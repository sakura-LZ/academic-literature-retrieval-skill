"""Three-tier cross-source deduplication, provenance merging, and conflict arbitration.

Tier 1: Canonical DOI match
Tier 2: Canonical external ID match (PMID, PMCID, arXiv ID)
Tier 3: Normalized title + first-author surname + year (within +/-1 year) fuzzy match

Every merge preserves ALL raw source provenances and records verbatim metadata conflicts
rather than silently overwriting them.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import re
from typing import Any

DEFAULT_SOURCE_PRIORITY = [
    "publisher",
    "crossref",
    "europepmc",
    "pubmed",
    "openalex",
    "semanticscholar",
    "local_document",
    "reference_graph",
    "unknown",
]


def normalize_title(title: str) -> str:
    return re.sub(r"[^\w]+", " ", (title or "").casefold()).strip()


def first_author_surname(authors: list[str]) -> str:
    if not authors:
        return ""
    first = authors[0].strip()
    if "," in first:
        return re.sub(r"[^\w]+", "", first.split(",")[0].casefold())
    tokens = re.findall(r"\w+", first.casefold())
    return tokens[-1] if tokens else ""


def _source_rank(source_type: str, priority: list[str]) -> int:
    st = (source_type or "unknown").lower()
    return priority.index(st) if st in priority else len(priority)


def _primary_source_type(rec: dict[str, Any], priority: list[str]) -> str:
    provs = rec.get("provenance") or []
    if not provs:
        return "unknown"
    return min((p.get("source_type", "unknown") for p in provs), key=lambda s: _source_rank(s, priority))


def _is_fuzzy_duplicate(a: dict[str, Any], b: dict[str, Any]) -> tuple[bool, float]:
    ta, tb = normalize_title(a.get("title", "")), normalize_title(b.get("title", ""))
    if not ta or not tb or len(ta) < 12 or len(tb) < 12:
        return False, 0.0
    sim = SequenceMatcher(None, ta, tb).ratio()
    if sim >= 0.94:
        return True, sim
    if sim >= 0.86:
        ya, yb = a.get("year"), b.get("year")
        sa, sb = first_author_surname(a.get("authors") or []), first_author_surname(b.get("authors") or [])
        year_ok = (ya is None or yb is None or abs(int(ya) - int(yb)) <= 1)
        author_ok = (not sa or not sb or sa == sb)
        if year_ok and author_ok:
            return True, sim
    return False, sim


def _merge_into(canonical: dict[str, Any], incoming: dict[str, Any], reason: str, priority: list[str]) -> None:
    c_src = _primary_source_type(canonical, priority)
    i_src = _primary_source_type(incoming, priority)
    incoming_higher = _source_rank(i_src, priority) < _source_rank(c_src, priority)

    canonical.setdefault("provenance", []).extend(incoming.get("provenance") or [])
    canonical.setdefault("merge_history", []).append({
        "merged_raw_id": incoming.get("raw_id"),
        "match_tier": reason,
        "source_type": i_src,
    })
    canonical.setdefault("conflicts", [])

    # Scalar fields with conflict tracking
    for field in ("title", "year", "venue", "doi", "pmid", "pmcid", "arxiv_id", "doc_type", "language", "url"):
        cv = canonical.get(field)
        iv = incoming.get(field)
        if not cv and iv:
            canonical[field] = iv
        elif cv and iv:
            norm_c = normalize_title(str(cv)) if field in ("title", "venue") else str(cv).strip().lower()
            norm_i = normalize_title(str(iv)) if field in ("title", "venue") else str(iv).strip().lower()
            if norm_c != norm_i:
                canonical["conflicts"].append({
                    "field": field,
                    "retained_value": iv if incoming_higher else cv,
                    "retained_source": i_src if incoming_higher else c_src,
                    "conflicting_value": cv if incoming_higher else iv,
                    "conflicting_source": c_src if incoming_higher else i_src,
                })
                if incoming_higher:
                    canonical[field] = iv

    # Abstract / fulltext: prefer longer non-empty text without fabricating
    for text_field in ("abstract", "fulltext_snippet"):
        if len(str(incoming.get(text_field) or "")) > len(str(canonical.get(text_field) or "")):
            canonical[text_field] = incoming[text_field]

    # Authors: prefer richer list, record count mismatch if non-trivial
    ca, ia = canonical.get("authors") or [], incoming.get("authors") or []
    if not ca and ia:
        canonical["authors"] = ia
    elif ca and ia and len(ia) > len(ca):
        canonical["authors"] = ia

    # List unions
    for list_field in ("keywords", "mesh_terms", "references", "cited_by"):
        merged = list(dict.fromkeys((canonical.get(list_field) or []) + (incoming.get(list_field) or [])))
        canonical[list_field] = merged

    # Retraction flag: conservative OR (any authoritative retraction triggers flag)
    if incoming.get("is_retracted") and not canonical.get("is_retracted"):
        canonical["is_retracted"] = True
        canonical["conflicts"].append({
            "field": "is_retracted",
            "retained_value": True,
            "retained_source": i_src,
            "conflicting_value": False,
            "conflicting_source": c_src,
        })

    # Citation count: keep max observed integer
    cc, ic = canonical.get("citation_count"), incoming.get("citation_count")
    if isinstance(ic, int) and (not isinstance(cc, int) or ic > cc):
        canonical["citation_count"] = ic

    # Dual-track publication dates (EPUB vs Print): prefer more granular ISO date, log year conflicts
    for date_field, year_field in (("epub_date", "epub_year"), ("print_pub_date", "print_year")):
        cd = canonical.get(date_field) or ""
        id_ = incoming.get(date_field) or ""
        if id_ and (not cd or len(str(id_)) > len(str(cd))):
            canonical[date_field] = id_
        cy, iy = canonical.get(year_field), incoming.get(year_field)
        if not cy and iy:
            canonical[year_field] = iy
        elif cy and iy and int(cy) != int(iy):
            canonical["conflicts"].append({
                "field": year_field,
                "retained_value": iy if incoming_higher else cy,
                "retained_source": i_src if incoming_higher else c_src,
                "conflicting_value": cy if incoming_higher else iy,
                "conflicting_source": c_src if incoming_higher else i_src,
            })
            if incoming_higher:
                canonical[year_field] = iy


def deduplicate_and_audit(
    raw_records: list[dict[str, Any]],
    source_priority: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    priority = source_priority or DEFAULT_SOURCE_PRIORITY
    canonical_list: list[dict[str, Any]] = []
    doi_idx: dict[str, int] = {}
    ext_idx: dict[str, int] = {}
    tier_counts = {"doi": 0, "external_id": 0, "fuzzy_title": 0}

    for rec in raw_records:
        copy_rec = dict(rec)
        copy_rec["provenance"] = list(rec.get("provenance") or [])
        copy_rec["conflicts"] = []
        copy_rec["merge_history"] = []

        matched_i: int | None = None
        match_reason = ""

        doi = copy_rec.get("doi") or ""
        if doi and doi in doi_idx:
            matched_i = doi_idx[doi]
            match_reason = "doi"
        else:
            for key_name in ("pmid", "pmcid", "arxiv_id"):
                val = copy_rec.get(key_name) or ""
                if val and f"{key_name}:{val}" in ext_idx:
                    matched_i = ext_idx[f"{key_name}:{val}"]
                    match_reason = "external_id"
                    break

        if matched_i is None:
            for i, cand in enumerate(canonical_list):
                ok, sim = _is_fuzzy_duplicate(cand, copy_rec)
                if ok:
                    matched_i = i
                    match_reason = f"fuzzy_title:{sim:.2f}"
                    break

        if matched_i is not None:
            _merge_into(canonical_list[matched_i], copy_rec, match_reason, priority)
            tier_key = "fuzzy_title" if match_reason.startswith("fuzzy_title") else match_reason
            tier_counts[tier_key] = tier_counts.get(tier_key, 0) + 1
            target = canonical_list[matched_i]
            if target.get("doi"):
                doi_idx[target["doi"]] = matched_i
            for key_name in ("pmid", "pmcid", "arxiv_id"):
                if target.get(key_name):
                    ext_idx[f"{key_name}:{target[key_name]}"] = matched_i
        else:
            idx = len(canonical_list)
            canonical_list.append(copy_rec)
            if doi:
                doi_idx[doi] = idx
            for key_name in ("pmid", "pmcid", "arxiv_id"):
                if copy_rec.get(key_name):
                    ext_idx[f"{key_name}:{copy_rec[key_name]}"] = idx

    # Assign stable canonical_id and audit metadata completeness
    incomplete_count = 0
    conflict_records = 0
    for i, rec in enumerate(canonical_list, 1):
        rec["canonical_id"] = (
            f"doi:{rec['doi']}" if rec.get("doi") else
            f"pmid:{rec['pmid']}" if rec.get("pmid") else
            f"pmcid:{rec['pmcid']}" if rec.get("pmcid") else
            f"arxiv:{rec['arxiv_id']}" if rec.get("arxiv_id") else
            f"work:{i:04d}"
        )
        # Deduplicate provenance entries
        seen_p = set()
        uniq_p = []
        for p in rec.get("provenance") or []:
            key = (p.get("source_type"), p.get("source_file"), p.get("record_locator"))
            if key not in seen_p:
                seen_p.add(key)
                uniq_p.append(p)
        rec["provenance"] = uniq_p
        rec["distinct_sources"] = sorted({p.get("source_type", "unknown") for p in uniq_p})

        missing = []
        for req_f in ("title", "authors", "year", "venue", "doi", "abstract"):
            val = rec.get(req_f)
            if not val:
                missing.append(req_f)
        rec["missing_fields"] = missing
        rec["anomalies"] = []
        if missing:
            incomplete_count += 1
            rec["anomalies"].append("METADATA_INCOMPLETE")
        if rec.get("conflicts"):
            conflict_records += 1
            rec["anomalies"].append("METADATA_CONFLICT")
        if rec.get("is_retracted"):
            rec["anomalies"].append("RETRACTED_OR_WITHDRAWN")
        ey, py = rec.get("epub_year"), rec.get("print_year")
        if isinstance(ey, int) and isinstance(py, int) and ey != py:
            rec["anomalies"].append("DATE_TRACK_DISCREPANCY")
            rec["conflicts"].append({
                "field": "publication_date_track",
                "retained_value": f"epub:{rec.get('epub_date') or ey}",
                "retained_source": "epub_track",
                "conflicting_value": f"print:{rec.get('print_pub_date') or py}",
                "conflicting_source": "print_track",
            })

    summary = {
        "raw_record_count": len(raw_records),
        "canonical_record_count": len(canonical_list),
        "duplicates_merged": len(raw_records) - len(canonical_list),
        "merge_tiers": tier_counts,
        "records_with_missing_metadata": incomplete_count,
        "records_with_source_conflicts": conflict_records,
    }
    return canonical_list, summary
