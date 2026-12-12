# Claims-to-evidence map

Every public differentiation claim this repository makes is listed
below with: the evidence that supports it, a command a reviewer can
run to verify it, the known limitations, and the date of the last
review. If any entry is wrong or out of date, please file an issue.

Last full review: **2026-05-26**.

---

## C1. 42 tools across 8 families

**Claim (README, OVERVIEW.md).** The server exposes 42 read-only MCP
tools organised into eight endpoint families.

**Evidence.**
- `src/uniprot_mcp/server.py` — each `@mcp.tool` decorator registers
  one tool.
- `.well-known/mcp.json` and `server.json` — manifest files listing
  the tool surface.
- `tests/contract/test_manifest_consistency.py` — contract test
  enforcing equality between code and manifest.

**Verify.**
```bash
grep -c "@mcp.tool" src/uniprot_mcp/server.py
# expected: 42
pytest tests/contract/test_manifest_consistency.py -v
```

**Limitation.** The count includes two tools that contact no upstream
service: `uniprot_replay_from_cache`, which reads a saved response, and
`uniprot_evidence_package`, which reports on the local record. All 42
tools are registered and callable; the count is mechanically verified by
CI. "Read-only" describes the tools: with `UNIPROT_MCP_CACHE_DIR` set the
server process itself writes a local record (see C5 and C5b).

**Last reviewed:** 2026-12-11.

---

## C2. Per-response SHA-256 provenance on every successful response

**Claim (README, OVERVIEW.md, provenance-guide.md).** Every
successful tool response carries a `Provenance` record: UniProt
release, retrieval timestamp, resolved URL, and a SHA-256 of the
canonical response body.

**Evidence.**
- `src/uniprot_mcp/client.py` — `_extract_provenance` and
  `canonical_response_hash` functions.
- `src/uniprot_mcp/formatters.py` — every `fmt_*` function appends
  the provenance footer.
- `tests/unit/test_provenance.py` — unit tests for hash computation
  and provenance extraction.
- `examples/01_clinical_variant_interpretation.jsonl` and
  `examples/captures/2026-10-15_tp53_r175h/` — recorded source bodies
  and an offline digest/footer-binding test
  (`tests/contract/test_tp53_capture_binding.py`). The test also checks
  agreement between two stored text copies, not independent correctness
  of all parsed claims.

**Verify.**
```bash
uniprot-mcp --self-test
# after the live TP53 fetch, the self-test prints a real provenance
# footer to stderr: a `[provenance]` marker followed by the
# `_Source: … • Retrieved …_`, `_Query: …_`, and `_SHA-256: …_` block.
pytest tests/unit/test_provenance.py -v
```

**Limitation.** JSON canonicalisation sorts dictionary keys but does
not sort array elements. If UniProt returns list elements in a
different order between requests within the same release, the
canonical hash may differ. This is documented in
`docs/provenance-guide.md`.

**Last reviewed:** 2026-05-26.

---

## C3. `uniprot_provenance_verify` with six enumerated verdicts

**Claim (README, OVERVIEW.md).** The `uniprot_provenance_verify` tool
re-fetches a previously recorded URL and compares the release tag and
canonical response SHA-256, returning one of six verdicts:
`verified`, `incomplete_evidence`, `release_drift`, `hash_drift`, `release_and_hash_drift`,
`url_unreachable`.

**Evidence.**
- `src/uniprot_mcp/server.py` — the tool registration and verdict
  logic.
- `tests/unit/test_provenance_verify.py` — unit tests covering all
  five verdict paths.
- `tests/integration/test_provenance_roundtrip_live.py` — optional
  live verifier integration tests; compare only with recorded run output.
  The former April 2026 example was withdrawn as evidence because it
  lacked source-body capture. The preserved October TP53 example
  verifies source-binding, not a live `verified` verdict today.

**Verify.**
```bash
pytest tests/unit/test_provenance_verify.py -v
```

**Limitation.** Verification requires network access to
`rest.uniprot.org`. The tool bypasses any `--pin-release`
configuration to compare against the live API. Cross-origin URLs
(AlphaFold, ClinVar) are not yet verifiable via this tool.

**Last reviewed:** 2026-05-26.

---

## C4. `--pin-release` strict release pinning

**Claim (README).** `--pin-release=YYYY_MM` (or
`UNIPROT_PIN_RELEASE` env var) causes the server to raise
`ReleaseMismatchError` when the upstream release differs from the
pinned value.

**Evidence.**
- `src/uniprot_mcp/client.py` — pin-release check in `_req`.
- `src/uniprot_mcp/server.py` — CLI argument forwarding.
- `tests/unit/test_pin_release.py` — unit tests for match and
  mismatch paths.

