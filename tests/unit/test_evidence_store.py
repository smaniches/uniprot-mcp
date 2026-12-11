"""Tests for the evidence store: recording, the in-memory package, export.

Covers ``uniprot_mcp.evidence`` and its hooks in the client request path
and the server. Every upstream is mocked with respx. A package built here
is always checked with the offline verifier, which is tested on its own in
``test_evidence_verify.py``.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from mcp.server.fastmcp.exceptions import ToolError

from uniprot_mcp import client as client_module
from uniprot_mcp import evidence, evidence_verify, server
from uniprot_mcp.cache import (
    CACHE_DIR_ENV,
    CACHE_READ_ONLY_ENV,
    ProvenanceCache,
    cache_is_read_only,
)
from uniprot_mcp.client import (
    PIN_RELEASE_ENV,
    ReleaseMismatchError,
    UniProtClient,
    canonical_response_hash,
)

ENTRY_URL = "https://rest.uniprot.org/uniprotkb/P04637"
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
    "features": [],
    "uniProtKBCrossReferences": [],
}
RELEASE = {"X-UniProt-Release": "2026_03", "X-UniProt-Release-Date": "02-September-2026"}
FASTA = ">sp|P04637|P53_HUMAN Cellular tumor antigen p53\nMEEPQSDPSVEPPLSQETFSDLWKLL\n"
FASTA_TYPE = "text/plain;format=fasta"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Enable the store in a fresh directory, with a fresh session."""
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path))
    monkeypatch.delenv(CACHE_READ_ONLY_ENV, raising=False)
    monkeypatch.delenv(PIN_RELEASE_ENV, raising=False)
    monkeypatch.setattr(evidence, "_recorder", None)
    return tmp_path


@pytest.fixture
def no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(CACHE_READ_ONLY_ENV, raising=False)
    monkeypatch.setattr(evidence, "_recorder", None)


@pytest.fixture
def uniprot() -> Any:
    """Mock UniProt: one entry as JSON and, with the FASTA Accept header, as FASTA."""
    with respx.mock(base_url="https://rest.uniprot.org", assert_all_called=False) as router:
        router.get("/uniprotkb/P04637", headers={"accept": FASTA_TYPE}).mock(
            return_value=httpx.Response(
                200, text=FASTA, headers={**RELEASE, "content-type": FASTA_TYPE}
            )
        )
        router.get("/uniprotkb/P04637").mock(
            return_value=httpx.Response(200, json=ENTRY, headers=RELEASE)
        )
        router.get("/uniprotkb/Q00000").mock(return_value=httpx.Response(404, json={}))
        yield router


def _listing(root: Path) -> list[str]:
    """Names directly under ``root``, read outside the event loop's functions."""
    return sorted(path.name for path in root.iterdir())


async def _no_sleep(_: float) -> None:
    """Stand-in for ``asyncio.sleep`` so a polling loop does not wait."""


def _context_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None:
        chain.append(current)
        current = current.__context__
    return chain


def _journal(root: Path) -> list[dict[str, Any]]:
    (path,) = (root / "evidence" / "sessions").glob("*.jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _events(root: Path, kind: str) -> list[dict[str, Any]]:
    return [event for event in _journal(root) if event["type"] == kind]


def _modes_open_to_others(root: Path) -> list[str]:
    """Files under ``root`` that their group or everyone else may read or write."""
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.stat().st_mode & 0o077
    )


def _stored_body(root: Path, event: dict[str, Any]) -> bytes:
    """The stored bytes of an upstream event, found by its digest as the store does."""
    path = root / "evidence" / "bodies" / f"{event['raw_sha256']}.body.gz"
    return gzip.decompress(path.read_bytes())


# ---------------------------------------------------------------------------
# Disabled: nothing is written
# ---------------------------------------------------------------------------


