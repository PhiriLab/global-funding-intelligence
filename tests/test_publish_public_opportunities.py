import asyncio
import json
from datetime import datetime, timezone

import pytest

import observatory.publish_public_opportunities as publisher
from observatory.funding_models import Opportunity, OpportunityStatus
from observatory.multi_source_public_feed import SourceCollectionResult
from observatory.public_funding_export import SourceState
from observatory.public_opportunity_feed import PublicSourceHealth, SourceHealthState, build_public_feed


NOW = datetime(2026, 8, 23, 1, 0, tzinfo=timezone.utc)


def opportunity(source_id: str, external_id: str, title: str) -> Opportunity:
    return Opportunity(
        source_id=source_id,
        external_id=external_id,
        title=title,
        funder="Test Funder",
        primary_url=f"https://example.org/{source_id}/{external_id}",
        status=OpportunityStatus.open,
        closing_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
        source_checked_at=NOW,
    )


def health(source_id: str, state: SourceHealthState) -> PublicSourceHealth:
    return PublicSourceHealth(
        source_id=source_id,
        source_state=SourceState.structured_beta,
        health=state,
        checked_at=NOW,
        discovered=1,
        accepted=1 if state != SourceHealthState.unavailable else 0,
    )


def test_valid_multi_source_feed_is_published_atomically(tmp_path, monkeypatch):
    target = tmp_path / "opportunities.json"
    target.write_text('{"old":true}\n', encoding="utf-8")
    feed = build_public_feed(
        [
            opportunity("eu_funding_tenders", "EU-1", "EU call"),
            opportunity("ukri_funding_finder", "UKRI-1", "UKRI call"),
        ],
        generated_at=NOW,
        source_health=[
            health("eu_funding_tenders", SourceHealthState.healthy),
            health("ukri_funding_finder", SourceHealthState.healthy),
        ],
    )
    results = (
        SourceCollectionResult("eu_funding_tenders", (), 1, 1),
        SourceCollectionResult("ukri_funding_finder", (), 1, 1),
    )

    async def fake_fetch(**kwargs):
        assert kwargs["eu_page_size"] == 100
        assert kwargs["html_source_limit"] == 20
        return feed, results

    monkeypatch.setattr(publisher, "fetch_resilient_multi_source_public_feed", fake_fetch)
    count = asyncio.run(publisher.generate_public_opportunity_file(target, min_records=1, min_sources=2))

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert count == 2
    assert payload["opportunity_count"] == 2
    assert {item["source_id"] for item in payload["opportunities"]} == {"eu_funding_tenders", "ukri_funding_finder"}
    assert not (tmp_path / ".opportunities.json.tmp").exists()


def test_zero_record_refresh_fails_closed_and_preserves_previous_file(tmp_path, monkeypatch):
    target = tmp_path / "opportunities.json"
    original = '{"schema_version":1,"sentinel":"last-good"}\n'
    target.write_text(original, encoding="utf-8")
    feed = build_public_feed(
        [],
        generated_at=NOW,
        source_health=[
            health("eu_funding_tenders", SourceHealthState.empty),
            health("ukri_funding_finder", SourceHealthState.empty),
        ],
    )

    async def fake_fetch(**kwargs):
        return feed, ()

    monkeypatch.setattr(publisher, "fetch_resilient_multi_source_public_feed", fake_fetch)
    with pytest.raises(ValueError, match="refusing to publish 0 records"):
        asyncio.run(publisher.generate_public_opportunity_file(target, min_records=1, min_sources=2))

    assert target.read_text(encoding="utf-8") == original


def test_quorum_failure_preserves_previous_file(tmp_path, monkeypatch):
    target = tmp_path / "opportunities.json"
    original = "last-good\n"
    target.write_text(original, encoding="utf-8")
    feed = build_public_feed(
        [opportunity("ukri_funding_finder", "UK-1", "UKRI")],
        generated_at=NOW,
        source_health=[
            health("eu_funding_tenders", SourceHealthState.unavailable),
            health("ukri_funding_finder", SourceHealthState.healthy),
        ],
    )

    async def fake_fetch(**kwargs):
        return feed, ()

    monkeypatch.setattr(publisher, "fetch_resilient_multi_source_public_feed", fake_fetch)
    with pytest.raises(ValueError, match="publication quorum not met"):
        asyncio.run(publisher.generate_public_opportunity_file(target, min_sources=2))

    assert target.read_text(encoding="utf-8") == original


