"""Offline verifier for a UniProt MCP evidence package.

This file is shipped twice: as ``uniprot_mcp.evidence_verify`` and, byte for
byte, as ``verify.py`` inside every exported package. It imports nothing but
the Python standard library and never opens a network connection, so the
recipient of a package can check it without installing this project. It
keeps to Python 3.8 syntax, older than the project itself requires, because
the recipient's interpreter is not ours to choose.

Usage::

    python -I verify.py              # check the package this file sits in
    python -I verify.py PACKAGE      # PACKAGE is a directory or a .zip file
    python -I verify.py PACKAGE --json

``-I`` keeps Python from importing modules out of the directory the script
sits in, which for a received package is a directory someone else filled.

Exit status: 0 when every check passed, 1 when a check failed, 2 when the
package could not be read.

What a pass means. The files are the ones the manifest lists, the stored
response bytes reproduce the digests recorded for them, each recorded answer
is unchanged, and every source digest an answer quotes is the digest of a
response stored for that same tool call.

What a pass does not mean. Nothing here authenticates UniProt, NCBI or
AlphaFold DB as the origin of the stored bytes, and nothing is signed: a
package rebuilt from scratch with different content verifies too. The
package digest printed below identifies this exact content; record it
somewhere the package cannot reach if you need to detect a later
substitution. The checks say nothing about whether an answer is
scientifically correct.

Which copy to run. The ``verify.py`` inside a package came with that
package. If you do not trust whoever sent it, run a copy you obtained
yourself: ``uniprot-mcp --verify-evidence=PACKAGE`` from an installed
release, or this file from the project's repository. ``MANIFEST.sha256``
lists the digest of the packaged copy, so it can be compared with the
released one.

A received package is read as hostile input. A zip that holds two files
with the same name is refused, text taken from the package is shown with
control characters escaped, and no file larger than ``MAX_FILE_BYTES`` is
held in memory. A zip is read through its central directory; a program
that reads a zip front to back can be shown other files by a zip built for
that, so if you will read the files after unzipping them, check the
unzipped directory, which is what you will read.

SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import sys
import unicodedata
import zipfile
import zlib
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import IO, Any

MANIFEST_NAME = "MANIFEST.sha256"
CAPTURE_MANIFEST_NAME = "capture_manifest.json"
TOOL_OUTPUTS_NAME = "tool_outputs.json"

# The replay tool answers from a cache entry saved earlier, so the digest it
# quotes belongs to a response that may predate this package.
REPLAY_TOOL = "uniprot_replay_from_cache"

# A stored body larger than this is refused instead of decompressed.
MAX_BODY_BYTES = 512 * 1024 * 1024

# A file that has to be held whole (an index, a compressed body) is refused
# above this size. A zip member can expand far beyond the size of the zip.
MAX_FILE_BYTES = 512 * 1024 * 1024

# What reading a zip member can raise when the archive is damaged or uses a
# feature this interpreter lacks (encryption, an unknown compression method).
_READ_ERRORS = (OSError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error)

# Characters a terminal acts on instead of showing: controls (escape,
# carriage return, newline), format characters (bidirectional overrides,
# zero-width marks), unpaired surrogates, and line or paragraph separators.
# Package content is shown with these escaped, so a package cannot redraw
# the report it is being judged by.
_UNPRINTABLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

# Files an operating system or Python leaves in a folder that has been opened
# or re-zipped. They are never part of a package. One that the manifest does
# not list is counted in the report and does not fail the check, so browsing
# an unpacked package cannot turn a pass into a fail.
_INCIDENTAL_NAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
_INCIDENTAL_DIRECTORIES = frozenset({"__pycache__", "__MACOSX"})

_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_MANIFEST_LINE_RE = re.compile(r"\A([0-9a-f]{64})  (\S.*)\Z")
# (URL line, digest line) pairs as the three text renderings print them.
_PAIRED_CITATION_RES = (
    re.compile(r"^_Query: (\S+)_\n_SHA-256: ([0-9a-f]{64})_$", re.MULTILINE),
    re.compile(r"^;URL: (\S+)\n;SHA-256: ([0-9a-f]{64})$", re.MULTILINE),
    re.compile(r"^- FASTA source URL: (\S+)\n- FASTA SHA-256: ([0-9a-f]{64})$", re.MULTILINE),
)
_ANY_DIGEST_LINE_RE = re.compile(r"SHA-256: ([0-9a-f]{64})")


class PackageError(Exception):
    """The package cannot be read as an evidence package at all."""


def _printable(text: str) -> str:
    """``text`` with every character a terminal would act on written as an escape."""
    return "".join(
        char.encode("unicode_escape").decode("ascii")
        if unicodedata.category(char) in _UNPRINTABLE_CATEGORIES
        else char
        for char in text
    )


class _Package:
    """Read-only view of a package stored as a directory or as a zip file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._zip: zipfile.ZipFile | None = None
        if path.is_dir():
            # A symbolic link is never a package member, wherever it points.
            self._names = sorted(
                p.relative_to(path).as_posix()
                for p in path.rglob("*")
                if p.is_file() and not p.is_symlink()
            )
        elif path.is_file():
            try:
                self._zip = zipfile.ZipFile(path)
            except zipfile.BadZipFile as exc:
                raise PackageError(f"{path} is neither a directory nor a zip file") from exc
            names = [n for n in self._zip.namelist() if not n.endswith("/")]
            repeated = sorted(name for name, count in Counter(names).items() if count > 1)
            if repeated:
                # zipfile reads the last copy; an extractor that keeps the
                # first, or a viewer that lists both, shows the other one.
                self._zip.close()
                raise PackageError(
                    f"the zip holds more than one file named {_printable(repeated[0])}; "
                    "extraction tools disagree on which copy they keep, so the package "
                    "cannot be read unambiguously"
                )
            self._names = sorted(names)
        else:
            raise PackageError(f"{path} does not exist")

    def names(self) -> list[str]:
        """Every file in the package, as POSIX paths relative to its root."""
        return list(self._names)

    def has(self, name: str) -> bool:
        """Whether the package holds a file called ``name``."""
        return name in self._names

    def size(self, name: str) -> int:
        """Size of one file in bytes, uncompressed."""
        if self._zip is not None:
            return self._zip.getinfo(name).file_size
        return (self.path / name).stat().st_size

    def read(self, name: str) -> bytes:
        """Return the bytes of one file, refusing one above ``MAX_FILE_BYTES``."""
        if self.size(name) > MAX_FILE_BYTES:
            raise ValueError(f"larger than {MAX_FILE_BYTES} bytes")
        if self._zip is not None:
            return self._zip.read(name)
        return (self.path / name).read_bytes()

    def sha256(self, name: str) -> str:
        """SHA-256 of one file, read in pieces so that no file is held whole."""
        digest = hashlib.sha256()
        zipped = self._zip
        stream: IO[bytes] = (
            zipped.open(name) if zipped is not None else (self.path / name).open("rb")
        )
        with stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()

    def close(self) -> None:
        """Release the zip file handle, if there is one."""
        if self._zip is not None:
            self._zip.close()


