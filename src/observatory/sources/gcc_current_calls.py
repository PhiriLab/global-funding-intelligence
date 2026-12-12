"""Conservative extraction from the funder's Current Opportunities section."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from observatory.funding_adapter import FundingSnapshot
from observatory.funding_models import Opportunity, OpportunityStatus

HOST = "www.grandchallenges.ca"
SOURCE = "grand_challenges_canada"
DEADLINE = re.compile(
    r"portal by ([A-Za-z]+ \d{1,2}, \d{4}), at (\d{1,2}:\d{2}) ([ap])\.m\. ET"
    r" \((\d{1,2}:\d{2}) ([ap])\.m\. UTC\)", re.I,
)


def parse_gcc_current_calls(snapshot: FundingSnapshot, *, now: datetime) -> tuple[tuple[Opportunity, ...], tuple[str, ...]]:
    if urlparse(snapshot.final_url).netloc != HOST:
        raise ValueError("unexpected GCC index host")
    soup = BeautifulSoup(snapshot.text, "html.parser")
    headings = soup.find_all("h2")
    section = next((h for h in headings if h.get_text(" ", strip=True).casefold() == "current opportunities"), None)
    if section is None:
        if "there are currently no open funding opportunities" in soup.get_text(" ", strip=True).casefold():
            return (), ()
        return (), ("GCC current opportunities section not recognised.",)
    out = {}
    incomplete = False
    cards_seen = 0
    explicitly_empty = False
    for part in section.next_siblings:
        if getattr(part, "name", None) == "h2":
            break
        if not getattr(part, "name", None):
            continue
        if part.name == "p" and part.get_text(" ", strip=True).casefold().rstrip(".") in {
            "we do not have any open funding opportunities at the moment",
            "there are currently no open funding opportunities",
        }:
            explicitly_empty = True
        for heading in part.select(".wp-block-column h3"):
            cards_seen += 1
            card = heading.find_parent(class_="wp-block-column")
            links = [urlparse(urljoin(snapshot.final_url, a["href"])) for a in card.select("a[href]")]
            details = [u for u in links if u.scheme == "https" and u.netloc == HOST
                       and re.fullmatch(r"/funding-opportunity-[a-z0-9-]+/?", u.path)]
            deadline_text = [" ".join(p.get_text(" ", strip=True).split()) for p in card.find_all("p")
                             if any(urlparse(a["href"]).netloc == "gcc.fluxx.io" for a in p.select("a[href]"))]
            match = DEADLINE.search(" ".join(deadline_text))
            if len(details) != 1 or not match:
                incomplete = True
                continue
            try:
                date, local_time, local_pm, utc_time, utc_pm = match.groups()
                deadline = datetime.strptime(f"{date} {local_time} {local_pm.upper()}M", "%B %d, %Y %I:%M %p").replace(
                    tzinfo=ZoneInfo("America/Toronto")).astimezone(timezone.utc)
                stated_utc = datetime.strptime(f"{utc_time} {utc_pm.upper()}M", "%I:%M %p").time()
                if deadline.time() != stated_utc:
                    incomplete = True
                    continue
            except ValueError:
                incomplete = True
                continue
            if deadline <= now:
                continue
            url = details[0]._replace(query="", fragment="").geturl()
            out[details[0].path.rstrip("/")] = Opportunity(
                source_id=SOURCE, external_id=details[0].path.rstrip("/").rsplit("/", 1)[-1],
                title=heading.get_text(" ", strip=True), funder="Grand Challenges Canada",
                primary_url=url, status=OpportunityStatus.open, funder_open_confirmed=True,
                closing_at=deadline, source_checked_at=now, raw_source_hash=snapshot.content_hash,
                provenance_note="Official GCC Current Opportunities section and matching ET/UTC application deadline; eligibility not inferred.",
            )
    if explicitly_empty:
        if cards_seen:
            return (), ("GCC current section contains conflicting open-card and no-open notices.",)
        return (), ()
    notes = ("Some GCC current cards could not be verified; see the funder.",) if incomplete or not cards_seen else ()
    return tuple(out.values()), notes
