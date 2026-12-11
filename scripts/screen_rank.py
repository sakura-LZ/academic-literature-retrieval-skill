"""Two-stage auditable screening (Rule Gate with dual-track date boundary handling) and transparent multi-signal ranking (Title-first concept coverage + BM25 + provenance + graph + metadata)."""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

FIELD_WEIGHTS = {
    "title": 3.5,
    "controlled": 2.3,
    "abstract": 1.3,
    "fulltext": 0.7,
}


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9\-]{1,}", (text or "").lower())


def _bm25_scores(records: list[dict[str, Any]], query_terms: list[str], k1: float = 1.5, b: float = 0.75) -> dict[str, float]:
    if not records or not query_terms:
        return {r["canonical_id"]: 0.0 for r in records}
    q_toks = list(dict.fromkeys(_tokens(" ".join(query_terms))))
    docs: dict[str, list[str]] = {}
    df: Counter[str] = Counter()
    for r in records:
        text = " ".join([
            r.get("title") or "",
            r.get("title") or "",
            " ".join(r.get("mesh_terms") or []),
            " ".join(r.get("keywords") or []),
            r.get("abstract") or "",
            (r.get("fulltext_snippet") or "")[:1500],
        ])
        toks = _tokens(text)
        docs[r["canonical_id"]] = toks
        for t in set(toks):
            df[t] += 1
    n_docs = len(records)
    avg_dl = sum(len(t) for t in docs.values()) / max(1, n_docs)
    raw_scores: dict[str, float] = {}
    for cid, toks in docs.items():
        tf = Counter(toks)
        dl = len(toks)
        score = 0.0
        for qt in q_toks:
            if tf[qt] == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
            score += idf * (tf[qt] * (k1 + 1.0)) / (tf[qt] + k1 * (1.0 - b + b * dl / max(1.0, avg_dl)))
        raw_scores[cid] = score
    max_s = max(raw_scores.values()) if raw_scores else 0.0
    if max_s <= 0:
        return {cid: 0.0 for cid in raw_scores}
    return {cid: round(val / max_s, 4) for cid, val in raw_scores.items()}