def test_public_projection_keeps_only_verified_current_open_statuses():
    from datetime import timedelta
    good = opportunity("ukri_funding_finder", "current", "Open call")
    fresh = build_public_feed([
        good,
        good.model_copy(update={"external_id": "empty", "closing_at": None}),
        good.model_copy(update={"external_id": "expires-now", "closing_at": NOW}),
        good.model_copy(update={"external_id": "expired", "closing_at": NOW - timedelta(days=1)}),
        good.model_copy(update={"external_id": "upcoming", "opening_at": NOW + timedelta(days=1)}),
        good.model_copy(update={"external_id": "unknown", "status": OpportunityStatus.unknown}),
        good.model_copy(update={"external_id": "rolling", "status": OpportunityStatus.rolling}),
        good.model_copy(update={"external_id": "closed", "status": OpportunityStatus.closed}),
        good.model_copy(update={"source_id": "eu_funding_tenders", "external_id": "cached"}),
    ], generated_at=NOW, source_health=[
        health("eu_funding_tenders", SourceHealthState.partial).model_copy(update={"using_last_known_good": True}),
    ])
    result = publisher.current_open_feed(fresh)
    assert [item.external_id for item in result.opportunities] == ["current", "rolling"]
    assert result.opportunity_count == 2
    assert fresh.opportunity_count == 9
    assert result.source_health == fresh.source_health


def test_successful_refresh_with_no_current_calls_publishes_empty(tmp_path, monkeypatch):
    old = opportunity("ukri_funding_finder", "old", "Expired").model_copy(
        update={"closing_at": datetime(2026, 8, 1, tzinfo=timezone.utc)})
    good_collection = build_public_feed([old], generated_at=NOW, source_health=[
        health("ukri_funding_finder", SourceHealthState.healthy),
        health("eu_funding_tenders", SourceHealthState.healthy),
    ])
    async def fake_fetch(**kwargs):
        return good_collection, ()
    monkeypatch.setattr(publisher, "fetch_resilient_multi_source_public_feed", fake_fetch)
    target = tmp_path / "opportunities.json"
    assert asyncio.run(publisher.generate_public_opportunity_file(target)) == 0
    payload = json.loads(target.read_text())
    assert payload["opportunity_count"] == 0 and payload["opportunities"] == []


def test_open_status_is_independent_of_evidence_and_undated_requires_funder_confirmation():
    from datetime import timedelta
    call = opportunity("ukri_funding_finder", "open-with-missing-details", "Open call")
    confirmed = call.model_copy(update={
        "source_id": "nihr_funding", "closing_at": None, "funder_open_confirmed": True,
        "external_id": "open-no-deadline",
    })
    pending = build_public_feed([
        call,
        confirmed,
        confirmed.model_copy(update={"external_id": "rolling", "status": OpportunityStatus.rolling}),
        confirmed.model_copy(update={"external_id": "unconfirmed", "funder_open_confirmed": False}),
        confirmed.model_copy(update={"external_id": "old-check", "source_checked_at": NOW - timedelta(hours=37)}),
        confirmed.model_copy(update={"external_id": "late-record", "source_checked_at": NOW + timedelta(hours=1)}),
        confirmed.model_copy(update={"external_id": "upcoming-undated", "opening_at": NOW + timedelta(days=1)}),
        confirmed.model_copy(update={"external_id": "expired-even-if-open", "closing_at": NOW}),
        confirmed.model_copy(update={"external_id": "closed-even-if-confirmed", "status": OpportunityStatus.closed}),
    ], generated_at=NOW)
    current = publisher.current_open_feed(pending)
    assert {record.external_id for record in current.opportunities} == {
        "open-with-missing-details", "open-no-deadline", "rolling",
    }
    assert len(pending.opportunities) == 9
    for record in current.opportunities:
        assert record.eligibility == "Not determined — verify at source"
    assert next(record for record in current.opportunities if record.external_id == "open-no-deadline").closing_at is None
