"""Concept-block query planning, V2 sanitization, multi-DB dual-track query export, multi-wave retrieval, reverse term mining, and bidirectional citation snowballing."""
from __future__ import annotations

from collections import Counter, defaultdict
import copy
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

MIN_WILDCARD_PREFIX_LEN = 4
DEFAULT_MAX_REQUIRED_BLOCKS = 3


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9\-]{1,}", (text or "").lower())


def _is_valid_wildcard(term: str) -> bool:
    t = term.strip()
    if "*" not in t:
        return True
    prefix = t.split("*", 1)[0].strip()
    alnum_prefix = re.sub(r"[^a-zA-Z0-9]+", "", prefix)
    return len(alnum_prefix) >= MIN_WILDCARD_PREFIX_LEN


def _prune_subsumed_phrases(terms: list[str], reference_terms: list[str] | None = None) -> tuple[list[str], list[dict[str, str]]]:
    """Drop longer multi-word phrases subsumed by a shorter whole-word term in the same OR block."""
    pool = list(reference_terms) if reference_terms is not None else list(terms)
    short_anchors = [
        t.strip() for t in pool
        if t.strip() and "*" not in t and len(t.strip()) >= 3
    ]
    kept: list[str] = []
    pruned: list[dict[str, str]] = []
    for t in terms:
        ts = t.strip()
        if not ts:
            continue
        ts_low = ts.lower()
        subsumed_by = None
        if " " in ts_low and "*" not in ts_low:
            for anc in short_anchors:
                anc_low = anc.lower()
                if anc_low == ts_low or len(anc_low) >= len(ts_low):
                    continue
                if re.search(rf"\b{re.escape(anc_low)}\b", ts_low):
                    subsumed_by = anc
                    break
        if subsumed_by:
            pruned.append({"pruned": ts, "subsumed_by": subsumed_by})
        else:
            kept.append(ts)
    return list(dict.fromkeys(kept)), pruned


