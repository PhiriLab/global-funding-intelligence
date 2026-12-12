import asyncio
from datetime import date, datetime, timezone

from observatory.funding_adapter import FundingSnapshot
from observatory.funding_models import OpportunityStatus
from observatory.public_opportunity_feed import OpportunityLifecycle, classify_lifecycle, to_public_opportunity
from observatory.resilient_multi_source import _merge_eu_call
from observatory.sources import hadea_funding as hadea
from observatory.sources.eu_funding_tenders import normalise_eu_record

REF = "EU4H-2027-SANTE-01-PJ-06"
URL = "https://hadea.ec.europa.eu/calls-proposals/test-primary-care_en"
DUE = datetime(2027, 2, 24, 11, tzinfo=timezone.utc)

def snapshot(url, html):
    return FundingSnapshot(hadea.SOURCE, url, url, 200, html, "fixture", ())


def example_bulk(deadline="2027-02-24T00:00:00.000Z", **extras):
    return normalise_eu_record({
        "identifier": REF, "title": "AI tools in primary care", "status": "31094502",
        "deadlineDate": deadline, **extras,
    })


def detail(clock="24 February 2027, 12:00 (CET)", *, status="Open"):
    return hadea.parse_hadea_call(snapshot(URL, f'<main><h1>AI tools in primary care</h1>'
        f'<dl><dt>Reference</dt><dd>{REF}</dd><dt>Status</dt><dd>{status}</dd>'
        f'<dt>Opening date</dt><dd><time datetime="2026-11-26T12:00:00Z">26 November 2026</time></dd>'
        f'<dt>Deadline date</dt><dd>{clock}</dd></dl></main>'))


def test_midnight_is_date_only_until_exact_funder_clock_is_available():
    bulk = example_bulk()
    assert bulk.closing_at is None
    assert bulk.closing_date_only == date(2027, 2, 24)
    assert bulk.funder_open_confirmed
    public = to_public_opportunity(bulk, now=datetime(2027, 2, 23, tzinfo=timezone.utc))
    assert public.closing_date_only == date(2027, 2, 24)
    assert "exact cutoff time" in public.warnings[0]
    merged = _merge_eu_call(bulk, detail(), [])
    assert merged.closing_at == DUE
    assert merged.closing_date_only is None
    assert classify_lifecycle(merged, now=DUE) == OpportunityLifecycle.closed


def test_date_only_uses_brussels_calendar_and_requires_same_day_evidence_at_uncertain_cutoff():
    bulk = example_bulk("2026-12-10")
    before = datetime(2026, 12, 9, 21, tzinfo=timezone.utc)
    during = datetime(2026, 12, 10, 9, tzinfo=timezone.utc)
    after = datetime(2026, 12, 10, 23, tzinfo=timezone.utc)
    old = bulk.model_copy(update={"source_checked_at": before})
    assert classify_lifecycle(old, now=before) == OpportunityLifecycle.closing_soon
    assert classify_lifecycle(old, now=during) == OpportunityLifecycle.unknown
    fresh = bulk.model_copy(update={"source_checked_at": during})
    assert classify_lifecycle(fresh, now=during) == OpportunityLifecycle.closing_soon
    assert classify_lifecycle(fresh, now=after) == OpportunityLifecycle.closed


def test_exact_cutoff_requires_source_zone_and_preserves_first_stage():
    exact = example_bulk(["2027-02-24T12:00:00+01:00", "2027-03-05T12:00:00+01:00"])
    assert exact.closing_at == DUE
    ambiguous = example_bulk(["2027-02-24T12:00:00", "2027-02-24T17:00:00+01:00"])
    assert ambiguous.closing_at is None and ambiguous.closing_date_only == date(2027, 2, 24)


def test_non_open_evidence_and_exact_time_conflicts_are_not_erased():
    bulk = example_bulk("2027-02-24T10:00:00Z")
    closed = detail("not supplied", status="Closed")
    assert _merge_eu_call(bulk, closed, []).status == OpportunityStatus.closed
    notes = []
    merged = _merge_eu_call(bulk, detail(), notes)
    assert merged.closing_at == datetime(2027, 2, 24, 10, tzinfo=timezone.utc)
    assert notes and "disagree" in merged.provenance_note
    conflict = detail("25 February 2027")
    assert _merge_eu_call(bulk, conflict, []).status == OpportunityStatus.unknown


def test_ha_dea_recovers_official_open_card_when_detail_unavailable(monkeypatch):
    def markup(status, ref, slug, *, day="24 February 2027"):
        return f'<article class="ecl-content-item"><span class="ecl-content-block__label-item">Call status: {status}</span>' \
               f'<a data-ecl-title-link href="/calls-proposals/{slug}_en">Official call</a>' \
               f'<dl><dt>Reference</dt><dd>{ref}</dd><dt>Deadline date</dt><dd>{day}</dd></dl></article>'

    async def read(source, url, **kwargs):
        if url == hadea.CURRENT_INDEX:
            return snapshot(url, markup("Open", REF, "test-primary-care") +
                            markup("Open", "ANOTHER-CALL", "another"))
        if url == hadea.INDEX:
            return snapshot(url, markup("Closed", "ANOTHER-CALL", "another"))
        if url.endswith("another_en"):
            return snapshot(url, '<h1>Another</h1><dl><dt>Reference</dt><dd>ANOTHER-CALL</dd><dt>Status</dt><dd>Open</dd></dl>')
        raise TimeoutError()

    monkeypatch.setattr(hadea, "fetch_primary_html", read)
    rows, notes = asyncio.run(hadea.collect_hadea_calls())
    by_id = {item.external_id: item for item in rows}
    assert by_id[REF].closing_date_only == date(2027, 2, 24)
    assert by_id[REF].funder == "European Commission (HaDEA)"
    assert by_id["ANOTHER-CALL"].status == OpportunityStatus.closed
    assert any("TimeoutError" in note for note in notes)


def test_date_only_survives_public_projection_without_a_fabricated_time():
    from observatory.public_opportunity_feed import PublicOpportunityFeed, build_public_feed
    from observatory.publish_public_opportunities import current_open_feed

    now = datetime(2027, 2, 23, 8, tzinfo=timezone.utc)
    bulk = example_bulk().model_copy(update={"source_checked_at": now})
    published = current_open_feed(build_public_feed([bulk], generated_at=now))
    encoded = published.model_dump_json(exclude_none=True)
    assert '"closing_date_only":"2027-02-24"' in encoded
    assert '"closing_at"' not in encoded
    assert PublicOpportunityFeed.model_validate_json(encoded).opportunity_count == 1
    following_morning = datetime(2027, 2, 25, 8, tzinfo=timezone.utc)
    assert current_open_feed(build_public_feed([bulk], generated_at=following_morning)).opportunity_count == 0
