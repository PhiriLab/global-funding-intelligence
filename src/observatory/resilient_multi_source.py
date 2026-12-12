from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from .sources.eu_funding_tenders import BRUSSELS, fetch_eu_open_calls, normalise_eu_records
from .sources.hadea_funding import collect_hadea_calls
from .funding_models import Opportunity, OpportunityStatus
from .multi_source_public_feed import (
    SourceCollectionResult,
    collect_fogarty,
    collect_grand_challenges_canada_watch,
    collect_idrc,
    collect_nihr,
    collect_nhmrc_mrff,
    collect_science_for_africa,
    collect_ukri,
    collect_wellcome,
    source_health_from_collection,
)
from .public_opportunity_feed import PublicOpportunityFeed, build_public_feed, date_only_deadline_is_current


def _merge_eu_call(bulk: Opportunity | None, hadea: Opportunity, errors: list[str]) -> Opportunity:
    if bulk is None:
        return hadea
    non_open = {OpportunityStatus.closed, OpportunityStatus.upcoming, OpportunityStatus.forecast}
    if hadea.status in non_open:
        return hadea
    if bulk.status in non_open:
        errors.append(f"EU and HaDEA status conflict: {hadea.external_id}; not shown as open.")
        return bulk
    if hadea.closing_at is not None and bulk.closing_at is not None and hadea.closing_at != bulk.closing_at:
        errors.append(f"EU and HaDEA exact cutoffs disagree: {hadea.external_id}.")
        return hadea.model_copy(update={
            "closing_at": min(hadea.closing_at, bulk.closing_at),
            "provenance_note": "Official HaDEA detail and EU Search API disagree; earlier published cutoff shown. Confirm at funder.",
        })
    if hadea.closing_at is not None:
        return hadea
    if bulk.closing_at is not None:
        bulk_day = bulk.closing_at.astimezone(BRUSSELS).date()
        if hadea.closing_date_only is None or hadea.closing_date_only == bulk_day:
            return hadea.model_copy(update={
                "closing_at": bulk.closing_at, "closing_date_only": None,
                "provenance_note": "HaDEA status corroborated by the EU Search API's exact cutoff; verify at funder.",
            })
        errors.append(f"EU and HaDEA closing dates disagree: {hadea.external_id}; not shown as open.")
        return hadea.model_copy(update={"status": OpportunityStatus.unknown, "funder_open_confirmed": False})
    if hadea.closing_date_only and bulk.closing_date_only and hadea.closing_date_only != bulk.closing_date_only:
        errors.append(f"EU and HaDEA closing dates disagree: {hadea.external_id}; not shown as open.")
        return hadea.model_copy(update={"status": OpportunityStatus.unknown, "funder_open_confirmed": False})
    if hadea.closing_date_only is None and bulk.closing_date_only is not None:
        return hadea.model_copy(update={
            "closing_date_only": bulk.closing_date_only,
            "provenance_note": "HaDEA status and EU Search API calendar deadline; cutoff time not verified.",
        })
    return hadea


def _eu_deadline_is_current(item: Opportunity, now: datetime) -> bool:
    if item.closing_at is not None:
        return item.closing_at > now
    if item.closing_date_only is not None:
        return date_only_deadline_is_current(item, now)
    return item.funder_open_confirmed


async def collect_eu(*, generated_at: datetime, page_size: int = 100) -> SourceCollectionResult:
    api_result, hadea_result = await asyncio.gather(
        fetch_eu_open_calls(page_size=page_size), collect_hadea_calls(), return_exceptions=True,
    )
    errors: list[str] = []
    combined: dict[str, Opportunity] = {}
    bulk: tuple[Opportunity, ...] = ()
    if isinstance(api_result, BaseException):
        errors.append(f"EU search unavailable: {type(api_result).__name__}")
    else:
        errors.extend(api_result.warnings)
        bulk = normalise_eu_records(api_result.records)
        for opportunity in bulk:
            if opportunity.external_id:
                combined[opportunity.external_id.upper()] = opportunity
    if isinstance(hadea_result, BaseException):
        errors.append(f"HaDEA calls unavailable: {type(hadea_result).__name__}")
    else:
        records, notes = hadea_result
        errors.extend(notes)
        for opportunity in records:
            if opportunity.external_id:
                key = opportunity.external_id.upper()
                combined[key] = _merge_eu_call(combined.get(key), opportunity, errors)
    # Retain source discovery counts, but report a failure/coverage problem when
    # Europe's bulk results contain only historical entries.
    opportunities = tuple(item for item in combined.values()
                          if item.status == OpportunityStatus.open
                          and (item.opening_at is None or item.opening_at <= generated_at)
                          and _eu_deadline_is_current(item, generated_at))
    if not isinstance(api_result, BaseException) and api_result.records and not any(
        (item.closing_at or item.closing_date_only) and _eu_deadline_is_current(item, generated_at) for item in bulk
    ):
        errors.append("EU bulk search returned no future deadlines; HaDEA coverage is health and digital only.")
    return SourceCollectionResult(
        "eu_funding_tenders", opportunities, len(combined), len(opportunities), tuple(errors),
    )


async def fetch_resilient_multi_source_public_feed(
    *,
    generated_at: datetime | None = None,
    eu_page_size: int = 100,
    html_source_limit: int = 20,
) -> tuple[PublicOpportunityFeed, tuple[SourceCollectionResult, ...]]:
    collection_started_at = generated_at or datetime.now(timezone.utc)
    results = await asyncio.gather(
        collect_eu(generated_at=collection_started_at, page_size=eu_page_size),
        collect_ukri(limit=html_source_limit),
        collect_nihr(limit=html_source_limit),
        collect_wellcome(limit=html_source_limit),
        collect_science_for_africa(limit=html_source_limit),
        collect_idrc(limit=html_source_limit),
        collect_grand_challenges_canada_watch(),
        collect_fogarty(limit=html_source_limit),
        collect_nhmrc_mrff(),
    )
    generated_at = generated_at or datetime.now(timezone.utc)
    combined: list[Opportunity] = []
    for result in results:
        combined.extend(result.opportunities)
    source_health = [source_health_from_collection(result, checked_at=generated_at) for result in results]
    return build_public_feed(combined, generated_at=generated_at, source_health=source_health), tuple(results)
