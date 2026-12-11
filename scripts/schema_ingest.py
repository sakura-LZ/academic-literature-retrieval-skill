"""Schema-agnostic source-bound ingestion for academic literature retrieval.

Discovers and normalizes heterogeneous local evidence bundles without external dependencies:
- case.json & task.md (constraints, research question, output_contract, incremental import state)
- Crossref JSON responses (message.items / message)
- EuropePMC JSON responses (resultList.result)
- PubMed JSON/XML (esummary / PubmedArticle)
- OpenAlex JSON (results / work object)
- Publisher / generic JSON, JSONL, CSV, TSV, BibTeX (.bib), RIS (.ris)
- Local scientific documents (.txt, .md, .pdf via pdftotext/pypdf/fitz when available)
- Retained reference graphs (edges, adjacency maps, or inline references/citations)

Strict zero-fabrication rule: missing fields stay None / empty and are never invented.
"""
from __future__ import annotations

import csv
import html
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(str(value))))
    return re.sub(r"\s+", " ", s).strip()


def normalize_doi(raw: Any) -> str:
    s = str(raw or "").strip()
    s = re.sub(r"^(?:https?://(?:dx\.|www\.)?doi\.org/|doi:\s*)", "", s, flags=re.I)
    return s.lower().rstrip(" .;,)>]")


def normalize_pmid(raw: Any) -> str:
    s = str(raw or "").strip()
    m = re.search(r"(?:pmid\s*[:=]?\s*|pubmed\.ncbi\.nlm\.nih\.gov/)?(\d{5,9})", s, flags=re.I)
    if re.fullmatch(r"\d+", s):
        return s
    return m.group(1) if m else ""


def normalize_pmcid(raw: Any) -> str:
    s = str(raw or "").strip()
    m = re.search(r"PMC(\d+)", s, flags=re.I)
    return f"PMC{m.group(1)}" if m else ""


def normalize_arxiv(raw: Any) -> str:
    s = str(raw or "").strip()
    m = re.search(r"(?:arxiv\s*[:/]|10\.48550/arxiv\.)([0-9]{4}\.[0-9]{4,5}(?:v\d+)?)", s, flags=re.I)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}(?:v\d+)?", s):
        return s.lower()
    return ""


def parse_year(raw: Any) -> int | None:
    if isinstance(raw, int):
        return raw if 1800 <= raw <= 2100 else None
    if isinstance(raw, list) and raw:
        return parse_year(raw[0])
    if isinstance(raw, dict):
        for k in ("date-parts", "year", "published", "issued"):
            if k in raw:
                y = parse_year(raw[k])
                if y:
                    return y
        return None
    s = str(raw or "")
    m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    return int(m.group(1)) if m else None


