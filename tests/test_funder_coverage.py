import asyncio
from datetime import datetime, timedelta, timezone

from observatory import resilient_multi_source as feed_runner
from observatory.funding_adapter import FundingSnapshot
from observatory.funding_models import Opportunity, OpportunityStatus
from observatory.multi_source_public_feed import SourceCollectionResult
from observatory.publish_public_opportunities import current_open_feed
from observatory.sources import eu_funding_tenders as eu
from observatory.sources import hadea_funding as hadea
from observatory.sources import nihr_funding as nihr
from observatory.sources import wellcome_funding as wellcome
from observatory.funding_extract import to_opportunity
from observatory.public_opportunity_feed import build_public_feed


def snapshot(url, body, source):
    return FundingSnapshot(source, url, url, 200, body, "fixture", ())


def test_eu_reads_all_pages_and_deduplicates(monkeypatch):
    observed = []

    async def page(client, params, files):
        observed.append(params["pageNumber"])
        assert "31094501" not in files["query"][1]
        number = int(params["pageNumber"])
        return {"totalResults": 5, "pageNumber": number, "pageSize": 2, "results": [
            {"identifier": i} for i in [["AA", "BB"], ["BB", "CC"], ["DD"]][number - 1]
        ]}

    monkeypatch.setattr(eu, "_fetch_page", page)
    result = asyncio.run(eu.fetch_eu_open_calls(page_size=2))
    assert observed == ["1", "2", "3"]
    assert [x["identifier"] for x in result.records] == ["AA", "BB", "CC", "DD"]
    assert not result.warnings


def test_eu_repeated_page_is_reported_not_retried_forever(monkeypatch):
    observed = []

    async def page(client, params, files):
        observed.append(params["pageNumber"])
        return {"totalResults": 50, "pageNumber": int(params["pageNumber"]), "pageSize": 1,
                "results": [{"identifier": "AA"}]}

    monkeypatch.setattr(eu, "_fetch_page", page)
    result = asyncio.run(eu.fetch_eu_open_calls(page_size=1))
    assert observed == ["1", "2"]
    assert len(result.records) == 1
    assert result.warnings


def test_hadea_extracts_exact_brussels_deadline_and_status():
    url = "https://hadea.ec.europa.eu/calls-proposals/mental-health_en"
    markup = """<h1>Youth mental health</h1><dl class="ecl-description-list">
      <dt>Status</dt><dd>Open</dd><dt>Reference</dt><dd>EU4H-TEST</dd>
      <dt>Opening date</dt><dd><time datetime="2026-11-26T12:00:00Z">26 November 2026</time></dd>
      <dt>Deadline date</dt><dd>24 February 2027, 17:00 (CET)</dd>
      <dt>Funding programme</dt><dd>EU4Health</dd></dl>"""
    item = hadea.parse_hadea_call(snapshot(url, markup, "eu_funding_tenders"))
    assert item.closing_at == datetime(2027, 2, 24, 16, tzinfo=timezone.utc)
    assert item.status == OpportunityStatus.open
    assert item.global_majority_access == "unclear"
    closed = hadea.parse_hadea_call(snapshot(url, markup.replace(">Open<", ">Closed<"), "eu_funding_tenders"))
    assert closed.status == OpportunityStatus.closed
    assert not closed.funder_open_confirmed


def test_authoritative_hadea_status_overrides_duplicate_eu_bulk(monkeypatch):
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(days=30)

    async def bulk(**kwargs):
        return eu.EUFundingResult({}, ({"identifier":"EU4H-TEST", "title":"old bulk title",
            "status":"31094502", "deadlineDate":deadline.isoformat()},))

    async def official(source, url, **kwargs):
        assert url == hadea.INDEX  # non-open official cards do not require a detail request
        return snapshot(url, """<article class="ecl-content-item">
            <div class="ecl-content-block__label-item">Call status: Closed</div>
            <a data-ecl-title-link href="/calls-proposals/mental-health_en">Official title</a>
            <dl><dt>Reference</dt><dd>eu4h-test</dd></dl></article>""", source)

    monkeypatch.setattr(feed_runner, "fetch_eu_open_calls", bulk)
    monkeypatch.setattr(hadea, "fetch_primary_html", official)
    result = asyncio.run(feed_runner.collect_eu(generated_at=now))
    assert result.discovered == 1
    assert not result.opportunities


