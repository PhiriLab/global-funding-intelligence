from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any
from urllib.parse import quote

import httpx

from observatory.funding_models import Opportunity, OpportunityStatus

EU_SEARCH_API = "https://api.tech.ec.europa.eu/search-api/prod/rest/search"
EU_PORTAL_BASE = "https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen"
_EU_IDENTIFIER = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_EDCTP3_MARKERS = ("edctp3", "edctp 3", "global health edctp")
MAX_JSON_BYTES = 2_000_000
BRUSSELS = ZoneInfo("Europe/Brussels")


@dataclass(frozen=True)
class EUFundingResult:
    raw: dict[str, Any]
    records: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...] = ()


def _flatten_search_result(item: dict[str, Any]) -> dict[str, Any]:
    """Flatten the EC search wrapper while preserving useful top-level provenance.

    Current SEDIA search results expose most topic fields inside ``metadata`` as
    single-item arrays. Older fixtures/variants may already be flat, so this is
    deliberately backward compatible.
    """
    source = item.get("_source") if isinstance(item.get("_source"), dict) else item
    metadata = source.get("metadata") if isinstance(source.get("metadata"), dict) else None
    if metadata is None:
        return source
    flattened = dict(metadata)
    for key in ("reference", "url", "content", "type"):
        if source.get(key) not in (None, "", [], {}):
            flattened.setdefault(key, source[key])
    return flattened


