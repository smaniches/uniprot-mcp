# Evidence package: TP53 R175H walkthrough, 2026-12-11

`uniprot-evidence-2ebc8330df2e45cd.zip` is a package the server recorded
and exported itself. It holds the same five calls as
[`examples/01_clinical_variant_interpretation.jsonl`](../../01_clinical_variant_interpretation.jsonl),
made again on 2026-12-11.

- **Recorded:** 2026-12-11 between 22:27:49Z and 22:27:52Z (UTC), live.
  `record.py` in this directory started the installed `uniprot-mcp`
  console script as a stdio server with `UNIPROT_MCP_CACHE_DIR` set and
  made the five calls through an MCP client session.
  `uniprot-mcp --export-evidence`, run from the shell afterwards, wrote
  the zip. The digest the server reported through
  `uniprot_evidence_package` before the export is the digest of the
  exported package.
- **Software:** a wheel built from commit
  `4d7fd44acdfe77f9a8cfbdb981c1ac6f95d275b0` of this repository
  (unreleased; it reports version 1.4.0), Python 3.12.3, httpx 0.29.0.
  The `verify.py` in the zip is that commit's
  `src/uniprot_mcp/evidence_verify.py`.
- **Upstream:** UniProt REST (release `2026_04`, release date
  04-November-2026), NCBI ClinVar E-utilities, AlphaFold DB
  (`AF-P04637-F1`, model v6).
- **Contents:** 5 answers and 7 upstream responses (5 distinct bodies), a
  manifest with a SHA-256 for every file, a README, and `verify.py`.
- **Package digest:**
  `2ebc8330df2e45cd41e88fa22260755cba4ca062b925cf2579f7d56c80af24e5`.
  This is the SHA-256 of `MANIFEST.sha256` inside the zip, and the file
  name carries its first 16 characters. The SHA-256 of the zip file is
  `fedab2a2fb38acda11fb049baccd9fd9ff56a5d7e514a8e0c727c51d993656cd`.

## Check it

```bash
unzip uniprot-evidence-2ebc8330df2e45cd.zip -d package
python -I package/verify.py
```

Python 3.8 or later is enough; nothing is installed and no network
connection is opened. With this project installed,
`uniprot-mcp --verify-evidence=uniprot-evidence-2ebc8330df2e45cd.zip`
does the same with your own copy of the verifier.

`tests/contract/test_evidence_package_contract.py` checks this file on
every CI run, with the current verifier and with the copy inside the zip.
A later change that stopped accepting a package written by this commit
would fail there.

## What a pass shows, and what it does not

A pass shows that the files are the ones the manifest lists, that the
stored bytes reproduce the digests the five answers print, and that the
answers are as they were written.

It does not authenticate UniProt, NCBI or AlphaFold DB as the origin of
the bytes, and nothing is signed. Reproducing source bytes does not
validate a clinical interpretation: a ClinVar germline classification is
not a somatic treatment recommendation, and a global AlphaFold pLDDT is
not residue-specific structural validation.

`record.py` contacts the live services, so running it again records
whatever they return then. This file is one run of it.

Upstream data licences: UniProt (CC BY 4.0), AlphaFold DB (CC BY 4.0),
NCBI ClinVar (NCBI data-use policies; public domain in the US).
