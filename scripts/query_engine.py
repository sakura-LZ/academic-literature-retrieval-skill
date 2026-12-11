"""Concept-block query planning, multi-wave retrieval, reverse term mining, and bidirectional citation snowballing."""
from __future__ import annotations

from collections import Counter, defaultdict
import re
from typing import Any

STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "as", "at", "by", "for", "from", "in", "into", "of", "on",
    "to", "via", "with", "within", "without", "about", "between", "during", "over", "through", "under",
    "is", "are", "was", "were", "be", "been", "being", "have", "has", "had", "can", "could", "may", "might",
    "this", "that", "these", "those", "which", "who", "what", "when", "where", "how", "all", "any", "both",
    "study", "studies", "research", "paper", "papers", "article", "review", "analysis", "data", "method",
    "methods", "results", "conclusion", "conclusions", "using", "used", "based", "find", "search", "retrieve",
    "literature", "academic", "scientific", "relevant", "related", "recent", "published", "between", "after",
}


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9\-]{1,}", (text or "").lower())


def _term_pattern(term: str) -> re.Pattern[str]:
    t = term.strip()
    if t.endswith("*"):
        stem = re.escape(t[:-1])
        return re.compile(rf"\b{stem}[a-z0-9\-]*", re.I)
    return re.compile(rf"\b{re.escape(t)}\b", re.I)


