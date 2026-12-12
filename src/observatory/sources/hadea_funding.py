from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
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


def _fields(soup):
    return {
        dt.get_text(" ", strip=True): dd
        for dt in soup.select("dt")
        if (dd := dt.find_next_sibling("dd")) is not None
    }


def _get(fields, name: str) -> str:
    return fields[name].get_text(" ", strip=True) if name in fields else ""


def _deadline(raw: str) -> tuple[datetime | None, date | None]:
    if not raw:
        return None, None
    raw = " ".join(raw.split())
    match = re.fullmatch(r"(\d{1,2} [A-Za-z]+ \d{4}),?\s+(?:at\s+)?(\d{1,2}[:.]\d{2})\s*\(?(CET|CEST)\)?", raw, re.I)
    if match:
        local = datetime.strptime(f"{match[1]} {match[2].replace('.', ':')}", "%d %B %Y %H:%M")
        offset = 2 if match[3].upper() == "CEST" else 1
        return local.replace(tzinfo=timezone(timedelta(hours=offset))).astimezone(timezone.utc), None
    return None, datetime.strptime(raw, "%d %B %Y").date()


def _opening(fields) -> datetime | None:
    term = fields.get("Opening date")
    tag = term.find("time") if term else None
    raw = tag.get("datetime") if tag else None
    if not raw and not _get(fields, "Opening date"):
        return None
    # The site's date-only <time> stores noon UTC as a display anchor,
    # not as evidence of an application opening time.
    if re.fullmatch(r"\d{1,2} [A-Za-z]+ \d{4}", _get(fields, "Opening date")):
        return datetime.strptime(_get(fields, "Opening date"), "%d %B %Y").replace(
            tzinfo=ZoneInfo("Europe/Brussels"))
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=ZoneInfo("Europe/Brussels"))


def _make_record(*, fields, title, url, status, source_hash, detail):
    identifier = _get(fields, "Reference").upper()
    # Programme-level labels with brackets or several references are not calls.
    if not title or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{2,127}", identifier) or status is None:
        raise ValueError("HaDEA call lacks title, reference or recognised status")
    try:
        exact, date_only = _deadline(_get(fields, "Deadline date"))
        opening = _opening(fields)
    except (ValueError, AttributeError):
        if status == OpportunityStatus.open:
            raise
        exact, date_only, opening = None, None, None
    if not detail and status == OpportunityStatus.open and exact is None and date_only is None:
        return None  # no open listing fallback without a future calendar boundary
    return Opportunity(
        source_id=SOURCE, external_id=identifier, title=title,
        funder="European Commission (HaDEA)", programme=_get(fields, "Funding programme") or None,
        primary_url=url, status=status, opening_at=opening, closing_at=exact, closing_date_only=date_only,
        funder_open_confirmed=status == OpportunityStatus.open, source_checked_at=datetime.now(timezone.utc),
        raw_source_hash=source_hash,
        provenance_note=("Official HaDEA call detail; applicant routes not inferred." if detail else
                         "Official HaDEA listing evidence; consult the call detail and verify applicant routes."),
    )


def parse_hadea_call(snapshot: FundingSnapshot) -> Opportunity | None:
    if not (url := _detail_url(snapshot.final_url)):
        raise ValueError("unexpected HaDEA call URL")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    title = soup.select_one("h1")
    fields = _fields(soup.select_one("main") or soup)
    status = {"open": OpportunityStatus.open, "closed": OpportunityStatus.closed,
              "forthcoming": OpportunityStatus.upcoming, "upcoming": OpportunityStatus.upcoming}.get(_get(fields, "Status").casefold())
    return _make_record(fields=fields, title=title.get_text(" ", strip=True) if title else "",
                        url=url, status=status, source_hash=snapshot.content_hash, detail=True)


async def _index_cards(index: str) -> tuple[list[str], dict[str, Opportunity], list[str]]:
    urls: list[str] = []
    notes: list[str] = []
    listed: dict[str, Opportunity] = {}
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
                status = {
                    "call status: open": OpportunityStatus.open,
                    "call status: closed": OpportunityStatus.closed,
                    "call status: forthcoming": OpportunityStatus.upcoming,
                    "call status: upcoming": OpportunityStatus.upcoming,
                }.get(status_label)
                if status is None:
                    continue
                if status == OpportunityStatus.open and url not in urls:
                    urls.append(url)
                try:
                    item = _make_record(fields=_fields(card), title=link.get_text(" ", strip=True),
                                        url=url, status=status, source_hash=snap.content_hash, detail=False)
                except (ValueError, AttributeError):
                    continue  # unrecognised group/date is not fallback evidence
                if item and (item.external_id not in listed or item.status != OpportunityStatus.open):
                    listed[item.external_id] = item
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

    return urls, listed, notes


async def collect_hadea_calls() -> tuple[tuple[Opportunity, ...], tuple[str, ...]]:
    # Keep the general index for closed-call overrides, and use the site's
    # current filter for coverage beyond the first pages of historical results.
    (general, general_listed, general_notes), (current, current_listed, notes) = await asyncio.gather(
        _index_cards(INDEX), _index_cards(CURRENT_INDEX),
    )
    notes.extend(note for note in general_notes if note != "HaDEA reached the configured page limit")
    listed = {**general_listed, **current_listed}
    # A known non-open state is never erased by an open card on another page.
    listed.update({key: value for evidence in (general_listed, current_listed)
                   for key, value in evidence.items() if value.status != OpportunityStatus.open})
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
    by_id = dict(listed)
    for item in results:
        if item is None:
            continue
        prior = by_id.get(item.external_id)
        if item.status != OpportunityStatus.open or prior is None or prior.status == OpportunityStatus.open:
            by_id[item.external_id] = item
        else:
            notes.append(f"HaDEA listing and detail disagree for {item.external_id}; not shown as open")
    return tuple(by_id.values()), tuple(sorted(notes))