def canonical_sha256(body: bytes, content_type: str) -> str:
    """Digest of a response body, as the server computes it.

    A body served with a JSON content type is parsed and re-serialised with
    sorted keys and compact separators before hashing, so key order and
    whitespace do not change the digest. Any other body, and a JSON body that
    does not parse, is hashed as received.
    """
    if "json" in content_type.lower():
        try:
            parsed = json.loads(body)
        except ValueError:
            return hashlib.sha256(body).hexdigest()
        canonical = json.dumps(
            parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()
    return hashlib.sha256(body).hexdigest()


def _is_safe_member(name: str) -> bool:
    """Reject absolute paths, parent references and backslashes."""
    if not name or "\\" in name or name.startswith("/"):
        return False
    return ".." not in PurePosixPath(name).parts


def _is_incidental(name: str) -> bool:
    """Whether ``name`` is a file the operating system or Python left behind."""
    parts = PurePosixPath(name).parts
    return parts[-1] in _INCIDENTAL_NAMES or not _INCIDENTAL_DIRECTORIES.isdisjoint(parts[:-1])


def _gunzip_bounded(data: bytes) -> bytes:
    """Decompress a gzip member, refusing output beyond ``MAX_BODY_BYTES``."""
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        body = stream.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        raise ValueError(f"decompresses to more than {MAX_BODY_BYTES} bytes")
    return body


def _load_json(package: _Package, name: str) -> Any:
    if not package.has(name):
        raise PackageError(f"{name} is missing")
    try:
        data = package.read(name)
    except (ValueError, *_READ_ERRORS) as exc:
        raise PackageError(f"{name} cannot be read ({exc})") from exc
    try:
        return json.loads(data)
    except ValueError as exc:
        raise PackageError(f"{name} is not valid JSON") from exc


def _check(check_id: str, title: str) -> dict[str, Any]:
    return {"id": check_id, "title": title, "status": "PASS", "detail": "", "failures": []}


def _finish(check: dict[str, Any], detail: str) -> dict[str, Any]:
    if check["failures"]:
        check["status"] = "FAIL"
    check["detail"] = detail
    return check


def _check_files(package: _Package) -> tuple[dict[str, Any], str | None]:
    """Every file is listed in the manifest with its digest, and nothing else is present."""
    check = _check("files", "Files match the manifest")
    if not package.has(MANIFEST_NAME):
        check["status"] = "SKIPPED"
        check["detail"] = (
            f"no {MANIFEST_NAME}: the files are not pinned by a package digest, "
            "so an added, removed or replaced file would go unnoticed"
        )
        return check, None
    try:
        manifest_bytes = package.read(MANIFEST_NAME)
    except (ValueError, *_READ_ERRORS) as exc:
        raise PackageError(f"{MANIFEST_NAME} cannot be read ({exc})") from exc
    listed: dict[str, str] = {}
    for number, line in enumerate(manifest_bytes.decode("utf-8", "replace").splitlines(), 1):
        match = _MANIFEST_LINE_RE.match(line)
        if match is None:
            check["failures"].append(f"{MANIFEST_NAME} line {number} is malformed")
            continue
        digest, name = match.groups()
        if not _is_safe_member(name):
            check["failures"].append(f"{MANIFEST_NAME} line {number} names an unsafe path")
        elif name in listed:
            check["failures"].append(f"{name} is listed twice")
        else:
            listed[name] = digest
    incidental = 0
    for name in package.names():
        if name == MANIFEST_NAME or name in listed:
            continue
        if _is_incidental(name):
            incidental += 1
        else:
            check["failures"].append(f"{name} is in the package but not in the manifest")
    for name, digest in sorted(listed.items()):
        if not package.has(name):
            check["failures"].append(f"{name} is in the manifest but not in the package")
            continue
        try:
            actual = package.sha256(name)
        except _READ_ERRORS as exc:
            check["failures"].append(f"{name} cannot be read ({exc})")
            continue
        if actual != digest:
            check["failures"].append(f"{name} does not match its manifest digest")
    detail = f"{len(listed)} files listed"
    if incidental:
        detail += (
            f"; {incidental} unlisted file(s) left by the operating system or Python "
            "are not part of the package and were ignored"
        )
    return _finish(check, detail), hashlib.sha256(manifest_bytes).hexdigest()


def _check_records(package: _Package, records: list[Any]) -> dict[str, Any]:
    """Stored response bytes reproduce the raw and canonical digests recorded for them."""
    check = _check("records", "Stored responses reproduce their recorded digests")
    for position, record in enumerate(records):
        label = f"upstream record {position}"
        if not isinstance(record, dict):
            check["failures"].append(f"{label} is not an object")
            continue
        url = record.get("url")
        if isinstance(url, str):
            label = f"{label} ({url})"
        if record.get("index") != position:
            check["failures"].append(f"{label} has index {record.get('index')!r}")
        body_file = record.get("body_file")
        raw = record.get("raw_sha256")
        canonical = record.get("canonical_sha256")
        headers = record.get("headers")
        if not (
            isinstance(body_file, str)
            and _is_safe_member(body_file)
            and isinstance(raw, str)
            and _SHA256_RE.match(raw)
            and isinstance(canonical, str)
            and _SHA256_RE.match(canonical)
            and isinstance(headers, dict)
        ):
            check["failures"].append(f"{label} is missing a field or has a malformed one")
            continue
        if not package.has(body_file):
            check["failures"].append(f"{label}: {body_file} is missing")
            continue
        try:
            body = _gunzip_bounded(package.read(body_file))
        except (ValueError, *_READ_ERRORS) as exc:
            check["failures"].append(f"{label}: {body_file} cannot be decompressed ({exc})")
            continue
        if hashlib.sha256(body).hexdigest() != raw:
            check["failures"].append(f"{label}: stored bytes do not match raw_sha256")
        content_type = headers.get("content-type")
        if canonical_sha256(body, content_type if isinstance(content_type, str) else "") != (
            canonical
        ):
            check["failures"].append(f"{label}: stored bytes do not match canonical_sha256")
    return _finish(check, f"{len(records)} responses")


def _check_answers(calls: list[Any], record_count: int) -> dict[str, Any]:
    """Each recorded answer is intact and points at records that exist."""
    check = _check("answers", "Recorded answers are intact")
    hashed = 0
    for position, call in enumerate(calls):
        label = f"answer {position}"
        if not isinstance(call, dict) or not isinstance(call.get("output"), str):
            check["failures"].append(f"{label} is not an object with a text output")
            continue
        label = f"{label} ({call.get('tool')})"
        links = call.get("upstream_records")
        if not isinstance(links, list) or not all(
            isinstance(i, int) and not isinstance(i, bool) and 0 <= i < record_count for i in links
        ):
            check["failures"].append(f"{label} points at a response that is not in the package")
        recorded = call.get("output_sha256")
        if recorded is None:
            continue
        hashed += 1
        if hashlib.sha256(call["output"].encode("utf-8")).hexdigest() != recorded:
            check["failures"].append(f"{label}: output does not match output_sha256")
    detail = f"{len(calls)} answers"
    if hashed < len(calls):
        detail += f", {len(calls) - hashed} recorded without an output digest"
    return _finish(check, detail)


def _provenance_objects(value: Any) -> list[tuple[str | None, str]]:
    """(url, digest) for every object in a JSON value that carries ``response_sha256``."""
    found: list[tuple[str | None, str]] = []
    if isinstance(value, dict):
        digest = value.get("response_sha256")
        if isinstance(digest, str) and _SHA256_RE.match(digest):
            url = value.get("url")
            found.append((url if isinstance(url, str) else None, digest))
        for child in value.values():
            found.extend(_provenance_objects(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_provenance_objects(child))
    return found


def quoted_sources(output: str) -> list[tuple[str | None, str]]:
    """Every source digest an answer quotes, with the URL printed beside it if any."""
    try:
        parsed = json.loads(output)
    except ValueError:
        parsed = None
    if isinstance(parsed, (dict, list)):
        return _provenance_objects(parsed)
    found: list[tuple[str | None, str]] = []
    for pattern in _PAIRED_CITATION_RES:
        found.extend((match.group(1), match.group(2)) for match in pattern.finditer(output))
    paired = {digest for _, digest in found}
    for digest in _ANY_DIGEST_LINE_RE.findall(output):
        if digest not in paired:
            found.append((None, digest))
            paired.add(digest)
    return found


def _check_citations(calls: list[Any], records: list[Any]) -> dict[str, Any]:
    """Every source digest an answer quotes belongs to a response stored for that call."""
    check = _check("citations", "Answers quote digests of their own stored responses")
    usable = [r if isinstance(r, dict) else {} for r in records]
    everywhere = {(r.get("url"), r.get("canonical_sha256")) for r in usable}
    quoted = 0
    external: list[str] = []
    for position, call in enumerate(calls):
        if not isinstance(call, dict) or not isinstance(call.get("output"), str):
            continue  # reported by the answers check
        tool = call.get("tool")
        label = f"answer {position} ({tool})"
        links = call.get("upstream_records")
        own = (
            [usable[i] for i in links if isinstance(i, int) and 0 <= i < len(usable)]
            if isinstance(links, list)
            else []
        )
        for url, digest in quoted_sources(call["output"]):
            quoted += 1
            matches = [r for r in own if r.get("canonical_sha256") == digest]
            if url is not None:
                matches = [r for r in matches if r.get("url") == url]
            if matches:
                continue
            if tool == REPLAY_TOOL:
                known = any(d == digest and (url is None or u == url) for u, d in everywhere)
                if not known:
                    external.append(f"{label} quotes {digest[:16]}… from a cache entry")
                continue
            where = f" for {url}" if url is not None else ""
            check["failures"].append(
                f"{label} quotes {digest[:16]}…{where}, which is not a response stored for it"
            )
    detail = f"{quoted} quoted digests"
    if external:
        detail += (
            f"; {len(external)} replayed from a cache entry whose response "
            "is not in this package (not a failure): " + "; ".join(external)
        )
    return _finish(check, detail)


def verify_package(path: str | Path) -> dict[str, Any]:
    """Run every check on the package at ``path`` and return a report.

    The report is a plain dict: ``ok`` (bool), ``package_sha256`` (the
    SHA-256 of ``MANIFEST.sha256``, or ``None`` when there is no manifest),
    ``checks`` (a list of ``{id, title, status, detail, failures}``) and the
    record and answer counts. Raises :class:`PackageError` when the path is
    not a readable package.
    """
    package = _Package(Path(path))
    try:
        files_check, package_sha256 = _check_files(package)
        capture = _load_json(package, CAPTURE_MANIFEST_NAME)
        calls = _load_json(package, TOOL_OUTPUTS_NAME)
        records = capture.get("upstream") if isinstance(capture, dict) else None
        if not isinstance(records, list) or not isinstance(calls, list):
            raise PackageError(
                f"{CAPTURE_MANIFEST_NAME} or {TOOL_OUTPUTS_NAME} does not have the expected shape"
            )
        checks = [
            files_check,
            _check_records(package, records),
            _check_answers(calls, len(records)),
            _check_citations(calls, records),
        ]
    finally:
        package.close()
    return {
        "package": str(path),
        "package_sha256": package_sha256,
        "ok": all(check["status"] != "FAIL" for check in checks),
        "upstream_records": len(records),
        "answers": len(calls),
        "checks": checks,
    }


def format_report(report: dict[str, Any]) -> str:
    """Render a report from :func:`verify_package` as plain text.

    Text taken from the package (file names, URLs, tool names) is shown with
    control and format characters escaped, so it cannot move the cursor,
    hide lines or start new ones in the terminal that displays the report.
    """
    lines = [f"Evidence package: {_printable(str(report['package']))}"]
    digest = report["package_sha256"]
    lines.append(f"Package digest (SHA-256 of {MANIFEST_NAME}): {digest or 'none'}")
    lines.append(f"{report['upstream_records']} stored responses, {report['answers']} answers")
    lines.append("")
    for check in report["checks"]:
        lines.append(f"[{check['status']}] {check['title']}: {_printable(check['detail'])}")
        lines.extend(f"    - {_printable(failure)}" for failure in check["failures"])
    lines.append("")
    if report["ok"]:
        lines.append("RESULT: PASS")
        lines.append(
            "The package is internally consistent. This does not authenticate the "
            "upstream sources and does not assess whether any answer is correct."
        )
    else:
        lines.append("RESULT: FAIL")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point. Returns the process exit status."""
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    paths = [arg for arg in args if arg != "--json"]
    if len(paths) > 1 or any(arg.startswith("-") for arg in paths):
        sys.stderr.write("usage: verify.py [PACKAGE] [--json]\n")
        return 2
    target = Path(paths[0]) if paths else Path(__file__).resolve().parent
    try:
        report = verify_package(target)
    except PackageError as exc:
        sys.stderr.write(f"Cannot read the package: {_printable(str(exc))}\n")
        return 2
    sys.stdout.write((json.dumps(report, indent=2) if as_json else format_report(report)) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
