"""Record the TP53 R175H walkthrough through a running server.

Usage::

    export UNIPROT_MCP_CACHE_DIR=/path/to/an/empty/directory
    python record.py
    uniprot-mcp --export-evidence

Starts ``uniprot-mcp`` over stdio with recording on, makes the five calls of
``examples/01_clinical_variant_interpretation.jsonl`` through an MCP client
session, and prints the package digest the server reports. The export is
the next command, run from the shell the way a person would; the package it
writes has the digest printed here.

The calls go to UniProt, NCBI and AlphaFold DB, so what is recorded changes
with their releases. The package in this directory is one run.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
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


async def _record(command: str) -> dict[str, object]:
    """Make the calls through a client session; return what the server reports."""
    # The whole environment is passed on so that the recording directory and
    # a proxy configuration, if there is one, reach the server process.
    server = StdioServerParameters(command=command, args=[], env=dict(os.environ))
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        for name, arguments in CALLS:
            result = await session.call_tool(name, arguments)
            sys.stdout.write(f"{name}: {'ERROR' if result.isError else 'ok'}\n")
            if result.isError:
                raise SystemExit(f"{name} failed; stop here and export nothing")
        reported = await session.call_tool("uniprot_evidence_package", {"response_format": "json"})
        (content,) = reported.content
        report: dict[str, object] = json.loads(content.text)
        return report


def main() -> int:
    """Record the five calls and print the digest the server reports."""
    if not os.environ.get(CACHE_DIR_ENV, "").strip():
        raise SystemExit(f"set {CACHE_DIR_ENV} to an empty directory first")
    command = shutil.which("uniprot-mcp")
    if command is None:
        raise SystemExit("uniprot-mcp is not on PATH; install the project first")
    report = asyncio.run(_record(command))
    sys.stdout.write(
        f"answers: {report['answers']}, upstream responses: {report['upstream_records']}\n"
        f"package digest reported by the server: {report['package_sha256']}\n"
        "now run: uniprot-mcp --export-evidence\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
