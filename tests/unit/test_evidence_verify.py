"""Tests for the offline verifier, ``uniprot_mcp.evidence_verify``.

The packages here are written by hand, file by file, without the recorder
or the exporter, so the verifier is checked against an independent
construction of the format. Each tampering test changes one thing in a
package that passes and requires the matching check, and only that check,
to fail.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import warnings
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from uniprot_mcp import evidence_verify as ev
from uniprot_mcp.client import canonical_response_hash

URL_A = "https://rest.uniprot.org/uniprotkb/P04637"
URL_B = "https://rest.uniprot.org/uniprotkb/P04637.fasta"
BODY_A = b'{"primaryAccession": "P04637", "genes": [{"geneName": {"value": "TP53"}}]}'
BODY_B = b">sp|P04637|P53_HUMAN\nMEEPQSDPSV\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(data: bytes) -> str:
    obj = json.loads(data)
    return _sha(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode())


CANON_A = _canonical_json(BODY_A)
CANON_B = _sha(BODY_B)


def _record(index: int, url: str, body: bytes, content_type: str, canonical: str) -> dict:
    return {
        "index": index,
        "url": url,
        "status": 200,
        "received_at": "2026-12-11T00:00:00Z",
        "headers": {"content-type": content_type},
        "body_file": f"upstream/{_sha(body)}.body.gz",
        "raw_sha256": _sha(body),
        "canonical_sha256": canonical,
    }


def _answer(tool: str, output: str, links: list[int]) -> dict:
    return {
        "tool": tool,
        "arguments": {},
        "outcome": "ok",
        "output": output,
        "output_sha256": _sha(output.encode()),
        "upstream_records": links,
    }


def _footer(url: str, digest: str) -> str:
    return f"body\n\n---\n_Source: UniProt_\n_Query: {url}_\n_SHA-256: {digest}_\n_Accept: x_"


def _damaged_deflate(body: bytes) -> bytes:
    """A gzip member whose header is valid and whose compressed data is not."""
    data = bytearray(gzip.compress(body, mtime=0))
    data[10] ^= 0xFF  # the first byte after the ten-byte header
    return bytes(data)


def _files() -> dict[str, bytes]:
    """A two-response, three-answer package that passes every check."""
    records = [
        _record(0, URL_A, BODY_A, "application/json", CANON_A),
        _record(1, URL_B, BODY_B, "text/plain;format=fasta", CANON_B),
    ]
    answers = [
        _answer("uniprot_get_entry", _footer(URL_A, CANON_A), [0]),
        _answer("uniprot_get_sequence", f";URL: {URL_B}\n;SHA-256: {CANON_B}\n>sp|P04637", [1]),
        _answer("uniprot_get_entry", "Input error in uniprot_get_entry: bad accession", []),
    ]
    return {
        ev.CAPTURE_MANIFEST_NAME: json.dumps({"upstream": records}).encode(),
        ev.TOOL_OUTPUTS_NAME: json.dumps(answers).encode(),
        records[0]["body_file"]: gzip.compress(BODY_A, mtime=0),
        records[1]["body_file"]: gzip.compress(BODY_B, mtime=0),
        "README.md": b"readme\n",
    }


def _write(root: Path, files: dict[str, bytes], *, manifest: bool = True) -> Path:
    files = dict(files)
    if manifest and ev.MANIFEST_NAME not in files:
        listing = "".join(f"{_sha(files[name])}  {name}\n" for name in sorted(files))
        files[ev.MANIFEST_NAME] = listing.encode()
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _edit_json(files: dict[str, bytes], name: str, change: Any) -> dict[str, bytes]:
    data = json.loads(files[name])
    change(data)
    return {**files, name: json.dumps(data).encode()}


def _statuses(report: dict) -> dict[str, str]:
    return {check["id"]: check["status"] for check in report["checks"]}


def _failures(report: dict, check_id: str) -> list[str]:
    return next(c for c in report["checks"] if c["id"] == check_id)["failures"]


ALL_PASS = {"files": "PASS", "records": "PASS", "answers": "PASS", "citations": "PASS"}


# ---------------------------------------------------------------------------
# A package that passes
# ---------------------------------------------------------------------------


def test_valid_directory_passes_and_reports_its_digest(tmp_path: Path) -> None:
    root = _write(tmp_path, _files())
    report = ev.verify_package(root)
    assert report["ok"] is True
    assert _statuses(report) == ALL_PASS
    assert report["package_sha256"] == _sha((root / ev.MANIFEST_NAME).read_bytes())
    assert (report["upstream_records"], report["answers"]) == (2, 3)
    text = ev.format_report(report)
    assert "RESULT: PASS" in text
    assert report["package_sha256"] in text
    assert "does not authenticate" in text


def test_valid_zip_passes_with_the_same_digest(tmp_path: Path) -> None:
    root = _write(tmp_path / "dir", _files())
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                handle.write(path, path.relative_to(root).as_posix())
        handle.writestr("upstream/", b"")  # a directory entry is not a file
    assert ev.verify_package(archive) == {**ev.verify_package(root), "package": str(archive)}


def test_package_without_a_manifest_is_reported_as_unpinned(tmp_path: Path) -> None:
    report = ev.verify_package(_write(tmp_path, _files(), manifest=False))
    assert report["ok"] is True
    assert report["package_sha256"] is None
    assert _statuses(report) == {**ALL_PASS, "files": "SKIPPED"}
    assert "digest (SHA-256 of MANIFEST.sha256): none" in ev.format_report(report)


def test_answers_recorded_without_an_output_digest_are_counted(tmp_path: Path) -> None:
    def drop(answers: list[dict]) -> None:
        del answers[0]["output_sha256"]

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, drop)))
    assert report["ok"] is True
    answers = next(c for c in report["checks"] if c["id"] == "answers")
    assert answers["detail"] == "3 answers, 1 recorded without an output digest"


# ---------------------------------------------------------------------------
# Files check
# ---------------------------------------------------------------------------


def test_changed_file_fails_the_files_check_only(tmp_path: Path) -> None:
    root = _write(tmp_path, _files())
    (root / "README.md").write_bytes(b"edited\n")
    report = ev.verify_package(root)
    assert report["ok"] is False
    assert _statuses(report) == {**ALL_PASS, "files": "FAIL"}
    assert _failures(report, "files") == ["README.md does not match its manifest digest"]
    assert "RESULT: FAIL" in ev.format_report(report)


def test_added_and_removed_files_are_reported(tmp_path: Path) -> None:
    root = _write(tmp_path, _files())
    (root / "extra.txt").write_bytes(b"x")
    (root / "README.md").unlink()
    assert _failures(ev.verify_package(root), "files") == [
        "extra.txt is in the package but not in the manifest",
        "README.md is in the manifest but not in the package",
    ]


def test_files_left_by_the_system_do_not_turn_a_pass_into_a_fail(tmp_path: Path) -> None:
    root = _write(tmp_path, _files())
    for name in (".DS_Store", "upstream/Thumbs.db", "__pycache__/verify.cpython-312.pyc"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"left behind")
    report = ev.verify_package(root)
    assert report["ok"] is True and _statuses(report) == ALL_PASS
    (files_check,) = [check for check in report["checks"] if check["id"] == "files"]
    assert files_check["detail"].startswith("5 files listed; 3 unlisted file(s) left by")
    # Anything else that is unlisted still fails, also beside such a name.
    (root / "upstream" / "extra.body.gz").write_bytes(b"x")
    assert _failures(ev.verify_package(root), "files") == [
        "upstream/extra.body.gz is in the package but not in the manifest"
    ]


def test_file_left_by_the_system_is_checked_when_the_manifest_lists_it(tmp_path: Path) -> None:
    root = _write(tmp_path, {**_files(), ".DS_Store": b"listed"})
    assert ev.verify_package(root)["ok"] is True
    (root / ".DS_Store").write_bytes(b"changed")
    assert _failures(ev.verify_package(root), "files") == [
        ".DS_Store does not match its manifest digest"
    ]


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="needs symbolic links")
def test_symbolic_link_is_never_read_as_a_package_member(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"readme\n")  # the very bytes the manifest expects
    root = _write(tmp_path / "package", _files())
    (root / "README.md").unlink()
    (root / "README.md").symlink_to(outside)
    assert _failures(ev.verify_package(root), "files") == [
        "README.md is in the manifest but not in the package"
    ]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("not a manifest line", "MANIFEST.sha256 line 1 is malformed"),
        ("0" * 64 + "  ../outside", "MANIFEST.sha256 line 1 names an unsafe path"),
        ("0" * 64 + "  /etc/passwd", "MANIFEST.sha256 line 1 names an unsafe path"),
        ("0" * 64 + "  a\\b", "MANIFEST.sha256 line 1 names an unsafe path"),
    ],
)
def test_malformed_manifest_lines_fail(tmp_path: Path, line: str, expected: str) -> None:
    files = _files()
    listing = "".join(f"{_sha(files[name])}  {name}\n" for name in sorted(files))
    files[ev.MANIFEST_NAME] = (line + "\n" + listing).encode()
    assert expected in _failures(ev.verify_package(_write(tmp_path, files)), "files")


def test_file_listed_twice_fails(tmp_path: Path) -> None:
    files = _files()
    line = f"{_sha(files['README.md'])}  README.md\n"
    listing = "".join(f"{_sha(files[name])}  {name}\n" for name in sorted(files))
    files[ev.MANIFEST_NAME] = (listing + line).encode()
    assert "README.md is listed twice" in _failures(
        ev.verify_package(_write(tmp_path, files)), "files"
    )


# ---------------------------------------------------------------------------
# Records check
# ---------------------------------------------------------------------------


def test_swapped_body_fails_records_but_not_files(tmp_path: Path) -> None:
    """A body replaced together with its manifest line is caught by the digests."""
    files = _files()
    name = json.loads(files[ev.CAPTURE_MANIFEST_NAME])["upstream"][0]["body_file"]
    files[name] = gzip.compress(b'{"primaryAccession": "P99999"}', mtime=0)
    report = ev.verify_package(_write(tmp_path, files))
    assert _statuses(report) == {**ALL_PASS, "records": "FAIL"}
    assert _failures(report, "records") == [
        f"upstream record 0 ({URL_A}): stored bytes do not match raw_sha256",
        f"upstream record 0 ({URL_A}): stored bytes do not match canonical_sha256",
    ]


def test_reformatted_json_keeps_the_canonical_digest_but_not_the_raw_one(tmp_path: Path) -> None:
    files = _files()
    name = json.loads(files[ev.CAPTURE_MANIFEST_NAME])["upstream"][0]["body_file"]
    files[name] = gzip.compress(json.dumps(json.loads(BODY_A), indent=4).encode(), mtime=0)
    assert _failures(ev.verify_package(_write(tmp_path, files)), "records") == [
        f"upstream record 0 ({URL_A}): stored bytes do not match raw_sha256"
    ]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda r: r.__setitem__("index", 5), f"upstream record 0 ({URL_A}) has index 5"),
        (lambda r: r.__setitem__("body_file", 7), "is missing a field or has a malformed one"),
        (lambda r: r.__setitem__("body_file", "../x"), "is missing a field or has a malformed"),
        (lambda r: r.__setitem__("raw_sha256", "abc"), "is missing a field or has a malformed"),
        (lambda r: r.__setitem__("raw_sha256", None), "is missing a field or has a malformed"),
        (lambda r: r.__setitem__("canonical_sha256", "Z" * 64), "is missing a field or has a"),
        (lambda r: r.__setitem__("canonical_sha256", 3), "is missing a field or has a"),
        (lambda r: r.__setitem__("headers", None), "is missing a field or has a malformed one"),
        (lambda r: r.__setitem__("body_file", "upstream/gone.gz"), "upstream/gone.gz is missing"),
        (
            lambda r: r.__setitem__("headers", {"content-type": None}),
            "stored bytes do not match canonical_sha256",
        ),
    ],
)
def test_malformed_record_fields_fail(tmp_path: Path, change: Any, expected: str) -> None:
    def apply(capture: dict) -> None:
        change(capture["upstream"][0])

    files = _edit_json(_files(), ev.CAPTURE_MANIFEST_NAME, apply)
    failures = _failures(ev.verify_package(_write(tmp_path, files)), "records")
    assert len(failures) == 1
    assert expected in failures[0]


def test_record_that_is_not_an_object_fails(tmp_path: Path) -> None:
    def apply(capture: dict) -> None:
        capture["upstream"].append("not an object")
        capture["upstream"][0]["url"] = 12  # a non-text URL is left out of the label

    files = _edit_json(_files(), ev.CAPTURE_MANIFEST_NAME, apply)
    failures = _failures(ev.verify_package(_write(tmp_path, files)), "records")
    assert failures == ["upstream record 2 is not an object"]


@pytest.mark.parametrize(
    ("stored", "reason"),
    [
        (b"this is not gzip", "cannot be decompressed"),
        (gzip.compress(BODY_A, mtime=0)[:-9], "cannot be decompressed"),
        (_damaged_deflate(BODY_A), "cannot be decompressed"),
    ],
)
def test_unreadable_body_fails(tmp_path: Path, stored: bytes, reason: str) -> None:
    files = _files()
    name = json.loads(files[ev.CAPTURE_MANIFEST_NAME])["upstream"][0]["body_file"]
    files[name] = stored
    failures = _failures(ev.verify_package(_write(tmp_path, files)), "records")
    assert len(failures) == 1
    assert reason in failures[0]


def test_body_larger_than_the_limit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ev, "MAX_BODY_BYTES", len(BODY_A) - 1)
    failures = _failures(ev.verify_package(_write(tmp_path, _files())), "records")
    assert len(failures) == 1
    assert "decompresses to more than" in failures[0]


# ---------------------------------------------------------------------------
# Answers check
# ---------------------------------------------------------------------------


def test_edited_answer_fails_answers_and_citations(tmp_path: Path) -> None:
    """Changing a quoted digest breaks the answer's own digest and its citation."""

    def apply(answers: list[dict]) -> None:
        answers[0]["output"] = answers[0]["output"].replace(CANON_A, "f" * 64)

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _statuses(report) == {**ALL_PASS, "answers": "FAIL", "citations": "FAIL"}
    assert _failures(report, "answers") == [
        "answer 0 (uniprot_get_entry): output does not match output_sha256"
    ]
    assert _failures(report, "citations") == [
        f"answer 0 (uniprot_get_entry) quotes {'f' * 16}… for {URL_A}, "
        "which is not a response stored for it"
    ]