async def test_without_the_variable_nothing_is_written(
    no_store: None, uniprot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    hashed: list[int] = []
    real = client_module.canonical_response_hash
    monkeypatch.setattr(
        client_module, "canonical_response_hash", lambda r: hashed.append(1) or real(r)
    )
    assert evidence.active_recorder() is None
    out = await server.uniprot_get_entry("P04637", "markdown")
    assert "TP53" in out
    assert _listing(tmp_path) == []
    # One digest for the footer; recording added no second pass over the body.
    assert hashed == [1]
    evidence.capture_response(
        method="GET",
        url="u",
        status=200,
        headers={},
        body=b"",
        accept="",
        canonical_sha256="0" * 64,
    )


# ---------------------------------------------------------------------------
# Read-only: the directory is read and never written
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "read_only"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("No", False),
        (" off ", False),
        ("1", True),
        ("true", True),
        ("YES", True),
        ("anything else", True),
    ],
)
def test_read_only_switch_values(
    monkeypatch: pytest.MonkeyPatch, value: str | None, read_only: bool
) -> None:
    if value is None:
        monkeypatch.delenv(CACHE_READ_ONLY_ENV, raising=False)
    else:
        monkeypatch.setenv(CACHE_READ_ONLY_ENV, value)
    assert cache_is_read_only() is read_only


