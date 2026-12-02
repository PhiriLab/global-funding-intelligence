"""Public search, selector, and profile ranking must never offer non-open calls."""
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"
OPPS_JS = (WEB / "opportunities.js").read_text(encoding="utf-8")
INDEX = (WEB / "index.html").read_text(encoding="utf-8")


def test_public_selector_only_offers_open_states():
    selector = INDEX.split('id="opportunityLifecycleFilter"', 1)[1].split("</select>", 1)[0]
    assert '<option value="actionable">Currently open</option>' in selector
    assert '<option value="closing_soon">' in selector
    for state in ("all", "closed", "upcoming", "unknown"):
        assert f'<option value="{state}">' not in selector


def test_current_open_guard_applies_to_search_matching_and_ingestion():
    assert "const rows = currentOpportunityRows().filter" in OPPS_JS
    assert "const ranked = currentOpportunityRows().map" in OPPS_JS
    assert "payload.opportunities.filter(item => opportunityIsCurrentOpen(item)" in OPPS_JS
    assert "Date.parse(item.closing_at) > now" in OPPS_JS
    assert "Date.parse(item.opening_at) > now" in OPPS_JS
    assert "opportunityFreshness(opportunityFeedGeneratedAt).stale" in OPPS_JS


def test_funder_confirmed_undated_calls_keep_unverified_evidence_labels():
    assert "item.funder_open_confirmed === true" in OPPS_JS
    assert "Not verified · check with funder" in OPPS_JS
    assert "Include unverified routes" in OPPS_JS
    assert "Verified route evidence only" in OPPS_JS
    assert '<option value="rolling">Rolling applications</option>' in INDEX