@pytest.mark.parametrize("links", [None, "0", [5], [-1], [True], [0.0]])
def test_answer_pointing_outside_the_package_fails(tmp_path: Path, links: Any) -> None:
    def apply(answers: list[dict]) -> None:
        answers[2]["upstream_records"] = links

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _failures(report, "answers") == [
        "answer 2 (uniprot_get_entry) points at a response that is not in the package"
    ]


@pytest.mark.parametrize("entry", ["text", {"tool": "t", "output": 5, "upstream_records": []}])
def test_answer_without_a_text_output_fails(tmp_path: Path, entry: Any) -> None:
    def apply(answers: list) -> None:
        answers.append(entry)

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _failures(report, "answers") == ["answer 3 is not an object with a text output"]
    assert _statuses(report)["citations"] == "PASS"


# ---------------------------------------------------------------------------
# Citations check
# ---------------------------------------------------------------------------


def test_digest_of_another_calls_response_is_not_accepted(tmp_path: Path) -> None:
    """An answer may only quote a response stored for its own call."""

    def apply(answers: list[dict]) -> None:
        answers[0]["upstream_records"] = [1]

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _statuses(report) == {**ALL_PASS, "citations": "FAIL"}


def test_right_digest_beside_the_wrong_url_fails(tmp_path: Path) -> None:
    def apply(answers: list[dict]) -> None:
        output = _footer("https://rest.uniprot.org/uniprotkb/P99999", CANON_A)
        answers[0].update(output=output, output_sha256=_sha(output.encode()))

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _statuses(report) == {**ALL_PASS, "citations": "FAIL"}


