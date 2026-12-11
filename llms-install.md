# Installing uniprot-mcp-server

This is an MCP server for the UniProt protein knowledgebase.

## One-line install (zero-install via uvx)

```bash
uvx uniprot-mcp-server
```

This downloads and runs the server in an isolated environment. No prior `pip install` is required.

## MCP client configuration

Add the following to your MCP client configuration (for example, Claude Desktop's `claude_desktop_config.json` or a client's `.mcp.json`):

```json
{
  "mcpServers": {
    "uniprot": {
      "command": "uvx",
      "args": ["uniprot-mcp-server"]
    }
  }
}
```

## Package name

The PyPI distribution is `uniprot-mcp-server`. An unrelated package named `uniprot-mcp` (different author) also exists on PyPI; install `uniprot-mcp-server` to get this server.

## Optional environment variables

Neither is required for normal use:

- `UNIPROT_PIN_RELEASE` — pin responses to a specific UniProt release (for example, `2026_01`) for strict reproducibility.
- `UNIPROT_MCP_CACHE_DIR` — directory in which the server records every upstream response a tool uses and every answer it returns. `uniprot_evidence_package` reports what is recorded, `uniprot-mcp --export-evidence` writes it as one archive that verifies offline, and `uniprot_replay_from_cache` replays a saved UniProt response. Unset, the server writes nothing to disk.
- `UNIPROT_MCP_CACHE_READ_ONLY` — set to `1` to keep the directory above for replay only; the server then writes nothing to it.
