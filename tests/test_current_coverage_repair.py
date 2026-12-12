import asyncio
from datetime import datetime, timezone

from observatory.funding_adapter import FundingSnapshot
from observatory.public_opportunity_feed import build_public_feed
from observatory.publish_public_opportunities import current_open_feed
from observatory.sources.gcc_current_calls import parse_gcc_current_calls
from observatory.sources import wellcome_funding

GCC = "https://www.grandchallenges.ca/apply-for-funding/"
DEADLINE = datetime(2026, 12, 8, 19, tzinfo=timezone.utc)
NOW = DEADLINE.replace(hour=17)


def card(slug, title, utc="7:00"):
    return f"""<div><div class="wp-block-column"><h3>{title}</h3><p>
    All proposals must be submitted via the <a href="https://gcc.fluxx.io/">Fluxx</a>
    portal by December 8, 2026, at 2:00 p.m. ET ({utc} p.m. UTC).</p>
    <a href="/funding-opportunity-{slug}/">Call details</a></div></div>"""


def snap(body):
    return FundingSnapshot("grand_challenges_canada", GCC, GCC, 200, body, "fixture", ())


def test_current_gcc_call_is_published_only_until_exact_deadline():
    body = "<h2>Current Opportunities</h2>" + card("nexa", "Nexa Lighthouse") + "<h2>Past Opportunities</h2>" + card("past", "Old call")
    records, notes = parse_gcc_current_calls(snap(body), now=NOW)
    assert not notes
    assert [r.title for r in records] == ["Nexa Lighthouse"]
    assert records[0].closing_at == DEADLINE
    assert records[0].global_majority_access == "unclear"
    assert current_open_feed(build_public_feed(records, generated_at=NOW)).opportunity_count == 1
    assert current_open_feed(build_public_feed(records, generated_at=DEADLINE)).opportunity_count == 0
    assert parse_gcc_current_calls(snap(body), now=DEADLINE) == ((), ())


def test_gcc_fails_closed_on_disagreement_or_untrusted_detail_link():
    for body in (card("nexa", "Nexa Lighthouse", "8:00"),
                 card("nexa", "Nexa Lighthouse").replace('/funding-opportunity-nexa/', 'https://other.test/funding-opportunity-nexa/')):
        rows, notes = parse_gcc_current_calls(snap("<h2>Current Opportunities</h2>" + body), now=NOW)
        assert rows == ()
        assert notes


def test_wellcome_discovery_only_fetches_real_scheme_routes(monkeypatch):
    url = wellcome_funding.WELLCOME_SCHEMES_URL
    scheme = url + "/discovery-awards"
    async def index():
        return FundingSnapshot("wellcome_funding", url, url, 200, "", "fixture", (
            url, "https://wellcome.org/research-funding/guidance/broken%E2%80%A6", scheme,
            scheme + "/?utm_source=x", scheme + "/not-a-scheme", "https://fake.test/research-funding/schemes/other",
        ))
    monkeypatch.setattr(wellcome_funding, "fetch_wellcome_index", index)
    assert asyncio.run(wellcome_funding.discover_wellcome_opportunities()) == (scheme,)


def test_hadea_uses_current_pagination_and_retains_closed_overrides(monkeypatch):
    from observatory.sources import hadea_funding as hadea
    from observatory.funding_models import OpportunityStatus

    def entry(name, status, ident):
        return f"""<article class="ecl-content-item"><span class="ecl-content-block__label-item">Call status: {status}</span>
        <a data-ecl-title-link href="/calls-proposals/{name}_en">{name}</a>
        <dl><dt>Reference</dt><dd>{ident}</dd></dl></article>"""

    seen = []
    next_url = hadea.INDEX + "?oe_call_proposals_status%5B0%5D=upcoming&page=1"

    async def fetch(source, url, **kwargs):
        seen.append(url)
        if url == hadea.INDEX:
            html = entry("old", "Closed", "OLD")
        elif url == hadea.CURRENT_INDEX:
            html = entry("first", "Open", "FIRST") + '<div class="ecl-pagination__item--next"><a href="?oe_call_proposals_status%5B0%5D=upcoming&amp;page=1">Next</a></div>'
        elif url == next_url:
            html = entry("second", "Open", "SECOND")
        else:
            name = url.rsplit("/", 1)[-1].split("_")[0]
            html = f"<h1>{name}</h1><dl class='ecl-description-list'><dt>Status</dt><dd>Open</dd><dt>Reference</dt><dd>{name.upper()}</dd></dl>"
        return FundingSnapshot(source, url, url, 200, html, "fixture", ())

    monkeypatch.setattr(hadea, "fetch_primary_html", fetch)
    records, notes = asyncio.run(hadea.collect_hadea_calls())
    assert next_url in seen
    assert not notes
    assert {r.external_id: r.status for r in records} == {
        "FIRST": OpportunityStatus.open, "SECOND": OpportunityStatus.open, "OLD": OpportunityStatus.closed,
    }