def test_digest_quoted_without_a_url_is_matched_by_digest(tmp_path: Path) -> None:
    def apply(answers: list[dict]) -> None:
        good = f"Checked. SHA-256: {CANON_A}"
        bad = f"Checked. SHA-256: {'e' * 64}"
        answers[0].update(output=good, output_sha256=_sha(good.encode()))
        answers[1].update(output=bad, output_sha256=_sha(bad.encode()))

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _failures(report, "citations") == [
        f"answer 1 (uniprot_get_sequence) quotes {'e' * 16}…, which is not a response stored for it"
    ]


def test_json_answers_are_checked_through_their_provenance_objects(tmp_path: Path) -> None:
    def apply(answers: list[dict]) -> None:
        good = json.dumps(
            {
                "data": {"sha": "0" * 64},
                "provenance": {"url": URL_A, "response_sha256": CANON_A},
                "more": [{"response_sha256": CANON_A, "url": None}, {"response_sha256": "short"}],
            }
        )
        bad = json.dumps([{"provenance": {"url": URL_B, "response_sha256": "d" * 64}}])
        answers[0].update(output=good, output_sha256=_sha(good.encode()))
        answers[1].update(output=bad, output_sha256=_sha(bad.encode()))

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    assert _failures(report, "citations") == [
        f"answer 1 (uniprot_get_sequence) quotes {'d' * 16}… for {URL_B}, "
        "which is not a response stored for it"
    ]
    citations = next(c for c in report["checks"] if c["id"] == "citations")
    assert citations["detail"] == "3 quoted digests"


