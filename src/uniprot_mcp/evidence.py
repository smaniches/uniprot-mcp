"""Evidence store: what the server received, what it answered, as one archive.

Opt-in through ``UNIPROT_MCP_CACHE_DIR``, the same variable that enables
the replay cache. While it is set, and ``UNIPROT_MCP_CACHE_READ_ONLY`` is
not, the server appends to a store under ``<dir>/evidence/``:

- every upstream response a tool used: the bytes exactly as received
  (``bodies/<sha256>.body.gz``, stored once per distinct body), the request
  method and URL, status, receive time, selected headers and both digests;
- every tool call: its name, arguments, the answer returned to the client
  (or the error message), and which stored responses it used.

Each server process writes its own append-only journal,
``sessions/<session id>.jsonl``, one JSON object per line.

:func:`build_package` turns one session, or all of them, into a package
held in memory: the answers, the stored responses, a manifest with a
SHA-256 for every file, and ``verify.py``, a standard-library-only copy of
:mod:`uniprot_mcp.evidence_verify` that checks the package offline. For
one installed version of this project, its content, and so its digest, is
a function of the recorded sessions alone; the verifier and the README it
carries are that version's.
:func:`export_package` writes that package as one zip file under
``<dir>/exports/``. The layout extends the one already used for the
recorded example under ``examples/captures/``.

No tool writes a package. The ``uniprot_evidence_package`` tool reports
what is recorded and the digest the package would have; the file is
written by ``uniprot-mcp --export-evidence``, which a person runs.

Recording fails closed. When the store is enabled and a record cannot be
written, the tool call raises :class:`EvidenceStoreError` and no answer is
returned, so an answer never leaves the server without its record.

Nothing in the store is sent anywhere. It holds the queries made and the
answers given, so treat the directory with the care those deserve.

SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import gzip
import hashlib
import inspect
import json
import os
import platform
import re
import secrets
import tempfile
import threading
import zipfile
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from uniprot_mcp import evidence_verify
from uniprot_mcp.cache import (
    CACHE_DIR_ENV,
    CACHE_READ_ONLY_ENV,
    cache_dir_from_env,
    cache_is_read_only,
)

FORMAT_VERSION = 1
EVIDENCE_SUBDIR = "evidence"
EXPORTS_SUBDIR = "exports"
PACKAGE_PREFIX = "uniprot-evidence-"

# Response headers kept with each record: the content type, which decides how
# the canonical digest is computed, and what the source says about its release.
RECORDED_HEADERS = (
    "content-type",
    "x-uniprot-release",
    "x-uniprot-release-date",
    "x-api-deployment-date",
    "date",
    "last-modified",
)

# Terms under which each origin publishes, repeated in every package so the
# attribution travels with the data.
SOURCE_TERMS = {
    "rest.uniprot.org": "UniProt, CC BY 4.0",
    "eutils.ncbi.nlm.nih.gov": "NCBI ClinVar (public domain; NCBI policies apply)",
    "alphafold.ebi.ac.uk": "AlphaFold DB, CC BY 4.0",
}

DIGEST_METHOD = (
    "SHA-256. raw_sha256 is over the response bytes exactly as received. "
    "canonical_sha256 is the digest the tools print: a body served with a JSON "
    "content type is parsed and re-serialized with sort_keys=True, "
    "separators=(',', ':'), ensure_ascii=False before hashing; any other body "
    "is hashed as received."
)

_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)

# The variable through which the client is told to pin a UniProt release
# (``uniprot_mcp.client.PIN_RELEASE_ENV``). It is named here, not imported:
# ``client`` imports this module, and the import graph stays acyclic. A test
# checks that the two names are the same.
_PIN_RELEASE_ENV = "UNIPROT_PIN_RELEASE"

# A session identifier as ``EvidenceRecorder`` generates it. Only journals
# named this way are read, so no other file name is ever taken for a session.
_SESSION_ID_RE = re.compile(r"\A\d{8}T\d{6}Z-[0-9a-f]{8}\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")


class EvidenceStoreError(RuntimeError):
    """The evidence store could not be written, read or exported.

    Every message is fixed text, in one case with a session identifier of
    the recorder's own form, and names no path, so it can be shown to an
    MCP client as it is. The path stays in the server log.
    """


class NothingRecordedError(EvidenceStoreError):
    """An export was asked for and there is no record to put in it."""


def write_failure(what: str) -> EvidenceStoreError:
    """The error for a record that could not be written, with what to do about it."""
    return EvidenceStoreError(
        f"{what} could not be written, so no answer was returned. Check that the "
        f"directory named by {CACHE_DIR_ENV} is writable and has free space, set "
        f"{CACHE_READ_ONLY_ENV}=1 to use it for replay only, or unset {CACHE_DIR_ENV} "
        "to turn recording off."
    )


def _utc_now() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _installed_version(distribution: str) -> str:
    try:
        return _pkg_version(distribution)
    except PackageNotFoundError:
        return "unknown"


def _write_atomic(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` through a temporary file in the same directory."""
    tmp_path: Path | None = None
    replaced = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
        os.replace(tmp_path, target)
        replaced = True
    finally:
        if not replaced and tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class EvidenceRecorder:
    """Appends upstream responses and tool calls to one session journal."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.root = base_dir / EVIDENCE_SUBDIR
        moment = datetime.now(tz=UTC)
        self.started_at = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.session_id = f"{moment.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
        self.journal = self.root / "sessions" / f"{self.session_id}.jsonl"
        self._next_seq = 0
        self._lock = threading.Lock()

    def _session_header(self) -> dict[str, Any]:
        return {
            "type": "session",
            "format_version": FORMAT_VERSION,
            "session_id": self.session_id,
            "started_at": self.started_at,
            "uniprot_mcp_version": _installed_version("uniprot-mcp-server"),
            "python": platform.python_version(),
            "httpx": _installed_version("httpx"),
            "pin_release": os.environ.get(_PIN_RELEASE_ENV, "").strip() or None,
        }

    def _append(self, event: dict[str, Any]) -> int:
        """Append one event to the journal and return its sequence number."""
        with self._lock:
            seq = self._next_seq
            lines = []
            if seq == 0:
                lines.append(self._session_header())
            lines.append({**event, "seq": seq})
            text = "".join(
                json.dumps(line, ensure_ascii=False, default=str) + "\n" for line in lines
            )
            try:
                self.journal.parent.mkdir(parents=True, exist_ok=True)
                # Owner-only where the system has such a notion: the journal
                # holds the arguments and the answer of every call. Bodies,
                # replay entries and packages are created the same way.
                descriptor = os.open(self.journal, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise write_failure("The evidence journal") from exc
            self._next_seq = seq + 1
            return seq

    def _store_body(self, body: bytes, raw_sha256: str) -> None:
        """Store a response body once, under the digest of its bytes."""
        target = _body_path(self.root, raw_sha256)
        try:
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                _write_atomic(target, gzip.compress(body, mtime=0))
        except OSError as exc:
            raise write_failure("A response body") from exc

    def record_upstream(
        self,
        *,
        method: str,
        url: str,
        status: int,
        headers: Mapping[str, str],
        body: bytes,
        accept: str,
        canonical_sha256: str,
    ) -> int:
        """Record one upstream response and return its sequence number."""
        raw_sha256 = hashlib.sha256(body).hexdigest()
        lowered = {key.lower(): value for key, value in headers.items()}
        self._store_body(body, raw_sha256)
        return self._append(
            {
                "type": "upstream",
                "method": method,
                "url": url,
                "status": status,
                "received_at": _utc_now(),
                "accept": accept,
                "headers": {name: lowered[name] for name in RECORDED_HEADERS if name in lowered},
                "bytes": len(body),
                "raw_sha256": raw_sha256,
                "canonical_sha256": canonical_sha256,
            }
        )

    def record_tool_call(
        self,
        *,
        tool: str,
        arguments: dict[str, Any],
        outcome: str,
        output: str,
        started_at: str,
        upstream: list[int],
    ) -> int:
        """Record one tool call with the answer (or error message) it returned."""
        return self._append(
            {
                "type": "tool_call",
                "tool": tool,
                "arguments": arguments,
                "started_at": started_at,
                "finished_at": _utc_now(),
                "outcome": outcome,
                "output": output,
                "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
                "upstream": list(upstream),
            }
        )


def _body_path(root: Path, raw_sha256: Any) -> Path:
    """Where the store keeps the body with this digest.

    The path comes from the digest alone. A journal names no file, so a
    journal that has been changed cannot point an export at a file outside
    the store.
    """
    if not (isinstance(raw_sha256, str) and _SHA256_RE.match(raw_sha256)):
        raise TypeError("raw_sha256 is not a SHA-256 digest")
    return root / "bodies" / f"{raw_sha256}.body.gz"


_recorder: EvidenceRecorder | None = None
_recorder_lock = threading.Lock()

# Sequence numbers of the responses received during the current tool call.
# ``None`` outside a recorded call. The list is shared by reference with any
# task the tool starts, so responses fetched concurrently are linked too.
_call_upstream: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "uniprot_evidence_call_upstream", default=None
)


def active_recorder() -> EvidenceRecorder | None:
    """Return this process's recorder, or ``None`` when the store is not enabled.

    The recorder is created on first use for the directory named by
    ``UNIPROT_MCP_CACHE_DIR`` and kept for the life of the process, so one
    server process is one session. With ``UNIPROT_MCP_CACHE_READ_ONLY`` set
    the directory is left unwritten and there is no recorder.
    """
    global _recorder
    cache_dir = cache_dir_from_env()
    if cache_dir is None or cache_is_read_only():
        return None
    with _recorder_lock:
        if _recorder is None or _recorder.base_dir != cache_dir:
            _recorder = EvidenceRecorder(cache_dir)
        return _recorder


def capture_response(
    *,
    method: str,
    url: str,
    status: int,
    headers: Mapping[str, str],
    body: bytes,
    accept: str,
    canonical_sha256: str,
) -> None:
    """Record an upstream response when the store is enabled; otherwise do nothing."""
    recorder = active_recorder()
    if recorder is None:
        return
    seq = recorder.record_upstream(
        method=method,
        url=url,
        status=status,
        headers=headers,
        body=body,
        accept=accept,
        canonical_sha256=canonical_sha256,
    )
    during_call = _call_upstream.get()
    if during_call is not None:
        during_call.append(seq)


def recorded_tool(name: str, fn: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
    """Wrap a tool so each call is recorded while the store is enabled.

    The wrapper returns exactly what ``fn`` returns and re-raises exactly
    what it raises. With the store disabled it adds nothing but the check.
    """
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        recorder = active_recorder()
        if recorder is None:
            return await fn(*args, **kwargs)
        try:
            bound = signature.bind(*args, **kwargs)
        except TypeError:
            # Not a valid call; let the tool raise its own error, unrecorded.
            return await fn(*args, **kwargs)
        bound.apply_defaults()
        arguments = dict(bound.arguments)
        upstream: list[int] = []
        token = _call_upstream.set(upstream)
        started_at = _utc_now()
        try:
            output = await fn(*args, **kwargs)
        except Exception as exc:
            recorder.record_tool_call(
                tool=name,
                arguments=arguments,
                outcome="error",
                output=str(exc),
                started_at=started_at,
                upstream=upstream,
            )
            raise
        finally:
            _call_upstream.reset(token)
        recorder.record_tool_call(
            tool=name,
            arguments=arguments,
            outcome="ok",
            output=output,
            started_at=started_at,
            upstream=upstream,
        )
        return output

    return wrapper


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidencePackage:
    """An evidence package held in memory, as :func:`build_package` returns it."""

    files: dict[str, bytes]
    package_sha256: str
    sessions: tuple[str, ...]
    upstream_records: int
    answers: int
    incomplete_journal_lines: int

    @property
    def file_name(self) -> str:
        """Name of the zip file this package is exported as."""
        return f"{PACKAGE_PREFIX}{self.package_sha256[:16]}.zip"


def session_ids(base_dir: Path) -> list[str]:
    """Identifiers of the recorded sessions, oldest first.

    Only journals named the way the recorder names them count. Any other
    file in the directory is ignored.
    """
    sessions_dir = base_dir / EVIDENCE_SUBDIR / "sessions"
    if not sessions_dir.is_dir():
        return []
    return sorted(
        path.stem for path in sessions_dir.glob("*.jsonl") if _SESSION_ID_RE.match(path.stem)
    )


def _read_journal(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Return the events of one journal and the number of lines that could not be read.

    A process that stops while appending can leave a last line cut short.
    Such a line is counted and skipped; it never held a completed record,
    because a record is returned to its caller only after it is on disk.
    """
    events: list[dict[str, Any]] = []
    unreadable = 0
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvidenceStoreError(f"session {path.stem} could not be read") from exc
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if isinstance(event, dict):
            events.append(event)
        else:
            unreadable += 1
    return events, unreadable