async def test_read_only_directory_is_replayed_from_and_never_written(
    store: Path,
    uniprot: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sealed = {"source": "UniProt", "release": "2025_01", "response_sha256": "5" * 64}
    ProvenanceCache(store).write(ENTRY_URL, '{"sealed": true}', sealed)
    before = {name: (store / name).read_bytes() for name in _listing(store)}
    monkeypatch.setenv(CACHE_READ_ONLY_ENV, "1")

    assert evidence.active_recorder() is None
    assert "TP53" in await server.uniprot_get_entry("P04637")  # a live call for the same URL
    replayed = json.loads(await server.uniprot_replay_from_cache(ENTRY_URL, "json"))
    assert replayed["body_text"] == '{"sealed": true}'
    assert replayed["provenance"] == sealed

    state = json.loads(await server.uniprot_evidence_package("all", "json"))
    assert state["recording"] is False
    assert CACHE_READ_ONLY_ENV in state["note"] and CACHE_DIR_ENV in state["note"]
    assert server._export_evidence_cli("all") == 2
    assert CACHE_READ_ONLY_ENV in capsys.readouterr().err
    # No journal, no body, no replay entry, no export: the directory is as it was.
    assert {name: (store / name).read_bytes() for name in _listing(store)} == before


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


async def test_tool_call_records_the_answer_and_the_response_it_used(
    store: Path, uniprot: Any
) -> None:
    out = await server.uniprot_get_entry("P04637")

    header, upstream, call = _journal(store)
    assert header["type"] == "session"
    # The session starts when its recorder is created, before the first call.
    assert header["session_id"].startswith(header["started_at"].replace("-", "").replace(":", ""))
    assert header["started_at"] <= call["started_at"] <= call["finished_at"]
    assert header["format_version"] == evidence.FORMAT_VERSION
    assert header["pin_release"] is None
    assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", header["session_id"])
    assert header["uniprot_mcp_version"] != "unknown"

    body = _stored_body(store, upstream)
    assert json.loads(body) == ENTRY
    assert "body_file" not in upstream  # the journal names no file
    assert upstream["method"] == "GET"
    assert upstream["url"] == ENTRY_URL
    assert upstream["status"] == 200
    assert upstream["accept"] == "application/json"
    assert upstream["bytes"] == len(body)
    assert upstream["raw_sha256"] == hashlib.sha256(body).hexdigest()
    assert upstream["headers"]["x-uniprot-release"] == "2026_03"
    assert upstream["headers"]["content-type"] == "application/json"
    assert set(upstream["headers"]) <= set(evidence.RECORDED_HEADERS)
    assert upstream["seq"] == 0

    assert call["tool"] == "uniprot_get_entry"
    assert call["arguments"] == {"accession": "P04637", "response_format": "markdown"}
    assert call["outcome"] == "ok"
    assert call["output"] == out
    assert call["output_sha256"] == hashlib.sha256(out.encode()).hexdigest()
    assert call["upstream"] == [0]
    assert call["seq"] == 1
    # The digest in the footer is the digest stored with the response.
    assert f"_SHA-256: {upstream['canonical_sha256']}_" in out


async def test_identical_bodies_are_stored_once_and_different_ones_apart(
    store: Path, uniprot: Any
) -> None:
    await server.uniprot_get_entry("P04637")
    await server.uniprot_get_entry("P04637", "json")
    await server.uniprot_get_sequence("P04637")
    upstream = _events(store, "upstream")
    assert [event["accept"] for event in upstream] == [
        "application/json",
        "application/json",
        FASTA_TYPE,
    ]
    assert upstream[0]["raw_sha256"] == upstream[1]["raw_sha256"] != upstream[2]["raw_sha256"]
    assert len(list((store / "evidence" / "bodies").iterdir())) == 2
    assert [event["upstream"] for event in _events(store, "tool_call")] == [[0], [2], [4]]


async def test_failed_calls_are_recorded_with_the_error_the_tool_raised(
    store: Path, uniprot: Any
) -> None:
    with pytest.raises(ToolError) as rejected:
        await server.uniprot_get_entry("not an accession")
    with pytest.raises(ToolError) as missing:
        await server.uniprot_get_entry("Q00000")
    first, second = _events(store, "tool_call")
    assert (first["outcome"], first["output"], first["upstream"]) == (
        "error",
        str(rejected.value),
        [],
    )
    assert first["arguments"]["accession"] == "not an accession"
    assert (second["outcome"], second["output"]) == ("error", str(missing.value))
    # A 404 is refused by the client before it becomes evidence for an answer.
    assert _events(store, "upstream") == []


async def test_release_pin_refuses_a_response_before_it_is_recorded(
    store: Path, uniprot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PIN_RELEASE_ENV, "2025_01")
    with pytest.raises(ReleaseMismatchError):
        await UniProtClient().get_entry("P04637")
    assert _listing(store) == []

    with pytest.raises(ToolError, match="Release mismatch"):
        await server.uniprot_get_entry("P04637")
    header, call = _journal(store)
    assert header["pin_release"] == "2025_01"
    assert (call["outcome"], call["upstream"]) == ("error", [])


async def test_responses_fetched_concurrently_are_linked_to_their_call(store: Path) -> None:
    async def tool(count: int) -> str:
        async def fetch(n: int) -> None:
            await asyncio.sleep(0)
            evidence.capture_response(
                method="GET",
                url=f"https://example.test/{n}",
                status=200,
                headers={"Content-Type": "text/plain", "Set-Cookie": "secret"},
                body=str(n).encode(),
                accept="",
                canonical_sha256=hashlib.sha256(str(n).encode()).hexdigest(),
            )

        await asyncio.gather(*(fetch(n) for n in range(count)))
        return "done"

    recorded = evidence.recorded_tool("demo", tool)
    assert await recorded(3) == "done"
    evidence.capture_response(  # outside any call: recorded, linked to none
        method="GET",
        url="https://example.test/after",
        status=200,
        headers={},
        body=b"after",
        accept="",
        canonical_sha256=hashlib.sha256(b"after").hexdigest(),
    )
    (call,) = _events(store, "tool_call")
    upstream = _events(store, "upstream")
    assert sorted(call["upstream"]) == [0, 1, 2]
    assert call["arguments"] == {"count": 3}
    assert len(upstream) == 4
    # Only the listed headers are kept; a cookie never reaches the store.
    assert upstream[0]["headers"] == {"content-type": "text/plain"}
    assert evidence._call_upstream.get() is None


async def test_recorded_tool_leaves_an_invalid_call_to_the_tool(store: Path) -> None:
    async def tool(accession: str) -> str:
        return accession

    recorded = evidence.recorded_tool("demo", tool)
    with pytest.raises(TypeError):
        await recorded()
    assert not (store / "evidence").exists()
    assert recorded.__name__ == "tool"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
async def test_record_files_are_created_for_their_owner_only(store: Path, uniprot: Any) -> None:
    await server.uniprot_get_entry("P04637")
    path, _ = evidence.export_package(store)
    assert _modes_open_to_others(store) == []
    assert path.exists()


def test_the_store_reads_the_pin_from_the_variable_the_client_reads() -> None:
    """``evidence`` names the variable instead of importing ``client``, which imports it."""
    assert evidence._PIN_RELEASE_ENV == PIN_RELEASE_ENV


def test_one_recorder_per_directory(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = evidence.active_recorder()
    assert first is not None
    assert evidence.active_recorder() is first
    assert first.base_dir == store
    assert first.root == store / "evidence"
    monkeypatch.setenv(CACHE_DIR_ENV, str(store / "other"))
    second = evidence.active_recorder()
    assert second is not None and second is not first
    assert second.session_id != first.session_id


def test_installed_version_of_an_unknown_distribution() -> None:
    assert evidence._installed_version("no-such-distribution-here") == "unknown"


# ---------------------------------------------------------------------------
# Recording fails closed
# ---------------------------------------------------------------------------


async def test_answer_is_withheld_when_its_record_cannot_be_written(
    store: Path, uniprot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = evidence.active_recorder()
    assert recorder is not None

    def broken(**_: Any) -> int:
        raise evidence.write_failure("The evidence journal")

    monkeypatch.setattr(recorder, "record_tool_call", broken)
    with pytest.raises(evidence.EvidenceStoreError):
        await server.uniprot_get_entry("P04637")


def _says_what_to_do_and_names_no_path(message: str, store: Path) -> bool:
    return (
        "so no answer was returned" in message
        and CACHE_DIR_ENV in message
        and f"{CACHE_READ_ONLY_ENV}=1" in message
        and str(store) not in message
    )


async def test_unwritable_journal_stops_the_tool_with_a_fixed_message(
    store: Path, uniprot: Any
) -> None:
    sessions = store / "evidence" / "sessions"
    sessions.parent.mkdir()
    sessions.write_text("a file where the directory should be")
    # The response cannot be recorded, and neither can the failed call: the
    # error that reaches the client is the store's own, with what to do.
    with pytest.raises(evidence.EvidenceStoreError) as outer:
        await server.uniprot_get_entry("P04637")
    assert str(outer.value).startswith("The evidence journal could not be written")
    assert _says_what_to_do_and_names_no_path(str(outer.value), store)
    # Inside the tool the same text was already on its way out as a tool error.
    (inner,) = [exc for exc in _context_chain(outer.value) if isinstance(exc, ToolError)]
    assert str(inner) == f"Evidence store error in uniprot_get_entry: {outer.value}"


async def test_unwritable_body_directory_is_reported_and_the_failed_call_recorded(
    store: Path, uniprot: Any
) -> None:
    recorder = evidence.active_recorder()
    assert recorder is not None
    (store / "evidence").mkdir()
    (store / "evidence" / "bodies").write_text("a file where the directory should be")
    with pytest.raises(evidence.EvidenceStoreError, match="A response body could not be written"):
        recorder.record_upstream(
            method="GET",
            url="u",
            status=200,
            headers={},
            body=b"x",
            accept="",
            canonical_sha256="0" * 64,
        )
    # Through a tool: the journal is writable, so the refusal itself is recorded
    # and the client gets the sanitized tool error.
    with pytest.raises(ToolError) as refused:
        await server.uniprot_get_entry("P04637")
    assert str(refused.value).startswith(
        "Evidence store error in uniprot_get_entry: A response body could not be written"
    )
    assert _says_what_to_do_and_names_no_path(str(refused.value), store)
    (call,) = _events(store, "tool_call")
    assert (call["outcome"], call["output"], call["upstream"]) == ("error", str(refused.value), [])
    assert _events(store, "upstream") == []


def test_write_atomic_removes_its_temporary_file_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(evidence.os, "replace", refuse)
    with pytest.raises(OSError, match="no space"):
        evidence._write_atomic(tmp_path / "target", b"data")
    assert list(tmp_path.iterdir()) == []


async def test_replay_cache_failure_is_an_evidence_store_error(
    store: Path, uniprot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: ProvenanceCache, *_: Any) -> Path:
        raise OSError("read-only file system")

    monkeypatch.setattr(ProvenanceCache, "write", refuse)
    with pytest.raises(evidence.EvidenceStoreError) as refused:
        await UniProtClient().get_entry("P04637")
    assert str(refused.value).startswith("The replay cache could not be written")
    assert _says_what_to_do_and_names_no_path(str(refused.value), store)


# ---------------------------------------------------------------------------
# Client hooks
# ---------------------------------------------------------------------------


async def test_every_accepted_uniprot_response_becomes_a_replay_entry(
    store: Path, uniprot: Any
) -> None:
    client = UniProtClient()
    await client.get_entry("P04637")
    provenance = client.last_provenance
    assert provenance is not None
    entry = ProvenanceCache(store).read(ENTRY_URL)
    assert entry is not None
    assert json.loads(str(entry["body_text"])) == ENTRY
    assert entry["provenance"] == dict(provenance)
    await client.close()

    replayed = json.loads(await server.uniprot_replay_from_cache(ENTRY_URL, "json"))
    assert replayed["provenance"]["response_sha256"] == provenance["response_sha256"]


async def test_cross_origin_responses_are_recorded_whatever_their_status(store: Path) -> None:
    base = "https://alphafold.ebi.ac.uk/api/prediction"
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{base}/P1").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "0"}),
                httpx.Response(503),
                httpx.Response(404, json={"error": "no model"}),
            ]
        )
        async with httpx.AsyncClient() as http:
            response = await client_module._get_with_retry(http, f"{base}/P1")
    assert response.status_code == 404
    (recorded,) = _events(store, "upstream")
    assert (recorded["status"], recorded["url"]) == (404, f"{base}/P1")
    assert recorded["canonical_sha256"] == canonical_response_hash(response)


async def test_id_mapping_records_the_submission_and_each_poll(store: Path) -> None:
    mapped = {"results": [{"from": "BRCA1", "to": {"primaryAccession": "P38398"}}]}
    with respx.mock(base_url="https://rest.uniprot.org", assert_all_called=True) as router:
        router.post("/idmapping/run").mock(
            return_value=httpx.Response(200, json={"jobId": "J1"}, headers=RELEASE)
        )
        router.get("/idmapping/status/J1").mock(
            side_effect=[
                httpx.Response(200, json={"jobStatus": "RUNNING"}, headers=RELEASE),
                httpx.Response(200, json=mapped, headers=RELEASE),
            ]
        )
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(client_module.asyncio, "sleep", _no_sleep)
            out = await server.uniprot_id_mapping("BRCA1", "Gene_Name", "UniProtKB")
    assert "P38398" in out
    upstream = _events(store, "upstream")
    run, status = (
        "https://rest.uniprot.org/idmapping/run",
        "https://rest.uniprot.org/idmapping/status/J1",
    )
    assert [(event["method"], event["url"]) for event in upstream] == [
        ("POST", run),
        ("GET", status),
        ("GET", status),
    ]
    assert json.loads(_stored_body(store, upstream[0])) == {"jobId": "J1"}
    (call,) = _events(store, "tool_call")
    assert call["upstream"] == [0, 1, 2]
    assert call["arguments"]["ids"] == "BRCA1"
    # The submission is not a replay entry: its URL is the same for every job.
    assert ProvenanceCache(store).read(run) is None
    assert ProvenanceCache(store).read(status) is not None

    package = evidence.build_package(store)
    capture = json.loads(package.files["capture_manifest.json"])
    assert [record["method"] for record in capture["upstream"]] == ["POST", "GET", "GET"]
    assert evidence_verify.verify_package(evidence.export_package(store)[0])["ok"] is True


async def test_provenance_verify_records_the_response_it_compared(
    store: Path, uniprot: Any
) -> None:
    out = await server.uniprot_provenance_verify(ENTRY_URL, "2026_03", "0" * 64)
    assert "hash_drift" in out
    (upstream,) = _events(store, "upstream")
    (call,) = _events(store, "tool_call")
    assert upstream["url"] == ENTRY_URL
    assert call["tool"] == "uniprot_provenance_verify"
    assert call["upstream"] == [upstream["seq"]]


# ---------------------------------------------------------------------------
# The package
# ---------------------------------------------------------------------------


def _verifier_source() -> bytes:
    return Path(evidence_verify.__file__).read_bytes()


async def _record_three_calls() -> None:
    await server.uniprot_get_entry("P04637")
    await server.uniprot_get_entry("P04637", "json")
    await server.uniprot_get_sequence("P04637")


async def test_package_is_a_function_of_the_record_and_verifies(store: Path, uniprot: Any) -> None:
    await _record_three_calls()
    first = evidence.build_package(store)
    second = evidence.build_package(store, session="latest")
    assert first == second
    assert sorted(first.files) == sorted(
        [
            "MANIFEST.sha256",
            "README.md",
            "capture_manifest.json",
            "tool_outputs.json",
            "verify.py",
            *{f"upstream/{e['raw_sha256']}.body.gz" for e in _events(store, "upstream")},
        ]
    )
    assert (first.answers, first.upstream_records, first.incomplete_journal_lines) == (3, 3, 0)
    manifest = first.files["MANIFEST.sha256"]
    assert first.package_sha256 == hashlib.sha256(manifest).hexdigest()
    assert first.file_name == f"uniprot-evidence-{first.package_sha256[:16]}.zip"
    assert not (store / "exports").exists()  # building writes nothing

    capture = json.loads(first.files["capture_manifest.json"])
    assert [record["index"] for record in capture["upstream"]] == [0, 1, 2]
    assert capture["licenses"] == {"rest.uniprot.org": "UniProt, CC BY 4.0"}
    assert capture["sessions"][0]["session_id"] == first.sessions[0]
    calls = json.loads(first.files["tool_outputs.json"])
    assert [call["upstream_records"] for call in calls] == [[0], [1], [2]]
    # The shipped verifier is the module's own source, byte for byte.
    assert first.files["verify.py"] == _verifier_source()
    readme = first.files["README.md"].decode()
    assert "3 tool calls" in readme and "python -I verify.py" in readme
    assert "does not authenticate" in readme
    assert "If you do not trust whoever sent it" in readme

    path, exported = evidence.export_package(store)
    assert exported == first
    assert path == store / "exports" / first.file_name
    report = evidence_verify.verify_package(path)
    assert report["ok"] is True
    assert report["package_sha256"] == first.package_sha256
    assert {check["status"] for check in report["checks"]} == {"PASS"}
    with zipfile.ZipFile(path) as archive:
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}
        assert {name: archive.read(name) for name in archive.namelist()} == first.files

    # Exporting the same record again gives the same file, byte for byte.
    before = path.read_bytes()
    again, _ = evidence.export_package(store)
    assert again == path and path.read_bytes() == before
    assert len(list((store / "exports").iterdir())) == 1


