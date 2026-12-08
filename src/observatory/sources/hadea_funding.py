from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from observatory.funding_adapter import FundingSnapshot, fetch_primary_html
from observatory.funding_models import Opportunity, OpportunityStatus

INDEX = "https://hadea.ec.europa.eu/calls-proposals_en"
CURRENT_INDEX = INDEX + "?oe_call_proposals_status%5B%5D=upcoming"
HOST = "hadea.ec.europa.eu"
SOURCE = "eu_funding_tenders"


def _detail_url(raw: str) -> str | None:
    url = urljoin(INDEX, raw)
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.netloc == HOST and re.fullmatch(r"/calls-proposals/[a-z0-9-]+_en", parsed.path):
        return parsed._replace(query="", fragment="").geturl()
    return None


def parse_hadea_call(snapshot: FundingSnapshot) -> Opportunity | None:
    if not _detail_url(snapshot.final_url):
        raise ValueError("unexpected HaDEA call URL")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    title = soup.select_one("h1")
    fields = {
        dt.get_text(" ", strip=True): dt.find_next_sibling("dd")
        for dt in soup.select("dl.ecl-description-list dt")
    }
    def field(name: str) -> str:
        return fields[name].get_text(" ", strip=True) if fields.get(name) else ""

    identifier = field("Reference").upper()
    status = {"open": OpportunityStatus.open, "closed": OpportunityStatus.closed,
              "forthcoming": OpportunityStatus.upcoming, "upcoming": OpportunityStatus.upcoming}.get(field("Status").casefold())
    if not title or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{2,127}", identifier) or status is None:
        raise ValueError("HaDEA call lacks title, reference or recognised status")
    raw_deadline = field("Deadline date")
    match = re.fullmatch(r"(.+),\s*(\d{1,2}:\d{2})\s*\((CET|CEST)\)", raw_deadline)
    deadline = None
    if match:
        deadline = datetime.strptime(f"{match[1]} {match[2]}", "%d %B %Y %H:%M").replace(
            tzinfo=ZoneInfo("Europe/Brussels")).astimezone(timezone.utc)
    elif raw_deadline:
        raise ValueError("HaDEA deadline present but unrecognised")
    tag = fields["Opening date"].find("time") if fields.get("Opening date") else None
    start = datetime.fromisoformat(tag["datetime"]) if tag and tag.has_attr("datetime") else None
    return Opportunity(
        source_id=SOURCE, external_id=identifier, title=title.get_text(" ", strip=True),
        funder="European Commission (HaDEA)", programme=field("Funding programme") or None,
        primary_url=snapshot.final_url, status=status, opening_at=start, closing_at=deadline,
        funder_open_confirmed=status == OpportunityStatus.open, source_checked_at=datetime.now(timezone.utc),
        raw_source_hash=snapshot.content_hash,
        provenance_note="Official HaDEA call status and dates; applicant routes not inferred.",
    )


async def _index_cards(index: str) -> tuple[list[str], dict[str, Opportunity], list[str]]:
    urls: list[str] = []
    notes: list[str] = []
    non_open: dict[str, Opportunity] = {}
    next_page = index
    visited = set()
    for page in range(4):
        try:
            if next_page in visited:
                raise ValueError("repeated HaDEA index page")
            visited.add(next_page)
            snap = await fetch_primary_html(SOURCE, next_page, timeout=12)
            if urlparse(snap.final_url).netloc != HOST:
                raise ValueError("unexpected HaDEA index host")
            soup = BeautifulSoup(snap.text, "html.parser")
            cards = soup.select("article.ecl-content-item")
            if not cards:
                raise ValueError("HaDEA index returned no call cards")
            for card in cards:
                label = card.select_one(".ecl-content-block__label-item")
                link = card.select_one("a[data-ecl-title-link][href]")
                if not label or not link or not (url := _detail_url(link["href"])):
                    continue
                status_label = label.get_text(" ", strip=True).casefold()
                if status_label == "call status: open":
                    if url not in urls:
                        urls.append(url)
                    continue
                status = {
                    "call status: closed": OpportunityStatus.closed,
                    "call status: forthcoming": OpportunityStatus.upcoming,
                    "call status: upcoming": OpportunityStatus.upcoming,
                }.get(status_label)
                if status:
                    for term in card.select("dt"):
                        if term.get_text(" ", strip=True).casefold() != "reference":
                            continue
                        definition = term.find_next_sibling("dd")
                        identifier = definition.get_text(" ", strip=True).upper() if definition else ""
                        if re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{2,127}", identifier):
                            non_open[identifier] = Opportunity(
                                source_id=SOURCE, external_id=identifier, title=link.get_text(" ", strip=True),
                                funder="European Commission (HaDEA)", primary_url=url, status=status,
                                source_checked_at=datetime.now(timezone.utc), raw_source_hash=snap.content_hash,
                                provenance_note="Official HaDEA listing overrules older bulk open status.",
                            )
                        break
            next_link = soup.select_one(".ecl-pagination__item--next a[href]")
            if not next_link:
                break
            next_page = urljoin(snap.final_url, next_link["href"])
            parsed = urlparse(next_page)
            if parsed.scheme != "https" or parsed.netloc != HOST or parsed.path != urlparse(INDEX).path:
                raise ValueError("invalid HaDEA pagination link")
        except Exception as exc:
            notes.append(f"HaDEA index page {page + 1}: {type(exc).__name__}")
            break
    else:
        notes.append("HaDEA reached the configured page limit")

    return urls, non_open, notes


async def collect_hadea_calls() -> tuple[tuple[Opportunity, ...], tuple[str, ...]]:
    # Keep the general index for closed-call overrides, and use the site's
    # current filter for coverage beyond the first pages of historical results.
    (general, non_open, general_notes), (current, upcoming, notes) = await asyncio.gather(
        _index_cards(INDEX), _index_cards(CURRENT_INDEX),
    )
    notes.extend(note for note in general_notes if note != "HaDEA reached the configured page limit")
    non_open.update(upcoming)
    urls = list(dict.fromkeys(current + general))
    if len(urls) > 40:
        urls = urls[:40]
        notes.append("HaDEA reached the configured detail limit")
    semaphore = asyncio.Semaphore(4)
    async def detail(url: str) -> Opportunity | None:
        async with semaphore:
            try:
                return parse_hadea_call(await fetch_primary_html(SOURCE, url, timeout=12))
            except Exception as exc:
                notes.append(f"HaDEA detail {url.rsplit('/', 1)[-1]}: {type(exc).__name__}")
                return None
    results = await asyncio.gather(*(detail(url) for url in urls))
    by_id = {item.external_id: item for item in results if item is not None}
    by_id.update(non_open)
    return tuple(by_id.values()), tuple(sorted(notes))
