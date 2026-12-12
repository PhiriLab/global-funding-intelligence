"""NHMRC-administered subset of Australia's Medical Research Future Fund."""
from __future__ import annotations

import asyncio
import re

import httpx
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from observatory.funding_adapter import FundingSnapshot, fetch_primary_html
from observatory.funding_models import Opportunity, OpportunityStatus

URL = "https://www.nhmrc.gov.au/funding/calendar"
SOURCE = "nhmrc_mrff"
HOST = "www.nhmrc.gov.au"
GRANTCONNECT_CURRENT = ("https://www.grants.gov.au/Go/List?GoId=&Keyword=mrff"
                        "&KeywordTypeSearch=AllWord&orderBy=Close+Date+%26+Time+-+Ascending")
CANBERRA = ZoneInfo("Australia/Canberra")
HEADERS = ("funding scheme", "applications open", "minimum data due", "applications close")


# Links published in the Department of Health's current MRFF table. The portal
# is authoritative for status on every refresh; pins never imply an open call.
_GRANTCONNECT_IDS = {
    "GO8734": "1326b496-6753-4182-a95d-5725fc768cfe",
    "GO8704": "64da44f8-ca93-43d5-afc2-4af9c2a38fd0",
    "GO8688": "9fed3afb-27e9-4be7-ba26-32dd5f840a4f",
    "GO8671": "0912e215-2eb2-498d-b764-653d7bbf6454",
    "GO8672": "A975F59B-AEE1-4368-88A5-E7570BAE5327",
    "GO8647": "bbe71953-1721-48e4-96c5-44c310a12d73",
    "GO8645": "be8cc4c6-5a4d-4fb3-bab3-f62deeec4295",
}


def parse_grantconnect(snapshot: FundingSnapshot, *, code: str, now: datetime, token: str | None = None) -> Opportunity | None:
    parsed = urlparse(snapshot.final_url)
    candidate_token = token or _GRANTCONNECT_IDS.get(code)
    if (not candidate_token or parsed.scheme != "https" or parsed.netloc != "www.grants.gov.au"
            or parsed.path.casefold() != "/go/show" or
            parse_qs(parsed.query).get("GoUuid", [""])[0].casefold() != candidate_token.casefold()):
        raise ValueError("unexpected GrantConnect detail URL")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    heading = soup.find("h1")
    headline = heading.get_text(" ", strip=True) if heading else ""
    if headline in {f"Closed Grant Opportunity View - {code}", f"Archived Grant Opportunity View - {code}"}:
        return None
    if headline != f"Current Grant Opportunity View - {code}":
        raise ValueError("GrantConnect did not confirm current application status")
    fields = {}
    for node in soup.select(".list-desc"):
        labels = node.find_all("span", recursive=False)
        if labels:
            label = labels[0].get_text(" ", strip=True)
            fields[label] = node.get_text(" ", strip=True).removeprefix(label).strip()
    title = soup.select_one("p.font20")
    if (fields.get("GO ID:") != code or not title or not title.get_text(" ", strip=True).startswith("MRFF")
            or "National Health and Medical Research Council" not in fields.get("Agency:", "")):
        raise ValueError("GrantConnect did not confirm the expected MRFF grant")
    match = re.match(r"^(\d{1,2}-[A-Za-z]{3}-\d{4} \d{1,2}:\d{2} [ap]m) \(ACT Local Time\)", fields.get("Close Date & Time:", ""), re.I)
    if not match:
        raise ValueError("GrantConnect did not provide an exact ACT deadline")
    close = datetime.strptime(match[1], "%d-%b-%Y %I:%M %p").replace(tzinfo=CANBERRA)
    if close <= now:
        return None
    return Opportunity(
        source_id=SOURCE, external_id=code, programme="Medical Research Future Fund",
        title=title.get_text(" ", strip=True), funder="Australian Government (administered by NHMRC)",
        primary_url=snapshot.final_url, status=OpportunityStatus.open, funder_open_confirmed=True,
        closing_at=close, source_checked_at=now, raw_source_hash=snapshot.content_hash,
        provenance_note="Official GrantConnect detail confirms current status and exact ACT cutoff. Check applicant eligibility at source.",
    )


def parse_grantconnect_current(snapshot: FundingSnapshot) -> dict[str, str]:
    parsed = urlparse(snapshot.final_url)
    if parsed.scheme != "https" or parsed.netloc != "www.grants.gov.au" or parsed.path.casefold() != "/go/list":
        raise ValueError("unexpected GrantConnect current-index URL")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    heading = soup.find("h1")
    if not heading or heading.get_text(" ", strip=True) != "Current Grant Opportunity List":
        raise ValueError("GrantConnect current index not recognised")
    out = {}
    cards = soup.select(".listInner")
    if not cards:
        if re.search(r"\b(?:no (?:grant opportunities|results) (?:were )?found|0 results)\b", soup.get_text(" ", strip=True), re.I):
            return out
        raise ValueError("GrantConnect did not confirm empty results")
    for card in cards:
        label = card.get_text(" ", strip=True)
        if "Agency: National Health and Medical Research Council (NHMRC)" not in label:
            continue
        for link in card.select("a[href]"):
            code = link.get_text(" ", strip=True)
            target = urlparse(urljoin(GRANTCONNECT_CURRENT, link["href"]))
            token = parse_qs(target.query).get("GoUuid", [""])[0]
            if (re.fullmatch(r"GO\d+", code) and target.scheme == "https"
                    and target.netloc == "www.grants.gov.au" and target.path.casefold() == "/go/show"
                    and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", token, re.I)):
                if code in out and out[code].casefold() != token.casefold():
                    raise ValueError("conflicting GrantConnect links for a grant")
                out[code] = token
    return out


async def fetch_grantconnect_mrff():
    now = datetime.now(timezone.utc)
    limit = asyncio.Semaphore(4)
    limited_discovery = 0
    try:
        index = await fetch_primary_html(SOURCE, GRANTCONNECT_CURRENT, timeout=12)
        current = parse_grantconnect_current(index)
    except (httpx.HTTPError, ValueError):
        current = _GRANTCONNECT_IDS
        limited_discovery = 1
    # No calendar-derived status: only an affirmative current detail can publish.
    # Bound this source to the first results page and at most 25 detail requests.
    cases = list(current.items())[:25]

    async def probe(code, token):
        async with limit:
            url = f"https://www.grants.gov.au/Go/Show?GoUuid={token}"
            snap = await fetch_primary_html(SOURCE, url, timeout=12)
            return parse_grantconnect(snap, code=code, now=now, token=token)

    results = await asyncio.gather(*(probe(code, key) for code, key in cases), return_exceptions=True)
    rows = tuple(result for result in results if isinstance(result, Opportunity))
    errors = sum(isinstance(result, BaseException) for result in results)
    if results and errors == len(results):
        failures = []
        for result in results:
            if isinstance(result, httpx.HTTPStatusError):
                failures.append(f"HTTP {result.response.status_code}")
            elif isinstance(result, (httpx.RequestError, ValueError)):
                failures.append(f"{type(result).__name__}: {str(result).partition(chr(10))[0][:140]}")
            else:
                failures.append(type(result).__name__)
        raise RuntimeError("all official GrantConnect detail checks failed: " + "; ".join(dict.fromkeys(failures)))
    return rows, errors + limited_discovery + max(0, len(current) - len(cases))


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
    return await fetch_grantconnect_mrff()