def parse_iso_date(raw: Any) -> str:
    """Parse heterogeneous date structures (Crossref date-parts, ISO strings, PubMed XML) into YYYY[-MM[-DD]]."""
    if raw is None:
        return ""
    if isinstance(raw, int):
        return str(raw) if 1800 <= raw <= 2100 else ""
    if isinstance(raw, dict):
        if "date-parts" in raw:
            return parse_iso_date(raw["date-parts"])
        if "date-time" in raw:
            return parse_iso_date(raw["date-time"])
        for k in ("date", "published", "issued", "year"):
            if k in raw:
                val = parse_iso_date(raw[k])
                if val:
                    return val
        return ""
    if isinstance(raw, list):
        if not raw:
            return ""
        if isinstance(raw[0], list):
            return parse_iso_date(raw[0])
        parts = []
        for x in raw[:3]:
            try:
                parts.append(int(x))
            except (TypeError, ValueError):
                break
        if parts and 1800 <= parts[0] <= 2100:
            if len(parts) >= 3 and 1 <= parts[1] <= 12 and 1 <= parts[2] <= 31:
                return f"{parts[0]:04d}-{parts[1]:02d}-{parts[2]:02d}"
            if len(parts) >= 2 and 1 <= parts[1] <= 12:
                return f"{parts[0]:04d}-{parts[1]:02d}"
            return f"{parts[0]:04d}"
        return parse_iso_date(raw[0])
    s = str(raw).strip()
    if not s:
        return ""
    m = re.search(r"\b(19\d{2}|20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"\b(19\d{2}|20\d{2})[-/](\d{1,2})\b", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"
    m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    return m.group(1) if m else ""


def _normalize_authors(raw: Any) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    if isinstance(raw, str):
        parts = re.split(r"\s*(?:;|\band\b|,)\s*", raw) if ";" in raw or " and " in raw.lower() else [raw]
        for p in parts:
            t = clean_text(p)
            if t:
                out.append(t)
        return out
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                t = clean_text(item)
                if t:
                    out.append(t)
            elif isinstance(item, dict):
                full = clean_text(item.get("fullName") or item.get("name") or item.get("display_name"))
                if not full:
                    given = clean_text(item.get("given") or item.get("firstName") or item.get("fore_name"))
                    family = clean_text(item.get("family") or item.get("lastName") or item.get("surname"))
                    full = f"{given} {family}".strip() if (given or family) else ""
                if not full and isinstance(item.get("author"), dict):
                    full = clean_text(item["author"].get("display_name") or item["author"].get("name"))
                if full:
                    out.append(full)
    return list(dict.fromkeys(out))


def _reconstruct_openalex_abstract(inv: Any) -> str:
    if not isinstance(inv, dict):
        return ""
    pos_words: list[tuple[int, str]] = []
    for word, positions in inv.items():
        if isinstance(positions, list):
            for pos in positions:
                if isinstance(pos, int):
                    pos_words.append((pos, str(word)))
    pos_words.sort(key=lambda x: x[0])
    return clean_text(" ".join(w for _, w in pos_words))


def _detect_source_type(path: Path, payload: Any = None) -> str:
    name = str(path).lower()
    if "crossref" in name:
        return "crossref"
    if "europepmc" in name or "epmc" in name:
        return "europepmc"
    if "pubmed" in name or "ncbi" in name:
        return "pubmed"
    if "openalex" in name:
        return "openalex"
    if "semantic" in name or "s2" in name:
        return "semanticscholar"
    if "publisher" in name or "springer" in name or "elsevier" in name or "nature" in name or "wiley" in name:
        return "publisher"
    if "reference" in name or "citation" in name or "graph" in name:
        return "reference_graph"
    if isinstance(payload, dict):
        if "message" in payload and isinstance(payload["message"], dict) and (
            "items" in payload["message"] or "DOI" in payload["message"]
        ):
            return "crossref"
        if "resultList" in payload:
            return "europepmc"
        if "results" in payload and isinstance(payload["results"], list):
            if payload["results"] and isinstance(payload["results"][0], dict) and "abstract_inverted_index" in payload["results"][0]:
                return "openalex"
    return "local_document"


def _extract_keywords(raw: Any) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    if isinstance(raw, str):
        out = [clean_text(x) for x in re.split(r"[;,|]", raw) if clean_text(x)]
    elif isinstance(raw, list):
        for x in raw:
            if isinstance(x, str):
                t = clean_text(x)
                if t:
                    out.append(t)
            elif isinstance(x, dict):
                t = clean_text(x.get("descriptorName") or x.get("display_name") or x.get("name") or x.get("keyword") or x.get("term"))
                if t:
                    out.append(t)
    elif isinstance(raw, dict):
        for k in ("keyword", "meshHeading", "terms"):
            if k in raw:
                out.extend(_extract_keywords(raw[k]))
    return list(dict.fromkeys(out))


def _make_record(
    *,
    source_type: str,
    source_file: str,
    record_locator: str,
    title: str = "",
    authors: list[str] | None = None,
    year: int | None = None,
    epub_date: str = "",
    print_pub_date: str = "",
    venue: str = "",
    doi: str = "",
    pmid: str = "",
    pmcid: str = "",
    arxiv_id: str = "",
    abstract: str = "",
    fulltext_snippet: str = "",
    keywords: list[str] | None = None,
    mesh_terms: list[str] | None = None,
    doc_type: str = "",
    language: str = "",
    url: str = "",
    is_retracted: bool = False,
    references: list[str] | None = None,
    cited_by: list[str] | None = None,
    citation_count: int | None = None,
    raw_id: str = "",
) -> dict[str, Any]:
    norm_epub = parse_iso_date(epub_date)
    norm_print = parse_iso_date(print_pub_date)
    epub_yr = parse_year(norm_epub) if norm_epub else None
    print_yr = parse_year(norm_print) if norm_print else None
    eff_year = year if year is not None else (print_yr or epub_yr)
    return {
        "raw_id": raw_id or record_locator,
        "title": clean_text(title),
        "authors": authors or [],
        "year": eff_year,
        "epub_date": norm_epub,
        "print_pub_date": norm_print,
        "epub_year": epub_yr,
        "print_year": print_yr,
        "venue": clean_text(venue),
        "doi": normalize_doi(doi),
        "pmid": normalize_pmid(pmid),
        "pmcid": normalize_pmcid(pmcid),
        "arxiv_id": normalize_arxiv(arxiv_id),
        "abstract": clean_text(abstract),
        "fulltext_snippet": clean_text(fulltext_snippet)[:4000],
        "keywords": list(dict.fromkeys([clean_text(k) for k in (keywords or []) if clean_text(k)])),
        "mesh_terms": list(dict.fromkeys([clean_text(m) for m in (mesh_terms or []) if clean_text(m)])),
        "doc_type": clean_text(doc_type).lower(),
        "language": clean_text(language).lower(),
        "url": clean_text(url),
        "is_retracted": bool(is_retracted),
        "references": [r for r in (references or []) if r],
        "cited_by": [c for c in (cited_by or []) if c],
        "citation_count": citation_count,
        "provenance": [
            {
                "source_type": source_type,
                "source_file": source_file,
                "record_locator": record_locator,
            }
        ],
    }


def _normalize_crossref_item(item: dict[str, Any], source_file: str, locator: str) -> dict[str, Any]:
    titles = item.get("title") or []
    title = titles[0] if isinstance(titles, list) and titles else str(titles or "")
    containers = item.get("container-title") or []
    venue = containers[0] if isinstance(containers, list) and containers else str(containers or "")
    epub_date = parse_iso_date(item.get("published-online") or item.get("epub"))
    print_pub_date = parse_iso_date(item.get("published-print"))
    year = (
        parse_year(print_pub_date)
        or parse_year(epub_date)
        or parse_year(item.get("issued"))
        or parse_year(item.get("created"))
    )
    refs = []
    for r in item.get("reference") or []:
        if isinstance(r, dict):
            ref_id = normalize_doi(r.get("DOI")) or clean_text(r.get("article-title") or r.get("unstructured"))
            if ref_id:
                refs.append(ref_id)
    update_to = item.get("update-to") or []
    retracted = any(
        "retract" in str(u.get("type", "")).lower() or "retract" in str(u.get("label", "")).lower()
        for u in update_to
        if isinstance(u, dict)
    ) or ("retracted" in title.lower())
    return _make_record(
        source_type="crossref",
        source_file=source_file,
        record_locator=locator,
        title=title,
        authors=_normalize_authors(item.get("author")),
        year=year,
        epub_date=epub_date,
        print_pub_date=print_pub_date,
        venue=venue,
        doi=item.get("DOI", ""),
        abstract=item.get("abstract", ""),
        keywords=_extract_keywords(item.get("subject")),
        doc_type=item.get("type", ""),
        language=item.get("language", ""),
        url=item.get("URL", ""),
        is_retracted=retracted,
        references=refs,
        citation_count=item.get("is-referenced-by-count") if isinstance(item.get("is-referenced-by-count"), int) else None,
        raw_id=normalize_doi(item.get("DOI", "")) or locator,
    )


def _normalize_epmc_item(item: dict[str, Any], source_file: str, locator: str) -> dict[str, Any]:
    authors = _normalize_authors((item.get("authorList") or {}).get("author") or item.get("authorString"))
    mesh = _extract_keywords((item.get("meshHeadingList") or {}).get("meshHeading"))
    kws = _extract_keywords((item.get("keywordList") or {}).get("keyword"))
    pub_types = (item.get("pubTypeList") or {}).get("pubType") or item.get("pubType") or ""
    if isinstance(pub_types, list):
        doc_type = ", ".join(str(x) for x in pub_types)
    else:
        doc_type = str(pub_types)
    retracted = "retract" in doc_type.lower() or "retracted" in str(item.get("title", "")).lower()
    return _make_record(
        source_type="europepmc",
        source_file=source_file,
        record_locator=locator,
        title=item.get("title", ""),
        authors=authors,
        year=parse_year(item.get("pubYear") or item.get("firstPublicationDate")),
        epub_date=parse_iso_date(item.get("electronicPublicationDate") or item.get("firstPublicationDate")),
        print_pub_date=parse_iso_date((item.get("journalInfo") or {}).get("printPublicationDate") or item.get("pubYear")),
        venue=item.get("journalTitle") or (item.get("journalInfo") or {}).get("journal", {}).get("title", ""),
        doi=item.get("doi", ""),
        pmid=item.get("pmid", ""),
        pmcid=item.get("pmcid", ""),
        abstract=item.get("abstractText", ""),
        keywords=kws,
        mesh_terms=mesh,
        doc_type=doc_type,
        language=item.get("language", ""),
        url=f"https://europepmc.org/article/MED/{item['pmid']}" if item.get("pmid") else "",
        is_retracted=retracted,
        citation_count=item.get("citedByCount") if isinstance(item.get("citedByCount"), int) else None,
        raw_id=str(item.get("id") or item.get("pmid") or item.get("doi") or locator),
    )


def _normalize_generic_dict(item: dict[str, Any], source_type: str, source_file: str, locator: str) -> dict[str, Any]:
    title = item.get("title") or item.get("display_name") or item.get("paper_title") or item.get("article_title") or ""
    if isinstance(title, list):
        title = title[0] if title else ""
    abstract = item.get("abstract") or item.get("abstractText") or item.get("summary") or ""
    if not abstract and "abstract_inverted_index" in item:
        abstract = _reconstruct_openalex_abstract(item.get("abstract_inverted_index"))
    venue = (
        item.get("venue")
        or item.get("journal")
        or item.get("journalTitle")
        or item.get("container-title")
        or ((item.get("primary_location") or {}).get("source") or {}).get("display_name", "")
    )
    if isinstance(venue, list):
        venue = venue[0] if venue else ""
    authors = _normalize_authors(item.get("authors") or item.get("author") or item.get("authorships"))
    epub_date = parse_iso_date(
        item.get("epub_date")
        or item.get("published_online")
        or item.get("published-online")
        or item.get("online_date")
        or item.get("electronic_date")
        or item.get("firstPublicationDate")
    )
    print_pub_date = parse_iso_date(
        item.get("print_pub_date")
        or item.get("published_print")
        or item.get("published-print")
        or item.get("print_date")
        or item.get("issue_date")
    )
    year = parse_year(
        item.get("year")
        or item.get("pubYear")
        or item.get("publication_year")
        or print_pub_date
        or epub_date
        or item.get("date")
        or item.get("published")
    )
    refs = []
    for r in item.get("references") or item.get("referenced_works") or []:
        if isinstance(r, str):
            refs.append(normalize_doi(r) or r.strip())
        elif isinstance(r, dict):
            rid = normalize_doi(r.get("doi") or r.get("DOI")) or str(r.get("id") or r.get("pmid") or r.get("title") or "").strip()
            if rid:
                refs.append(rid)
    cited = []
    for c in item.get("cited_by") or item.get("citations") or []:
        if isinstance(c, str):
            cited.append(normalize_doi(c) or c.strip())
        elif isinstance(c, dict):
            cid = normalize_doi(c.get("doi") or c.get("DOI")) or str(c.get("id") or c.get("pmid") or "").strip()
            if cid:
                cited.append(cid)
    ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
    retracted = bool(item.get("is_retracted") or item.get("retracted")) or ("retracted" in str(title).lower())
    return _make_record(
        source_type=str(item.get("source") or item.get("source_type") or source_type).lower(),
        source_file=source_file,
        record_locator=locator,
        title=str(title),
        authors=authors,
        year=year,
        epub_date=epub_date,
        print_pub_date=print_pub_date,
        venue=str(venue or ""),
        doi=item.get("doi") or item.get("DOI") or ids.get("doi", ""),
        pmid=item.get("pmid") or item.get("PMID") or ids.get("pmid", ""),
        pmcid=item.get("pmcid") or item.get("PMCID") or ids.get("pmcid", ""),
        arxiv_id=item.get("arxiv_id") or item.get("arxiv") or ids.get("arxiv", ""),
        abstract=str(abstract or ""),
        fulltext_snippet=str(item.get("fulltext") or item.get("text") or item.get("body") or ""),
        keywords=_extract_keywords(item.get("keywords") or item.get("concepts") or item.get("topics") or item.get("subject")),
        mesh_terms=_extract_keywords(item.get("mesh_terms") or item.get("mesh") or item.get("MeSH")),
        doc_type=str(item.get("doc_type") or item.get("type") or item.get("publication_type") or ""),
        language=str(item.get("language") or ""),
        url=str(item.get("url") or item.get("URL") or ""),
        is_retracted=retracted,
        references=refs,
        cited_by=cited,
        citation_count=item.get("citation_count") if isinstance(item.get("citation_count"), int) else (
            item.get("cited_by_count") if isinstance(item.get("cited_by_count"), int) else None
        ),
        raw_id=str(item.get("doc_id") or item.get("paper_id") or item.get("id") or item.get("doi") or locator),
    )


def _extract_pdf_text(path: Path) -> str:
    if shutil.which("pdftotext"):
        try:
            res = subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True, timeout=20)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout
        except Exception:
            pass
    for mod_name in ("pypdf", "PyPDF2", "fitz"):
        try:
            mod = __import__(mod_name)
            if mod_name == "fitz":
                doc = mod.open(str(path))
                return "\n".join(page.get_text() for page in doc[:5])
            reader = mod.PdfReader(str(path))
            return "\n".join((p.extract_text() or "") for p in reader.pages[:5])
        except Exception:
            continue
    return ""


