import asyncio
from datetime import datetime, timezone

import pytest

from observatory import multi_source_public_feed as feed
from observatory.funding_adapter import FundingSnapshot
from observatory.funding_extract import to_opportunity
from observatory.public_opportunity_feed import classify_lifecycle
from observatory.sources import nihr_funding as nihr

URL = nihr.NIHR_PDG_OCTOBER_2026


def detail(status="Closing soon", deadline="16 December 2026 at 1:00 pm"):
    html = f"""<h1>Programme Development Grants - October 2026</h1>
    <div>Opportunity status:</div><div>{status}</div>
    <div>Opening date:</div><div>21 October 2026 at 1:00 pm</div>
    <div>Closing date:</div><div>{deadline}</div>"""
    return FundingSnapshot("nihr_funding", URL, URL, 200, html, "fixture", ())


def test_primary_detail_exact_cutoff_and_uk_dst():
    record = nihr._extract_pdg_october_2026(detail())
    opportunity = to_opportunity(record)
    assert record.opening_at == datetime(2026, 10, 21, 12, tzinfo=timezone.utc)
    assert record.closing_at == datetime(2026, 12, 16, 13, tzinfo=timezone.utc)
    assert classify_lifecycle(opportunity, now=datetime(2026, 12, 16, 12, 59, 59, tzinfo=timezone.utc)).value == "closing_soon"
    assert classify_lifecycle(opportunity, now=record.closing_at).value == "closed"
    assert not record.eligibility_evidence


def test_source_closed_and_changed_deadline_are_not_overridden():
    record = nihr._extract_pdg_october_2026(detail("Closed"))
    assert to_opportunity(record).status.value == "closed"
    changed = nihr._extract_pdg_october_2026(detail(deadline="17 December 2026 at 2:00 pm"))
    assert changed.closing_at == datetime(2026, 12, 17, 14, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        nihr._extract_pdg_october_2026(detail(deadline="16 December 2026"))


@pytest.mark.parametrize("index_fails", [True, False])
def test_canonical_round_survives_discovery_failure_and_is_not_duplicated(monkeypatch, index_fails):
    visited = []

    async def discover(limit):
        if index_fails:
            raise TimeoutError
        return (URL,)

    async def fetch(url):
        visited.append(url)
        return nihr._extract_pdg_october_2026(detail())

    async def empty_calendar():
        return ()

    monkeypatch.setattr(feed, "discover_nihr_opportunities", discover)
    monkeypatch.setattr(feed, "fetch_nihr_opportunity", fetch)
    monkeypatch.setattr(feed, "fetch_nihr_brc_open_calls", empty_calendar)
    monkeypatch.setattr(feed, "verified_nihr_rounds", lambda now: ())
    result = asyncio.run(feed.collect_nihr())
    assert visited == [URL]
    assert len(result.opportunities) == 1
    assert bool(result.errors) == index_fails


def test_backup_notice_requires_the_exact_round_open_statement_and_link():
    html = f"""<h1>NIHR Programme Development Grants (October 2026)</h1>
    <div class="besclwp-post-content">
    <p>The October 2026 round is open now.</p>
    <ul><li>21 October 2026, 1pm: opens</li><li>16 December 2026, 1pm: closes</li></ul>
    <a href="{URL}">Read the full details and apply</a></div>"""
    backing = nihr.NIHR_PDG_BACKUP_URL

    def record(body):
        return nihr._extract_pdg_backup(FundingSnapshot("nihr_funding", backing, backing, 200, body, "fixture", ()))

    assert record(html).primary_url == URL
    assert nihr.PDG_BACKUP_PROVENANCE in record(html).extraction_warnings
    with pytest.raises(ValueError):
        record(html.replace("is open now.", "has closed."))
    with pytest.raises(ValueError):
        record(html.replace(URL, "https://www.nihr.ac.uk/funding-programmes/programme-development-grants"))
