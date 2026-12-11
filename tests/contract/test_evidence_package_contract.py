"""Contract: a recorded piece of work can be exported and checked offline.

Binds what the README says about the evidence package to behaviour.

- Calls go through the registered MCP ``tools/call`` handler, the way a
  client's do, with every upstream mocked.
- The digest ``uniprot_evidence_package`` reports is the digest of the zip
  that ``uniprot-mcp --export-evidence`` writes in a separate process.
- The ``verify.py`` inside that zip passes when it runs alone: another
  interpreter, isolated mode, no site-packages. It fails once a stored
  response is changed.
- The verifier imports nothing outside the standard library, keeps to
  Python 3.8 syntax, and the built wheel carries it byte for byte.
- The same verifier passes on the capture recorded on 2026-10-15, which
  predates the file manifest.
- The package the server recorded live on 2026-12-11 still verifies, with
  this revision's verifier and with the copy it carries.
- A record that cannot be written reaches the client as an error and never
  as an answer.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
import respx
from hatchling.build import build_wheel
from mcp import types

from uniprot_mcp import evidence, evidence_verify
from uniprot_mcp.cache import CACHE_DIR_ENV, CACHE_READ_ONLY_ENV
from uniprot_mcp.client import PIN_RELEASE_ENV
from uniprot_mcp.server import mcp

ROOT = Path(__file__).resolve().parents[2]
CAPTURE = ROOT / "examples" / "captures" / "2026-10-15_tp53_r175h"
EXAMPLE = ROOT / "examples" / "captures" / "2026-12-11_tp53_r175h_evidence_package"
EXAMPLE_DIGEST = "704aa2ff4846453c91ca04e85efe878bdd7b229efcf80f9c87ed55146b8825b0"
EXAMPLE_ZIP = EXAMPLE / f"uniprot-evidence-{EXAMPLE_DIGEST[:16]}.zip"
VERIFIER = Path(evidence_verify.__file__)
VERIFIER_SOURCE = VERIFIER.read_bytes()

ENTRY_URL = "https://rest.uniprot.org/uniprotkb/P04637"
RELEASE = {"X-UniProt-Release": "2026_03", "X-UniProt-Release-Date": "02-September-2026"}
FASTA_TYPE = "text/plain;format=fasta"
FASTA = ">sp|P04637|P53_HUMAN Cellular tumor antigen p53\nMEEPQSDPSVEPPLSQETFSDLWKLL\n"
ENTRY = {
    "primaryAccession": "P04637",
    "entryType": "UniProtKB reviewed (Swiss-Prot)",
    "proteinDescription": {
        "recommendedName": {"fullName": {"value": "Cellular tumor antigen p53"}}
    },
    "genes": [{"geneName": {"value": "TP53"}}],
    "organism": {"scientificName": "Homo sapiens"},
    "sequence": {"length": 393, "molWeight": 43653},
    "comments": [],
    "features": [
        {
            "type": "Natural variant",
            "description": "in a sporadic cancer",
            "location": {"start": {"value": 175}, "end": {"value": 175}},
            "alternativeSequence": {"originalSequence": "R", "alternativeSequences": ["H"]},
        }
    ],
    "uniProtKBCrossReferences": [],
}


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Turn recording on in a fresh directory, as a fresh server process would."""
    directory = tmp_path / "record"
    monkeypatch.setenv(CACHE_DIR_ENV, str(directory))
    monkeypatch.delenv(CACHE_READ_ONLY_ENV, raising=False)
    monkeypatch.delenv(PIN_RELEASE_ENV, raising=False)
    monkeypatch.setattr(evidence, "_recorder", None)
    monkeypatch.setattr(evidence, "_recorder_dir", None)
    return directory


async def _call_tool(name: str, arguments: dict[str, object]) -> types.CallToolResult:
    """Invoke the registered MCP ``tools/call`` handler and return its result."""
    handler = mcp._mcp_server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )
    return (await handler(request)).root


def _text(result: types.CallToolResult) -> str:
    (content,) = result.content
    assert content.type == "text"
    return content.text