def test_wellcome_calendar_only_accepts_affirmative_application_status():
    markup = """<table><tr><th>Funding opportunity</th><th>Preliminary application</th>
    <th>Full application</th><th>Interviews</th></tr>
    <tr><td><a href="/research-funding/schemes/discovery">Discovery</a></td><td>n/a</td><td>Apply anytime</td><td>July</td></tr>
    <tr><td><a href="/research-funding/schemes/discovery">Discovery</a></td><td>n/a</td><td>Apply anytime</td><td>November</td></tr>
    <tr><td><a href="/research-funding/schemes/later">Later</a></td><td>Apply anytime</td><td>Opens soon</td><td>July</td></tr>
    <tr><td><a href="https://example.org/research-funding/schemes/no">Wrong host</a></td><td>n/a</td><td>Apply anytime</td><td>July</td></tr></table>"""
    rows = wellcome.rolling_wellcome_opportunities(snapshot(wellcome.WELLCOME_DEADLINES_URL, markup, "wellcome_funding"))
    assert len(rows) == 1
    opportunity = to_opportunity(rows[0])
    result = current_open_feed(build_public_feed([opportunity]))
    assert result.opportunities[0].funder_open_confirmed
    assert result.opportunities[0].status == OpportunityStatus.rolling
    assert result.opportunities[0].global_majority_access == "unclear"


def test_nihr_corroboration_rejects_closed_or_changed_rounds(monkeypatch):
    def card(detail, message):
        return f"""<div class="js-accordion-item"><h3>NIHR – call</h3><div class="js-accordion-content"><p>{message}</p>
        <a href="https://www.nihr.ac.uk/funding-programmes/{detail}">Website</a></div></div>"""

    async def fetch(*args, **kwargs):
        return snapshot(nihr.NIHR_BRC_CALENDAR,
            card("health-technology-assessment", "Currently open, closes on 06 January 2027")
            + card("research-for-patient-benefit", "Currently open and closes on 25 Febuary 2027")
            + card("research-for-patient-benefit", "Closed"), "nihr_funding")

    monkeypatch.setattr(nihr, "fetch_primary_html", fetch)
    rows = asyncio.run(nihr.fetch_nihr_brc_open_calls())
    assert len(rows) == 1
    assert rows[0].closing_at == datetime(2027, 1, 6, 13, tzinfo=timezone.utc)


def test_publication_timestamp_follows_live_timestamp(monkeypatch):
    async def dated(*args, **kwargs):
        await asyncio.sleep(.002)
        item = Opportunity(source_id="wellcome_funding", title="Rolling", funder="Wellcome",
                           primary_url="https://wellcome.org/research-funding/schemes/test",
                           status=OpportunityStatus.rolling, rolling=True, funder_open_confirmed=True,
                           source_checked_at=datetime.now(timezone.utc))
        return SourceCollectionResult("wellcome_funding", (item,), 1, 1)

    async def empty(*args, **kwargs):
        return SourceCollectionResult("nihr_funding", (), 0, 0)

    for name in ("collect_eu", "collect_ukri", "collect_nihr", "collect_science_for_africa",
                 "collect_idrc", "collect_grand_challenges_canada_watch", "collect_fogarty", "collect_nhmrc_mrff"):
        monkeypatch.setattr(feed_runner, name, empty)
    monkeypatch.setattr(feed_runner, "collect_wellcome", dated)
    feed, _ = asyncio.run(feed_runner.fetch_resilient_multi_source_public_feed())
    assert current_open_feed(feed).opportunity_count == 1


def test_wellcome_rolling_calendar_never_overrides_closed_detail(monkeypatch):
    from observatory import multi_source_public_feed as multi
    from observatory.funding_extract import ExtractedFundingRecord

    url = "https://wellcome.org/research-funding/schemes/example"
    closed = ExtractedFundingRecord("wellcome_funding", url, "Example", status="Closed")

    async def detail(requested):
        assert requested == url
        return closed

    async def discover(limit):
        return (url,)

    async def timetable():
        return None

    monkeypatch.setattr(multi, "fetch_wellcome_opportunity", detail)
    monkeypatch.setattr(multi, "discover_wellcome_opportunities", discover)
    monkeypatch.setattr(multi, "fetch_wellcome_deadlines", timetable)
    monkeypatch.setattr(multi, "rolling_wellcome_opportunities", lambda _: (
        ExtractedFundingRecord("wellcome_funding", url, "Example", status="Rolling", rolling=True),))
    result = asyncio.run(multi.collect_wellcome())
    assert result.errors
    assert result.opportunities[0].status == OpportunityStatus.closed
    assert not current_open_feed(build_public_feed(result.opportunities)).opportunities