def _select_sessions(base_dir: Path, session: str) -> list[str]:
    available = session_ids(base_dir)
    if session == "all":
        chosen = available
    elif session == "latest":
        chosen = available[-1:]
    else:
        chosen = [session] if session in available else []
    if not chosen:
        raise NothingRecordedError(
            "nothing has been recorded yet"
            if session in {"all", "latest"}
            else "no recorded session has that identifier"
        )
    return chosen


def _package_readme(capture: dict[str, Any], answers: int) -> str:
    sessions = capture["sessions"]
    terms = capture["licenses"]
    lines = [
        "# UniProt MCP evidence package",
        "",
        f"Recorded by uniprot-mcp-server {', '.join(sorted({s['uniprot_mcp_version'] for s in sessions}))}.",
        "",
        "## What is in it",
        "",
        (
            f"- `{evidence_verify.TOOL_OUTPUTS_NAME}`: {answers} tool calls in the order "
            "they were made. Each has the tool name, its arguments, the answer returned "
            "to the client (or the error message), and the stored responses it used."
        ),
        (
            f"- `{evidence_verify.CAPTURE_MANIFEST_NAME}`: {len(capture['upstream'])} upstream "
            "responses. Each has its request method and URL, HTTP status, receive time, "
            "selected headers and two digests. The body of a POST request is not stored; "
            "the arguments of the tool call carry its inputs."
        ),
        (
            "- `upstream/`: the response bodies exactly as received, gzip-compressed, "
            "one file per distinct body."
        ),
        (
            f"- `{evidence_verify.MANIFEST_NAME}`: the SHA-256 of every other file. The "
            "SHA-256 of this file is the package digest; it identifies this exact content."
        ),
        "- `verify.py`: an offline checker that needs only the Python standard library.",
        "",
        "## Sessions",
        "",
    ]
    for item in sessions:
        pin = item["pin_release"] or "none"
        lines.append(
            f"- `{item['session_id']}`, started {item['started_at']}, pinned UniProt release: {pin}"
        )
    lines += [
        "",
        "## How to check it",
        "",
        "```",
        "python -I verify.py",
        "```",
        "",
        (
            "Run it from the unpacked package, or pass it the path of the zip file. "
            "It opens no network connection. `-I` keeps Python from importing modules "
            "out of the package directory. A pass means that the files are the ones "
            "the manifest lists, that the stored bytes reproduce the digests recorded "
            "for them, that each answer is unchanged, and that every source digest an "
            "answer quotes is the digest of a response stored for that same tool call."
        ),
        "",
        (
            "This `verify.py` came with the package. If you do not trust whoever sent "
            "it, use a verifier you obtained yourself: `uniprot-mcp --verify-evidence=PATH` "
            "from an installed release, or `src/uniprot_mcp/evidence_verify.py` from the "
            "project's repository. The manifest lists the digest of the packaged copy, "
            "so it can be compared with the released file."
        ),
        "",
        "## What a pass does not show",
        "",
        (
            "- It does not authenticate UniProt, NCBI or AlphaFold DB as the origin of "
            "the stored bytes, and nothing is signed. A package rebuilt with different "
            "content verifies too. To detect a later substitution, record the package "
            "digest somewhere this package cannot reach."
        ),
        (
            "- It does not show that an answer is scientifically correct, or that the "
            "tool derived it correctly from the stored responses."
        ),
        (
            "- It does not show what the sources return today. For a UniProt record, "
            "the `uniprot_provenance_verify` tool compares a recorded URL, release and "
            "digest with the current response."
        ),
        "",
        "## Digests",
        "",
        capture["digest_method"],
        "",
        "## Sources and their terms",
        "",
    ]
    lines += [f"- `{host}`: {terms[host]}" for host in sorted(terms)]
    lines += [
        "",
        (
            "Cite the sources when you reuse their data. UniProt asks for a citation of "
            "the UniProt Consortium; see https://www.uniprot.org/help/publications."
        ),
        "",
    ]
    return "\n".join(lines)