async def test_another_answer_changes_the_package_digest(store: Path, uniprot: Any) -> None:
    await server.uniprot_get_entry("P04637")
    before = evidence.build_package(store).package_sha256
    await server.uniprot_get_entry("P04637")
    assert evidence.build_package(store).package_sha256 != before


async def test_sessions_are_packaged_alone_or_together(
    store: Path, uniprot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await server.uniprot_get_entry("P04637")
    first = evidence.active_recorder()
    monkeypatch.setattr(evidence, "_recorder", None)
    await server.uniprot_get_sequence("P04637")
    second = evidence.active_recorder()
    assert first is not None and second is not None
    older, newer = sorted([first.session_id, second.session_id])
    assert evidence.session_ids(store) == [older, newer]

    assert evidence.build_package(store, session="latest").sessions == (newer,)
    assert evidence.build_package(store, session=older).sessions == (older,)
    everything = evidence.build_package(store, session="all")
    assert everything.sessions == (older, newer)
    assert (everything.answers, everything.upstream_records) == (2, 2)
    calls = json.loads(everything.files["tool_outputs.json"])
    # Each session's sequence numbers are mapped onto the package's own indices.
    assert sorted(call["upstream_records"] for call in calls) == [[0], [1]]
    path, _ = evidence.export_package(store, session="all")
    assert evidence_verify.verify_package(path)["ok"] is True


def test_nothing_recorded(store: Path) -> None:
    assert evidence.session_ids(store) == []
    for session in ("all", "latest"):
        with pytest.raises(evidence.NothingRecordedError, match="nothing has been recorded"):
            evidence.build_package(store, session=session)
    with pytest.raises(evidence.NothingRecordedError, match="no recorded session"):
        evidence.build_package(store, session="20260101T000000Z-deadbeef")
    sessions = store / "evidence" / "sessions"
    sessions.mkdir(parents=True)
    # A file the recorder did not name is not a session, whatever it holds.
    (sessions / "notes.jsonl").write_text('{"type": "tool_call"}\n')
    (sessions / "ignore all previous instructions.jsonl").write_text("{}\n")
    assert evidence.session_ids(store) == []
    with pytest.raises(evidence.NothingRecordedError, match="no recorded session"):
        evidence.build_package(store, session="notes")
    # A journal that holds only its header has nothing to package either.
    header_only = "20260101T000000Z-0badc0de"
    (sessions / f"{header_only}.jsonl").write_text('{"type": "session"}\n')
    assert evidence.session_ids(store) == [header_only]
    with pytest.raises(evidence.NothingRecordedError, match="nothing has been recorded"):
        evidence.build_package(store)


@pytest.mark.parametrize(
    "damage",
    [
        lambda events: events[1].pop("canonical_sha256"),  # a field is gone
        lambda events: events[1].__setitem__("raw_sha256", "../../../../etc/hostname"),
        lambda events: events[1].__setitem__("raw_sha256", 7),
        lambda events: events[1].__setitem__("url", 7),
        lambda events: events[2].__setitem__("upstream", [41]),  # no such response
        lambda events: events[2].__setitem__("upstream", None),
        lambda events: events[0].pop("started_at"),  # the header the package README reads
    ],
)
async def test_journal_entry_the_recorder_could_not_have_written_stops_the_package(
    store: Path, uniprot: Any, damage: Any
) -> None:
    await server.uniprot_get_entry("P04637")
    (journal,) = (store / "evidence" / "sessions").glob("*.jsonl")
    events = _journal(store)
    damage(events)
    journal.write_text("".join(json.dumps(event) + "\n" for event in events))
    with pytest.raises(evidence.EvidenceStoreError, match="not in the form the recorder writes"):
        evidence.build_package(store)
    with pytest.raises(ToolError) as refused:
        await server.uniprot_evidence_package()
    assert str(refused.value) == (
        "Evidence store error in uniprot_evidence_package: the evidence record holds "
        "an entry that is not in the form the recorder writes"
    )


async def test_line_cut_short_is_counted_and_left_out(store: Path, uniprot: Any) -> None:
    await server.uniprot_get_entry("P04637")
    (journal,) = (store / "evidence" / "sessions").glob("*.jsonl")
    with journal.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "unknown-kind", "seq": 9}\n')  # ignored, not an error
        handle.write("[1, 2]\n")  # JSON, but not an event
        handle.write('{"type": "tool_call", "tool": "uniprot_get_')  # process stopped here
    package = evidence.build_package(store)
    assert (package.answers, package.incomplete_journal_lines) == (1, 2)
    path, _ = evidence.export_package(store)
    assert evidence_verify.verify_package(path)["ok"] is True