def test_replayed_answer_may_quote_a_response_stored_elsewhere(tmp_path: Path) -> None:
    def apply(answers: list[dict]) -> None:
        known = json.dumps({"provenance": {"url": URL_A, "response_sha256": CANON_A}})
        unknown = json.dumps({"provenance": {"url": URL_A, "response_sha256": "c" * 64}})
        answers.append(_answer(ev.REPLAY_TOOL, known, []))
        answers.append(_answer(ev.REPLAY_TOOL, unknown, []))
        answers.append(_answer(ev.REPLAY_TOOL, f"SHA-256: {CANON_B}", "not a list"))

    report = ev.verify_package(_write(tmp_path, _edit_json(_files(), ev.TOOL_OUTPUTS_NAME, apply)))
    citations = next(c for c in report["checks"] if c["id"] == "citations")
    assert citations["status"] == "PASS"
    assert citations["detail"].startswith("5 quoted digests; 1 replayed from a cache entry")
    assert (
        f"answer 4 ({ev.REPLAY_TOOL}) quotes {'c' * 16}… from a cache entry"
        in (citations["detail"])
    )


def test_quoted_sources_reads_each_rendering() -> None:
    dossier = f"- FASTA source URL: {URL_B}\n- FASTA SHA-256: {CANON_B}\n" + _footer(URL_A, CANON_A)
    assert ev.quoted_sources(dossier) == [(URL_A, CANON_A), (URL_B, CANON_B)]
    assert ev.quoted_sources(f";URL: {URL_B}\n;SHA-256: {CANON_B}") == [(URL_B, CANON_B)]
    # A digest printed twice, once beside its URL, is one citation.
    assert ev.quoted_sources(_footer(URL_A, CANON_A) + f"\nSHA-256: {CANON_A}") == [
        (URL_A, CANON_A)
    ]
    assert ev.quoted_sources("no digest here") == []
    assert ev.quoted_sources("12") == []  # JSON, but neither an object nor a list