def _extract_records(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    candidates = (
        payload.get("results"), payload.get("result"), payload.get("items"),
        payload.get("documents"), payload.get("hits", {}).get("hits") if isinstance(payload.get("hits"), dict) else None,
    )
    for candidate in candidates:
        if isinstance(candidate, list):
            return tuple(_flatten_search_result(item) for item in candidate if isinstance(item, dict))
    return ()


def _first(record: dict[str, Any], *keys: str):
    for key in keys:
        value = record.get(key)
        if value not in (None, "", [], {}):
            if isinstance(value, list) and len(value) == 1:
                return value[0]
            return value
    return None


def _parse_api_date(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _eu_deadline(value: Any) -> tuple[date, datetime | None] | None:
    if not value:
        return None
    raw = str(value).strip()
    parsed = _parse_api_date(raw)
    if parsed is None:
        return None
    # SEDIA has emitted date-only fields as UTC midnight; a clock of 00:00
    # in this date field does not establish a reliable submission cutoff.
    if len(raw) == 10 or parsed.time() == datetime.min.time():
        return parsed.date(), None
    if not datetime.fromisoformat(raw.replace("Z", "+00:00")).tzinfo:
        # Explicit clock, but no source zone. Do not claim an exact instant.
        return parsed.date(), None
    return parsed.astimezone(BRUSSELS).date(), parsed


def is_edctp3_record(record: dict[str, Any]) -> bool:
    values = (
        _first(record, "identifier", "topicIdentifier", "callIdentifier", "id"),
        _first(record, "title", "topicTitle", "name", "content"),
        _first(record, "programme", "programmePeriod", "frameworkProgrammeDescription", "frameworkProgramme"),
        _first(record, "callTitle", "callIdentifier"),
    )
    haystack = " ".join(str(value) for value in values if value not in (None, "", [], {})).lower()
    return any(marker in haystack for marker in _EDCTP3_MARKERS)


def normalise_eu_record(record: dict[str, Any]) -> Opportunity:
    identifier = str(_first(record, "identifier", "topicIdentifier", "callIdentifier", "reference", "id") or "eu-topic")
    title = str(_first(record, "title", "topicTitle", "name", "content") or identifier)
    programme = _first(record, "frameworkProgrammeDescription", "frameworkProgramme", "programme", "programmePeriod")
    status_raw = str(_first(record, "statusDescription", "status", "callStatus") or "").lower()
    if status_raw.strip() in {"open", "open for submission", "open for submissions", "31094502"}:
        status = OpportunityStatus.open
    elif "forth" in status_raw or "upcoming" in status_raw or status_raw == "31094501":
        status = OpportunityStatus.upcoming
    elif "closed" in status_raw or status_raw == "31094503":
        status = OpportunityStatus.closed
    else:
        status = OpportunityStatus.unknown
    opening_at = _parse_api_date(_first(record, "openingDate", "startDate", "publicationDate"))
    deadlines = _first(record, "deadlineDate", "deadline", "closingDate")
    # For multiple stages, use the earliest deadline rather than implying that
    # a later stage is open to new applicants.
    values = deadlines if isinstance(deadlines, list) else [deadlines]
    stages = [parsed for value in values if (parsed := _eu_deadline(value))]
    closing_at = closing_date_only = None
    if stages:
        first_day = min(day for day, _ in stages)
        # A date-only stage on the earliest date can close before any exact
        # timestamps on that date; do not use a later time as its cutoff.
        first_day_cutoffs = [instant for day, instant in stages if day == first_day]
        if None in first_day_cutoffs:
            closing_date_only = first_day
        else:
            closing_at = min(first_day_cutoffs)
    ccm2_id = _first(record, "ccm2Id", "callccm2Id", "nid")
    authoritative_url = _first(record, "url")
    provenance = "Normalised deterministically from the European Commission Funding & Tenders public Search API. Eligibility remains unverified until explicit structured rules are available."
    if isinstance(authoritative_url, str) and authoritative_url.startswith("https://ec.europa.eu/"):
        primary_url = authoritative_url
    elif _EU_IDENTIFIER.match(identifier):
        primary_url = f"{EU_PORTAL_BASE}/opportunities/topic-details/{quote(identifier, safe='')}"
    else:
        primary_url = f"{EU_PORTAL_BASE}/opportunities/topic-search"
        provenance += " Topic identifier was not in the expected format; linked to portal search rather than a derived deep link."
    # EUCF round 8's official notice and EC ManagEnergy both specify 17:00
    # Brussels time; this exact portal row exposes that wall clock as UTC.
    # Scope the correction to this round, endpoint and known erroneous value.
    if (identifier.upper() == "LIFE-2025-CET-EUCF"
            and primary_url == f"{EU_PORTAL_BASE}/opportunities/competitive-calls-cs/48256791"
            and closing_at == datetime(2026, 12, 21, 17, tzinfo=timezone.utc)):
        closing_at = datetime(2026, 12, 21, 17, tzinfo=BRUSSELS).astimezone(timezone.utc)
        provenance += (" EUCF round 8 cutoff corrected to the funder's published Brussels time: "
                       "https://eucityfacility.eu/ongoing-call.")
    if ccm2_id:
        provenance += f" ccm2Id={ccm2_id}."
    return Opportunity(source_id="eu_funding_tenders", external_id=identifier, title=title, funder="European Commission", programme=str(programme) if programme is not None else None, primary_url=primary_url, status=status, funder_open_confirmed=status == OpportunityStatus.open and closing_date_only is not None, opening_at=opening_at, closing_at=closing_at, closing_date_only=closing_date_only, global_majority_access="unclear", source_checked_at=datetime.now(timezone.utc), provenance_note=provenance)


def normalise_edctp3_record(record: dict[str, Any]) -> Opportunity:
    opportunity = normalise_eu_record(record)
    note = (opportunity.provenance_note or "") + " Identified as Global Health EDCTP3 from authoritative EU programme metadata; call-specific applicant route remains unverified."
    return opportunity.model_copy(update={
        "source_id": "edctp3",
        "funder": "Global Health EDCTP3 Joint Undertaking",
        "provenance_note": note.strip(),
        "global_majority_access": "unclear",
    })


def normalise_eu_records(records: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> tuple[Opportunity, ...]:
    return tuple(normalise_edctp3_record(record) if is_edctp3_record(record) else normalise_eu_record(record) for record in records)


def normalise_edctp3_records(records: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> tuple[Opportunity, ...]:
    return tuple(normalise_edctp3_record(record) for record in records if is_edctp3_record(record))


async def _fetch_page(client: httpx.AsyncClient, params: dict, files: dict) -> dict[str, Any]:
    async with client.stream("POST", EU_SEARCH_API, params=params, files=files) as response:
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").lower()
        if "json" not in content_type:
            raise ValueError(f"expected JSON from EU Funding & Tenders API, got {content_type or 'unknown'}")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > MAX_JSON_BYTES:
                raise ValueError("EU Funding & Tenders API response exceeds maximum allowed size")
            body.extend(chunk)
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError("unexpected EU Funding & Tenders API response shape")
    return payload


async def fetch_eu_open_calls(*, timeout: float = 15.0, page_size: int = 100, max_pages: int = 24) -> EUFundingResult:
    query = {"bool": {"must": [
        {"terms": {"type": ["1", "2", "8"]}},
        {"terms": {"status": ["31094502"]}},
        {"term": {"programmePeriod": "2021 - 2027"}},
    ]}}
    size = max(1, min(page_size, 50))
    params = {"apiKey": "SEDIA", "text": "***", "pageSize": str(size), "pageNumber": "1"}
    files = {
        "query": ("blob", json.dumps(query, separators=(",", ":")), "application/json"),
        "languages": ("blob", json.dumps(["en"], separators=(",", ":")), "application/json"),
        "displayLanguage": (None, "en"),
    }
    headers = {
        "User-Agent": "PhiriLab-GFI/1.0 (+https://phirilab.github.io/global-funding-intelligence/)",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://ec.europa.eu",
        "Referer": "https://ec.europa.eu/info/funding-tenders/opportunities/portal/",
    }
    if not 1 <= max_pages <= 30:
        raise ValueError("EU page limit must be between 1 and 30")
    pages: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    warnings: list[str] = []
    async with httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=False) as client:
        for number in range(1, max_pages + 1):
            try:
                payload = await _fetch_page(client, {**params, "pageNumber": str(number)}, files)
            except (httpx.HTTPError, ValueError) as exc:
                if not pages:
                    raise
                warnings.append(f"EU search page {number} failed: {type(exc).__name__}")
                break
            if str(payload.get("pageNumber", number)) != str(number):
                warnings.append("EU search pagination returned an unexpected page")
                break
            pages.append(payload)
            additions = 0
            for record in _extract_records(payload):
                identifier = str(_first(record, "identifier", "topicIdentifier", "callIdentifier", "reference", "id") or "").upper()
                if not _EU_IDENTIFIER.fullmatch(identifier) or identifier in seen:
                    continue
                seen.add(identifier)
                records.append(record)
                additions += 1
            total = payload.get("totalResults")
            size_actual = payload.get("pageSize", size)
            if not isinstance(size_actual, int) or size_actual < 1:
                size_actual = size
            if isinstance(total, int):
                if number * size_actual >= total:
                    break
            elif len(payload["results"]) < size_actual:
                break
            if additions == 0:
                warnings.append("EU search pagination returned no new topic identifiers")
                break
        else:
            warnings.append("EU search reached the configured page limit")
    return EUFundingResult(raw=pages[0] if pages else {}, records=tuple(records), warnings=tuple(warnings))
