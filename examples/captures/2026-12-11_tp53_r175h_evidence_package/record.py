"""Record the TP53 R175H walkthrough through a running server, then export it.

Usage::

    UNIPROT_MCP_CACHE_DIR=/path/to/an/empty/directory python record.py

Starts ``uniprot-mcp`` over stdio with recording on, makes the five calls of
``examples/01_clinical_variant_interpretation.jsonl`` through an MCP client
session, asks the server which package digest it reports, and then runs
``uniprot-mcp --export-evidence`` the way a person would. It contacts
UniProt, NCBI and AlphaFold DB, so the content it records changes with
their releases; the package in this directory is one run of it.

Exit status: 0 when the exported package has the digest the server
reported, 1 otherwise.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from uniprot_mcp.cache import CACHE_DIR_ENV

CALLS: list[tuple[str, dict[str, object]]] = [
    (
        "uniprot_search",
        {"query": "gene_exact:TP53 AND organism_id:9606 AND reviewed:true", "size": 1},
    ),
    ("uniprot_features_at_position", {"accession": "P04637", "position": 175}),
    ("uniprot_lookup_variant", {"accession": "P04637", "change": "R175H"}),
    ("uniprot_resolve_clinvar", {"accession": "P04637", "change": "R175H", "size": 5}),
    ("uniprot_get_alphafold_confidence", {"accession": "P04637"}),
]


def _server_command() -> str:
    command = shutil.which("uniprot-mcp")
    if command is None:
        raise SystemExit("uniprot-mcp is not on PATH; install the project first")
    return command


async def _record(command: str) -> dict[str, object]:
    """Make the calls through a client session; return what the server reports."""
    # The whole environment is passed on so that a proxy configuration, if
    # there is one, reaches the server process.
    server = StdioServerParameters(command=command, args=[], env=dict(os.environ))
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        for name, arguments in CALLS:
            result = await session.call_tool(name, arguments)
            sys.stdout.write(f"{name}: {'ERROR' if result.isError else 'ok'}\n")
            if result.isError:
                raise SystemExit(f"{name} failed; nothing was exported")
        reported = await session.call_tool("uniprot_evidence_package", {"response_format": "json"})
        (content,) = reported.content
        return json.loads(content.text)


def main() -> int:
    """Record, export, and compare the two digests."""
    if not os.environ.get(CACHE_DIR_ENV, "").strip():
        raise SystemExit(f"set {CACHE_DIR_ENV} to an empty directory first")
    command = _server_command()
    reported = asyncio.run(_record(command))
    # The command is the uniprot-mcp found on PATH, with a fixed argument.
    exported = subprocess.run(  # noqa: S603
        [command, "--export-evidence"], capture_output=True, text=True, check=True
    )
    written = json.loads(exported.stdout)
    sys.stdout.write(json.dumps(written, indent=2) + "\n")
    same = written["package_sha256"] == reported["package_sha256"]
    sys.stdout.write(f"exported digest equals the digest the server reported: {same}\n")
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