**Verify.**
```bash
pytest tests/unit/test_pin_release.py -v
```

**Limitation.** UniProt's REST API does not honour a release-selector
query parameter. Pinning is assertion-only: the server refuses drift
rather than requesting a specific release. For byte-level
reproducibility of a historical answer, use the UniProt FTP snapshot.

**Last reviewed:** 2026-05-26.

---

## C5. Offline replay via `uniprot_replay_from_cache`

**Claim (README).** With `UNIPROT_MCP_CACHE_DIR` set, the server saves
every UniProt response it accepts in answer to a GET request, and
`uniprot_replay_from_cache` reads a saved response without hitting
UniProt. With `UNIPROT_MCP_CACHE_READ_ONLY=1` as well, the server reads
the directory and writes nothing to it.

**Evidence.**
- `src/uniprot_mcp/cache.py` — `ProvenanceCache` class.
- `src/uniprot_mcp/client.py` — `_write_replay_entry`, called from
  `UniProtClient._req` after the release pin has accepted the response.
- `src/uniprot_mcp/server.py` — tool registration.
- `tests/unit/test_cache.py` — unit tests for read/write/miss paths.
- `tests/unit/test_evidence_store.py` —
  `test_every_accepted_uniprot_response_becomes_a_replay_entry`,
  `test_release_pin_refuses_a_response_before_it_is_recorded`,
  `test_without_the_variable_nothing_is_written`,
  `test_read_only_directory_is_replayed_from_and_never_written`.

**Verify.**
```bash
pytest tests/unit/test_cache.py tests/unit/test_evidence_store.py -v
```

**Limitation.** One entry per URL, replaced by the next response for the
same URL; a JSON and a FASTA response for one URL share an entry. Only
UniProt responses are saved for replay; ClinVar and AlphaFold DB
responses, and the response to an ID-mapping submission, are kept in the
evidence record (C5b), not here. An entry is a plain file: anyone who can
write to the directory can change it, and the tool does not detect that.
A directory that was populated by hand before this release is added to,
and its entries replaced, unless the read-only switch is set. The v1.1.2
wording that promised this behaviour before it existed was retracted in
v1.1.3 (see CHANGELOG.md); the write path is new in this release.

**Last reviewed:** 2026-12-11.

---

## C5b. A recorded piece of work can be exported and checked offline

**Claim (README).** With `UNIPROT_MCP_CACHE_DIR` set, every upstream
response a tool uses and every answer a tool returns is recorded;
`uniprot-mcp --export-evidence` writes them as one zip; the `verify.py`
in the zip checks it offline with the Python standard library only; and
`uniprot_evidence_package` reports the digest that package will have.
An answer that cannot be recorded is not returned.

**Evidence.**
- `src/uniprot_mcp/evidence.py` — recorder, in-memory package, export.
- `src/uniprot_mcp/evidence_verify.py` — the verifier, shipped in each
  package as `verify.py`.
- `tests/unit/test_evidence_store.py`, `tests/unit/test_evidence_verify.py`
  — unit and property tests, including one tampering test per check and
  tests with packages built to mislead the verifier or its reader: a zip
  holding two files of one name (refused), control characters in URLs
  and file names (escaped in the report), damaged zip members and gzip
  bodies (reported as failures), and files too large to hold.
- `tests/contract/test_evidence_package_contract.py` — the same flow
  through the registered MCP `tools/call` handler; the package written
  by the command line in a separate process; `verify.py` run in a
  separate Python process in isolated mode with site-packages disabled,
  before and after a stored response is changed; the verifier's imports
  checked against the standard library and its syntax against Python
  3.8; the built wheel checked for the verifier; the verifier run on the
  stored 2026-10-15 TP53 capture.
- `examples/captures/2026-12-11_tp53_r175h_evidence_package/` — a
  package the installed server recorded live on 2026-12-11 (UniProt
  release 2026_04, ClinVar, AlphaFold DB) and exported. The same contract
  test verifies it with the current verifier and with the copy it
  carries.

**Verify.**
```bash
pytest tests/unit/test_evidence_store.py tests/unit/test_evidence_verify.py \
       tests/contract/test_evidence_package_contract.py -v
python -I src/uniprot_mcp/evidence_verify.py examples/captures/2026-10-15_tp53_r175h
python -I src/uniprot_mcp/evidence_verify.py \
    examples/captures/2026-12-11_tp53_r175h_evidence_package/uniprot-evidence-2ebc8330df2e45cd.zip
```

