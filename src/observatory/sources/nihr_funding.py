from __future__ import annotations

from urllib.parse import urlparse

from observatory.funding_adapter import FundingSnapshot, fetch_primary_html
from observatory.funding_extract import ExtractedFundingRecord, extract_structured_funding

NIHR_FUNDING_URL = "https://www.nihr.ac.uk/funding-opportunities"


def _is_nihr_opportunity_url(url: str) -> bool:
    """Accept only canonical NIHR call-detail pages, not programme/navigation pages."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.rstrip("/")
    if host not in {"nihr.ac.uk", "www.nihr.ac.uk"}:
        return False
    if path in {"/funding-opportunities", "/research-funding", "/funding"}:
        return False
    # Current NIHR opportunity detail pages use /funding/<slug>/<reference>.
    parts = [part for part in path.split("/") if part]
    return len(parts) >= 3 and parts[0] == "funding"


async def fetch_nihr_funding() -> FundingSnapshot:
    return await fetch_primary_html(
        "nihr_funding",
        NIHR_FUNDING_URL,
        keywords=("fund", "call", "programme", "award", "global-health"),
    )


async def fetch_nihr_opportunity(url: str) -> ExtractedFundingRecord:
    if not _is_nihr_opportunity_url(url):
        raise ValueError("NIHR detail URL is not a canonical funding opportunity page")
    snapshot = await fetch_primary_html(
        "nihr_funding",
        url,
        keywords=("fund", "call", "programme", "award", "global-health"),
    )
    return extract_structured_funding(snapshot)


async def discover_nihr_opportunities(limit: int = 50) -> tuple[str, ...]:
    if limit <= 0:
        return ()
    index = await fetch_nihr_funding()
    found: list[str] = []
    seen: set[str] = set()
    for url in index.candidate_links:
        if url in seen or not _is_nihr_opportunity_url(url):
            continue
        seen.add(url)
        found.append(url)
        if len(found) >= limit:
            break
    return tuple(found)


NIHR_BRC_CALENDAR = "https://moorfieldsbrc.nihr.ac.uk/about-us/find-out-how-we-help-with-funding-at-nihr-moorfields-biomedical-research-centre/"

# These exact times were cross-checked against the national programme cards.
# Do not carry the clock time forward to a changed or newly listed round.
_PROGRAMME_ROUNDS = {
    "/funding-programmes/health-technology-assessment": (
        "HTA Researcher-led: primary research", "2027-01-06", "2026-09-03",
    ),
    "/funding-programmes/research-for-patient-benefit": (
        "Research for Patient Benefit – November 2026", "2027-02-24", "2026-11-11",
    ),
}


async def fetch_nihr_brc_open_calls() -> tuple[ExtractedFundingRecord, ...]:
    """Read the NIHR Moorfields centre's public calendar, not a bypass of the national catalogue."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from bs4 import BeautifulSoup

    snap = await fetch_primary_html("nihr_funding", NIHR_BRC_CALENDAR, timeout=12)
    if urlparse(snap.final_url).hostname != "moorfieldsbrc.nihr.ac.uk":
        raise ValueError("unexpected NIHR centre calendar host")
    soup = BeautifulSoup(snap.text, "html.parser")
    cards = soup.select(".js-accordion-item")
    if not cards:
        raise ValueError("NIHR centre calendar structure not recognised")
    results: dict[str, ExtractedFundingRecord] = {}
    uk = ZoneInfo("Europe/London")
    for card in cards:
        title = card.select_one("h3")
        body = card.select_one(".js-accordion-content")
        if not title or not title.get_text(" ", strip=True).startswith("NIHR") or not body:
            continue
        status = body.find("p")
        if status is None:
            continue
        match = re.fullmatch(r"Currently open(?:,| and) closes on (\d{1,2} [A-Za-z]+ \d{4})\.?", status.get_text(" ", strip=True), re.I)
        if not match:
            continue
        for link in body.select("a[href]"):
            parsed = urlparse(link["href"])
            if parsed.scheme != "https" or parsed.netloc != "www.nihr.ac.uk":
                continue
            path = parsed.path.rstrip("/")
            if path not in _PROGRAMME_ROUNDS:
                continue
            label, closes, opens = _PROGRAMME_ROUNDS[path]
            date = datetime.strptime(match[1].replace("Febuary", "February"), "%d %B %Y").date()
            if date.isoformat() != closes:
                continue
            url = f"https://www.nihr.ac.uk{path}"
            results[path] = ExtractedFundingRecord(
                source_id="nihr_funding", title=label, funder="National Institute for Health and Care Research",
                primary_url=url, status="open", closing_at=datetime.fromisoformat(f"{closes}T13:00").replace(tzinfo=uk),
                opening_at=datetime.fromisoformat(f"{opens}T13:00").replace(tzinfo=uk),
                source_hash=snap.content_hash,
            )
    return tuple(results.values())
