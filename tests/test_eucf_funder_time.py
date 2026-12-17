from datetime import datetime, timezone
from observatory.public_opportunity_feed import build_public_feed
from observatory.publish_public_opportunities import current_open_feed
from observatory.sources.eu_funding_tenders import EU_PORTAL_BASE, normalise_eu_record


def test_eucf_round_eight_uses_funder_cutoff_through_public_feed():
    data = {
        'identifier': 'LIFE-2025-CET-EUCF', 'title': 'European City Facility',
        'url': f'{EU_PORTAL_BASE}/opportunities/competitive-calls-cs/48256791',
        'status': '31094502', 'deadlineDate': '2026-12-21T17:00:00Z',
    }
    row = normalise_eu_record(data)
    due = datetime(2026, 12, 21, 16, tzinfo=timezone.utc)
    assert row.closing_at == due
    assert 'eucityfacility.eu/ongoing-call' in row.provenance_note
    before = due.replace(hour=15, minute=59, second=59)
    assert current_open_feed(build_public_feed([row], generated_at=before)).opportunities[0].closing_at == due
    assert current_open_feed(build_public_feed([row], generated_at=due)).opportunity_count == 0
    assert normalise_eu_record({**data, 'url': data['url'].replace('48256791', '48256792')}).closing_at.hour == 17
    assert normalise_eu_record({**data, 'deadlineDate': '2026-12-21T18:00:00Z'}).closing_at.hour == 18
    assert not current_open_feed(build_public_feed([normalise_eu_record({**data, 'status': 'closed'})],
                                                   generated_at=before)).opportunities
