---
name: academic-literature-retrieval
description: Source-bound academic literature retrieval, concept-block hygiene and multi-wave query planning, Title-First tiered matching, bidirectional citation-graph snowballing, cross-source deduplication with dual-track date auditing, and PRISMA-style auditable screening.
---

# Academic Literature Retrieval & Auditable Screening Skill

## Purpose & Scope

Use this Skill to perform reproducible, auditable academic literature retrieval and screening for a research question under strict source-bound evidence rules. It ingests heterogeneous local bibliographic bundles (Crossref, EuropePMC, PubMed XML, OpenAlex, publisher JSON, JSONL, CSV/TSV, BibTeX, RIS, local Markdown/Text/PDF, retained reference graphs, and organizer-local incremental import states), deduplicates works across sources while preserving conflicts and EPUB/Print dual-track dates, runs multi-wave concept-block retrieval with Title-First tiering and bidirectional citation-graph snowballing, applies two-stage auditable screening (Rule Gate + transparent 100-point ranking), and exports contract-compliant structured outputs.

**Applicability & Boundaries**
- Designed for source-bound literature search, candidate ranking, screening justification, and omission/uncertainty reporting.
- Does **not** fabricate missing metadata, abstracts, full text, DOIs, or citations.
- Does **not** claim live remote database coverage, global novelty, or latest-publication completeness when operating on local/incremental snapshots.
- Does **not** perform full-text systematic review meta-analysis or manuscript drafting.

## Runtime Paths & Budget Strategy

- **Skill root**: `/skills/weekly-skill` (or local directory containing this `SKILL.md`).
- **Inputs**: `/input/case.json`, `/input/task.md`, and any accompanying snapshots, documents, PDFs, or graph files under `/input`.
- **Workspace**: `/app/work` (store custom `query_plan.json` and intermediate inspection notes here).
- **Final outputs**: `/app/output/result.json` (required), `/app/output/audit_trail.json`, `/app/output/screening_summary.md`.
- **Early-save discipline**: Always generate a valid baseline `/app/output/result.json` early in the run, then refine `/app/work/query_plan.json` and re-run so a complete, verified deliverable is always on disk well within the 64-request / 900-second budget.

## Standard Execution Workflow

Always set `PYTHONDONTWRITEBYTECODE=1` (or pass `python3 -B`) when invoking scripts.

### Step 1 — Inspect the Actual Input Bundle
Read `/input/task.md` and `/input/case.json` directly, and run the inspector to inventory all local files, record counts, reference-graph edges, incremental import states, and `output_contract` fields:

```bash
python3 -B /skills/weekly-skill/scripts/run_retrieval.py inspect \
  --input-dir /input > /app/work/inspect_summary.json
```

Check `/app/work/inspect_summary.json` for:
- `case_id` and exact `output_contract` schema requirements.
- `raw_records_found`, `graph_edges_found`, `import_states`, and `ingest_warnings`.
- Auto-extracted `research_question` and initial `auto_concept_blocks`.

### Step 2 — Produce an Immediate Verified Baseline
Before doing deep query tuning, run the pipeline once with the auto-generated plan so `/app/output/result.json` is immediately populated and verified:

```bash
python3 -B /skills/weekly-skill/scripts/run_retrieval.py run \
  --input-dir /input \
  --output-dir /app/output
```

### Step 3 — Author a Refined Concept-Block Query Plan
Based on `/input/task.md`, `/input/case.json`, and the actual ingested corpus (read actual files rather than guessing from filenames), create `/app/work/query_plan.json` following `/skills/weekly-skill/templates/query_plan_template.json`:

1. **Core vs. Secondary Concept Cap (`<= 3` Required `AND` Blocks)**: Split the research question into at most **2-3 required core `concept_blocks`** (`"required": true`, e.g., Population/Disease + Intervention/Mechanism). Demote secondary qualifiers (study design, age group, secondary outcomes, setting) to `"required": false` (ranking/boost facets) to prevent false-negative over-intersection. `sanitize_query_plan()` automatically enforces this cap and logs any demotions in `plan_audit` and `change_records`.
2. **Terminology Expansion & Auto-Mirrored Controlled Terms (`OR` within block, `AND` across required blocks)**:
   - `core_terms`: primary domain terms and exact phrases.
   - `synonyms`: abbreviations, aliases, and cross-disciplinary equivalents.
   - `controlled_terms`: MeSH descriptors or controlled vocabulary terms. Every controlled term is automatically mirrored into free-text matching so recent in-process or unindexed articles are never missed.
   - `variants`: British/American spellings and morphological stems.
