#!/usr/bin/env python3
"""End-to-end deterministic self-test for the Academic Literature Retrieval Skill."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
RUNNER = SKILL_ROOT / "scripts" / "run_retrieval.py"
EXAMPLE_DIR = SKILL_ROOT / "examples" / "minimal_case"


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "out"
        cmd = [
            sys.executable,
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

        # 2. Backward citation-graph snowballing rescued 10.1000/ex.2022.002
        cids = [r["canonical_id"] for r in results]
        assert "doi:10.1000/ex.2022.002" in cids, f"Expected snowball hit 002 in {cids}"
        snow = [r for r in results if r["canonical_id"] == "doi:10.1000/ex.2022.002"][0]
        assert snow["snowball_links"], "Expected snowball_links provenance on 002"

        # 3. Auditable hard-gate exclusions
        assert excluded.get("doi:10.1000/ex.2018.003") == "OUT_OF_YEAR_RANGE", f"Bad exclusion for 003: {excluded}"
        assert excluded.get("doi:10.1000/ex.2024.004") == "RETRACTED_OR_WITHDRAWN", f"Bad exclusion for 004: {excluded}"
        assert excluded.get("doi:10.1000/ex.2025.005") == "OFF_TOPIC_CONCEPT_MISSING", f"Bad exclusion for 005: {excluded}"

        # 4. Incremental import state & external reference omissions disclosed
        assert "INCREMENTAL_IMPORT_PENDING" in res["status_details"]["anomalies"]
        assert any("outbound reference" in o for o in res["omissions"])

        # 5. Determinism check (repeat run produces identical ranking & scores)
        out_dir2 = Path(tmp) / "out2"
        subprocess.run([
            sys.executable, str(RUNNER), "run",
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
