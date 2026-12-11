# Academic Literature Retrieval & Auditable Screening Skill

A deterministic, zero-dependency Python 3 Skill for **source-bound academic literature retrieval**, core/secondary concept-block query planning, Title-First tiered matching, MeSH-to-free-text mirroring, multi-DB dual-track query export, bidirectional citation-graph snowballing, cross-source deduplication with dual-track date auditing, and PRISMA-style auditable screening.

## Requirements & Installation

- **Runtime**: Python 3.10+ (standard library only; zero `pip` packages required).
- **Optional PDF helpers**: Uses `pdftotext`, `pypdf`, or `PyMuPDF (fitz)` automatically if present in the container; gracefully skips binary PDF text extraction if none is installed.
- **Installation**: Copy this directory to `/skills/weekly-skill` (or invoke `scripts/run_retrieval.py` directly).

## Directory Structure

- `SKILL.md` — Agent-facing operational instructions and runtime contract.
- `scripts/run_retrieval.py` — Unified CLI entrypoint (`inspect`, `run`, `verify`).
- `scripts/schema_ingest.py` — Heterogeneous local source ingestion with dual-track date parsing (`epub_date` vs. `print_pub_date`) across Crossref, EuropePMC, PubMed XML, OpenAlex, publisher JSON, JSONL, CSV/TSV, BibTeX, RIS, Markdown/Text/PDF, reference graphs, and incremental import states.
- `scripts/dedupe_verify.py` — Three-tier deduplication (DOI -> PMID/PMCID/arXiv -> fuzzy title+author+year), provenance preservation, and source-priority + dual-track date conflict arbitration.
- `scripts/query_engine.py` — Query hygiene sanitizer (core `AND` <= 3 cap, >= 4-char wildcard prefix guard, subsumed phrase pruning, MeSH-to-free-text mirroring), explicitly parenthesized multi-DB query generation (PubMed, WOS, Scopus, EuropePMC, Google Scholar, OpenAlex, Crossref), Title-First 3-wave retrieval, zero-LLM reverse term mining, and bidirectional citation-graph snowballing.
- `scripts/screen_rank.py` — Stage 1 Rule Gate (standardized exclusion codes + dual-track date boundary retention) + Stage 2 transparent Title-First multi-signal scoring (concept coverage + BM25 + provenance consensus + citation graph + metadata quality).
- `scripts/audit_export.py` — Contract-aware exporter (`result.json`, `audit_trail.json`, `screening_summary.md`) and integrity verifier.
- `scripts/live_sources.py` — Optional stdlib-only open-DB adapter (disabled by default in source-bound mode).
- `scripts/self_test.py` — End-to-end deterministic self-verification test suite.
- `templates/exclusion_codes.json` — Standardized exclusion codes, anomaly codes, and source priority.
- `templates/query_plan_template.json` — Concept-block multi-wave query plan template.
- `examples/minimal_case/` — Minimal runnable example (**clearly marked as example only, not a formal test case**).

## Quick Start (Minimal Example)

```bash
# 1. Inspect the example input bundle
python3 -B scripts/run_retrieval.py inspect --input-dir examples/minimal_case

# 2. Run retrieval, deduplication, screening, and ranking
python3 -B scripts/run_retrieval.py run \
  --input-dir examples/minimal_case \
  --output-dir examples/minimal_case_out \
  --plan examples/minimal_case/query_plan.json

# 3. Verify output contract and provenance integrity
python3 -B scripts/run_retrieval.py verify --result-json examples/minimal_case_out/result.json

# 4. Run full self-test suite
python3 -B scripts/self_test.py
```

## Methodology Highlights

1. **Core/Secondary Concept Hygiene & MeSH Mirroring**: Caps required `AND` concept blocks at <= 3 by default (demoting narrow qualifiers to optional screening/ranking facets), auto-mirrors `controlled_terms` into free-text matching so newly published unindexed papers are not missed, guards wildcards (`*` >= 4 prefix chars), and prunes redundant subsumed phrases.
2. **Title-First Multi-Wave Recall & Bidirectional Snowballing**: Wave 1 prioritizes Title-level matches (`title_exact` / `title_assisted`) before Abstract/Topic-only hits -> Wave 2 synonym expansion + reverse term mining + backward/forward reference-graph traversal -> Wave 3 automatic relaxation fallback on sparse recall.
3. **Explicitly Parenthesized Multi-DB Dual-Track Export**: Emits unambiguous parenthesized boolean queries across PubMed (`[Title/Abstract]` + `[MeSH Terms]` and `[Title]` track), Web of Science (`TS=` and `TI=`), Scopus (`TITLE-ABS-KEY`), EuropePMC, Google Scholar, OpenAlex, and Crossref.
4. **Auditable Two-Stage Screening & Dual-Track Date Handling**: Captures `epub_date` vs. `print_pub_date` to avoid falsely excluding EPUB-ahead-of-print boundary papers, preserves every exclusion reason with standardized codes, and computes a reproducible 100-point transparent score.

## Known Limitations

- Does not perform deep full-text synthesis, claim extraction, or manuscript generation.
- In source-bound mode, recall is strictly limited to locally provided documents, snapshots, and reference graphs; external references absent from the local corpus are reported as omissions rather than fetched or fabricated.