3. **Query Hygiene Guards**:
   - **Wildcard prefix floor (`>= 4` chars)**: Short stems (`< 4` alphanumeric prefix characters before `*`, e.g. `cat*`, `ai*`) are automatically blocked/stripped to prevent noise explosion.
   - **Subsumed phrase pruning**: Redundant narrower multi-word phrases already covered by a broader core term within the same `OR` block are automatically pruned and audited.
4. **Hard Constraints**: Populate `constraints` (`start_year`, `end_year`, `allowed_types`, `excluded_types`, `languages`, `top_k`, `source_bound_only: true`) strictly from `/input/case.json` and `/input/task.md`.
5. **Negative Filters & Seeds**: Add explicit `exclude_terms` only when stated in the case; add known high-confidence `seed_identifiers` (DOIs/PMIDs) if provided in the case to anchor citation-graph snowballing.

### Step 4 — Re-Run Multi-Wave Retrieval, Snowballing & Auditable Screening
Execute the pipeline with your refined plan:

```bash
python3 -B /skills/weekly-skill/scripts/run_retrieval.py run \
  --input-dir /input \
  --output-dir /app/output \
  --plan /app/work/query_plan.json
```

What the deterministic engine executes:
- **3-Tier Deduplication, Conflict Arbitration & Dual-Track Date Auditing** (`dedupe_verify.py`): Merges by exact DOI -> PMID/PMCID/arXiv -> fuzzy normalized title + first-author surname + year (±1). Preserves every raw source provenance, merges `epub_date`/`print_pub_date` preferring more granular ISO dates, logs cross-source disagreements in `conflicts` using `templates/exclusion_codes.json` (`source_priority`), and flags intra-record `epub_year != print_year` discrepancies with `DATE_TRACK_DISCREPANCY`.
- **3-Wave Retrieval, Title-First Tiering, Multi-DB Export & Snowballing** (`query_engine.py`): Runs `sanitize_query_plan()` -> exports explicitly parenthesized queries for 9 targets (`pubmed`, `pubmed_title_first`, `europepmc`, `wos`, `wos_title_first`, `scopus`, `google_scholar`, `openalex`, `crossref`) -> Wave 1 high-precision core `AND` -> Wave 2 synonym/variant expansion + zero-LLM reverse term mining + bidirectional reference/citation graph traversal -> Wave 3 automatic sparse-recall relaxation fallback. Assigns a Title-First `match_tier` (`title_exact`, `title_assisted`, `abstract_topic_only`, `partial`, `none`) to every candidate.
- **Two-Stage Screening, Dual-Track Year Window & 100-Point Ranking** (`screen_rank.py`): Stage 1 Rule Gate assigns standardized exclusion codes (`OUT_OF_YEAR_RANGE`, `WRONG_LANGUAGE`, `WRONG_STUDY_TYPE`, `RETRACTED_OR_WITHDRAWN`, `EXCLUDED_TERM_MATCH`, `OFF_TOPIC_CONCEPT_MISSING`) without silently dropping records, and applies **dual-track year-window boundary retention** (retaining boundary papers when either `epub_year` or `print_year` falls within `[start_year, end_year]` and recording them in `dual_track_date_resolutions`). Stage 2 computes a deterministic 100-point score with Title-First field weights (`title: 3.5`, `controlled: 2.3`, `abstract: 1.3`, `fulltext: 0.7`) and tier boosts (`title_exact +2.0`, `title_assisted +1.0`) across `concept_coverage` (40) + `lexical_bm25` (25) + `provenance_consensus` (15) + `citation_graph` (12) + `metadata_quality` (8).