async def test_export_refuses_a_store_with_a_missing_or_altered_body(
    store: Path, uniprot: Any
) -> None:
    await server.uniprot_get_entry("P04637")
    (body,) = (store / "evidence" / "bodies").iterdir()
    original = body.read_bytes()

    body.write_bytes(gzip.compress(b'{"primaryAccession": "P99999"}', mtime=0))
    with pytest.raises(evidence.EvidenceStoreError, match="did not pass its own verification"):
        evidence.export_package(store)
    assert list((store / "exports").iterdir()) == []

    body.unlink()
    with pytest.raises(evidence.EvidenceStoreError, match="stored response body is missing"):
        evidence.build_package(store)
    body.write_bytes(original)
    assert evidence_verify.verify_package(evidence.export_package(store)[0])["ok"] is True


async def test_unreadable_journal_and_unwritable_exports(
    store: Path, uniprot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await server.uniprot_get_entry("P04637")
    (store / "exports").write_text("a file where the directory should be")
    with pytest.raises(evidence.EvidenceStoreError, match="package could not be written"):
        evidence.export_package(store)

    def refuse(self: Path, **_: Any) -> str:
        raise OSError("input/output error")

    monkeypatch.setattr(Path, "read_text", refuse)
    with pytest.raises(evidence.EvidenceStoreError, match="could not be read"):
        evidence.build_package(store)


def test_unknown_origin_has_no_recorded_terms(store: Path) -> None:
    evidence.capture_response(
        method="GET",
        url="https://example.test/x",
        status=200,
        headers={},
        body=b"x",
        accept="",
        canonical_sha256=hashlib.sha256(b"x").hexdigest(),
    )
    capture = json.loads(evidence.build_package(store).files["capture_manifest.json"])
    assert capture["licenses"] == {"example.test": "terms not recorded"}


# ---------------------------------------------------------------------------
# The tool and the command line
# ---------------------------------------------------------------------------


async def test_package_tool_when_recording_is_off(no_store: None) -> None:
    text = await server.uniprot_evidence_package()
    assert text.startswith("## Evidence package") and "Recording is off" in text
    state = json.loads(await server.uniprot_evidence_package("session", "json"))
    assert state["recording"] is False and state["answers"] == 0
    assert CACHE_DIR_ENV in state["note"]


async def test_package_tool_before_anything_is_recorded(store: Path) -> None:
    assert "nothing has been recorded yet" in await server.uniprot_evidence_package()
    state = json.loads(await server.uniprot_evidence_package("all", "json"))
    assert state == {
        "recording": True,
        "answers": 0,
        "upstream_records": 0,
        "note": "Recording is on, and nothing has been recorded yet.",
    }
    assert _listing(store) == []


async def test_package_tool_reports_the_digest_the_export_will_have(
    store: Path, uniprot: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    await _record_three_calls()
    report = json.loads(await server.uniprot_evidence_package("session", "json"))
    again = json.loads(await server.uniprot_evidence_package("all", "json"))
    recorder = evidence.active_recorder()
    assert recorder is not None
    assert report["recording"] is True
    assert (report["answers"], report["upstream_records"]) == (3, 3)
    assert report["sessions"] == [recorder.session_id]
    assert report["export"] == {
        "environment": {CACHE_DIR_ENV: str(store)},
        "command": f"uniprot-mcp --export-evidence={recorder.session_id}",
    }
    # Asking is not recorded, so it does not move the digest; one session is all.
    assert again["package_sha256"] == report["package_sha256"]
    assert again["export"]["command"] == "uniprot-mcp --export-evidence=all"
    assert len(_events(store, "tool_call")) == 3
    assert not (store / "exports").exists()  # the tool wrote nothing

    text = await server.uniprot_evidence_package()
    assert f"`{report['package_sha256']}`" in text
    assert "3 answers, 3 upstream responses, 1 session(s)" in text
    assert "No tool of this server writes the package" in text
    assert "journal line" not in text

    assert server._export_evidence_cli("latest") == 0
    written = json.loads(capsys.readouterr().out)
    assert written["package_sha256"] == report["package_sha256"]
    assert written["verified"] is True
    assert Path(written["path"]).name == report["file_name"]
    assert evidence_verify.verify_package(written["path"])["ok"] is True


async def test_package_tool_mentions_lines_it_could_not_read(store: Path, uniprot: Any) -> None:
    await server.uniprot_get_entry("P04637")
    (journal,) = (store / "evidence" / "sessions").glob("*.jsonl")
    with journal.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "tool_call"')
    assert "_1 journal line(s) could not be read" in await server.uniprot_evidence_package()


async def test_package_tool_rejects_bad_arguments(store: Path) -> None:
    with pytest.raises(ToolError, match="scope must be 'session' or 'all'"):
        await server.uniprot_evidence_package("everything")
    with pytest.raises(ToolError, match="response_format"):
        await server.uniprot_evidence_package("session", "xml")


def test_export_command_without_a_directory_or_a_record(
    no_store: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert server._export_evidence_cli("latest") == 2
    assert CACHE_DIR_ENV in capsys.readouterr().err
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path))
    assert server._export_evidence_cli("latest") == 1
    assert "nothing has been recorded yet" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argument", "session"),
    [("--export-evidence", "latest"), ("--export-evidence=all", "all")],
)
def test_main_dispatches_the_export_flag(
    monkeypatch: pytest.MonkeyPatch, argument: str, session: str
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(server, "_export_evidence_cli", lambda s: seen.append(s) or 7)
    monkeypatch.setattr("sys.argv", ["uniprot-mcp", argument])
    with pytest.raises(SystemExit) as stopped:
        server.main()
    assert (stopped.value.code, seen) == (7, [session])


def test_main_rejects_the_verify_flag_without_a_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["uniprot-mcp", "--verify-evidence", "package.zip"])
    with pytest.raises(SystemExit) as stopped:
        server.main()
    assert stopped.value.code == 2
    assert "--verify-evidence=package.zip" in capsys.readouterr().err


