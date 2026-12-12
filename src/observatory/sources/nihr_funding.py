from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from observatory.funding_adapter import FundingSnapshot, fetch_primary_html
from observatory.funding_extract import ExtractedFundingRecord, extract_structured_funding, _value_after_label, visible_lines

NIHR_FUNDING_URL = "https://www.nihr.ac.uk/funding-opportunities"
NIHR_PDG_OCTOBER_2026 = (
    "https://www.nihr.ac.uk/funding/programme-development-grants-october-2026/"
    "2026522-2026521-2026520-2026519"
)


NIHR_PDG_BACKUP_URL = (
    "https://www.dementiaresearcher.nihr.ac.uk/funding/"
    "nihr-programme-development-grants-october-2026/"
)
PDG_BACKUP_PROVENANCE = (
    "Current round and exact deadline from NIHR Dementia Researcher’s dated notice; "
    "the primary NIHR call detail was unavailable to the collector. Eligibility not inferred."
)


def _extract_pdg_backup(snapshot: FundingSnapshot) -> ExtractedFundingRecord:
    from bs4 import BeautifulSoup

    if snapshot.final_url.rstrip("/") != NIHR_PDG_BACKUP_URL.rstrip("/"):
        raise ValueError("unexpected NIHR PDG supporting notice")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    title = soup.select_one("h1")
    body = soup.select_one(".besclwp-post-content")
    if title is None or title.get_text(" ", strip=True) != "NIHR Programme Development Grants (October 2026)" or body is None:
        raise ValueError("unexpected NIHR PDG supporting notice structure")
    link = body.find("a", href=NIHR_PDG_OCTOBER_2026)
    full = body.get_text(" ", strip=True)
    if (not link or "The October 2026 round is open now" not in full
            or any(phrase in full.casefold() for phrase in (
                "applications are closed", "round has closed", "applications have closed", "round was withdrawn"))):
        raise ValueError("supporting notice does not confirm the exact NIHR round is open")
    items = {li.get_text(" ", strip=True) for li in body.find_all("li")}
    if not {"21 October 2026, 1pm: opens", "16 December 2026, 1pm: closes"} <= items:
        raise ValueError("supporting notice changed its October round dates")
    return ExtractedFundingRecord(
        source_id="nihr_funding", primary_url=NIHR_PDG_OCTOBER_2026,
        title="Programme Development Grants - October 2026",
        funder="National Institute for Health and Care Research", status="open",
        opening_at=datetime(2026, 10, 21, 12, tzinfo=timezone.utc),
        closing_at=datetime(2026, 12, 16, 13, tzinfo=timezone.utc),
        extraction_warnings=(PDG_BACKUP_PROVENANCE,), source_hash=snapshot.content_hash,
    )


def is_pdg_october_2026(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.hostname in {"nihr.ac.uk", "www.nihr.ac.uk"} and (
        parsed.path.rstrip("/") == urlparse(NIHR_PDG_OCTOBER_2026).path
    )


def _extract_pdg_october_2026(snapshot: FundingSnapshot) -> ExtractedFundingRecord:
    # Pin the round, not the dates. Read current status and exact times from NIHR.
    if not is_pdg_october_2026(snapshot.final_url):
        raise ValueError("NIHR PDG detail redirected away from the expected round")
    record = extract_structured_funding(snapshot)
    lines = visible_lines(snapshot.text)
    if record.title.casefold() != "programme development grants - october 2026":
        raise ValueError("unexpected NIHR PDG round title")
    status = (record.status or "").strip().casefold()
    if status not in {"open", "closing soon", "closed", "upcoming"}:
        raise ValueError("unrecognised NIHR PDG status")
    uk = ZoneInfo("Europe/London")

    def parse_exact(label: str):
        raw = _value_after_label(lines, label) or ""
        local_value = re.fullmatch(r"(\d{1,2} [A-Za-z]+ \d{4}) at (\d{1,2}:\d{2})\s*([ap]m)", raw, re.I)
        if not local_value:
            raise ValueError(f"NIHR PDG {label.lower()} lacks a verifiable time")
        date = datetime.strptime(" ".join(local_value.groups()), "%d %B %Y %I:%M %p")
        return date.replace(tzinfo=uk).astimezone(timezone.utc)

    opens, closes = parse_exact("Opening date"), parse_exact("Closing date")
    if opens >= closes:
        raise ValueError("NIHR PDG dates are inconsistent")
    return replace(record, primary_url=NIHR_PDG_OCTOBER_2026,
                   status="open" if status == "closing soon" else status,
                   opening_at=opens, closing_at=closes, eligibility_evidence=(),
                   extraction_warnings=(), rolling=False)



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
    try:
        snapshot = await fetch_primary_html(
            "nihr_funding", url, keywords=("fund", "call", "programme", "award", "global-health"),
        )
    except httpx.HTTPError as exc:
        inaccessible = isinstance(exc, httpx.TransportError) or (
            isinstance(exc, httpx.HTTPStatusError) and
            (exc.response.status_code == 403 or exc.response.status_code >= 500)
        )
        if not is_pdg_october_2026(url) or not inaccessible:
            raise
        if not datetime(2026, 10, 21, 12, tzinfo=timezone.utc) <= datetime.now(timezone.utc) < datetime(2026, 12, 16, 13, tzinfo=timezone.utc):
            raise
        return _extract_pdg_backup(await fetch_primary_html("nihr_funding", NIHR_PDG_BACKUP_URL))
    if is_pdg_october_2026(url):
        return _extract_pdg_october_2026(snapshot)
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