def screen_and_rank(
    records: list[dict[str, Any]],
    plan: dict[str, Any],
    retrieval_out: dict[str, Any],
) -> dict[str, Any]:
    eff_plan = retrieval_out.get("sanitized_plan") or plan
    constraints = eff_plan.get("constraints") or {}
    start_year = constraints.get("start_year")
    end_year = constraints.get("end_year")
    allowed_types = {str(t).lower() for t in (constraints.get("allowed_types") or []) if str(t).strip()}
    excluded_types = {str(t).lower() for t in (constraints.get("excluded_types") or []) if str(t).strip()}
    languages = {str(l).lower() for l in (constraints.get("languages") or []) if str(l).strip()}
    exclude_terms = [str(t).strip() for t in (eff_plan.get("exclude_terms") or []) if str(t).strip()]
    blocks = eff_plan.get("concept_blocks") or []
    retrieved_by_wave = retrieval_out.get("retrieved_by_wave") or {}
    match_details = retrieval_out.get("match_details") or {}
    snowball_links = retrieval_out.get("snowball_links") or {}

    included_candidates: list[dict[str, Any]] = []
    excluded_records: list[dict[str, Any]] = []
    exclusion_counts: Counter[str] = Counter()
    date_resolutions: list[dict[str, Any]] = []
    boundary_notes: dict[str, str] = {}

    for r in records:
        cid = r["canonical_id"]
        reasons: list[dict[str, str]] = []

        # Hard gate 1: Retraction
        if r.get("is_retracted"):
            reasons.append({"code": "RETRACTED_OR_WITHDRAWN", "detail": "Marked retracted/withdrawn in source metadata."})

        # Hard gate 2: Dual-track year window (primary year, epub_year, print_year)
        yr = r.get("year")
        epub_yr = r.get("epub_year")
        print_yr = r.get("print_year")
        candidate_years = list(dict.fromkeys(int(y) for y in (yr, epub_yr, print_yr) if y is not None))
        if candidate_years and (start_year is not None or end_year is not None):
            in_window = [
                y for y in candidate_years
                if (start_year is None or y >= int(start_year)) and (end_year is None or y <= int(end_year))
            ]
            if not in_window:
                bound_desc = f"[{start_year or '-inf'}, {end_year or '+inf'}]"
                reasons.append({
                    "code": "OUT_OF_YEAR_RANGE",
                    "detail": f"All known publication years {candidate_years} fall outside {bound_desc}.",
                })
            elif yr is not None and int(yr) not in in_window:
                note = (
                    f"Retained via dual-track date boundary: primary year {yr} outside "
                    f"[{start_year or '-inf'}, {end_year or '+inf'}], but alternate track year(s) {in_window} "
                    f"(epub={r.get('epub_date') or 'N/A'}, print={r.get('print_pub_date') or 'N/A'}) fall within window."
                )
                boundary_notes[cid] = note
                date_resolutions.append({
                    "canonical_id": cid,
                    "primary_year": yr,
                    "epub_date": r.get("epub_date") or "",
                    "print_pub_date": r.get("print_pub_date") or "",
                    "in_window_years": in_window,
                    "detail": note,
                })

        # Hard gate 3: Document type
        dtype = (r.get("doc_type") or "").lower()
        if dtype:
            if any(et in dtype for et in excluded_types):
                reasons.append({"code": "WRONG_STUDY_TYPE", "detail": f"doc_type '{dtype}' matches excluded_types."})
            elif allowed_types and not any(at in dtype for at in allowed_types):
                reasons.append({"code": "WRONG_STUDY_TYPE", "detail": f"doc_type '{dtype}' not in allowed_types."})

        # Hard gate 4: Language
        lang = (r.get("language") or "").lower()
        if languages and lang and lang not in languages:
            reasons.append({"code": "WRONG_LANGUAGE", "detail": f"language '{lang}' not in {sorted(languages)}."})

        # Hard gate 5: Explicit negative terms
        combined_text = f"{r.get('title', '')} {r.get('abstract', '')}"
        for eterm in exclude_terms:
            if re.search(rf"\b{re.escape(eterm)}\b", combined_text, flags=re.I):
                reasons.append({"code": "EXCLUDED_TERM_MATCH", "detail": f"Matched exclude_term '{eterm}'."})
                break

        # Hard gate 6: Relevance / retrieval gate
        waves = retrieved_by_wave.get(cid) or []
        md = match_details.get(cid) or {"matched_blocks": {}, "total_blocks_hit": 0, "all_required_hit": False}
        if not waves and md.get("total_blocks_hit", 0) == 0:
            reasons.append({
                "code": "OFF_TOPIC_CONCEPT_MISSING",
                "detail": "Zero concept-block matches and not linked via bidirectional citation snowballing.",
            })

        if reasons:
            primary_code = reasons[0]["code"]
            exclusion_counts[primary_code] += 1
            excluded_records.append({
                "canonical_id": cid,
                "title": r.get("title", ""),
                "year": r.get("year"),
                "epub_date": r.get("epub_date", ""),
                "print_pub_date": r.get("print_pub_date", ""),
                "doi": r.get("doi", ""),
                "primary_exclusion_code": primary_code,
                "exclusion_reasons": reasons,
                "provenance": r.get("provenance") or [],
            })
        else:
            included_candidates.append(r)

    # Stage 2: Transparent multi-signal scoring
    all_query_terms = [eff_plan.get("research_question", "")]
    for b in blocks:
        all_query_terms += (b.get("core_terms") or []) + (b.get("synonyms") or []) + (b.get("controlled_terms") or [])
    bm25_map = _bm25_scores(included_candidates, all_query_terms)

    ranked: list[dict[str, Any]] = []
    total_block_weight = sum(float(b.get("weight", 1.0)) for b in blocks) or 1.0
    block_weights = {b["id"]: float(b.get("weight", 1.0)) for b in blocks}
    max_fw = FIELD_WEIGHTS["title"]

    for r in included_candidates:
        cid = r["canonical_id"]
        md = match_details.get(cid) or {"matched_blocks": {}, "total_blocks_hit": 0, "all_required_hit": False, "match_tier": "none"}
        mb = md.get("matched_blocks") or {}
        match_tier = md.get("match_tier") or "none"

        # Signal 1 (0..40): Concept-block coverage & Title-first tiered field weight
        cov_num = 0.0
        field_bonus = 0.0
        for bid, info in mb.items():
            w = block_weights.get(bid, 1.0)
            cov_num += w
            best_fw = max((FIELD_WEIGHTS.get(fn, 0.5) for fn in (info.get("fields") or {})), default=0.0)
            field_bonus += (best_fw / max_fw) * w
        tier_boost = 2.0 if match_tier == "title_exact" else (1.0 if match_tier == "title_assisted" else 0.0)
        concept_score = round(
            min(40.0, 40.0 * (0.60 * (cov_num / total_block_weight) + 0.40 * (field_bonus / total_block_weight)) + tier_boost),
            2,
        )

        # Signal 2 (0..25): Lexical BM25 relevance
        bm25_norm = bm25_map.get(cid, 0.0)
        lexical_score = round(25.0 * bm25_norm, 2)

        # Signal 3 (0..15): Multi-source provenance consensus
        n_sources = len(r.get("distinct_sources") or [])
        provenance_score = round(min(15.0, 6.0 + max(0, n_sources - 1) * 4.5), 2)

        # Signal 4 (0..12): Bidirectional citation graph support
        s_links = snowball_links.get(cid) or []
        is_seed = cid in (retrieval_out.get("seed_ids") or [])
        graph_score = round(min(12.0, (4.0 if is_seed else 0.0) + len(s_links) * 3.0), 2)

        # Signal 5 (0..8): Metadata completeness & verification
        missing_n = len(r.get("missing_fields") or [])
        conflict_n = len(r.get("conflicts") or [])
        metadata_score = round(max(0.0, 8.0 - missing_n * 1.2 - conflict_n * 0.8), 2)

        total_score = round(concept_score + lexical_score + provenance_score + graph_score + metadata_score, 2)

        rationale_parts = []
        if mb:
            rationale_parts.append(f"Tier={match_tier}; Matched concept blocks: " + ", ".join(f"{k}({list(v['fields'].keys())})" for k, v in mb.items()))
        if s_links:
            rationale_parts.append(f"Citation-graph linked ({len(s_links)} edge(s) to seeds)")
        if n_sources > 1:
            rationale_parts.append(f"Cross-verified across {n_sources} sources ({', '.join(r['distinct_sources'])})")
        if cid in boundary_notes:
            rationale_parts.append(boundary_notes[cid])
        if r.get("missing_fields"):
            rationale_parts.append(f"Missing metadata disclosed: {', '.join(r['missing_fields'])}")

        ranked.append({
            "canonical_id": cid,
            "title": r.get("title", ""),
            "authors": r.get("authors") or [],
            "year": r.get("year"),
            "epub_date": r.get("epub_date", ""),
            "print_pub_date": r.get("print_pub_date", ""),
            "venue": r.get("venue", ""),
            "doi": r.get("doi", ""),
            "pmid": r.get("pmid", ""),
            "pmcid": r.get("pmcid", ""),
            "arxiv_id": r.get("arxiv_id", ""),
            "doc_type": r.get("doc_type", ""),
            "language": r.get("language", ""),
            "url": r.get("url", ""),
            "abstract": r.get("abstract", ""),
            "keywords": r.get("keywords") or [],
            "mesh_terms": r.get("mesh_terms") or [],
            "match_tier": match_tier,
            "score": total_score,
            "score_breakdown": {
                "concept_coverage": concept_score,
                "lexical_bm25": lexical_score,
                "provenance_consensus": provenance_score,
                "citation_graph": graph_score,
                "metadata_quality": metadata_score,
            },
            "retrieved_waves": retrieved_by_wave.get(cid) or [],
            "matched_blocks": mb,
            "snowball_links": s_links,
            "relevance_rationale": "; ".join(rationale_parts),
            "provenance": r.get("provenance") or [],
            "distinct_sources": r.get("distinct_sources") or [],
            "missing_fields": r.get("missing_fields") or [],
            "conflicts": r.get("conflicts") or [],
            "anomalies": r.get("anomalies") or [],
        })

    ranked.sort(key=lambda x: (-x["score"], -(x["year"] or 0), x["canonical_id"]))
    top_k = int(constraints.get("top_k") or 20)
    for idx, item in enumerate(ranked, 1):
        item["rank"] = idx

    return {
        "ranked_results": ranked[:top_k],
        "all_included_count": len(ranked),
        "truncated_count": max(0, len(ranked) - top_k),
        "excluded_records": excluded_records,
        "exclusion_breakdown": dict(exclusion_counts),
        "dual_track_date_resolutions": date_resolutions,
    }