from __future__ import annotations

import re
from urllib.parse import urlparse

from observatory.funding_adapter import FundingSnapshot, fetch_primary_html
from observatory.funding_extract import ExtractedFundingRecord, extract_structured_funding

WELLCOME_SCHEMES_URL = "https://wellcome.org/research-funding/schemes"
WELLCOME_DEADLINES_URL = "https://wellcome.org/research-funding/guidance/prepare-to-apply/scheme-application-deadlines"


async def fetch_wellcome_index() -> FundingSnapshot:
    return await fetch_primary_html("wellcome_funding", WELLCOME_SCHEMES_URL, keywords=("scheme", "award", "fund", "research-funding"))


async def fetch_wellcome_deadlines() -> FundingSnapshot:
    return await fetch_primary_html("wellcome_deadlines", WELLCOME_DEADLINES_URL, keywords=("scheme", "deadline", "award", "fund"))


async def fetch_wellcome_opportunity(url: str) -> ExtractedFundingRecord:
    snapshot = await fetch_primary_html("wellcome_funding", url, keywords=("scheme", "award", "fund", "apply", "eligib"))
    return extract_structured_funding(snapshot)


async def discover_wellcome_opportunities(limit: int = 30) -> tuple[str, ...]:
    index = await fetch_wellcome_index()
    candidates = tuple(dict.fromkeys(
        parsed._replace(path=parsed.path.rstrip("/"), query="", fragment="").geturl()
        for url in index.candidate_links if (parsed := urlparse(url)).scheme == "https"
        and parsed.netloc == "wellcome.org"
        and re.fullmatch(r"/research-funding/schemes/[a-z0-9-]+/?", parsed.path)
    ))
    return candidates[: max(0, limit)]


def rolling_wellcome_opportunities(snapshot: FundingSnapshot) -> tuple[ExtractedFundingRecord, ...]:
    """A timetable row only confirms rolling when its full application cell says so."""
    from urllib.parse import urljoin, urlparse

    from bs4 import BeautifulSoup

    if urlparse(snapshot.final_url).hostname != "wellcome.org":
        raise ValueError("unexpected Wellcome deadline page host")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    found: dict[str, ExtractedFundingRecord] = {}
    calendar_seen = False
    for table in soup.find_all("table"):
        headers = [cell.get_text(" ", strip=True).casefold() for cell in table.find_all("th")]
        if headers[:3] != ["funding opportunity", "preliminary application", "full application"]:
            continue
        calendar_seen = True
        for row in table.find_all("tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) < 3 or cells[2].get_text(" ", strip=True).casefold() != "apply anytime":
                continue
            link = cells[0].find("a", href=True)
            if not link:
                continue
            parsed = urlparse(urljoin(snapshot.final_url, link["href"]))
            if parsed.scheme != "https" or parsed.netloc != "wellcome.org" or not parsed.path.rstrip("/").startswith("/research-funding/schemes/"):
                continue
            url = parsed._replace(path=parsed.path.rstrip("/"), query="", fragment="").geturl()
            found[url] = ExtractedFundingRecord(
                source_id="wellcome_funding", primary_url=url, title=link.get_text(" ", strip=True),
                funder="Wellcome", status="rolling", rolling=True, source_hash=snapshot.content_hash,
            )
    if not calendar_seen:
        raise ValueError("Wellcome full-application calendar not found")
    return tuple(found.values())