**Limitation.** A pass shows internal consistency. It does not
authenticate UniProt, NCBI or AlphaFold DB as the origin of the bytes;
nothing is signed, so a package rebuilt with different content verifies
too; there is no trusted timestamp. The `verify.py` inside a package is
as trustworthy as the package. A pass does not show that an answer was
derived correctly from the stored responses, or that it is
scientifically correct. The store is not tamper-evident and has no size
limit. The verifier reads a zip through its central directory; a reader
that walks a zip front to back can be shown other files by a zip built
for that, so the directory a person reads is the one to verify. A UniProt
response with an HTTP error status, a response the
release pin refuses and a response that was retried are not stored; the
call is recorded with the error it returned. The body of a POST request
is not stored; the arguments of the tool call carry its inputs. The
package digest depends on the server version as well as on the record,
because a package carries that version's verifier. The tests use no
live upstream: every response in them is mocked, except the bytes stored
in the two captures. The 2026-12-11 package is one live run on Linux
with Python 3.12; the verifier alone was also run under Python 3.8 to
3.13 on Linux that day.

**Last reviewed:** 2026-12-11.

---

## C6. Offline and live-integration test suites

**Claim (README testing section, docs/index.md).** CI runs an offline
test suite on every push, and a live integration suite is available on
request. Neither document states a count; the count is whatever
`pytest --collect-only` reports. On 2026-11-11 that was 1258 offline
tests and 46 live integration tests.

**Evidence.**
- `pytest --collect-only --ignore=tests/integration -q` — offline
  count.
- `pytest --collect-only tests/integration -q` — integration count.

**Verify.**
```bash
pytest --collect-only --ignore=tests/integration -q 2>/dev/null | tail -1
pytest --collect-only tests/integration -q 2>/dev/null | tail -1
```

**Limitation.** Test counts change with each release, so the figures
above are a dated observation. The authoritative count is always
`pytest --collect-only`.

**Last reviewed:** 2026-11-11.

---

## C7. 100% line + branch coverage (gate-enforced)

**Claim (README, OVERVIEW.md).** Measured coverage is 100.00% line +
branch across all seven source files, with the gate set to enforce it.

**Evidence.**
- `pyproject.toml` `[tool.coverage.report]` — `fail_under = 100` (the
  enforced floor; the measured figure equals it).
- The suite reports `Total coverage: 100.00%`; the per-file table
  shows 100% for `__init__`, `cache`, `client`, `eco`, `formatters`,
  `proteinchem`, and `server`.
- Two branches carry a justified `# pragma: no cover` for
  genuinely-unreachable code: the client.py and `__init__.py`
  import-time version-lookup fallbacks (exercising them needs a module
  reload that breaks exception-class identity). Each is annotated
  inline with its justification. The server.py target-dossier
  FASTA-fetch fallback is covered by a regression test and logs a
  warning rather than carrying a pragma. (`_extract_provenance` reads
  the accept header directly from `response.request`, which is always
  present because the function also reads `response.url`; no guard or
  pragma is needed.)

**Verify.**
```bash
pytest tests/unit tests/property tests/client tests/contract --cov --cov-branch --cov-report=term-missing
```

**Limitation.** Coverage had dipped from the v1.0.0 100% high-water
mark to 92.20% across the v1.1.x clinical/biomedical work; it has been
restored to 100% with assertion-bearing tests for every previously
-uncovered arc, and the gate now enforces 100% so a future regression
fails CI. The two `# pragma: no cover` branches are unreachable in
normal operation, not untested behaviour.

**Last reviewed:** 2026-07-12.

---

## C8. Sealed 30-prompt benchmark answer key, re-derived 30/30 from live UniProt

**Claim (README, OVERVIEW.md).** A 30-prompt benchmark protocol with
SHA-256-committed expected answers exists on `main`, and its answer key
was re-derived 30/30 from live UniProt on 2026-04-26 at v1.1.0. **No
system has been evaluated:** neither this server nor a baseline has
been run against the prompts.

**Evidence.**
- `tests/benchmark/expected.hashes.jsonl` — committed SHA-256
  commitments.
- `tests/benchmark/run-2026-04-26-v1.1.0/` — record of the
  answer-key verification (corrected 2026-11-11; it is not a benchmark
  run).
- `tests/benchmark/verify_answers.py` + `tests/benchmark/verify.py` —
  the maintainer cryptographic verification path (run with the local
  `expected.jsonl`; this is what produced the 30/30 result above).
- `tests/benchmark/verify_against_hashes.py` — third-party
  live answer-reproduction tool (no local `expected.jsonl` required).
  It re-derives and prints every answer from live UniProt; it does
  **not** recompute the seal, because the committed digest binds a
  withheld rationale.
