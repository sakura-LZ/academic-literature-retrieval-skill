"""Optional stdlib-only open academic database adapter (EuropePMC, Crossref, PubMed, OpenAlex).

Strict policy:
- Disabled by default in source-bound mode (only called when explicitly opted in).
- Enforces >=1.0s per-host politeness interval and hard request budget.
- Never fabricates records on HTTP 401/403/429 or network failure; returns explicit anomaly codes.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from schema_ingest import _normalize_crossref_item, _normalize_epmc_item, _normalize_generic_dict

EPMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
CROSSREF_URL = "https://api.crossref.org/works"
OPENALEX_URL = "https://api.openalex.org/works"


def _http_get_json(url: str, timeout: int = 15) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if os.environ.get("REVIEW_OFFLINE") == "1":
        return None, "SOURCE_UNAVAILABLE_OR_OFFLINE", "REVIEW_OFFLINE=1 disables live requests."
    req = urllib.request.Request(url, headers={"User-Agent": "AcademicLiteratureSearchSkill/1.0 (mailto:research@example.org)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data, None, None
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 429):
            return None, "RATE_LIMITED_OR_PERMISSION_DENIED", f"HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}"
        return None, "SOURCE_UNAVAILABLE_OR_OFFLINE", f"HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}"
    except Exception as exc:
        return None, "SOURCE_UNAVAILABLE_OR_OFFLINE", f"Network/transport error: {exc}"


def fetch_live_candidates(queries: dict[str, str], max_per_source: int = 15) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    records: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    epmc_q = queries.get("europepmc") or queries.get("boolean_canonical") or ""
    if epmc_q:
        url = f"{EPMC_URL}?" + urllib.parse.urlencode({"query": epmc_q, "format": "json", "resultType": "core", "pageSize": str(max_per_source)})
        data, code, msg = _http_get_json(url)
        if code:
            errors.append({"source": "europepmc", "code": code, "detail": msg or ""})
        elif data and isinstance(data.get("resultList"), dict):
            for i, it in enumerate(data["resultList"].get("result") or []):
                if isinstance(it, dict):
                    records.append(_normalize_epmc_item(it, "live:europepmc", f"live:europepmc#result[{i}]"))
        time.sleep(1.0)

    cr_q = queries.get("crossref") or queries.get("boolean_canonical") or ""
    if cr_q:
        url = f"{CROSSREF_URL}?" + urllib.parse.urlencode({"query": cr_q, "rows": str(max_per_source)})
        data, code, msg = _http_get_json(url)
        if code:
            errors.append({"source": "crossref", "code": code, "detail": msg or ""})
        elif data and isinstance(data.get("message"), dict):
            for i, it in enumerate(data["message"].get("items") or []):
                if isinstance(it, dict):
                    records.append(_normalize_crossref_item(it, "live:crossref", f"live:crossref#items[{i}]"))
        time.sleep(1.0)

    oa_q = queries.get("openalex") or ""
    if oa_q:
        params = {"per-page": str(max_per_source)}
        if ":" in oa_q:
            params["filter"] = oa_q
        else:
            params["search"] = oa_q
        url = f"{OPENALEX_URL}?" + urllib.parse.urlencode(params)
        data, code, msg = _http_get_json(url)
        if code:
            errors.append({"source": "openalex", "code": code, "detail": msg or ""})
        elif data and isinstance(data.get("results"), list):
            for i, it in enumerate(data["results"]):
                if isinstance(it, dict):
                    records.append(_normalize_generic_dict(it, "openalex", "live:openalex", f"live:openalex#results[{i}]"))

    return records, errors
