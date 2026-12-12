"""NHMRC-administered subset of Australia's Medical Research Future Fund."""
from __future__ import annotations

import asyncio
import re

import httpx
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from observatory.funding_adapter import FundingSnapshot, fetch_primary_html
from observatory.funding_models import Opportunity, OpportunityStatus

URL = "https://www.nhmrc.gov.au/funding/calendar"
SOURCE = "nhmrc_mrff"
HOST = "www.nhmrc.gov.au"
CANBERRA = ZoneInfo("Australia/Canberra")
HEADERS = ("funding scheme", "applications open", "minimum data due", "applications close")


def parse_calendar(snapshot: FundingSnapshot, *, now: datetime) -> tuple[tuple[Opportunity, ...], int]:
    if urlparse(snapshot.final_url).netloc != HOST:
        raise ValueError("unexpected NHMRC calendar host")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    for table in soup.find_all("table"):
        headers = tuple(th.get_text(" ", strip=True).casefold() for th in table.find_all("th"))
        if headers[:4] == HEADERS:
            break
    else:
        raise ValueError("NHMRC funding calendar structure not recognised")
    records = {}
    skipped = 0
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if not cells:
            continue
        title = cells[0].get_text(" ", strip=True)
        if not re.match(r"MRFF\s*[-–—]", title, re.I):
            continue
        code = re.search(r"\((GO\d+)\)\s*$", title)
        link = cells[0].find("a", href=True)
        if len(cells) < 4 or not code or not link:
            skipped += 1
            continue
        parsed = urlparse(urljoin(snapshot.final_url, link["href"]))
        if (parsed.scheme != "https" or parsed.netloc != HOST
                or not re.fullmatch(r"/funding/find-funding/[a-z0-9-]+/?", parsed.path)
                or not parsed.path.rstrip("/").endswith("-" + code[1].lower())):
            skipped += 1
            continue
        try:
            open_day = datetime.strptime(cells[1].get_text(" ", strip=True), "%d %b %Y").replace(tzinfo=CANBERRA)
            # No opening time is printed; do not claim it is open on opening day.
            safe_open = open_day + timedelta(days=1)
            close = datetime.strptime(cells[3].get_text(" ", strip=True), "%d %b %Y - %I:%M%p").replace(tzinfo=CANBERRA)
        except ValueError:
            skipped += 1
            continue
        if not safe_open <= now < close:
            continue
        minimum_data = cells[2].get_text(" ", strip=True)
        provenance = "Official NHMRC funding calendar; check the issuing guidance for eligibility and any application stages."
        if minimum_data:
            try:
                parsed_min = datetime.strptime(minimum_data, "%d %b %Y")
                provenance += f" Minimum data due {parsed_min.date().isoformat()}; verify applicability with the funder."
            except ValueError:
                provenance += " Check the funder’s minimum data requirement."
        records[code[1]] = Opportunity(
            source_id=SOURCE, external_id=code[1], programme="Medical Research Future Fund", title=title,
            funder="Australian Government (administered by NHMRC)", primary_url=parsed._replace(query="", fragment="").geturl(),
            status=OpportunityStatus.open, closing_at=close, source_checked_at=now,
            raw_source_hash=snapshot.content_hash, provenance_note=provenance,
        )
    return tuple(records.values()), skipped


async def fetch_nhmrc_mrff() -> tuple[tuple[Opportunity, ...], int]:
    try:
        snapshot = await fetch_primary_html(SOURCE, URL, timeout=15)
    except (httpx.TimeoutException, httpx.ConnectError):
        await asyncio.sleep(1)
        snapshot = await fetch_primary_html(SOURCE, URL, timeout=15)
    return parse_calendar(snapshot, now=datetime.now(timezone.utc))