def _package_files(base_dir: Path, chosen: list[str]) -> tuple[dict[str, bytes], int, int, int]:
    """Build every file of a package except the manifest."""
    root = base_dir / EVIDENCE_SUBDIR
    files: dict[str, bytes] = {}
    sessions: list[dict[str, Any]] = []
    upstream: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    unreadable = 0
    for session_id in chosen:
        events, skipped = _read_journal(root / "sessions" / f"{session_id}.jsonl")
        unreadable += skipped
        index_of: dict[int, int] = {}
        for event in events:
            kind = event.get("type")
            if kind == "session":
                sessions.append({k: v for k, v in event.items() if k != "type"})
            elif kind == "upstream":
                index_of[event["seq"]] = len(upstream)
                stored = _body_path(root, event["raw_sha256"])
                name = f"upstream/{stored.name}"
                if name not in files:
                    try:
                        files[name] = stored.read_bytes()
                    except OSError as exc:
                        raise EvidenceStoreError(
                            "a stored response body is missing from the evidence store"
                        ) from exc
                upstream.append(
                    {
                        "index": len(upstream),
                        "session_id": session_id,
                        "method": event["method"],
                        "url": event["url"],
                        "status": event["status"],
                        "received_at": event["received_at"],
                        "accept": event["accept"],
                        "headers": event["headers"],
                        "bytes": event["bytes"],
                        "body_file": name,
                        "raw_sha256": event["raw_sha256"],
                        "canonical_sha256": event["canonical_sha256"],
                    }
                )
            elif kind == "tool_call":
                calls.append(
                    {
                        "session_id": session_id,
                        "tool": event["tool"],
                        "arguments": event["arguments"],
                        "started_at": event["started_at"],
                        "finished_at": event["finished_at"],
                        "outcome": event["outcome"],
                        "output": event["output"],
                        "output_sha256": event["output_sha256"],
                        "upstream_records": [index_of[seq] for seq in event["upstream"]],
                    }
                )
    if not upstream and not calls:
        raise NothingRecordedError("nothing has been recorded yet")
    hosts = sorted({urlsplit(record["url"]).hostname or "" for record in upstream})
    capture = {
        "format_version": FORMAT_VERSION,
        "sessions": sessions,
        "digest_method": DIGEST_METHOD,
        "storage": (
            "Bodies are stored gzip-compressed (mtime=0) under the SHA-256 of the bytes "
            "as received. Identical bodies are stored once."
        ),
        "licenses": {host: SOURCE_TERMS.get(host, "terms not recorded") for host in hosts},
        "upstream": upstream,
    }

    def encode(value: Any) -> bytes:
        return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    files[evidence_verify.CAPTURE_MANIFEST_NAME] = encode(capture)
    files[evidence_verify.TOOL_OUTPUTS_NAME] = encode(calls)
    files["README.md"] = _package_readme(capture, len(calls)).encode("utf-8")
    files["verify.py"] = resources.files("uniprot_mcp").joinpath("evidence_verify.py").read_bytes()
    return files, len(upstream), len(calls), unreadable


