#!/usr/bin/env python3
"""CLI entrypoint for the Source-Bound Academic Literature Retrieval Skill.

Subcommands:
  inspect  Inspect /input directory, case.json, task.md, and discovered source snapshots.
  run      Execute end-to-end ingestion, deduplication, multi-wave retrieval, screening, ranking, and export.
  verify   Validate /app/output/result.json for schema integrity and zero-hallucination provenance.
"""
from __future__ import annotations

import argparse
import json
import sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from audit_export import assemble_outputs, verify_result_file
from dedupe_verify import deduplicate_and_audit
from live_sources import fetch_live_candidates
from query_engine import auto_plan_from_case, build_citation_graph, build_database_queries, run_multi_wave_retrieval
from schema_ingest import ingest_input_directory
from screen_rank import screen_and_rank


def _load_source_priority() -> list[str] | None:
    tpl = SCRIPT_DIR.parent / "templates" / "exclusion_codes.json"
    if tpl.is_file():
        try:
            return json.loads(tpl.read_text(encoding="utf-8")).get("source_priority")
        except Exception:
            pass
    return None


def cmd_inspect(args: argparse.Namespace) -> int:
    ingested = ingest_input_directory(args.input_dir)
    plan = auto_plan_from_case(ingested["case"], ingested["task_md"])
    summary = {
        "input_dir": ingested["input_dir"],
        "case_id": ingested["case"].get("case_id") or ingested["case"].get("id"),
        "research_question": plan["research_question"],
        "scanned_files": ingested["scanned_files"],
        "raw_records_found": len(ingested["records"]),
        "graph_edges_found": len(ingested["graph_edges"]),
        "import_states": ingested["import_states"],
        "output_contract": ingested["case"].get("output_contract"),
        "auto_concept_blocks": plan["concept_blocks"],
        "ingest_warnings": ingested["ingest_warnings"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    ingested = ingest_input_directory(args.input_dir)
    if args.plan and Path(args.plan).is_file():
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))
        auto_p = auto_plan_from_case(ingested["case"], ingested["task_md"])
        plan.setdefault("research_question", auto_p["research_question"])
        plan.setdefault("constraints", auto_p["constraints"])
    else:
        plan = auto_plan_from_case(ingested["case"], ingested["task_md"])

    raw_records = list(ingested["records"])
    live_errors: list[dict[str, str]] = []
    source_bound_only = bool((plan.get("constraints") or {}).get("source_bound_only", True))
    mode = "source_bound_local"

    if args.allow_live and not source_bound_only:
        mode = "hybrid_local_and_live"
        queries = build_database_queries(plan, include_expanded=True)
        live_recs, live_errors = fetch_live_candidates(queries, max_per_source=args.live_max)
        raw_records.extend(live_recs)

    canonical, dedupe_summary = deduplicate_and_audit(raw_records, _load_source_priority())
    graph = build_citation_graph(canonical, ingested["graph_edges"])
    retrieval_out = run_multi_wave_retrieval(canonical, plan, graph)
    screen_out = screen_and_rank(canonical, plan, retrieval_out)

    result_payload, audit_payload, md_summary = assemble_outputs(
        ingested=ingested,
        plan=plan,
        dedupe_summary=dedupe_summary,
        graph=graph,
        retrieval_out=retrieval_out,
        screen_out=screen_out,
        live_errors=live_errors,
        mode=mode,
    )

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    result_path = out_dir / "result.json"
    audit_path = out_dir / "audit_trail.json"
    md_path = out_dir / "screening_summary.md"

    result_path.write_text(json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    audit_path.write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(md_summary, encoding="utf-8")

    check = verify_result_file(result_path)
    print(json.dumps({
        "status": result_payload["status"],
        "result_json": str(result_path),
        "audit_trail_json": str(audit_path),
        "screening_summary_md": str(md_path),
        "evidence_summary": result_payload["evidence_summary"],
        "verification": check,
    }, ensure_ascii=False, indent=2))
    return 0 if check["valid"] else 2


def cmd_verify(args: argparse.Namespace) -> int:
    check = verify_result_file(args.result_json)
    print(json.dumps(check, ensure_ascii=False, indent=2))
    return 0 if check["valid"] else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Source-bound academic literature retrieval & auditable screening")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Inspect input case and local evidence files")
    p_ins.add_argument("--input-dir", default="/input")
    p_ins.set_defaults(func=cmd_inspect)

    p_run = sub.add_parser("run", help="Run end-to-end retrieval, deduplication, screening, and ranking")
    p_run.add_argument("--input-dir", default="/input")
    p_run.add_argument("--output-dir", default="/app/output")
    p_run.add_argument("--plan", default="", help="Optional path to refined query_plan.json")
    p_run.add_argument("--allow-live", action="store_true", help="Enable optional live open-DB queries if not source_bound_only")
    p_run.add_argument("--live-max", type=int, default=15)
    p_run.set_defaults(func=cmd_run)

    p_ver = sub.add_parser("verify", help="Verify output result.json integrity")
    p_ver.add_argument("--result-json", default="/app/output/result.json")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
