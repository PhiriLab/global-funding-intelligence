from __future__ import annotations

import argparse
import asyncio
from datetime import timedelta
from pathlib import Path

from .funding_models import OpportunityStatus
from .public_opportunity_feed import OpportunityLifecycle, PublicOpportunityFeed
from .resilient_multi_source import fetch_resilient_multi_source_public_feed
from .source_resilience import reconcile_last_known_good, require_publication_quorum


def current_open_feed(feed: PublicOpportunityFeed) -> PublicOpportunityFeed:
    """Project the source records to calls confirmed open in the current refresh."""
    now = feed.generated_at
    stale_sources = {item.source_id for item in feed.source_health if item.using_last_known_good}
    current = [
        item for item in feed.opportunities
        if item.source_id not in stale_sources
        and item.status in {OpportunityStatus.open, OpportunityStatus.rolling}
        and item.lifecycle in {OpportunityLifecycle.open, OpportunityLifecycle.closing_soon, OpportunityLifecycle.rolling}
        and (
            (item.closing_at is not None and item.closing_at.tzinfo is not None and item.closing_at > now)
            or (item.closing_at is None and item.funder_open_confirmed
                and item.source_checked_at.tzinfo is not None
                and now - timedelta(hours=36) <= item.source_checked_at <= now)
        )
        and (item.opening_at is None or (item.opening_at.tzinfo is not None and item.opening_at <= now))
    ]
    return feed.model_copy(update={"opportunities": current, "opportunity_count": len(current)})


async def generate_public_opportunity_file(
    output: str | Path,
    *,
    min_records: int = 1,
    min_sources: int = 2,
    page_size: int = 100,
    html_source_limit: int = 20,
) -> int:
    """Fetch, reconcile, quorum-check and atomically publish the public feed.

    Every upstream source is collected independently. Failed sources may reuse only
    their own bounded last-known-good records during internal reconciliation. The
    public projection excludes those records and uses only current open calls.
    """
    if min_records < 0:
        raise ValueError("min_records must be non-negative")
    if html_source_limit < 0:
        raise ValueError("html_source_limit must be non-negative")
    if min_sources < 1:
        raise ValueError("min_sources must be at least 1")

    destination = Path(output)
    previous: PublicOpportunityFeed | None = None
    if destination.exists():
        try:
            previous = PublicOpportunityFeed.model_validate_json(destination.read_text(encoding="utf-8"))
        except Exception:
            previous = None

    feed, source_results = await fetch_resilient_multi_source_public_feed(
        eu_page_size=page_size,
        html_source_limit=html_source_limit,
    )
    feed = reconcile_last_known_good(feed, previous)
    require_publication_quorum(feed, minimum_sources=min_sources)

    if feed.opportunity_count != len(feed.opportunities):
        raise ValueError("opportunity_count does not match published records")
    if feed.opportunity_count < min_records:
        raise ValueError(
            f"refusing to publish {feed.opportunity_count} records; "
            f"minimum safe threshold is {min_records}"
        )

    # A good collection can legitimately have no open calls. Keep the minimum
    # threshold on pre-filter records so upstream collection failure stays distinct.
    feed = current_open_feed(feed)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    temporary.write_text(feed.model_dump_json(indent=2, exclude_none=True) + "\n", encoding="utf-8")
    temporary.replace(destination)

    for result in source_results:
        print(
            f"{result.source_id}: discovered={result.discovered} "
            f"accepted={result.accepted} errors={len(result.errors)}"
        )
    return feed.opportunity_count


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Publish the current structured opportunity feed for GitHub Pages")
    parser.add_argument("--output", default="web/data/opportunities.json")
    parser.add_argument("--min-records", type=int, default=1)
    parser.add_argument("--min-sources", type=int, default=2)
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--html-source-limit", type=int, default=20)
    return parser


def main() -> int:
    args = _parser().parse_args()
    count = asyncio.run(
        generate_public_opportunity_file(
            args.output,
            min_records=args.min_records,
            min_sources=args.min_sources,
            page_size=args.page_size,
            html_source_limit=args.html_source_limit,
        )
    )
    print(f"Published {count} structured opportunities to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