def auto_plan_from_case(case_data: dict[str, Any], task_md: str = "") -> dict[str, Any]:
    """Derive a structured concept-block query plan from case.json / task.md when no custom plan is provided."""
    question = (
        case_data.get("research_question")
        or case_data.get("question")
        or case_data.get("query")
        or case_data.get("topic")
        or case_data.get("title")
        or ""
    )
    if not question and task_md:
        for ln in task_md.splitlines():
            s = ln.strip().lstrip("# ")
            if len(s) > 12:
                question = s
                break

    constraints = dict(case_data.get("constraints") or {})
    year_range = case_data.get("year_range") or constraints.get("year_range")
    if isinstance(year_range, list) and len(year_range) == 2:
        constraints.setdefault("start_year", year_range[0])
        constraints.setdefault("end_year", year_range[1])
    constraints.setdefault("start_year", case_data.get("start_year"))
    constraints.setdefault("end_year", case_data.get("end_year"))
    constraints.setdefault("allowed_types", case_data.get("allowed_types") or [])
    constraints.setdefault("excluded_types", case_data.get("excluded_types") or ["erratum", "retraction", "corrigendum"])
    constraints.setdefault("languages", case_data.get("languages") or [])
    constraints.setdefault("top_k", case_data.get("top_k") or 20)
    constraints.setdefault("source_bound_only", True)

    blocks = []
    raw_blocks = case_data.get("concept_blocks") or case_data.get("concepts") or []
    if isinstance(raw_blocks, list) and raw_blocks:
        for idx, blk in enumerate(raw_blocks, 1):
            if isinstance(blk, dict):
                blocks.append({
                    "id": blk.get("id") or f"C{idx}",
                    "name": blk.get("name") or f"Concept {idx}",
                    "required": bool(blk.get("required", idx <= 2)),
                    "weight": float(blk.get("weight", 1.0)),
                    "core_terms": list(blk.get("core_terms") or blk.get("terms") or []),
                    "synonyms": list(blk.get("synonyms") or []),
                    "controlled_terms": list(blk.get("controlled_terms") or blk.get("mesh_terms") or []),
                    "variants": list(blk.get("variants") or []),
                })
            elif isinstance(blk, list):
                blocks.append({
                    "id": f"C{idx}",
                    "name": f"Concept {idx}",
                    "required": idx <= 2,
                    "weight": 1.0,
                    "core_terms": [str(x) for x in blk if str(x).strip()],
                    "synonyms": [],
                    "controlled_terms": [],
                    "variants": [],
                })

    if not blocks:
        # Extract explicit keywords if provided, otherwise split salient terms from question
        kws = case_data.get("keywords") or case_data.get("seed_terms") or []
        if isinstance(kws, list) and kws:
            mid = max(1, len(kws) // 2)
            blocks = [
                {"id": "C1", "name": "Primary Topic", "required": True, "weight": 1.0, "core_terms": [str(x) for x in kws[:mid]], "synonyms": [], "controlled_terms": [], "variants": []},
            ]
            if kws[mid:]:
                blocks.append({"id": "C2", "name": "Secondary Facet", "required": False, "weight": 0.8, "core_terms": [str(x) for x in kws[mid:]], "synonyms": [], "controlled_terms": [], "variants": []})
        else:
            tokens = [t for t in _tokenize(question) if t not in STOPWORDS and len(t) > 2]
            uniq = list(dict.fromkeys(tokens))[:8]
            if len(uniq) >= 4:
                blocks = [
                    {"id": "C1", "name": "Core Concept A", "required": True, "weight": 1.0, "core_terms": uniq[:2], "synonyms": uniq[2:4], "controlled_terms": [], "variants": []},
                    {"id": "C2", "name": "Core Concept B", "required": False, "weight": 0.9, "core_terms": uniq[4:6], "synonyms": uniq[6:8], "controlled_terms": [], "variants": []},
                ]
            elif uniq:
                blocks = [
                    {"id": "C1", "name": "Core Concept", "required": True, "weight": 1.0, "core_terms": uniq, "synonyms": [], "controlled_terms": [], "variants": []},
                ]

    return {
        "research_question": question,
        "constraints": constraints,
        "concept_blocks": blocks,
        "exclude_terms": list(case_data.get("exclude_terms") or []),
        "seed_identifiers": list(case_data.get("seed_identifiers") or case_data.get("seed_dois") or []),
    }


def build_database_queries(plan: dict[str, Any], include_expanded: bool = True) -> dict[str, str]:
    """Generate auditable boolean query strings across PubMed, EuropePMC, OpenAlex, and Crossref syntax."""
    blocks = plan.get("concept_blocks") or []
    groups: list[list[str]] = []
    mesh_groups: list[list[str]] = []
    for blk in blocks:
        terms = list(blk.get("core_terms") or [])
        if include_expanded:
            terms += list(blk.get("synonyms") or []) + list(blk.get("variants") or [])
        terms = list(dict.fromkeys(t.strip() for t in terms if str(t).strip()))
        mesh = list(dict.fromkeys(t.strip() for t in (blk.get("controlled_terms") or []) if str(t).strip()))
        if terms or mesh:
            groups.append(terms)
            mesh_groups.append(mesh)

    if not groups:
        q = str(plan.get("research_question") or "").strip()
        return {"boolean_canonical": q, "pubmed": q, "europepmc": q, "openalex": q, "crossref": q}

    c = plan.get("constraints") or {}
    sy, ey = c.get("start_year"), c.get("end_year")

    pm_parts, epmc_parts, oa_parts, canon_parts = [], [], [], []
    for terms, mesh in zip(groups, mesh_groups):
        pm_or = [f'"{t}"[Title/Abstract]' if "*" not in t else f"{t}[Title/Abstract]" for t in terms]
        pm_or += [f'"{m}"[MeSH Terms]' for m in mesh]
        epmc_or = [f'TITLE_ABS:"{t}"' if "*" not in t else f"TITLE_ABS:{t}" for t in terms]
        epmc_or += [f'KW:"{m}"' for m in mesh]
        all_plain = list(dict.fromkeys([t.replace("*", "") for t in terms + mesh if t.replace("*", "").strip()]))
        oa_or = [f'"{t}"' for t in all_plain]
        pm_parts.append("(" + " OR ".join(pm_or) + ")")
        epmc_parts.append("(" + " OR ".join(epmc_or) + ")")
        oa_parts.append("(" + " OR ".join(oa_or) + ")")
        canon_parts.append("(" + " OR ".join(all_plain) + ")")

    pm_q = " AND ".join(pm_parts)
    epmc_q = " AND ".join(epmc_parts)
    oa_q = " AND ".join(oa_parts)
    if sy and ey:
        pm_q += f' AND ("{sy}/01/01"[Date - Publication] : "{ey}/12/31"[Date - Publication])'
        epmc_q += f" AND FIRST_PDATE:[{sy}-01-01 TO {ey}-12-31]"
        oa_q = f"title_and_abstract.search:{oa_q},from_publication_date:{sy}-01-01,to_publication_date:{ey}-12-31"
    crossref_q = " ".join(dict.fromkeys(t.replace("*", "") for g in groups for t in g[:3]))
    return {
        "boolean_canonical": " AND ".join(canon_parts),
        "pubmed": pm_q,
        "europepmc": epmc_q,
        "openalex": oa_q,
        "crossref": crossref_q,
    }


_NEGATION_RE = re.compile(
    r"\b(?:without|no|not|neither|nor|lack|lacks|lacking|absence\s+of|independent\s+of|unrelated\s+to|excluding)\b",
    re.I,
)


def _has_positive_match(pattern: re.Pattern[str], text: str) -> bool:
    """Return True if pattern has at least one non-negated occurrence in the same clause."""
    for m in pattern.finditer(text):
        prefix = text[max(0, m.start() - 48):m.start()]
        clause = re.split(r"[.;:!?\n]", prefix)[-1]
        if not _NEGATION_RE.search(clause):
            return True
    return False


def match_record_to_blocks(rec: dict[str, Any], blocks: list[dict[str, Any]], use_expanded: bool) -> dict[str, Any]:
    fields = {
        "title": rec.get("title") or "",
        "controlled": " ; ".join((rec.get("mesh_terms") or []) + (rec.get("keywords") or [])),
        "abstract": rec.get("abstract") or "",
        "fulltext": rec.get("fulltext_snippet") or "",
    }
    matched_blocks: dict[str, dict[str, Any]] = {}
    for blk in blocks:
        terms = list(blk.get("core_terms") or []) + list(blk.get("controlled_terms") or [])
        if use_expanded:
            terms += list(blk.get("synonyms") or []) + list(blk.get("variants") or [])
        terms = list(dict.fromkeys(str(t).strip() for t in terms if str(t).strip()))
        hits_by_field: dict[str, list[str]] = {}
        for fname, ftext in fields.items():
            if not ftext:
                continue
            found = [t for t in terms if _has_positive_match(_term_pattern(t), ftext)]
            if found:
                hits_by_field[fname] = found
        if hits_by_field:
            matched_blocks[blk["id"]] = {
                "block_name": blk.get("name", blk["id"]),
                "required": bool(blk.get("required", False)),
                "fields": hits_by_field,
            }
    req_ids = [b["id"] for b in blocks if b.get("required")]
    req_hit = [bid for bid in req_ids if bid in matched_blocks]
    return {
        "matched_blocks": matched_blocks,
        "required_total": len(req_ids),
        "required_hit": len(req_hit),
        "all_required_hit": (len(req_ids) == 0 and len(matched_blocks) > 0) or (len(req_ids) > 0 and len(req_hit) == len(req_ids)),
        "total_blocks_hit": len(matched_blocks),
    }


def build_citation_graph(
    records: list[dict[str, Any]],
    extra_edges: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Build bidirectional reference/citation graph over canonical works."""
    id_map: dict[str, str] = {}
    for r in records:
        cid = r["canonical_id"]
        for k in (cid, r.get("doi"), r.get("pmid"), r.get("pmcid"), r.get("arxiv_id"), r.get("raw_id")):
            if k:
                id_map[str(k).strip().lower()] = cid

    forward: dict[str, set[str]] = defaultdict(set)   # cid -> papers that cite cid
    backward: dict[str, set[str]] = defaultdict(set)  # cid -> papers that cid references
    external_refs: dict[str, set[str]] = defaultdict(set)

    for r in records:
        src = r["canonical_id"]
        for ref in r.get("references") or []:
            key = str(ref).strip().lower()
            dst = id_map.get(key)
            if dst and dst != src:
                backward[src].add(dst)
                forward[dst].add(src)
            elif key:
                external_refs[src].add(ref)
        for c in r.get("cited_by") or []:
            key = str(c).strip().lower()
            citer = id_map.get(key)
            if citer and citer != src:
                forward[src].add(citer)
                backward[citer].add(src)

    for e in extra_edges or []:
        src = id_map.get(str(e.get("source", "")).strip().lower())
        dst = id_map.get(str(e.get("target", "")).strip().lower())
        if src and dst and src != dst:
            backward[src].add(dst)
            forward[dst].add(src)

    return {
        "forward": {k: sorted(v) for k, v in forward.items()},
        "backward": {k: sorted(v) for k, v in backward.items()},
        "external_refs": {k: sorted(v) for k, v in external_refs.items()},
        "edge_count": sum(len(v) for v in backward.values()),
    }


def mine_reverse_terms(seed_records: list[dict[str, Any]], top_k: int = 8) -> list[str]:
    """Zero-LLM reverse term mining from Wave 1 seed records (MeSH + author keywords)."""
    counts: Counter[str] = Counter()
    for r in seed_records:
        for term in (r.get("mesh_terms") or []) + (r.get("keywords") or []):
            t = term.strip()
            if len(t) >= 3 and t.lower() not in STOPWORDS:
                counts[t] += 1
    return [t for t, _ in counts.most_common(top_k)]


def run_multi_wave_retrieval(
    records: list[dict[str, Any]],
    plan: dict[str, Any],
    graph: dict[str, Any],
) -> dict[str, Any]:
    """Execute deterministic 3-wave retrieval + bidirectional snowballing over canonical records."""
    blocks = plan.get("concept_blocks") or []
    by_id = {r["canonical_id"]: r for r in records}
    wave_logs: list[dict[str, Any]] = []
    retrieved_by_wave: dict[str, list[str]] = defaultdict(list)
    match_details: dict[str, dict[str, Any]] = {}
    anomalies: list[str] = []

    # Wave 1: High-precision core + controlled terms (all required blocks)
    w1_hits = []
    for r in records:
        m = match_record_to_blocks(r, blocks, use_expanded=False)
        if m["all_required_hit"]:
            cid = r["canonical_id"]
            w1_hits.append(cid)
            retrieved_by_wave[cid].append("wave_1_core")
            match_details[cid] = m
    wave_logs.append({
        "wave": 1,
        "name": "high_precision_core",
        "queries": build_database_queries(plan, include_expanded=False),
        "hit_count": len(w1_hits),
        "hit_ids": w1_hits,
    })
    if not w1_hits:
        anomalies.append("EMPTY_QUERY_RESULT")

    # Wave 2a: Expanded synonyms/variants
    w2_term_hits = []
    for r in records:
        cid = r["canonical_id"]
        m = match_record_to_blocks(r, blocks, use_expanded=True)
        if cid not in match_details or m["total_blocks_hit"] >= match_details[cid]["total_blocks_hit"]:
            match_details[cid] = m
        if m["all_required_hit"] and cid not in w1_hits:
            w2_term_hits.append(cid)
            retrieved_by_wave[cid].append("wave_2_synonym_expansion")

    # Wave 2b: Bidirectional snowballing from Wave 1 + explicit seed_identifiers
    seed_ids = list(w1_hits)
    for sid in plan.get("seed_identifiers") or []:
        s_low = str(sid).strip().lower()
        for r in records:
            if s_low in {r["canonical_id"].lower(), (r.get("doi") or "").lower(), (r.get("pmid") or "").lower()}:
                if r["canonical_id"] not in seed_ids:
                    seed_ids.append(r["canonical_id"])

    mined_terms = mine_reverse_terms([by_id[s] for s in seed_ids if s in by_id])
    snowball_hits: list[str] = []
    snowball_links: dict[str, list[dict[str, str]]] = defaultdict(list)
    for sid in seed_ids:
        for target in graph["backward"].get(sid, []):
            snowball_links[target].append({"direction": "backward_reference", "via_seed": sid})
            if target not in retrieved_by_wave:
                snowball_hits.append(target)
            if "wave_2_snowball_backward" not in retrieved_by_wave[target]:
                retrieved_by_wave[target].append("wave_2_snowball_backward")
        for citer in graph["forward"].get(sid, []):
            snowball_links[citer].append({"direction": "forward_citation", "via_seed": sid})
            if citer not in retrieved_by_wave:
                snowball_hits.append(citer)
            if "wave_2_snowball_forward" not in retrieved_by_wave[citer]:
                retrieved_by_wave[citer].append("wave_2_snowball_forward")

    wave_logs.append({
        "wave": 2,
        "name": "synonym_expansion_and_bidirectional_snowball",
        "queries": build_database_queries(plan, include_expanded=True),
        "seed_ids": seed_ids,
        "reverse_mined_terms": mined_terms,
        "synonym_new_hits": len(w2_term_hits),
        "snowball_new_hits": len(set(snowball_hits)),
        "hit_ids": list(dict.fromkeys(w2_term_hits + snowball_hits)),
    })

    # Wave 3: Gap-fill / relaxation fallback if recall is sparse (< 3 hits) or any block matched partially
    w3_hits = []
    if len(retrieved_by_wave) < min(2, len(records)):
        for r in records:
            cid = r["canonical_id"]
            m = match_details.get(cid) or match_record_to_blocks(r, blocks, use_expanded=True)
            match_details[cid] = m
            if m["total_blocks_hit"] >= 1 and cid not in retrieved_by_wave:
                w3_hits.append(cid)
                retrieved_by_wave[cid].append("wave_3_relaxed_recall")
    wave_logs.append({
        "wave": 3,
        "name": "gap_fill_and_relaxation",
        "triggered": len(w3_hits) > 0 or len(retrieved_by_wave) == 0,
        "hit_count": len(w3_hits),
        "hit_ids": w3_hits,
    })

    return {
        "wave_logs": wave_logs,
        "retrieved_by_wave": dict(retrieved_by_wave),
        "match_details": match_details,
        "snowball_links": dict(snowball_links),
        "seed_ids": seed_ids,
        "reverse_mined_terms": mined_terms,
        "anomalies": list(dict.fromkeys(anomalies)),
    }
