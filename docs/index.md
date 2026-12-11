# uniprot-mcp

Produce verifiable, release-aware protein evidence packages from UniProt and linked scientific sources.

Use `uniprot-mcp` to find proteins, assemble protein, target, and variant evidence, and retain a checkable record of where each result came from. Successful retrievals carry source-specific provenance: provider, retrieval time, resolved source URL, and canonical SHA-256 digest. The UniProt release is recorded for UniProt responses when supplied; ClinVar and AlphaFold DB use their own provenance fields.

The complete tool catalog remains available for specialized research workflows.

## Tool surface (42)

| Family | Tools | Question it answers |
|---|---|---|
| **Core UniProtKB** | 10 | "what does UniProt say about this protein?" |
| **Controlled vocabularies** | 4 | "what's the canonical KW / SL identifier for X?" |
| **Sequence archives & clusters** | 4 | "what's in this UniRef cluster / UniParc record?" |
| **Proteomes & literature** | 4 | "what is the human reference proteome / who cites this entry?" |
| **Structured cross-DB resolvers** | 4 | "what PDB / AlphaFold / InterPro / ChEMBL records exist?" |
| **Biomedical features** | 7 | "what's at residue 175 / is R175H known / what diseases / what's the chemistry / where are the active sites / how is it processed / what PTMs?" |
| **Cross-origin enrichment** | 3 | "AlphaFold pLDDT / ClinVar significance / publications" |
| **Composition + provenance** | 6 | "give me a full target dossier / verify a recorded provenance / replay from cache / what has been recorded for this work / orthology / evidence-quality summary" |

[Full list →](tools.md)

## When to use it

- You're building an LLM agent that needs **citable** UniProt data — not just text the model paraphrases.
- You're writing a regulatory or clinical-research workflow that requires **per-query auditability**.
- You want **reproducibility** across releases — pin via `--pin-release=YYYY_MM` and the client refuses any drift.
- You want to **stop writing UniProt URL strings by hand** and let a typed surface handle accession validation, retry, error envelopes, and rate-limit politeness.

## Quickstart

See the [quickstart guide](quickstart.md). One-liner:

```bash
pip install uniprot-mcp-server   # PyPI distribution; console script is `uniprot-mcp`
uniprot-mcp --self-test
```

## What this project explicitly is not

- **Not** a general biomedical orchestration platform. It exposes
  UniProtKB and the explicitly documented AlphaFold DB and ClinVar
  retrieval paths, with no required companion product or clinical atlas.
  This package is licensed under Apache-2.0.
- **Not** a structure-prediction service. AlphaFold confidence is
  surfaced; structure files (CIF/PDB) are URLs the agent can fetch
  separately.
- **Not** a variant-effect predictor. ClinVar significance is
  surfaced; functional impact prediction belongs in dedicated tools
  like Ensembl VEP.
- **Not** a free-tier / freemium ladder. Every tool is and remains
  Apache-2.0.

## Status

| Layer | State |
|---|---|
| Tool surface | **42 tools** across 8 families |
| Tests | Offline suite on every push plus an opt-in live integration suite; current counts via `pytest --collect-only` |
| Static analysis | **mypy strict** + **ruff** + **bandit** + **pip-audit** clean |
| Provenance verification | **Live round-trip-tested against real UniProt** |
| Benchmark protocol | 30 prompts with a SHA-256-sealed answer key on `main`; the answer key was re-derived 30/30 from live UniProt on 2026-04-26. **No system has been run against it yet.** |
| Mutation testing | Workflow shipped (`.github/workflows/mutation.yml`); measurement-only per-module results in [`docs/MUTATION_SCORES.md`](MUTATION_SCORES.md), last recorded in April 2026. No kill-rate threshold is enforced. |
| 3 × 3 CI matrix on `main` | **Green** (Ubuntu / Windows / macOS × Python 3.11 / 3.12 / 3.13) |

[Read the release runbook →](RELEASE.md)

## Citation

```
@software{maniches2026uniprotmcp,
  author = {Maniches, Santiago},
  title = {uniprot-mcp: A Model Context Protocol server for the UniProt protein knowledgebase},
  year = {2026},
  url = {https://github.com/smaniches/uniprot-mcp},
  orcid = {0009-0005-6480-1987}
}
```

Always also cite the UniProt Consortium:

> The UniProt Consortium. *UniProt: the Universal Protein Knowledgebase
> in 2025.* Nucleic Acids Research (2025).
> [doi:10.1093/nar/gkae1010](https://doi.org/10.1093/nar/gkae1010)
