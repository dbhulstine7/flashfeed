"""SEC and FDA press releases, from the agencies' own RSS feeds (free, no key).

Each item comes back with source "SEC" or "FDA", so the News page shows it
whenever SEC or FDA is in the Sources list on the Settings page.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import config
from sources.web import SourceError, request

FEEDS = {
    "SEC": lambda: (config.SEC_RSS, config.SEC_USER_AGENT),
    "FDA": lambda: (config.FDA_RSS, ""),
}


def available(name: str) -> tuple[bool, str | None]:
    """Can this feed be read? -> (ok, reason shown on the page when it can't)."""
    if name == "SEC" and not config.SEC_USER_AGENT:
        return False, 'Set SEC_USER_AGENT in .env ("Your Name your@email.com"); the SEC refuses requests without it.'
    return True, None


def press_releases(name: str) -> list[dict]:
    """Download one agency RSS feed -> [{title, url, source, published, tickers}]."""
    url, agent = FEEDS[name]()
    headers = {"Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.5"}
    if agent:
        headers["User-Agent"] = agent
    body, _ = request(url, headers=headers, name=f"The {name} feed")
    if b"<!DOCTYPE" in body[:2000] or b"<!ENTITY" in body[:4000]:
        raise SourceError(f"The {name} feed sent a web page instead of RSS.")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise SourceError(f"The {name} feed sent RSS that couldn't be read.") from None

    items = []
    for it in root.iter("item"):
        title = html.unescape((it.findtext("title") or "").strip())
        link = (it.findtext("link") or "").strip()
        when = None
        raw = it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date")
        if raw:
            try:
                when = parsedate_to_datetime(raw.strip())
            except (TypeError, ValueError):
                when = None
        if title and link.startswith("http"):
            items.append({"title": re.sub(r"\s+", " ", title), "url": link, "source": name,
                          "published": when.isoformat() if when else None, "tickers": []})
    return items