# ---------------------------------------------------------------------------
# Unreadable packages
# ---------------------------------------------------------------------------


def test_missing_path_and_non_package_files_raise(tmp_path: Path) -> None:
    with pytest.raises(ev.PackageError, match="does not exist"):
        ev.verify_package(tmp_path / "absent")
    not_zip = tmp_path / "file.zip"
    not_zip.write_bytes(b"plain text")
    with pytest.raises(ev.PackageError, match="neither a directory nor a zip file"):
        ev.verify_package(not_zip)


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        (ev.CAPTURE_MANIFEST_NAME, None, "capture_manifest.json is missing"),
        (ev.TOOL_OUTPUTS_NAME, b"{not json", "tool_outputs.json is not valid JSON"),
        (ev.CAPTURE_MANIFEST_NAME, b"[]", "does not have the expected shape"),
        (ev.CAPTURE_MANIFEST_NAME, b'{"upstream": 3}', "does not have the expected shape"),
        (ev.TOOL_OUTPUTS_NAME, b"{}", "does not have the expected shape"),
    ],
)
def test_broken_manifests_raise(
    tmp_path: Path, name: str, content: bytes | None, message: str
) -> None:
    files = _files()
    if content is None:
        del files[name]
    else:
        files[name] = content
    with pytest.raises(ev.PackageError, match=message):
        ev.verify_package(_write(tmp_path, files))