def _parse_text_document(path: Path, rel_path: str) -> dict[str, Any] | None:
    text = _extract_pdf_text(path) if path.suffix.lower() == ".pdf" else path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        return None
    lines = [clean_text(ln) for ln in text.splitlines() if clean_text(ln)]
    title = lines[0].lstrip("# ") if lines else path.stem
    doi_m = re.search(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b", text)
    pmid_m = re.search(r"\bPMID\s*[:=]?\s*(\d{5,9})\b", text, flags=re.I)
    year_m = re.search(r"\b(19\d{2}|20\d{2})\b", text[:1500])
    abs_m = re.search(r"(?is)\babstract\b[:\s]*(.{40,1800}?)(?:\n\s*(?:keywords?|introduction|1\.)|\Z)", text)
    return _make_record(
        source_type="local_document",
        source_file=rel_path,
        record_locator=f"{rel_path}#document",
        title=title[:300],
        year=int(year_m.group(1)) if year_m else None,
        doi=doi_m.group(1) if doi_m else "",
        pmid=pmid_m.group(1) if pmid_m else "",
        abstract=abs_m.group(1) if abs_m else "",
        fulltext_snippet=text[:4000],
        raw_id=path.stem,
    )


def _parse_bibtex(text: str, rel_path: str) -> list[dict[str, Any]]:
    records = []
    entries = re.split(r"(?=@\w+\s*\{)", text)
    for idx, entry in enumerate(entries):
        m = re.match(r"@(\w+)\s*\{\s*([^,]+),", entry.strip())
        if not m:
            continue
        doc_type, citekey = m.group(1).lower(), m.group(2).strip()
        fields = dict(re.findall(r"(\w+)\s*=\s*[{\"]([^}\n\"]+)[}\"]", entry))
        fields = {k.lower(): clean_text(v) for k, v in fields.items()}
        records.append(_make_record(
            source_type="local_document",
            source_file=rel_path,
            record_locator=f"{rel_path}#@{citekey}",
            title=fields.get("title", ""),
            authors=_normalize_authors(fields.get("author", "")),
            year=parse_year(fields.get("year")),
            venue=fields.get("journal") or fields.get("booktitle", ""),
            doi=fields.get("doi", ""),
            abstract=fields.get("abstract", ""),
            keywords=_extract_keywords(fields.get("keywords", "")),
            doc_type=doc_type,
            url=fields.get("url", ""),
            raw_id=citekey,
        ))
    return records


def _parse_ris(text: str, rel_path: str) -> list[dict[str, Any]]:
    records = []
    cur: dict[str, list[str]] = {}
    idx = 0
    for line in text.splitlines():
        m = re.match(r"^([A-Z0-9]{2})\s{2}-\s?(.*)$", line)
        if not m:
            continue
        tag, val = m.group(1), clean_text(m.group(2))
        if tag == "ER":
            if cur:
                idx += 1
                records.append(_make_record(
                    source_type="local_document",
                    source_file=rel_path,
                    record_locator=f"{rel_path}#ris:{idx}",
                    title=(cur.get("TI") or cur.get("T1") or [""])[0],
                    authors=cur.get("AU") or cur.get("A1") or [],
                    year=parse_year((cur.get("PY") or cur.get("Y1") or [""])[0]),
                    venue=(cur.get("JO") or cur.get("JF") or cur.get("T2") or [""])[0],
                    doi=(cur.get("DO") or [""])[0],
                    abstract=" ".join(cur.get("AB") or cur.get("N2") or []),
                    keywords=cur.get("KW") or [],
                    doc_type=(cur.get("TY") or [""])[0],
                    url=(cur.get("UR") or [""])[0],
                    raw_id=f"ris_{idx}",
                ))
                cur = {}
        else:
            cur.setdefault(tag, []).append(val)
    return records


def _extract_graph_edges(payload: Any, rel_path: str) -> list[dict[str, str]]:
    edges: list[dict[str, str]] = []
    if isinstance(payload, dict):
        raw_edges = payload.get("edges") or payload.get("links") or payload.get("reference_edges") or payload.get("citations")
        if isinstance(raw_edges, list):
            for e in raw_edges:
                if isinstance(e, dict):
                    src = str(e.get("source") or e.get("from") or e.get("citing") or "").strip()
                    dst = str(e.get("target") or e.get("to") or e.get("cited") or "").strip()
                    if src and dst:
                        edges.append({"source": normalize_doi(src) or src, "target": normalize_doi(dst) or dst, "origin": rel_path})
        adj = payload.get("adjacency") or payload.get("reference_graph")
        if isinstance(adj, dict):
            for src, targets in adj.items():
                if isinstance(targets, list):
                    for dst in targets:
                        if isinstance(dst, str) and dst.strip():
                            edges.append({"source": normalize_doi(src) or src, "target": normalize_doi(dst) or dst.strip(), "origin": rel_path})
    return edges


def _parse_json_payload(payload: Any, path: Path, rel_path: str) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, Any]]:
    records: list[dict[str, Any]] = []
    edges = _extract_graph_edges(payload, rel_path)
    import_state: dict[str, Any] = {}
    src_type = _detect_source_type(path, payload)

    if isinstance(payload, dict):
        for k in ("incremental_import", "import_state", "import_status", "pending_imports", "source_boundary"):
            if k in payload:
                import_state[k] = payload[k]

        if src_type == "crossref" and isinstance(payload.get("message"), dict):
            msg = payload["message"]
            if isinstance(msg.get("items"), list):
                for i, it in enumerate(msg["items"]):
                    if isinstance(it, dict):
                        records.append(_normalize_crossref_item(it, rel_path, f"{rel_path}#message.items[{i}]"))
            elif "DOI" in msg or "title" in msg:
                records.append(_normalize_crossref_item(msg, rel_path, f"{rel_path}#message"))
            return records, edges, import_state

        if src_type == "europepmc" and isinstance(payload.get("resultList"), dict):
            res = payload["resultList"].get("result") or []
            for i, it in enumerate(res):
                if isinstance(it, dict):
                    records.append(_normalize_epmc_item(it, rel_path, f"{rel_path}#resultList.result[{i}]"))
            return records, edges, import_state

        for list_key in ("records", "documents", "papers", "articles", "results", "items", "nodes", "works", "candidates"):
            val = payload.get(list_key)
            if isinstance(val, list) and val and isinstance(val[0], dict):
                for i, it in enumerate(val):
                    if isinstance(it, dict) and any(k in it for k in ("title", "DOI", "doi", "pmid", "display_name", "abstract")):
                        records.append(_normalize_generic_dict(it, src_type, rel_path, f"{rel_path}#{list_key}[{i}]"))
                if records:
                    return records, edges, import_state

        if any(k in payload for k in ("title", "DOI", "doi", "pmid", "abstractText")) and "case_id" not in payload:
            records.append(_normalize_generic_dict(payload, src_type, rel_path, f"{rel_path}#root"))
    elif isinstance(payload, list):
        for i, it in enumerate(payload):
            if isinstance(it, dict) and any(k in it for k in ("title", "DOI", "doi", "pmid", "display_name", "abstract")):
                records.append(_normalize_generic_dict(it, src_type, rel_path, f"{rel_path}[{i}]"))
    return records, edges, import_state


