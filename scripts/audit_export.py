"""Contract-aware result assembly, PRISMA-style summary export, and zero-hallucination self-audit."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def assemble_outputs(
    *,
    ingested: dict[str, Any],
    plan: dict[str, Any],
    dedupe_summary: dict[str, Any],
    graph: dict[str, Any],
    retrieval_out: dict[str, Any],
    screen_out: dict[str, Any],
    live_errors: list[dict[str, str]],
    mode: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    case_data = ingested.get("case") or {}
    case_id = str(case_data.get("case_id") or case_data.get("id") or Path(ingested["input_dir"]).name)
    ranked = screen_out["ranked_results"]
    excluded = screen_out["excluded_records"]
    import_states = ingested.get("import_states") or []

    # Aggregate honest anomalies & uncertainties
    anomalies = list(retrieval_out.get("anomalies") or [])
    if dedupe_summary.get("records_with_missing_metadata", 0) > 0:
        anomalies.append("METADATA_INCOMPLETE")
    if dedupe_summary.get("records_with_source_conflicts", 0) > 0:
        anomalies.append("METADATA_CONFLICT")
    if import_states:
        anomalies.append("INCREMENTAL_IMPORT_PENDING")
    for err in live_errors:
        if err.get("code"):
            anomalies.append(err["code"])
    anomalies = list(dict.fromkeys(anomalies))

    uncertainties: list[str] = [
        "Results are strictly bounded to inspected evidence sources; no global novelty, latest-publication, or live full-web coverage is claimed."
    ]
    if import_states:
        uncertainties.append("Organizer-local incremental import state detected; unimported records are outside current coverage.")
    if dedupe_summary.get("records_with_missing_metadata", 0) > 0:
        uncertainties.append(
            f"{dedupe_summary['records_with_missing_metadata']} canonical record(s) have missing bibliographic fields left blank rather than fabricated."
        )
    if dedupe_summary.get("records_with_source_conflicts", 0) > 0:
        uncertainties.append(
            f"{dedupe_summary['records_with_source_conflicts']} canonical record(s) have cross-source metadata conflicts preserved in `conflicts`."
        )
    if live_errors:
        uncertainties.append(f"Live source errors encountered: {len(live_errors)} (details in `status_details.live_errors`).")

    omissions: list[str] = []
    if not ranked:
        omissions.append("Zero records passed screening; review `excluded_records` and consider relaxing constraints or adding synonyms.")
    if graph.get("external_refs"):
        ext_count = sum(len(v) for v in graph["external_refs"].values())
        omissions.append(
            f"{ext_count} outbound reference identifier(s) appear in retained bibliographies but are not present in the local evidence corpus."
        )
    if import_states:
        omissions.append("Records queued in incremental import states are not yet locally available and are excluded from claims.")

    status = "completed" if ranked else "partial_empty_result"
    if ingested.get("ingest_warnings") or live_errors:
        status = "completed_with_warnings" if ranked else "partial_with_warnings"

    sources_used = sorted({p["source_file"] for r in ranked + excluded for p in (r.get("provenance") or [])})

    result_payload: dict[str, Any] = {
        "case_id": case_id,
        "status": status,
        "mode": mode,
        "generated_at": _utc_now(),
        "research_question": plan.get("research_question", ""),
        "constraints": plan.get("constraints") or {},
        "query_plan": {
            "concept_blocks": plan.get("concept_blocks") or [],
            "waves": retrieval_out.get("wave_logs") or [],
            "reverse_mined_terms": retrieval_out.get("reverse_mined_terms") or [],
        },
        "results": ranked,
        "excluded_records": excluded,
        "evidence_summary": {
            "raw_records_ingested": dedupe_summary["raw_record_count"],
            "canonical_records": dedupe_summary["canonical_record_count"],
            "duplicates_merged": dedupe_summary["duplicates_merged"],
            "included_count": screen_out["all_included_count"],
            "returned_top_k": len(ranked),
            "excluded_count": len(excluded),
            "exclusion_breakdown": screen_out["exclusion_breakdown"],
            "reference_graph_edges": graph.get("edge_count", 0),
        },
        "sources": sources_used,
        "uncertainty": uncertainties,
        "omissions": omissions,
        "status_details": {
            "anomalies": anomalies,
            "import_states": import_states,
            "ingest_warnings": ingested.get("ingest_warnings") or [],
            "live_errors": live_errors,
        },
        "change_records": [
            {
                "timestamp": _utc_now(),
                "action": "deterministic_multi_wave_retrieval_and_auditable_screening",
                "summary": f"Ingested {dedupe_summary['raw_record_count']} raw records -> {dedupe_summary['canonical_record_count']} canonical -> {len(ranked)} ranked, {len(excluded)} excluded.",
            }
        ],
    }

    # Honor any extra fields specified in case.json output_contract
    contract = case_data.get("output_contract")
    if isinstance(contract, dict):
        required_fields = contract.get("required_fields") or contract.get("fields") or list(contract.keys())
        if isinstance(required_fields, list):
            alias_map = {
                "candidates": ranked,
                "ranked_papers": ranked,
                "papers": ranked,
                "literature": ranked,
                "excluded": excluded,
                "queries": retrieval_out.get("wave_logs") or [],
                "audit": result_payload["evidence_summary"],
                "limitations": omissions,
                "missing_or_uncertain": uncertainties,
            }
            for fname in required_fields:
                if isinstance(fname, str) and fname not in result_payload:
                    result_payload[fname] = alias_map.get(fname, None)

    audit_payload: dict[str, Any] = {
        "case_id": case_id,
        "generated_at": _utc_now(),
        "scanned_files": ingested.get("scanned_files") or [],
        "dedupe_summary": dedupe_summary,
        "graph_summary": {
            "internal_edges": graph.get("edge_count", 0),
            "nodes_with_forward_citations": len(graph.get("forward") or {}),
            "nodes_with_backward_references": len(graph.get("backward") or {}),
            "external_reference_counts": {k: len(v) for k, v in (graph.get("external_refs") or {}).items()},
        },
        "wave_logs": retrieval_out.get("wave_logs") or [],
        "exclusion_breakdown": screen_out["exclusion_breakdown"],
        "anomalies": anomalies,
        "import_states": import_states,
    }

    # Concise PRISMA-style Markdown summary
    md_lines = [
        f"# Literature Retrieval & Screening Summary ({case_id})",
        "",
        f"- **Status**: `{status}` | **Mode**: `{mode}`",
        f"- **Research Question**: {plan.get('research_question', '')}",
        f"- **PRISMA Counts**: Raw={dedupe_summary['raw_record_count']} -> Canonical={dedupe_summary['canonical_record_count']} (Merged={dedupe_summary['duplicates_merged']}) -> Included={screen_out['all_included_count']} (Top-K={len(ranked)}) | Excluded={len(excluded)}",
        f"- **Reference Graph**: {graph.get('edge_count', 0)} internal citation edges",
        "",
        "## Top Ranked Candidates",
        "",
        "| Rank | ID | Year | Score | Sources | Title | Rationale |",
        "|---:|---|---:|---:|---|---|---|",
    ]
    for r in ranked:
        title_s = (r.get("title") or "").replace("|", "/")[:90]
        rat_s = (r.get("relevance_rationale") or "").replace("|", "/")[:120]
        md_lines.append(
            f"| {r['rank']} | `{r['canonical_id']}` | {r.get('year') or 'N/A'} | {r['score']} | {','.join(r.get('distinct_sources') or [])} | {title_s} | {rat_s} |"
        )
    if excluded:
        md_lines += ["", "## Excluded Records (Auditable Rule Gate)", ""]
        for ex in excluded:
            detail = ex["exclusion_reasons"][0]["detail"] if ex.get("exclusion_reasons") else ""
            md_lines.append(f"- `{ex['canonical_id']}` ({ex['primary_exclusion_code']}): {ex.get('title', '')[:80]} — {detail}")
    md_lines += ["", "## Uncertainties & Omissions", ""]
    for u in uncertainties + omissions:
        md_lines.append(f"- {u}")

    return result_payload, audit_payload, "\n".join(md_lines) + "\n"


def verify_result_file(result_path: str | Path) -> dict[str, Any]:
    p = Path(result_path)
    data = json.loads(p.read_text(encoding="utf-8"))
    issues: list[str] = []
    for req in ("case_id", "status", "results", "sources", "uncertainty", "change_records"):
        if req not in data:
            issues.append(f"Missing required top-level field: {req}")
    for idx, r in enumerate(data.get("results") or [], 1):
        if not r.get("provenance"):
            issues.append(f"Result #{idx} ({r.get('canonical_id')}) lacks source provenance.")
        if "score_breakdown" not in r:
            issues.append(f"Result #{idx} ({r.get('canonical_id')}) lacks transparent score_breakdown.")
    return {"valid": len(issues) == 0, "issue_count": len(issues), "issues": issues}
