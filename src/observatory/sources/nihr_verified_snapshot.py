"""Bounded recovery for an inaccessible national NIHR finder.

Human-verified against the linked NIHR cards on 17 December 2026.
This is not a complete finder mirror or a substitute for live discovery.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from observatory.funding_extract import ExtractedFundingRecord

CHECKED_AT = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
RECHECK_BY = datetime(2026, 12, 24, 9, tzinfo=timezone.utc)
PROVENANCE = (
    "NIHR official call or programme card manually checked 17 December 2026. "
    "National automated discovery is unavailable; applicant routes remain unverified."
)

# NIHR displays these times in UK civil time, including BST.
_ROUNDS = (
    ("HSDR - Researcher-led", "/funding/hsdr-researcher-led/2026529", "2026-10-13", "2027-01-20"),
    ("NIHR James Lind Alliance Priority Setting Partnerships rolling funding opportunity (HSDR Programme)",
     "/funding/nihr-james-lind-alliance-priority-setting-partnerships-rolling-funding-opportunity-hsdr-programme/2026528",
     "2026-10-13", "2027-01-20"),
    ("ES Programme - researcher-led", "/funding/es-programme-researcher-led/2026546", "2026-11-17", "2027-02-09"),
    ("Transition from education to employment",
     "/funding/transition-education-employment/2026467", "2026-07-21", "2027-04-20"),
    ("Maternal and paternal mental health", "/funding-programmes/public-health-research", "2026-12-15", "2027-04-20"),
    ("Public Health Research Programme Rapid Funding Scheme",
     "/funding/public-health-research-programme-rapid-funding-scheme/20247", "2026-12-16", "2027-12-16"),
    ("EME Programme Researcher-led", "/funding/eme-programme-researcher-led/2026533", "2026-11-26", "2027-03-24"),
    ("NIHR James Lind Alliance Priority Setting Partnerships rolling funding opportunity (EME Programme)",
     "/funding/nihr-james-lind-alliance-priority-setting-partnerships-rolling-funding-opportunity-eme-programme/2026534",
     "2026-11-26", "2027-03-24"),
    ("NIHR NICE Rolling funding opportunity (EME Programme)",
     "/funding/nihr-nice-rolling-funding-opportunity-eme-programme/2026535", "2026-11-26", "2027-03-24"),

)


def verified_nihr_rounds(now: datetime) -> tuple[ExtractedFundingRecord, ...]:
    if not CHECKED_AT <= now < RECHECK_BY:
        return ()
    uk = ZoneInfo("Europe/London")
    rows = []
    for title, path, start, end in _ROUNDS:
        opening = datetime.fromisoformat(start + "T13:00").replace(tzinfo=uk)
        closing = datetime.fromisoformat(end + "T13:00").replace(tzinfo=uk)
        if opening <= now < closing:
            rows.append(ExtractedFundingRecord(
                source_id="nihr_funding", primary_url="https://www.nihr.ac.uk" + path,
                title=title, funder="National Institute for Health and Care Research",
                status="open", opening_at=opening, closing_at=closing,
            ))
    return tuple(rows)