### Step 5 — Audit, Align Output Contract & Verify
1. Review `/app/output/screening_summary.md` and `/app/output/audit_trail.json`:
   - Check `plan_audit`, `multi_db_queries`, `dual_track_date_resolutions`, and the `Tier` column in `screening_summary.md`.
   - Verify that included records truly match the research question and that excluded records have accurate, evidence-backed exclusion codes.
   - If recall is unexpectedly sparse or noisy, refine `/app/work/query_plan.json` (up to 2-3 focused iterations) and re-run.
2. Check `/input/case.json` `output_contract`: `audit_export.py` automatically preserves `case_id`, `status`, `sources`, `uncertainty`, `change_records`, and contract keys. If the case defines additional case-specific fields in `output_contract` that require domain synthesis from the verified records, update `/app/output/result.json` cleanly while keeping every claim grounded in verified local evidence.
3. Run final integrity verification:

```bash
python3 -B /skills/weekly-skill/scripts/run_retrieval.py verify \
  --result-json /app/output/result.json
```

Confirm `"valid": true` and zero errors before finishing.

## Exception & Edge-Case Handling

Never silently hide failures or invent missing records. Use standardized codes from `templates/exclusion_codes.json`:
- **Empty query wave (`EMPTY_QUERY_RESULT`)**: Automatically triggers Wave 2 expansion/snowballing and Wave 3 relaxation; if still empty, return `status: "partial"` or `"no_results"` honestly with query logs.
- **Cross-source metadata conflict (`METADATA_CONFLICT`)**: Select primary field via `source_priority` (`publisher > crossref > europepmc > pubmed > openalex > semanticscholar > local_document > reference_graph`) and retain all conflicting raw values in `conflicts`.
- **Dual-track date discrepancy (`DATE_TRACK_DISCREPANCY`)**: When a work's online `epub_year` differs from its `print_year` (e.g., EPUB Dec 2019 vs. Print Feb 2020), retain it if either track satisfies `[start_year, end_year]` and log the resolution in `dual_track_date_resolutions` and `conflicts`.
- **Incomplete metadata (`METADATA_INCOMPLETE`)**: Leave missing DOI, abstract, authors, or venue as `null`/`[]` rather than guessing.
- **Incremental import pending (`INCREMENTAL_IMPORT_PENDING`)**: Disclose unimported local state explicitly in `status_details`, `omissions`, and `uncertainty`.
- **External references outside local corpus**: Report referenced DOIs/IDs absent from the local bundle in `omissions` instead of fabricating bibliographic entries.
- **Unreadable PDF or malformed input file**: Log in `ingest_warnings` and `uncertainty`; continue processing all valid sources.
- **Source-bound vs. live mode**: `--allow-live` is disabled by default (`source_bound_only: true`). Do **not** enable `--allow-live` in source-bound evaluation cases.

## Bundled Resources

- `scripts/run_retrieval.py`: Unified CLI (`inspect`, `run`, `verify`).
- `scripts/schema_ingest.py`: Heterogeneous local corpus, dual-track date parsing, reference-graph, and import-state ingestion.
- `scripts/dedupe_verify.py`: 3-tier deduplication, provenance retention, conflict arbitration, and dual-track date auditing.
- `scripts/query_engine.py`: Concept-block hygiene sanitizer, multi-DB parenthesized query export, Title-First tiering, 3-wave retrieval, reverse term mining, and bidirectional snowballing.
- `scripts/screen_rank.py`: Two-stage auditable screening, dual-track year-window resolution, and Title-First 100-point ranking.
- `scripts/audit_export.py`: Contract-aware output assembler (`plan_audit`, `multi_db_queries`, `dual_track_date_resolutions`, `change_records`) and zero-hallucination verifier.
- `scripts/live_sources.py`: Optional stdlib-only open-DB adapter (disabled in source-bound mode).
- `scripts/self_test.py`: Deterministic self-verification suite (V2 unit tests + minimal_case end-to-end test).
- `templates/exclusion_codes.json`: Standardized exclusion codes, anomaly codes, and source priority.
- `templates/query_plan_template.json`: Reference query plan schema.
- `examples/minimal_case/`: Minimal runnable example (**illustrative only, not a formal test case**).