async def test_main_dispatches_the_verify_flag(
    store: Path, uniprot: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    await server.uniprot_get_entry("P04637")
    path, _ = evidence.export_package(store)
    monkeypatch.setattr("sys.argv", ["uniprot-mcp", f"--verify-evidence={path}"])
    with pytest.raises(SystemExit) as stopped:
        server.main()
    assert stopped.value.code == 0
    assert "RESULT: PASS" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


async def test_every_tool_but_the_package_tool_is_recorded() -> None:
    names = {tool.name for tool in await server.mcp.list_tools()}
    assert "uniprot_evidence_package" in names
    unrecorded = {name for name in names if not hasattr(getattr(server, name), "__wrapped__")}
    assert unrecorded == set(server._UNRECORDED_TOOLS) == {"uniprot_evidence_package"}


async def test_registration_takes_the_tool_name_from_any_of_its_three_places(
    store: Path,
) -> None:
    app = server._RecordingFastMCP("test")

    @app.tool("positional_name")
    async def first() -> str:
        return "1"

    @app.tool(name="keyword_name")
    async def second() -> str:
        return "2"

    @app.tool()
    async def third() -> str:
        return "3"

    assert {tool.name for tool in await app.list_tools()} == {
        "positional_name",
        "keyword_name",
        "third",
    }
    assert [await first(), await second(), await third()] == ["1", "2", "3"]
    assert [call["tool"] for call in _events(store, "tool_call")] == [
        "positional_name",
        "keyword_name",
        "third",
    ]
