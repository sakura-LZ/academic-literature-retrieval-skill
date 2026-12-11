# Academic Literature Retrieval & Auditable Screening Skill

A deterministic, zero-dependency Python 3 Skill for **source-bound academic literature retrieval**, multi-wave concept-block query planning, bidirectional citation-graph snowballing, cross-source deduplication with conflict arbitration, and PRISMA-style auditable screening.

## Requirements & Installation

- **Runtime**: Python 3.10+ (standard library only; zero `pip` packages required).
- **Optional PDF helpers**: Uses `pdftotext`, `pypdf`, or `PyMuPDF (fitz)` automatically if present in the container; gracefully skips binary PDF text extraction if none is installed.
- **Installation**: Copy this directory to `/skills/weekly-skill` (or invoke `scripts/run_retrieval.py` directly).

## Directory Structure

- `SKILL.md` — Agent-facing operational instructions and runtime contract.
- `scripts/run_retrieval.py` — Unified CLI entrypoint (`inspect`, `run`, `verify`).
- `scripts/schema_ingest.py` — Heterogeneous local source ingestion (Crossref, EuropePMC, PubMed XML, OpenAlex, publisher JSON, JSONL, CSV/TSV, BibTeX, RIS, Markdown/Text/PDF, reference graphs, incremental import states).
- `scripts/dedupe_verify.py` — Three-tier deduplication (DOI -> PMID/PMCID/arXiv -> fuzzy title+author+year), provenance preservation, and source-priority conflict arbitration.
- `scripts/query_engine.py` — Concept-block boolean query generation (PubMed/EuropePMC/OpenAlex/Crossref), 3-wave retrieval, zero-LLM reverse term mining, and bidirectional citation-graph snowballing.
- `scripts/screen_rank.py` — Stage 1 Rule Gate (standardized exclusion codes) + Stage 2 transparent multi-signal scoring (concept coverage + BM25 + provenance consensus + citation graph + metadata quality).
- `scripts/audit_export.py` — Contract-aware exporter (`result.json`, `audit_trail.json`, `screening_summary.md`) and integrity verifier.
- `scripts/live_sources.py` — Optional stdlib-only open-DB adapter (disabled by default in source-bound mode).
- `scripts/self_test.py` — End-to-end self-verification test suite.
- `templates/exclusion_codes.json` — Standardized exclusion codes, anomaly codes, and source priority.
- `templates/query_plan_template.json` — Concept-block multi-wave query plan template.
- `examples/minimal_case/` — Minimal runnable example (**clearly marked as example only, not a formal test case**).

## Quick Start (Minimal Example)

```bash
# 1. Inspect the example input bundle
python3 scripts/run_retrieval.py inspect --input-dir examples/minimal_case

# 2. Run retrieval, deduplication, screening, and ranking
python3 scripts/run_retrieval.py run \
  --input-dir examples/minimal_case \
  --output-dir examples/minimal_case_out \
  --plan examples/minimal_case/query_plan.json

# 3. Verify output contract and provenance integrity
python3 scripts/run_retrieval.py verify --result-json examples/minimal_case_out/result.json

# 4. Run full self-test suite
python3 scripts/self_test.py
```

## Methodology Highlights

1. **Concept-Block Query Planning**: Splits research questions into required/optional concept blocks (`OR` within block, `AND` across required blocks) supporting MeSH/controlled descriptors, synonyms, abbreviations, and stem wildcards.
2. **Multi-Wave Recall & Bidirectional Snowballing**: Wave 1 high-precision core -> Wave 2 synonym expansion + reverse term mining + backward/forward reference-graph traversal -> Wave 3 automatic relaxation fallback on sparse recall.
3. **Auditable Two-Stage Screening**: Hard constraints (year window, study type, language, retraction, negative terms) never silently drop records; every exclusion is logged with standardized codes and exact evidence.
4. **Reproducible Multi-Signal Ranking**: Deterministic 100-point transparent score (`concept_coverage` 40 + `lexical_bm25` 25 + `provenance_consensus` 15 + `citation_graph` 12 + `metadata_quality` 8), ensuring high stability across repeated runs.

## Known Limitations

- Does not perform deep full-text synthesis, claim extraction, or manuscript generation.
- In source-bound mode, recall is strictly limited to locally provided documents, snapshots, and reference graphs; external references absent from the local corpus are reported as omissions rather than fetched or fabricated.