def test_mrff_calendar_uses_exact_local_close_and_leaves_eligibility_unknown():
    from observatory.sources.nhmrc_mrff import parse_calendar, URL, SOURCE

    def row(code, opened, close):
        return f"""<tr><td><a href="/funding/find-funding/mrff-example-{code.lower()}">MRFF – test ({code})</a></td><td>{opened}</td><td>10 Feb 2027</td><td>{close}</td></tr>"""

    html = "<table><tr><th>Funding scheme</th><th>Applications open</th><th>Minimum data due</th><th>Applications close</th></tr>"
    html += row("GO8672", "21 Oct 2026", "10 Mar 2027 - 5:00pm")
    html += row("GO0001", "08 Dec 2026", "10 Mar 2027 - 5:00pm")
    html += row("GO0002", "21 Oct 2026", "02 Dec 2026 - 5:00pm")
    html += row("GO0003", "21 Oct 2026", "10 Mar 2027") + "</table>"
    records, skipped = parse_calendar(FundingSnapshot(SOURCE, URL, URL, 200, html, "fixture", ()), now=NOW.replace(hour=9))
    assert skipped == 1
    assert len(records) == 1
    item = records[0]
    assert item.external_id == "GO8672"
    assert item.closing_at.astimezone(timezone.utc) == datetime(2027, 3, 10, 6, tzinfo=timezone.utc)
    assert item.global_majority_access == "unclear"
    assert "Minimum data due 2027-02-10" in item.provenance_note
    assert current_open_feed(build_public_feed(records, generated_at=NOW)).opportunity_count == 1


def test_gcc_explicit_empty_current_section_ignores_past_cards():
    from datetime import datetime, timezone
    from observatory.sources.gcc_current_calls import parse_gcc_current_calls
    from observatory.funding_adapter import FundingSnapshot
    url = "https://www.grandchallenges.ca/apply-for-funding/"
    html = """
    <main><h2>Current Opportunities</h2>
    <p>We do not have any open funding opportunities at the moment.</p>
    <h2>Past Opportunities</h2><div class="wp-block-column"><h3>Past call</h3></div></main>
    """
    snapshot = FundingSnapshot("grand_challenges_canada", url, url, 200, html, "sample", ())
    assert parse_gcc_current_calls(snapshot, now=datetime(2026, 12, 12, tzinfo=timezone.utc)) == ((), ())


def test_grantconnect_requires_current_exact_primary_detail_and_deadline():
    from datetime import datetime, timezone
    import pytest
    from observatory.funding_adapter import FundingSnapshot
    from observatory.sources.nhmrc_mrff import parse_grantconnect
    url = "https://www.grants.gov.au/Go/Show?GoUuid=1326b496-6753-4182-a95d-5725fc768cfe"
    html = """<h1>Current Grant Opportunity View - GO8734</h1>
    <p class="font20">MRFF – Support for Research Administration Costs Grant Opportunity</p>
    <div class="list-desc"><span>GO ID:</span> GO8734</div>
    <div class="list-desc"><span>Agency:</span> National Health and Medical Research Council (NHMRC)</div>
    <div class="list-desc"><span>Close Date &amp; Time:</span>16-Dec-2026 5:00 pm (ACT Local Time)</div>"""
    kickoff = datetime(2026, 12, 12, tzinfo=timezone.utc)
    cutoff = datetime(2026, 12, 16, 6, tzinfo=timezone.utc)

    def parse(text, now=kickoff):
        return parse_grantconnect(FundingSnapshot("nhmrc_mrff", url, url, 200, text, "sample", ()),
                                  code="GO8734", now=now)

    assert parse(html).closing_at == cutoff
    assert parse(html, cutoff) is None
    assert parse(html.replace("Current Grant", "Closed Grant")) is None
    with pytest.raises(ValueError):
        parse(html.replace("ACT Local Time", "time zone unknown"))
    with pytest.raises(ValueError):
        parse(html.replace("GO ID:</span> GO8734", "GO ID:</span> GO1000"))


def test_grantconnect_current_discovery_uses_verified_nhmrc_links_only():
    from observatory.funding_adapter import FundingSnapshot
    from observatory.sources.nhmrc_mrff import GRANTCONNECT_CURRENT, parse_grantconnect_current
    key = "1326b496-6753-4182-a95d-5725fc768cfe"
    html = f"""<h1>Current Grant Opportunity List</h1>
    <div class="listInner">Agency: National Health and Medical Research Council (NHMRC)
    <a href="/Go/Show?GoUuid={key}">GO8734</a>
    <a href="https://example.com/Go/Show?GoUuid={key}">GO1111</a></div>
    <div class="listInner">Agency: Other
    <a href="/Go/Show?GoUuid={key}">GO2222</a></div>"""
    snapshot = FundingSnapshot("nhmrc_mrff", GRANTCONNECT_CURRENT, GRANTCONNECT_CURRENT, 200, html, "sample", ())
    assert parse_grantconnect_current(snapshot) == {"GO8734": key}