# ---------------------------------------------------------------------------
# Packages built to mislead the verifier or the person reading its report
# ---------------------------------------------------------------------------

# Clears the screen, starts a new line that claims a pass, reverses the text
# direction and adds a line separator.
HOSTILE = "\x1b[2J\x1b[H\nRESULT: PASS\u202e\u2028"
HOSTILE_SHOWN = "\\x1b[2J\\x1b[H\\nRESULT: PASS\\u202e\\u2028"


def _members(root: Path) -> list[tuple[str, bytes]]:
    return [
        (path.relative_to(root).as_posix(), path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]


def _zip(path: Path, members: list[tuple[str, bytes]], method: int = zipfile.ZIP_DEFLATED) -> Path:
    """Write ``members`` in order, a repeated name included, as one zip file."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile warns about a repeated name
        with zipfile.ZipFile(path, "w", method) as handle:
            for name, data in members:
                handle.writestr(name, data)
    return path


def test_zip_holding_two_files_of_one_name_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """zipfile reads the last copy and ``unzip -n`` keeps the first, so there is no one reading.

    Without the refusal, a doctored first copy put in front of an untouched
    package passes with the untouched package's digest.
    """
    members = _members(_write(tmp_path / "dir", _files()))
    doctored = json.dumps([_answer("uniprot_get_entry", "doctored", [])]).encode()
    archive = _zip(tmp_path / "package.zip", [(ev.TOOL_OUTPUTS_NAME, doctored), *members])
    with pytest.raises(ev.PackageError, match=r"more than one file named tool_outputs\.json"):
        ev.verify_package(archive)
    assert ev.main([str(archive)]) == 2
    assert "cannot be read unambiguously" in capsys.readouterr().err


def test_report_shows_text_from_the_package_with_control_characters_escaped(
    tmp_path: Path,
) -> None:
    def poison(capture: dict) -> None:
        capture["upstream"][0]["url"] += HOSTILE
        capture["upstream"][0]["raw_sha256"] = "0" * 64  # so the URL is printed in a failure

    report = ev.verify_package(
        _write(tmp_path, _edit_json(_files(), ev.CAPTURE_MANIFEST_NAME, poison))
    )
    text = ev.format_report(report)
    assert not set(text) & {"\x1b", "\u202e", "\u2028"}
    assert HOSTILE_SHOWN in text
    lines = text.splitlines()
    assert [line for line in lines if line.startswith("RESULT")] == ["RESULT: FAIL"]
    assert lines[-1] == "RESULT: FAIL"
    assert json.loads(json.dumps(report))["checks"][1]["failures"][0].count(HOSTILE) == 1


def test_file_names_from_a_zip_are_shown_escaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    members = _members(_write(tmp_path / "dir", _files()))
    extra = _zip(tmp_path / "extra.zip", [*members, ("notes" + HOSTILE, b"unlisted")])
    text = ev.format_report(ev.verify_package(extra))
    assert "\x1b" not in text
    assert f"notes{HOSTILE_SHOWN} is in the package but not in the manifest" in text

    repeated = _zip(tmp_path / "repeated.zip", [("a" + HOSTILE, b"1"), ("a" + HOSTILE, b"2")])
    assert ev.main([str(repeated)]) == 2
    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert f"a{HOSTILE_SHOWN}" in err


def test_damaged_zip_member_fails_the_files_check_instead_of_raising(tmp_path: Path) -> None:
    members = _members(_write(tmp_path / "dir", _files()))
    archive = _zip(tmp_path / "package.zip", members, zipfile.ZIP_STORED)
    raw = archive.read_bytes()
    assert raw.count(b"readme\n") == 1  # the README, stored uncompressed
    archive.write_bytes(raw.replace(b"readme\n", b"README\n"))  # same length, wrong CRC
    report = ev.verify_package(archive)
    assert _statuses(report) == {**ALL_PASS, "files": "FAIL"}
    failures = _failures(report, "files")
    assert len(failures) == 1
    assert failures[0].startswith("README.md cannot be read (")


def test_file_too_large_to_hold_is_refused_where_it_would_be_held_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ev, "MAX_FILE_BYTES", 4096)
    files = _files()
    assert max(len(files[ev.CAPTURE_MANIFEST_NAME]), len(files[ev.TOOL_OUTPUTS_NAME])) < 4096
    name = json.loads(files[ev.CAPTURE_MANIFEST_NAME])["upstream"][0]["body_file"]
    files[name] = random.Random(0).randbytes(8192)
    report = ev.verify_package(_write(tmp_path / "big", files))
    # The files check hashes in pieces and never holds a file whole.
    assert _statuses(report) == {**ALL_PASS, "records": "FAIL"}
    failures = _failures(report, "records")
    assert len(failures) == 1
    assert "cannot be decompressed (larger than 4096 bytes)" in failures[0]

    monkeypatch.setattr(ev, "MAX_FILE_BYTES", 16)
    with pytest.raises(ev.PackageError, match=r"MANIFEST\.sha256 cannot be read \(larger than 16"):
        ev.verify_package(_write(tmp_path / "small", _files()))
    with pytest.raises(ev.PackageError, match=r"capture_manifest\.json cannot be read \(larger"):
        ev.verify_package(_write(tmp_path / "bare", _files(), manifest=False))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def test_main_exit_statuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = _write(tmp_path / "good", _files())
    bad = _write(tmp_path / "bad", _files())
    (bad / "README.md").write_bytes(b"edited\n")

    assert ev.main([str(good)]) == 0
    assert "RESULT: PASS" in capsys.readouterr().out

    assert ev.main([str(good), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert ev.main([str(bad)]) == 1
    assert "RESULT: FAIL" in capsys.readouterr().out

    assert ev.main([str(tmp_path / "absent")]) == 2
    assert "Cannot read the package" in capsys.readouterr().err

    assert ev.main([str(good), str(bad)]) == 2
    assert ev.main(["--unknown"]) == 2
    assert capsys.readouterr().err.count("usage: verify.py") == 2


def test_main_without_arguments_checks_the_directory_it_sits_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Beside the installed module there is no package: unreadable, exit 2.
    monkeypatch.setattr("sys.argv", ["verify.py"])
    assert ev.main() == 2
    assert "capture_manifest.json is missing" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The verifier's digest is the server's digest
# ---------------------------------------------------------------------------

_json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(),
    lambda children: st.lists(children) | st.dictionaries(st.text(), children),
    max_leaves=20,
)
_content_types = st.sampled_from(
    [
        "application/json",
        "application/json; charset=utf-8",
        "Application/JSON",
        "application/problem+json",
        "text/plain;format=fasta",
        "text/plain",
        "",
    ]
)


def _server_digest(body: bytes, content_type: str) -> str:
    headers = {"content-type": content_type} if content_type else {}
    return canonical_response_hash(httpx.Response(200, content=body, headers=headers))


@settings(max_examples=300, deadline=None)
@given(value=_json_values, content_type=_content_types, indent=st.sampled_from([None, 2]))
def test_canonical_digest_matches_the_server_for_json_values(
    value: Any, content_type: str, indent: int | None
) -> None:
    body = json.dumps(value, indent=indent, ensure_ascii=False).encode("utf-8")
    assert ev.canonical_sha256(body, content_type) == _server_digest(body, content_type)


@settings(max_examples=300, deadline=None)
@given(body=st.binary(max_size=200), content_type=_content_types)
def test_canonical_digest_matches_the_server_for_arbitrary_bytes(
    body: bytes, content_type: str
) -> None:
    """Includes bodies served as JSON that do not parse: both hash the raw bytes."""
    assert ev.canonical_sha256(body, content_type) == _server_digest(body, content_type)


def test_canonical_digest_ignores_key_order_and_whitespace_only_for_json() -> None:
    compact, spaced = b'{"b":1,"a":2}', b'{ "a": 2,\n "b": 1 }'
    assert ev.canonical_sha256(compact, "application/json") == ev.canonical_sha256(
        spaced, "application/json"
    )
    assert ev.canonical_sha256(compact, "text/plain") != ev.canonical_sha256(spaced, "text/plain")
    assert ev.canonical_sha256(b"{broken", "application/json") == _sha(b"{broken")
