from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from .sources.eu_funding_tenders import fetch_eu_open_calls, normalise_eu_records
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
from .public_opportunity_feed import PublicOpportunityFeed, build_public_feed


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
                combined[opportunity.external_id.upper()] = opportunity
    # Retain source discovery counts, but report a failure/coverage problem when
    # Europe's bulk results contain only historical entries.
    opportunities = tuple(item for item in combined.values()
                          if item.status == OpportunityStatus.open
                          and (item.opening_at is None or item.opening_at <= generated_at)
                          and (item.closing_at > generated_at if item.closing_at else item.funder_open_confirmed))
    if not isinstance(api_result, BaseException) and api_result.records and not any(
        item.closing_at and item.closing_at > generated_at for item in bulk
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