- `tests/benchmark/AUDIT.md` — per-prompt source attribution and
  independence statement.

**Verify (maintainer cryptographic path — requires local `expected.jsonl`).**
```bash
python tests/benchmark/verify.py \
  tests/benchmark/expected.jsonl tests/benchmark/expected.hashes.jsonl
# OK: 30 commitments verified

python tests/benchmark/verify_answers.py tests/benchmark/expected.jsonl
# OK: all 30 prompts verified against https://rest.uniprot.org
```

**Reproduce (third party — no seal needed).** Re-derive every answer
live from the primary source. This confirms answer reproducibility, not
a cryptographic match (the committed digest is sealed over
`{prompt_id, answer, rationale}` with the rationale withheld):
```bash
python tests/benchmark/verify_against_hashes.py \
  tests/benchmark/expected.hashes.jsonl
```

**Limitation.** The 30/30 figure counts expected answers confirmed
against UniProt. It is not a score for this server: the verifiers query
the UniProt REST API directly and call no `uniprot-mcp` tool. The
30/30 result was obtained by the maintainer
cryptographic path at UniProt release `2026_01`. If UniProt has since
released a new version, the maintainer re-derivation
(`verify_answers.py`) may legitimately report drift for some prompts;
Tier C set-inclusion prompts (28, 29) tolerate a live superset of the
seal by design. The third-party tool (`verify_against_hashes.py`)
re-derives and prints answers but does not recompute the seal — the
committed digest binds the withheld rationale, so a third party
confirms answer-reproducibility, not a cryptographic match (a true
third-party crypto path would require sealing `{prompt_id, answer}`
only — an owner methodology decision, not implemented; see
`tests/benchmark/AUDIT.md`). `run.py` and `score.py` are scaffolds
(argparse-wired; they print a notice and exit with status 1), so no
comparator has answered the prompts and nothing has been scored. A
comparative run remains future work.

**Last reviewed:** 2026-11-11.

---

## C9. SLSA + Sigstore + CycloneDX SBOM on every release

**Claim (README, OVERVIEW.md, COMPETITIVE_LANDSCAPE.md).** Every
release artifact ships with SLSA build provenance, Sigstore keyless
signatures, and a CycloneDX SBOM.

**Evidence.**
- `.github/workflows/release.yml` — the release workflow that
  produces these artifacts.
- `.github/workflows/release-verify.yml` — post-release verification
  that all four links of the chain landed.
- GitHub Releases page — each release has attached `.sigstore` and
  SBOM files.

**Verify.**
```bash
bash scripts/replicate.sh
# step 3 runs: gh attestation verify
```

**Limitation.** Requires `gh` CLI with attestation support. The
`replicate.sh` script defaults to a specific version (update the
`VERSION` env var for other releases). PyPI Trusted Publishing (OIDC)
is used — no long-lived API tokens — but verifying the full chain
end-to-end requires network access to both PyPI and GitHub.

**Last reviewed:** 2026-05-26.

---

## C10. Provenance+verify stack absent from every other surveyed bio-MCP

**Claim (README, COMPETITIVE_LANDSCAPE.md).** The combination of
per-response SHA-256, a verify primitive with six verdicts, release
pinning, offline replay, a pre-registered benchmark protocol with a
sealed answer key, and SLSA/Sigstore supply chain is, in the reviewed set, absent from every other bio-MCP
server surveyed.

**Evidence.**
- `docs/COMPETITIVE_LANDSCAPE.md` — 14-server survey conducted
  2026-04-26, with method, per-server assessment, and honest
  weaknesses section.

**Verify.** The competitive landscape document describes the survey
method. A reviewer can re-run the same searches (GitHub code search,
MCP Registry, Smithery, Anthropic Connectors Directory, PyPI) and
check whether any new server has appeared with the same feature set.

**Limitation.** This is a **survey-dated claim**, not an absolute
statement. The survey was conducted on 2026-04-26. The bio-MCP
ecosystem is moving fast; a counterexample may have appeared since
the survey date. The claim is hedged as "to the best of my survey"
and "in the reviewed set documented here." The maintenance procedure
at `docs/COMPETITIVE_LANDSCAPE_MAINTENANCE.md` describes how to
update the survey. If you find a counterexample, file an issue.

**Last reviewed:** 2026-05-26 (claim language reviewed; survey data
from 2026-04-26).

---

## C11. Mutation testing scores: cache 82%, proteinchem 92%, client 70%

**Claim (README, OVERVIEW.md, docs/MUTATION_SCORES.md).** Per-module
mutation kill rates measured via mutmut.