def ingest_input_directory(input_dir: str | Path) -> dict[str, Any]:
    root = Path(input_dir).resolve()
    case_data: dict[str, Any] = {}
    task_text = ""
    records: list[dict[str, Any]] = []
    graph_edges: list[dict[str, str]] = []
    import_states: list[dict[str, Any]] = []
    scanned_files: list[str] = []
    ingest_warnings: list[str] = []

    case_path = root / "case.json"
    if case_path.is_file():
        try:
            case_data = json.loads(case_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            ingest_warnings.append(f"Failed to parse case.json: {exc}")

    task_path = root / "task.md"
    if task_path.is_file():
        task_text = task_path.read_text(encoding="utf-8", errors="replace")

    if case_data:
        c_recs, c_edges, c_imp = _parse_json_payload(case_data, case_path, "case.json")
        records.extend(c_recs)
        graph_edges.extend(c_edges)
        if c_imp:
            import_states.append({"file": "case.json", "state": c_imp})

    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in ("case.json", "task.md") or path.name.startswith("."):
            continue
        scanned_files.append(rel)
        suf = path.suffix.lower()
        try:
            if suf == ".json":
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                r, e, imp = _parse_json_payload(payload, path, rel)
                records.extend(r)
                graph_edges.extend(e)
                if imp:
                    import_states.append({"file": rel, "state": imp})
            elif suf == ".jsonl":
                for idx, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(_normalize_generic_dict(obj, _detect_source_type(path, obj), rel, f"{rel}:L{idx}"))
            elif suf in (".csv", ".tsv"):
                delim = "\t" if suf == ".tsv" else ","
                with path.open("r", encoding="utf-8-sig", newline="") as f:
                    for idx, row in enumerate(csv.DictReader(f, delimiter=delim), 1):
                        if any(row.values()):
                            records.append(_normalize_generic_dict(row, _detect_source_type(path), rel, f"{rel}:row{idx}"))
            elif suf == ".bib":
                records.extend(_parse_bibtex(path.read_text(encoding="utf-8", errors="replace"), rel))
            elif suf == ".ris":
                records.extend(_parse_ris(path.read_text(encoding="utf-8", errors="replace"), rel))
            elif suf in (".txt", ".md", ".pdf"):
                doc_rec = _parse_text_document(path, rel)
                if doc_rec:
                    records.append(doc_rec)
            elif suf == ".xml":
                root_el = ET.fromstring(path.read_text(encoding="utf-8", errors="replace"))
                for idx, art in enumerate(root_el.findall(".//PubmedArticle"), 1):
                    title = "".join(art.findtext(".//ArticleTitle") or "")
                    pmid = (art.findtext(".//PMID") or "").strip()
                    pub_y = art.findtext(".//PubDate/Year") or ""
                    pub_m = art.findtext(".//PubDate/Month") or ""
                    pub_d = art.findtext(".//PubDate/Day") or ""
                    print_pub_date = parse_iso_date("-".join(x for x in (pub_y, pub_m, pub_d) if x) or art.findtext(".//PubDate/MedlineDate"))
                    epub_el = art.find(".//ArticleDate[@DateType='Electronic']")
                    epub_date = ""
                    if epub_el is not None:
                        epub_date = parse_iso_date("-".join(x for x in (epub_el.findtext("Year") or "", epub_el.findtext("Month") or "", epub_el.findtext("Day") or "") if x))
                    year = parse_year(print_pub_date or epub_date or art.findtext(".//PubDate/MedlineDate"))
                    journal = art.findtext(".//Journal/Title") or ""
                    abstract = " ".join(clean_text("".join(el.itertext())) for el in art.findall(".//AbstractText"))
                    doi = ""
                    for aid in art.findall(".//ArticleId"):
                        if (aid.attrib.get("IdType") or "").lower() == "doi":
                            doi = (aid.text or "").strip()
                    mesh = [clean_text(m.text) for m in art.findall(".//MeshHeading/DescriptorName") if m.text]
                    records.append(_make_record(
                        source_type="pubmed",
                        source_file=rel,
                        record_locator=f"{rel}#PubmedArticle[{idx}]",
                        title=title,
                        year=year,
                        epub_date=epub_date,
                        print_pub_date=print_pub_date,
                        venue=journal,
                        doi=doi,
                        pmid=pmid,
                        abstract=abstract,
                        mesh_terms=mesh,
                        raw_id=pmid or f"xml_{idx}",
                    ))
        except Exception as exc:
            ingest_warnings.append(f"Skipped/partial parse for {rel}: {exc}")

    return {
        "input_dir": str(root),
        "case": case_data,
        "task_md": task_text,
        "records": records,
        "graph_edges": graph_edges,
        "import_states": import_states,
        "scanned_files": scanned_files,
        "ingest_warnings": ingest_warnings,
    }