def _run(*command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a command in another process, with recording variables as this test set them."""
    return subprocess.run(
        command, cwd=cwd, env=dict(os.environ), capture_output=True, text=True, timeout=120
    )


def _unpack(archive: Path, target: Path) -> Path:
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target)
    return target


def _packaged_calls_and_verifier(archive: Path) -> tuple[list[dict[str, object]], bytes]:
    with zipfile.ZipFile(archive) as bundle:
        return json.loads(bundle.read("tool_outputs.json")), bundle.read("verify.py")


def _replace_first_stored_body(unpacked: Path) -> str:
    """Overwrite one stored response in an unpacked package; return its file name."""
    (body, *_) = sorted((unpacked / "upstream").iterdir())
    body.write_bytes(gzip.compress(b'{"primaryAccession": "P99999"}', mtime=0))
    return body.name


def _block_the_journal(store: Path) -> None:
    """Put a file where the journal directory belongs, so no record can be written."""
    sessions = store / "evidence" / "sessions"
    sessions.parent.mkdir(parents=True)
    sessions.write_text("a file where the directory should be")


async def test_recorded_work_exports_to_the_reported_digest_and_verifies_alone(
    store: Path, tmp_path: Path
) -> None:
    with respx.mock(base_url="https://rest.uniprot.org", assert_all_called=True) as router:
        router.get("/uniprotkb/P04637", headers={"accept": FASTA_TYPE}).mock(
            return_value=httpx.Response(
                200, text=FASTA, headers={**RELEASE, "content-type": FASTA_TYPE}
            )
        )
        router.get("/uniprotkb/P04637").mock(
            return_value=httpx.Response(200, json=ENTRY, headers=RELEASE)
        )
        results = [
            await _call_tool("uniprot_get_entry", {"accession": "P04637"}),
            await _call_tool(
                "uniprot_get_entry", {"accession": "P04637", "response_format": "json"}
            ),
            await _call_tool("uniprot_get_sequence", {"accession": "P04637"}),
            await _call_tool("uniprot_lookup_variant", {"accession": "P04637", "change": "R175H"}),
            await _call_tool("uniprot_get_entry", {"accession": "not an accession"}),
            await _call_tool("uniprot_replay_from_cache", {"url": ENTRY_URL}),
        ]
    assert [bool(result.isError) for result in results] == [False, False, False, False, True, False]

    reported = json.loads(
        _text(await _call_tool("uniprot_evidence_package", {"response_format": "json"}))
    )
    asked_again = await _call_tool("uniprot_evidence_package", {"response_format": "json"})
    assert json.loads(_text(asked_again)) == reported  # asking does not move the digest
    assert reported["recording"] is True
    assert (reported["answers"], reported["upstream_records"]) == (6, 4)
    assert not (store / "exports").exists()  # no tool wrote a package

    # A person writes the package, in another process, with the console entry point.
    exported = _run(
        sys.executable,
        "-c",
        "from uniprot_mcp.server import main; main()",
        "--export-evidence",
        cwd=tmp_path,
    )
    assert exported.returncode == 0, exported.stderr
    written = json.loads(exported.stdout)
    assert written["package_sha256"] == reported["package_sha256"]
    archive = Path(written["path"])
    assert archive == store / "exports" / reported["file_name"]

    # The answers in the package are the ones the client received.
    calls, packaged_verifier = _packaged_calls_and_verifier(archive)
    assert packaged_verifier == VERIFIER_SOURCE
    assert [call["tool"] for call in calls] == [
        "uniprot_get_entry",
        "uniprot_get_entry",
        "uniprot_get_sequence",
        "uniprot_lookup_variant",
        "uniprot_get_entry",
        "uniprot_replay_from_cache",
    ]
    for call, result in zip(calls, results, strict=True):
        if result.isError:
            # The SDK puts its own prefix before the message the tool raised.
            assert call["outcome"] == "error" and _text(result).endswith(call["output"])
        else:
            assert call["outcome"] == "ok" and _text(result) == call["output"]

    # The packaged verifier, alone: isolated mode, no site-packages, no project.
    unpacked = _unpack(archive, tmp_path / "unpacked")
    alone = _run(sys.executable, "-I", "-S", str(unpacked / "verify.py"), cwd=tmp_path)
    assert alone.returncode == 0, alone.stdout + alone.stderr
    assert (
        f"Package digest (SHA-256 of MANIFEST.sha256): {reported['package_sha256']}" in alone.stdout
    )
    assert "RESULT: PASS" in alone.stdout
    # README, the two indexes, verify.py and two distinct bodies (the entry, the FASTA).
    assert "[PASS] Files match the manifest: 6 files listed" in alone.stdout
    assert "[PASS] Stored responses reproduce their recorded digests: 4 responses" in alone.stdout
    assert "[PASS] Recorded answers are intact: 6 answers" in alone.stdout
    assert "[PASS] Answers quote digests of their own stored responses" in alone.stdout
    on_the_zip = _run(
        sys.executable,
        "-I",
        "-S",
        str(unpacked / "verify.py"),
        str(archive),
        "--json",
        cwd=tmp_path,
    )
    assert on_the_zip.returncode == 0 and json.loads(on_the_zip.stdout)["ok"] is True

    # One stored response changed: the same command now fails, and says where.
    body_name = _replace_first_stored_body(unpacked)
    altered = _run(sys.executable, "-I", "-S", str(unpacked / "verify.py"), cwd=tmp_path)
    assert altered.returncode == 1
    assert "RESULT: FAIL" in altered.stdout
    assert f"upstream/{body_name} does not match its manifest digest" in altered.stdout
    assert "stored bytes do not match raw_sha256" in altered.stdout


async def test_record_that_cannot_be_written_reaches_the_client_as_an_error(store: Path) -> None:
    _block_the_journal(store)
    with respx.mock(base_url="https://rest.uniprot.org") as router:
        router.get("/uniprotkb/P04637").mock(
            return_value=httpx.Response(200, json=ENTRY, headers=RELEASE)
        )
        result = await _call_tool("uniprot_get_entry", {"accession": "P04637"})
    assert result.isError is True
    message = _text(result)
    assert "The evidence journal could not be written, so no answer was returned." in message
    assert f"{CACHE_READ_ONLY_ENV}=1" in message
    assert "TP53" not in message and "Cellular tumor antigen" not in message
    assert str(store) not in message and "Traceback" not in message


def test_verifier_imports_only_the_standard_library() -> None:
    tree = ast.parse(VERIFIER.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "the verifier must not use a relative import"
            imported.add((node.module or "").split(".")[0])
    assert imported, "no imports found: the check is not looking at the verifier"
    assert imported <= sys.stdlib_module_names, sorted(imported - sys.stdlib_module_names)


def test_verifier_keeps_to_python_3_8_syntax() -> None:
    """The recipient of a package may have an older interpreter than this project needs."""
    ast.parse(VERIFIER_SOURCE, feature_version=(3, 8))
    with pytest.raises(SyntaxError):  # the check does reject newer syntax
        ast.parse("match x:\n    case 1:\n        pass\n", feature_version=(3, 8))


def test_built_wheel_carries_the_verifier_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package gets its ``verify.py`` from the installed distribution."""
    monkeypatch.chdir(ROOT)
    wheel = tmp_path / build_wheel(str(tmp_path))
    with zipfile.ZipFile(wheel) as built:
        assert built.read("uniprot_mcp/evidence_verify.py") == VERIFIER_SOURCE
        assert "uniprot_mcp/evidence.py" in built.namelist()


@pytest.mark.skipif(
    not (CAPTURE / "capture_manifest.json").exists(), reason="capture data not present"
)
def test_verifier_passes_on_the_capture_recorded_before_the_manifest_existed() -> None:
    report = evidence_verify.verify_package(CAPTURE)
    assert report["ok"] is True
    assert report["package_sha256"] is None
    assert {check["id"]: check["status"] for check in report["checks"]} == {
        "files": "SKIPPED",
        "records": "PASS",
        "answers": "PASS",
        "citations": "PASS",
    }
    assert (report["upstream_records"], report["answers"]) == (7, 5)


@pytest.mark.skipif(not EXAMPLE_ZIP.exists(), reason="example package not present")
def test_package_recorded_live_on_2026_12_11_still_verifies(tmp_path: Path) -> None:
    """A package written by an earlier revision must stay checkable."""
    report = evidence_verify.verify_package(EXAMPLE_ZIP)
    assert report["ok"] is True
    assert {check["id"]: check["status"] for check in report["checks"]} == {
        "files": "PASS",
        "records": "PASS",
        "answers": "PASS",
        "citations": "PASS",
    }
    assert report["package_sha256"] == EXAMPLE_DIGEST
    assert (report["upstream_records"], report["answers"]) == (7, 5)

    calls, packaged_verifier = _packaged_calls_and_verifier(EXAMPLE_ZIP)
    assert [call["tool"] for call in calls] == [
        "uniprot_search",
        "uniprot_features_at_position",
        "uniprot_lookup_variant",
        "uniprot_resolve_clinvar",
        "uniprot_get_alphafold_confidence",
    ]
    assert all(call["outcome"] == "ok" for call in calls)

    # The verifier the package carries, alone, as its recipient would run it.
    unpacked = _unpack(EXAMPLE_ZIP, tmp_path / "unpacked")
    assert (unpacked / "verify.py").read_bytes() == packaged_verifier
    alone = _run(sys.executable, "-I", "-S", str(unpacked / "verify.py"), cwd=tmp_path)
    assert alone.returncode == 0, alone.stdout + alone.stderr
    assert f"Package digest (SHA-256 of MANIFEST.sha256): {EXAMPLE_DIGEST}" in alone.stdout
    assert "RESULT: PASS" in alone.stdout

    # The README beside the file states the digest of the package and of the zip.
    readme = (EXAMPLE / "README.md").read_text(encoding="utf-8")
    assert EXAMPLE_DIGEST in readme
    assert hashlib.sha256(EXAMPLE_ZIP.read_bytes()).hexdigest() in readme


def test_readme_says_what_a_pass_does_not_show() -> None:
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    for statement in (
        "Recording fails closed: when a record cannot be written, the tool returns an error and no answer.",
        "A pass does not authenticate UniProt, NCBI or AlphaFold DB as the origin of the bytes",
        "nothing is signed: a package rebuilt with different content also verifies",
        "A pass says nothing about whether an answer is scientifically correct.",
    ):
        assert statement in readme, f"README.md no longer states: {statement!r}"