**Evidence.**
- `docs/MUTATION_SCORES.md` — full per-module table with CI run
  links, survivor breakdowns, and uplift action items.
- `.github/workflows/mutation.yml` — the matrix workflow.
- CI run links in MUTATION_SCORES.md point to specific GitHub Actions
  runs with downloadable artifacts.

**Verify.**
```bash
pip install mutmut
mutmut run --paths-to-mutate=src/uniprot_mcp/cache.py
mutmut results
```

**Limitation.** No kill-rate threshold is enforced: the summary
script reports a threshold of 0.0 (measurement only), and the workflow
fails only when a shard does not complete. >=95% is an aspiration
without a release commitment. The recorded `formatters` and `server`
figures are partial (those runs timed out). The scores are from specific
CI runs dated 2026-04-27 and 2026-04-28 and describe the code of that
time; the table has not been updated since, and `proteinchem.py` and its
tests changed in November 2026 (pK table).

**Last reviewed:** 2026-11-11.

---

## C12. PyPI wheel built from this exact repo

**Claim (README, OVERVIEW.md).** The published PyPI wheel can be
cryptographically traced back to a specific git commit in this
repository.

**Evidence.**
- `scripts/replicate.sh` (POSIX) / `scripts/replicate.ps1`
  (Windows) — end-to-end verification script.
- `.github/workflows/release.yml` — PyPI Trusted Publishing (OIDC),
  SLSA attestation, Sigstore signing.

**Verify.**
```bash
bash scripts/replicate.sh
# cross-checks SHA-256 across PyPI / GitHub Release / SLSA attestation
# exit 0 iff every step passes
```

**Limitation.** Requires `gh` CLI, `curl`, `jq`, Python >= 3.11, and
network access to PyPI and GitHub. The script verifies a single
version (default in the `VERSION` variable); override to check other
releases.

**Last reviewed:** 2026-05-26.

---

## C13. Sequence chemistry states its basis; theoretical pI equals ExPASy ProtParam on the regression sequences

**Claim (README, docs/sequence-chemistry.md).** `uniprot_compute_properties`
and the dossier's chemistry section compute on the full canonical
sequence, say so in every result, and name the pK values behind the pI
and net charge. The theoretical pI uses the Bjellqvist pK set and equals
the value ExPASy ProtParam reports for 27 UniProt canonical sequences
and 23 of 24 probe peptides; the remaining probe differs by 0.01 at an
exact rounding tie.

**Evidence.**
- `src/uniprot_mcp/proteinchem.py` — the pK table and the calculation.
- `tests/unit/test_proteinchem_pi_reference.py` — the reference values
  (ExPASy ProtParam queried 2026-11-11; Biopython 1.88 for the net
  charge) and the comparison.
- `tests/unit/test_chemistry_disclosure.py` — the sequence-basis and
  pK-model statements in Markdown and JSON output.
- `docs/sequence-chemistry.md` — methods, the per-protein table and the
  limits.

**Verify.**
```bash
pytest tests/unit/test_proteinchem_pi_reference.py \
  tests/unit/test_chemistry_disclosure.py -v
```
To repeat a reference value by hand, paste the canonical sequence of an
entry into https://web.expasy.org/protparam/.

**Limitation.** Agreement is established for those 51 sequences and no
further; the ExPASy tools are web services and their output can change.
Biopython 1.88 differs from ProtParam by up to 0.05 pH for acidic
proteins that end in Asp or Glu, and this server follows ProtParam
there. The pI and net charge are sequence-only estimates that ignore
post-translational modification, disulfide bonds and folding. For a
secreted or otherwise processed protein every value describes the
precursor, not the mature chain. A pI or net charge from version 1.3.17
or earlier used a different pK table and is not comparable.

**Last reviewed:** 2026-11-11.

---

## C14. `uniprot_lookup_variant` checks the stated reference against the sequence

**Claim (README, docs/tools.md).** A lookup reports whether the stated
reference residue is confirmed by the canonical sequence, differs from
it, or lies beyond its end, so a wrong reference is not presented as a
variant without annotation.

**Evidence.**
- `src/uniprot_mcp/server.py` — `_check_variant_reference`.
- `tests/unit/test_variant_reference_check.py` — the four outcomes in
  Markdown and JSON.

**Verify.**
```bash
pytest tests/unit/test_variant_reference_check.py -v
```

**Limitation.** The check is against the canonical sequence only. A
change given in isoform, mature-chain or legacy numbering is reported
as a mismatch or as out of range; the tool does not try to renumber it.
`reference_confirmed` with no match means UniProt has no natural-variant
annotation for that exact change, which says nothing about its clinical
significance.

**Last reviewed:** 2026-11-11.