@contextlib.contextmanager
def _zip_writer(target: Path) -> Iterator[zipfile.ZipFile]:
    """Write a zip file to ``target`` through a temporary file in the same directory."""
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
    ) as handle:
        tmp_path = Path(handle.name)
    try:
        with zipfile.ZipFile(tmp_path, "w") as archive:
            yield archive
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def build_package(base_dir: Path, *, session: str = "all") -> EvidencePackage:
    """Assemble the evidence package for the recorded sessions, in memory.

    ``session`` is ``"all"``, ``"latest"`` or a session identifier. Nothing
    is written. Under one installed version of this project the same
    recorded sessions always give the same files and the same package
    digest, so a digest reported now identifies the file
    :func:`export_package` writes later, as long as nothing more has been
    recorded and the project has not been upgraded in between (a package
    carries its version's verifier). Raises :class:`NothingRecordedError`
    when there is nothing to package, and :class:`EvidenceStoreError` when a
    journal holds an entry the recorder could not have written or a stored
    body is gone.
    """
    chosen = _select_sessions(base_dir, session)
    try:
        files, upstream_count, answer_count, unreadable = _package_files(base_dir, chosen)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise EvidenceStoreError(
            "the evidence record holds an entry that is not in the form the recorder writes"
        ) from exc
    manifest = "".join(
        f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n" for name in sorted(files)
    ).encode("utf-8")
    files[evidence_verify.MANIFEST_NAME] = manifest
    return EvidencePackage(
        files=files,
        package_sha256=hashlib.sha256(manifest).hexdigest(),
        sessions=tuple(chosen),
        upstream_records=upstream_count,
        answers=answer_count,
        incomplete_journal_lines=unreadable,
    )