def sanitize_query_plan(plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply V2 deterministic query hygiene without mutating caller's dict.

    1. Cap required AND concept blocks at <= max_required_blocks (default 3); demote excess to optional.
    2. Guard wildcard '*' terms with < 4 alphanumeric prefix chars.
    3. Prune redundant multi-word phrases subsumed by shorter terms in the same OR block.
    4. Auto-mirror controlled_terms (MeSH) into free-text matching so unindexed recent papers are not missed.
    """
    clean = copy.deepcopy(plan)
    constraints = clean.setdefault("constraints", {})
    max_req = int(constraints.get("max_required_blocks") or DEFAULT_MAX_REQUIRED_BLOCKS)
    blocks = clean.get("concept_blocks") or []

    audit: dict[str, Any] = {
        "max_required_blocks": max_req,
        "demoted_blocks": [],
        "blocked_wildcards": [],
        "pruned_redundant_phrases": [],
        "mirrored_controlled_terms": [],
    }

    # 1. Core AND block cap (<= 3 by default): keep highest-weight required blocks
    req_indices = [i for i, b in enumerate(blocks) if b.get("required")]
    if len(req_indices) > max_req:
        ranked_req = sorted(req_indices, key=lambda idx: (-float(blocks[idx].get("weight", 1.0)), idx))
        keep_set = set(ranked_req[:max_req])
        for idx in req_indices:
            if idx not in keep_set:
                blocks[idx]["required"] = False
                blocks[idx]["demoted_from_required"] = True
                audit["demoted_blocks"].append({
                    "block_id": blocks[idx].get("id", f"C{idx+1}"),
                    "block_name": blocks[idx].get("name", ""),
                    "reason": f"Exceeded max_required_blocks ({max_req}); demoted to optional screening/ranking facet.",
                })

    # 2-4. Per-block wildcard guard, phrase de-redundancy, and MeSH->free-text mirroring
    for blk in blocks:
        bid = blk.get("id", "")
        for field in ("core_terms", "synonyms", "variants"):
            raw_list = [str(x).strip() for x in (blk.get(field) or []) if str(x).strip()]
            safe_list: list[str] = []
            for term in raw_list:
                if not _is_valid_wildcard(term):
                    audit["blocked_wildcards"].append({
                        "block_id": bid,
                        "field": field,
                        "term": term,
                        "reason": f"Wildcard prefix shorter than {MIN_WILDCARD_PREFIX_LEN} characters.",
                    })
                else:
                    safe_list.append(term)
            blk[field] = list(dict.fromkeys(safe_list))

        controlled = list(dict.fromkeys(str(x).strip() for x in (blk.get("controlled_terms") or []) if str(x).strip()))
        blk["controlled_terms"] = controlled

        # Auto-mirror controlled terms into free-text pool (recorded for audit)
        existing_lower = {t.lower() for t in blk.get("core_terms", []) + blk.get("synonyms", []) + blk.get("variants", [])}
        mirrored = []
        for ct in controlled:
            if ct.lower() not in existing_lower:
                mirrored.append(ct)
                audit["mirrored_controlled_terms"].append({"block_id": bid, "term": ct})
        blk["mirrored_free_terms"] = mirrored

        # Prune redundant phrases within core_terms, then within synonyms/variants against core+synonyms
        core_kept, core_pruned = _prune_subsumed_phrases(blk["core_terms"], blk["core_terms"])
        blk["core_terms"] = core_kept
        for pr in core_pruned:
            audit["pruned_redundant_phrases"].append({"block_id": bid, "field": "core_terms", **pr})

        anchor_pool = blk["core_terms"] + blk["controlled_terms"] + blk["synonyms"]
        syn_kept, syn_pruned = _prune_subsumed_phrases(blk["synonyms"], anchor_pool)
        blk["synonyms"] = syn_kept
        for pr in syn_pruned:
            audit["pruned_redundant_phrases"].append({"block_id": bid, "field": "synonyms", **pr})

        var_kept, var_pruned = _prune_subsumed_phrases(blk["variants"], anchor_pool + blk["variants"])
        blk["variants"] = var_kept
        for pr in var_pruned:
            audit["pruned_redundant_phrases"].append({"block_id": bid, "field": "variants", **pr})

    clean["concept_blocks"] = blocks
    clean["plan_audit"] = audit
    return clean, audit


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
    constraints.setdefault("max_required_blocks", DEFAULT_MAX_REQUIRED_BLOCKS)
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

    raw_plan = {
        "research_question": question,
        "constraints": constraints,
        "concept_blocks": blocks,
        "exclude_terms": list(case_data.get("exclude_terms") or []),
        "seed_identifiers": list(case_data.get("seed_identifiers") or case_data.get("seed_dois") or []),
    }
    clean_plan, _ = sanitize_query_plan(raw_plan)
    return clean_plan


def _quote_if_phrase(term: str) -> str:
    t = term.strip()
    if "*" in t:
        return t
    return f'"{t}"'


def build_database_queries(plan: dict[str, Any], include_expanded: bool = True) -> dict[str, str]:
    """Generate explicitly parenthesized, dual-track boolean queries across PubMed, EuropePMC, WOS, Scopus, Google Scholar, OpenAlex, and Crossref."""
    clean_plan, _ = sanitize_query_plan(plan)
    all_blocks = clean_plan.get("concept_blocks") or []
    req_blocks = [b for b in all_blocks if b.get("required")]
    active_blocks = req_blocks if req_blocks else all_blocks

    groups: list[list[str]] = []
    mesh_groups: list[list[str]] = []
    for blk in active_blocks:
        # Auto-mirror controlled_terms into free-text terms so recent unindexed papers are captured
        terms = list(blk.get("core_terms") or []) + list(blk.get("controlled_terms") or [])
        if include_expanded:
            terms += list(blk.get("synonyms") or []) + list(blk.get("variants") or [])
        terms = list(dict.fromkeys(t.strip() for t in terms if str(t).strip()))
        mesh = list(dict.fromkeys(t.strip() for t in (blk.get("controlled_terms") or []) if str(t).strip()))
        if terms or mesh:
            groups.append(terms)
            mesh_groups.append(mesh)

    if not groups:
        q = str(clean_plan.get("research_question") or "").strip()
        return {
            "boolean_canonical": q,
            "pubmed": q,
            "pubmed_title_first": q,
            "europepmc": q,
            "wos": q,
            "wos_title_first": q,
            "scopus": q,
            "google_scholar": q,
            "openalex": q,
            "crossref": q,
        }

    c = clean_plan.get("constraints") or {}
    sy, ey = c.get("start_year"), c.get("end_year")
    excl = [str(e).strip() for e in (clean_plan.get("exclude_terms") or []) if str(e).strip()]

    pm_parts, pm_ti_parts, epmc_parts, wos_parts, wos_ti_parts, scopus_parts, gs_parts, oa_parts, canon_parts = (
        [], [], [], [], [], [], [], [], []
    )
    for terms, mesh in zip(groups, mesh_groups):
        pm_or = [f'"{t}"[Title/Abstract]' if "*" not in t else f"{t}[Title/Abstract]" for t in terms]
        pm_or += [f'"{m}"[MeSH Terms]' for m in mesh]
        pm_ti_or = [f'"{t}"[Title]' if "*" not in t else f"{t}[Title]" for t in terms]

        epmc_or = [f'TITLE_ABS:"{t}"' if "*" not in t else f"TITLE_ABS:{t}" for t in terms]
        epmc_or += [f'KW:"{m}"' for m in mesh]

        wos_or = [_quote_if_phrase(t) for t in terms]
        scopus_or = [_quote_if_phrase(t) for t in terms]

        all_plain = list(dict.fromkeys([t.replace("*", "") for t in terms if t.replace("*", "").strip()]))
        gs_or = [f'"{t}"' if " " in t else t for t in all_plain[:5]]
        oa_or = [f'"{t}"' for t in all_plain]

        pm_parts.append("(" + " OR ".join(dict.fromkeys(pm_or)) + ")")
        pm_ti_parts.append("(" + " OR ".join(dict.fromkeys(pm_ti_or)) + ")")
        epmc_parts.append("(" + " OR ".join(dict.fromkeys(epmc_or)) + ")")
        wos_parts.append("TS=(" + " OR ".join(dict.fromkeys(wos_or)) + ")")
        wos_ti_parts.append("TI=(" + " OR ".join(dict.fromkeys(wos_or)) + ")")
        scopus_parts.append("TITLE-ABS-KEY(" + " OR ".join(dict.fromkeys(scopus_or)) + ")")
        gs_parts.append("(" + " OR ".join(dict.fromkeys(gs_or)) + ")")
        oa_parts.append("(" + " OR ".join(dict.fromkeys(oa_or)) + ")")
        canon_parts.append("(" + " OR ".join(dict.fromkeys(all_plain)) + ")")

    # Explicit outer parentheses prevent cross-DB precedence ambiguity (PubMed L->R vs WOS NOT>AND>OR)
    pm_core = "(" + " AND ".join(pm_parts) + ")"
    pm_ti_core = "(" + " AND ".join(pm_ti_parts) + ")"
    epmc_core = "(" + " AND ".join(epmc_parts) + ")"
    wos_core = "(" + " AND ".join(wos_parts) + ")"
    wos_ti_core = "(" + " AND ".join(wos_ti_parts) + ")"
    scopus_core = "(" + " AND ".join(scopus_parts) + ")"
    gs_core = " ".join(gs_parts)
    oa_core = "(" + " AND ".join(oa_parts) + ")"
    canon_core = "(" + " AND ".join(canon_parts) + ")"

    if excl:
        pm_not = "(" + " OR ".join(f'"{e}"[Title/Abstract]' for e in excl) + ")"
        pm_core = f"({pm_core} NOT {pm_not})"
        pm_ti_core = f"({pm_ti_core} NOT {pm_not})"
        epmc_not = "(" + " OR ".join(f'TITLE_ABS:"{e}"' for e in excl) + ")"
        epmc_core = f"({epmc_core} NOT {epmc_not})"
        wos_not = "TS=(" + " OR ".join(f'"{e}"' for e in excl) + ")"
        wos_core = f"({wos_core} NOT {wos_not})"
        wos_ti_core = f"({wos_ti_core} NOT {wos_not})"
        scopus_not = "TITLE-ABS-KEY(" + " OR ".join(f'"{e}"' for e in excl) + ")"
        scopus_core = f"({scopus_core} AND NOT {scopus_not})"
        gs_core = gs_core + " " + " ".join(f'-"{e}"' if " " in e else f"-{e}" for e in excl)
        canon_core = f"({canon_core} NOT (" + " OR ".join(excl) + "))"

    if sy and ey:
        pm_core = f'({pm_core} AND ("{sy}/01/01"[Date - Publication] : "{ey}/12/31"[Date - Publication]))'
        pm_ti_core = f'({pm_ti_core} AND ("{sy}/01/01"[Date - Publication] : "{ey}/12/31"[Date - Publication]))'
        epmc_core = f"({epmc_core} AND FIRST_PDATE:[{sy}-01-01 TO {ey}-12-31])"
        wos_core = f"({wos_core} AND PY=({sy}-{ey}))"
        wos_ti_core = f"({wos_ti_core} AND PY=({sy}-{ey}))"
        scopus_core = f"({scopus_core} AND PUBYEAR > {int(sy) - 1} AND PUBYEAR < {int(ey) + 1})"
        oa_core = f"title_and_abstract.search:{oa_core},from_publication_date:{sy}-01-01,to_publication_date:{ey}-12-31"

    crossref_q = " ".join(dict.fromkeys(t.replace("*", "") for g in groups for t in g[:3]))
    return {
        "boolean_canonical": canon_core,
        "pubmed": pm_core,
        "pubmed_title_first": pm_ti_core,
        "europepmc": epmc_core,
        "wos": wos_core,
        "wos_title_first": wos_ti_core,
        "scopus": scopus_core,
        "google_scholar": gs_core,
        "openalex": oa_core,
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
        # Controlled terms are always auto-mirrored into free-text matching
        terms = list(blk.get("core_terms") or []) + list(blk.get("controlled_terms") or [])
        if use_expanded:
            terms += list(blk.get("synonyms") or []) + list(blk.get("variants") or [])
        terms = list(dict.fromkeys(str(t).strip() for t in terms if str(t).strip() and _is_valid_wildcard(str(t))))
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
    title_blocks_hit = sum(1 for info in matched_blocks.values() if "title" in (info.get("fields") or {}))
    req_title_hit = sum(1 for bid in req_hit if "title" in (matched_blocks[bid].get("fields") or {}))
    all_req = (len(req_ids) == 0 and len(matched_blocks) > 0) or (len(req_ids) > 0 and len(req_hit) == len(req_ids))

    if all_req:
        if (len(req_ids) > 0 and req_title_hit == len(req_ids)) or (len(req_ids) == 0 and title_blocks_hit > 0):
            match_tier = "title_exact"
        elif req_title_hit > 0 or title_blocks_hit > 0:
            match_tier = "title_assisted"
        else:
            match_tier = "abstract_topic_only"
    elif matched_blocks:
        match_tier = "partial"
    else:
        match_tier = "none"

    return {
        "matched_blocks": matched_blocks,
        "required_total": len(req_ids),
        "required_hit": len(req_hit),
        "all_required_hit": all_req,
        "total_blocks_hit": len(matched_blocks),
        "title_blocks_hit": title_blocks_hit,
        "required_title_hit": req_title_hit,
        "match_tier": match_tier,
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

    forward: dict[str, set[str]] = defaultdict(set)
    backward: dict[str, set[str]] = defaultdict(set)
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
    """Execute deterministic 3-wave retrieval (Title-First -> Title/Abstract -> Snowball -> Relaxation) over canonical records."""
    clean_plan, plan_audit = sanitize_query_plan(plan)
    blocks = clean_plan.get("concept_blocks") or []
    by_id = {r["canonical_id"]: r for r in records}
    wave_logs: list[dict[str, Any]] = []
    retrieved_by_wave: dict[str, list[str]] = defaultdict(list)
    match_details: dict[str, dict[str, Any]] = {}
    anomalies: list[str] = []

    # Wave 1: High-precision core + mirrored controlled terms, tiered Title-First -> Title/Abstract
    w1_hits: list[str] = []
    w1_title_priority: list[str] = []
    w1_abstract_only: list[str] = []
    for r in records:
        m = match_record_to_blocks(r, blocks, use_expanded=False)
        if m["all_required_hit"]:
            cid = r["canonical_id"]
            w1_hits.append(cid)
            if m["match_tier"] in ("title_exact", "title_assisted"):
                w1_title_priority.append(cid)
                retrieved_by_wave[cid].append("wave_1a_title_priority")
            else:
                w1_abstract_only.append(cid)
            retrieved_by_wave[cid].append("wave_1_core")
            match_details[cid] = m
    wave_logs.append({
        "wave": 1,
        "name": "high_precision_core_title_first",
        "queries": build_database_queries(clean_plan, include_expanded=False),
        "hit_count": len(w1_hits),
        "title_priority_hits": len(w1_title_priority),
        "abstract_only_hits": len(w1_abstract_only),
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
    for sid in clean_plan.get("seed_identifiers") or []:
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
        "queries": build_database_queries(clean_plan, include_expanded=True),
        "seed_ids": seed_ids,
        "reverse_mined_terms": mined_terms,
        "synonym_new_hits": len(w2_term_hits),
        "snowball_new_hits": len(set(snowball_hits)),
        "hit_ids": list(dict.fromkeys(w2_term_hits + snowball_hits)),
    })

    # Wave 3: Gap-fill / relaxation fallback if recall is sparse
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
        "sanitized_plan": clean_plan,
        "plan_audit": plan_audit,
        "wave_logs": wave_logs,
        "retrieved_by_wave": dict(retrieved_by_wave),
        "match_details": match_details,
        "snowball_links": dict(snowball_links),
        "seed_ids": seed_ids,
        "reverse_mined_terms": mined_terms,
        "anomalies": list(dict.fromkeys(anomalies)),
    }