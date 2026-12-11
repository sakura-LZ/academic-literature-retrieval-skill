#!/usr/bin/env python3
"""End-to-end deterministic self-test for the Academic Literature Retrieval Skill (including all V2 upgrades)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
RUNNER = SCRIPTS_DIR / "run_retrieval.py"
EXAMPLE_DIR = SKILL_ROOT / "examples" / "minimal_case"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from dedupe_verify import deduplicate_and_audit
from query_engine import build_citation_graph, build_database_queries, run_multi_wave_retrieval, sanitize_query_plan
from schema_ingest import _make_record
from screen_rank import screen_and_rank


def test_v2_upgrades() -> None:
    # 1. Query plan hygiene: <=3 required blocks cap, >=4 char wildcard guard, redundant phrase pruning, MeSH mirroring
    raw_plan = {
        "research_question": "Sleep quality and colorectal microbiome ferroptosis in randomized trials",
        "constraints": {"start_year": 2020, "end_year": 2026, "top_k": 10},
        "concept_blocks": [
            {
                "id": "C1", "name": "Sleep", "required": True, "weight": 1.0,
                "core_terms": ["sleep", "sleep habits"],
                "synonyms": ["sleep quality", "insomnia"],
                "controlled_terms": ["Sleep Wake Disorders"],
                "variants": ["col*", "colo*"],
            },
            {"id": "C2", "name": "Ferroptosis", "required": True, "weight": 1.0, "core_terms": ["ferroptosis"], "synonyms": [], "controlled_terms": [], "variants": []},
            {"id": "C3", "name": "Colorectal", "required": True, "weight": 0.9, "core_terms": ["colorectal"], "synonyms": [], "controlled_terms": [], "variants": []},
            {"id": "C4", "name": "Study Setting", "required": True, "weight": 0.5, "core_terms": ["randomized"], "synonyms": [], "controlled_terms": [], "variants": []},
        ],
        "exclude_terms": ["editorial"],
    }
    clean, audit = sanitize_query_plan(raw_plan)
    req_ids = [b["id"] for b in clean["concept_blocks"] if b["required"]]
    assert req_ids == ["C1", "C2", "C3"], f"Expected <=3 required blocks, got {req_ids}"
    assert any(d["block_id"] == "C4" for d in audit["demoted_blocks"]), f"Expected C4 demoted: {audit}"
    assert any(w["term"] == "col*" for w in audit["blocked_wildcards"]), f"Expected short wildcard col* blocked: {audit}"
    assert "colo*" in clean["concept_blocks"][0]["variants"], "Expected 4-char wildcard colo* kept"
    pruned_terms = {p["pruned"] for p in audit["pruned_redundant_phrases"]}
    assert "sleep habits" in pruned_terms and "sleep quality" in pruned_terms, f"Expected subsumed phrases pruned: {audit}"
    assert any(m["term"] == "Sleep Wake Disorders" for m in audit["mirrored_controlled_terms"]), "Expected MeSH auto-mirrored"

    # 2. Multi-DB dual-track query export with explicit parenthesization & MeSH mirrored in Title/Abstract
    qs = build_database_queries(clean, include_expanded=True)
    assert '"Sleep Wake Disorders"[Title/Abstract]' in qs["pubmed"] and '"Sleep Wake Disorders"[MeSH Terms]' in qs["pubmed"]
    assert "[Title]" in qs["pubmed_title_first"]
    assert "TS=(" in qs["wos"] and "TI=(" in qs["wos_title_first"]
    assert "TITLE-ABS-KEY(" in qs["scopus"]
    assert "-editorial" in qs["google_scholar"]
    assert qs["pubmed"].startswith("(") and qs["wos"].startswith("(")

    # 3. Title-First tiering, MeSH-as-free-text rescue, and Dual-Track date boundary retention
    plan_simple = {
        "research_question": "Ferroptosis and Sleep Wake Disorders",
        "constraints": {"start_year": 2020, "end_year": 2026, "top_k": 10},
        "concept_blocks": [
            {"id": "C1", "name": "Sleep", "required": True, "weight": 1.0, "core_terms": ["sleep"], "synonyms": [], "controlled_terms": ["Sleep Wake Disorders"], "variants": []},
            {"id": "C2", "name": "Ferroptosis", "required": True, "weight": 1.0, "core_terms": ["ferroptosis"], "synonyms": [], "controlled_terms": [], "variants": []},
        ],
    }
    r_title = _make_record(
        source_type="crossref", source_file="t.json", record_locator="1",
        title="Ferroptosis and Sleep Wake Disorders in Clinical Cohorts",
        abstract="Detailed study of iron-dependent cell death.",
        year=2023, doi="10.1000/v2.title", authors=["Alice Wang"], venue="J Med",
    )
    r_abs = _make_record(
        source_type="crossref", source_file="t.json", record_locator="2",
        title="Novel Metabolic Pathways in Clinical Cohorts",
        abstract="Here we examine ferroptosis and Sleep Wake Disorders without prior MeSH indexing.",
        year=2023, doi="10.1000/v2.abs", authors=["Bob Chen"], venue="J Med",
    )
    r_epub_boundary = _make_record(
        source_type="crossref", source_file="t.json", record_locator="3",
        title="Ferroptosis signaling in sleep regulation",
        abstract="Published online late 2019, print issue early 2020.",
        year=2019, epub_date="2019-12-15", print_pub_date="2020-02-01",
        doi="10.1000/v2.epub", authors=["Carol Li"], venue="J Med",
    )
    canon, _ = deduplicate_and_audit([r_title, r_abs, r_epub_boundary])
    graph = build_citation_graph(canon)
    ret = run_multi_wave_retrieval(canon, plan_simple, graph)
    scr = screen_and_rank(canon, plan_simple, ret)

    ranked_map = {r["canonical_id"]: r for r in scr["ranked_results"]}
    assert "doi:10.1000/v2.title" in ranked_map and "doi:10.1000/v2.abs" in ranked_map
    assert ranked_map["doi:10.1000/v2.title"]["match_tier"] == "title_exact"
    assert ranked_map["doi:10.1000/v2.abs"]["match_tier"] == "abstract_topic_only"
    assert ranked_map["doi:10.1000/v2.title"]["score"] > ranked_map["doi:10.1000/v2.abs"]["score"], "Title-exact must outrank abstract-only"
    assert "doi:10.1000/v2.epub" in ranked_map, "EPUB-2019 / Print-2020 boundary paper must be retained under [2020, 2026]"
    assert "DATE_TRACK_DISCREPANCY" in ranked_map["doi:10.1000/v2.epub"]["anomalies"]
    assert len(scr["dual_track_date_resolutions"]) == 1


def main() -> int:
    test_v2_upgrades()

    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "out"
        cmd = [
            sys.executable,
            "-B",
            str(RUNNER),
            "run",
            "--input-dir",
            str(EXAMPLE_DIR),
            "--output-dir",
            str(out_dir),
            "--plan",
            str(EXAMPLE_DIR / "query_plan.json"),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            print("FAIL: run_retrieval exited non-zero:", proc.returncode)
            print(proc.stdout)
            print(proc.stderr)
            return 1

        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        results = res["results"]
        excluded = {e["canonical_id"]: e["primary_exclusion_code"] for e in res["excluded_records"]}

        # 1. Deduplication & conflict preservation on 10.1000/ex.2023.001 (2023 Crossref vs 2024 EuropePMC)
        assert res["evidence_summary"]["duplicates_merged"] == 1, f"Expected 1 merge, got {res['evidence_summary']}"
        top = results[0]
        assert top["canonical_id"] == "doi:10.1000/ex.2023.001", f"Unexpected top result: {top['canonical_id']}"
        assert top["year"] == 2023, f"Expected Crossref priority year 2023, got {top['year']}"
        assert any(c["field"] == "year" for c in top["conflicts"]), "Expected year conflict recorded"
        assert len(top["distinct_sources"]) == 2, "Expected crossref + europepmc provenance"

        # 2. Multi-DB queries exported
        mdq = res["query_plan"].get("multi_db_queries") or {}
        assert "wave_1_core" in mdq and "wos" in mdq["wave_1_core"] and "pubmed_title_first" in mdq["wave_1_core"]

        # 3. Backward citation-graph snowballing rescued 10.1000/ex.2022.002
        cids = [r["canonical_id"] for r in results]
        assert "doi:10.1000/ex.2022.002" in cids, f"Expected snowball hit 002 in {cids}"
        snow = [r for r in results if r["canonical_id"] == "doi:10.1000/ex.2022.002"][0]
        assert snow["snowball_links"], "Expected snowball_links provenance on 002"

        # 4. Auditable hard-gate exclusions
        assert excluded.get("doi:10.1000/ex.2018.003") == "OUT_OF_YEAR_RANGE", f"Bad exclusion for 003: {excluded}"
        assert excluded.get("doi:10.1000/ex.2024.004") == "RETRACTED_OR_WITHDRAWN", f"Bad exclusion for 004: {excluded}"
        assert excluded.get("doi:10.1000/ex.2025.005") == "OFF_TOPIC_CONCEPT_MISSING", f"Bad exclusion for 005: {excluded}"

        # 5. Incremental import state & external reference omissions disclosed
        assert "INCREMENTAL_IMPORT_PENDING" in res["status_details"]["anomalies"]
        assert any("outbound reference" in o for o in res["omissions"])

        # 6. Determinism check (repeat run produces identical ranking & scores)
        out_dir2 = Path(tmp) / "out2"
        subprocess.run([
            sys.executable, "-B", str(RUNNER), "run",
            "--input-dir", str(EXAMPLE_DIR), "--output-dir", str(out_dir2),
            "--plan", str(EXAMPLE_DIR / "query_plan.json"),
        ], check=True, capture_output=True)
        res2 = json.loads((out_dir2 / "result.json").read_text(encoding="utf-8"))
        assert [(r["canonical_id"], r["score"]) for r in res["results"]] == [
            (r["canonical_id"], r["score"]) for r in res2["results"]
        ], "Non-deterministic ranking detected!"

        print("SELF_TEST_PASSED:", json.dumps(res["evidence_summary"], ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())