def export_package(base_dir: Path, *, session: str = "all") -> tuple[Path, EvidencePackage]:
    """Write the evidence package as one zip file and return its path and content.

    The file goes to ``<base_dir>/exports/`` under a name taken from the
    package digest, so exporting the same records twice gives the same
    name. It is checked with
    :func:`uniprot_mcp.evidence_verify.verify_package` before it is
    reported; a file that does not verify is deleted and
    :class:`EvidenceStoreError` is raised.
    """
    package = build_package(base_dir, session=session)
    exports = base_dir / EXPORTS_SUBDIR
    target = exports / package.file_name
    try:
        exports.mkdir(parents=True, exist_ok=True)
        with _zip_writer(target) as archive:
            for name in sorted(package.files):
                info = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
                info.external_attr = 0o644 << 16
                # Bodies are already gzip-compressed; store them as they are.
                info.compress_type = (
                    zipfile.ZIP_STORED if name.endswith(".gz") else zipfile.ZIP_DEFLATED
                )
                archive.writestr(info, package.files[name])
    except OSError as exc:
        raise EvidenceStoreError("the evidence package could not be written") from exc

    report = evidence_verify.verify_package(target)
    if not report["ok"] or report["package_sha256"] != package.package_sha256:
        target.unlink(missing_ok=True)
        raise EvidenceStoreError(
            "the exported package did not pass its own verification and was deleted"
        )
    return target, package


__all__ = [
    "EVIDENCE_SUBDIR",
    "EXPORTS_SUBDIR",
    "FORMAT_VERSION",
    "EvidencePackage",
    "EvidenceRecorder",
    "EvidenceStoreError",
    "NothingRecordedError",
    "active_recorder",
    "build_package",
    "capture_response",
    "export_package",
    "recorded_tool",
    "session_ids",
    "write_failure",
]
