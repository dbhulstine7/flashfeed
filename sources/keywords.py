"""Keyword and source matching for the News page and the social keyword feed.

Keywords match whole words, case-insensitively, with plural endings:
    Merger    -> Merger, Mergers, merger
    Earning   -> Earning, Earnings
    BuyBack   -> buyback, buy-back, buy back, Buybacks   (a capital inside a word marks a split)
    "PR Newswire" -> PR Newswire, PR-Newswire, PRNewswire
Short all-capital keywords (SEC, FDA, IPO) match only in capitals, so "sec"
in "10 sec delay" doesn't count, but IPOs does.

Sources match the provider name loosely: spacing, case and punctuation are
ignored, and a few renamed wires have aliases (ACCESSWIRE is now "ACCESS Newswire").
"""
from __future__ import annotations

import re
from functools import lru_cache

ALIASES = {
    "accesswire": ("accesswire", "accessnewswire"),
    "accessnewswire": ("accesswire", "accessnewswire"),
    "globenewswire": ("globenewswire",),
    "prnewswire": ("prnewswire",),
    "businesswire": ("businesswire",),
    "benzinga": ("benzinga",),
    "sec": ("sec", "securitiesandexchangecommission"),
    "fda": ("fda", "foodanddrugadministration"),
}


def _norm(s: str) -> str:
    """Lower-case and drop everything but letters and digits: "PR-Newswire" -> "prnewswire"."""
    return "".join(ch for ch in s.lower() if ch.isalnum())


@lru_cache(maxsize=512)
def _pattern(kw: str) -> re.Pattern:
    """Compile the regex for one keyword (cached, since the same keywords are
    checked against thousands of headlines).

    Each word may be split at an inner capital (BuyBack -> Buy[ -]?Back), words
    may be joined by spaces or dashes, and an optional plural or possessive
    ending is allowed. The look-arounds make it match whole words only."""
    words = kw.split()
    parts = []
    for w in words:
        pieces = re.split(r"(?<=[a-z])(?=[A-Z])", w)          # BuyBack -> Buy, Back
        parts.append(r"[\s\-]?".join(re.escape(p) for p in pieces))
    body = r"[\s\-]*".join(parts)
    flags = 0 if (kw.isupper() and len(kw.replace(" ", "")) <= 5) else re.IGNORECASE
    return re.compile(r"(?<![A-Za-z0-9])(" + body + r")(?:e?s|'s)?(?![A-Za-z0-9])", flags)


def find_keywords(text: str, keywords: list[str]) -> tuple[list[str], list[list[int]]]:
    """-> (keywords found, [[start, end], ...] spans to highlight, merged and sorted)."""
    found, spans = [], []
    if not text:
        return found, spans
    for kw in keywords:
        hits = [m.span() for m in _pattern(kw).finditer(text)]
        if hits:
            found.append(kw)
            spans.extend(hits)
    spans.sort()
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return found, merged


def match_source(source: str, entries: list[str]) -> list[str]:
    """Which Settings source entries this provider name counts as."""
    if not source:
        return []
    ns, tokens = _norm(source), set(re.findall(r"[a-z0-9]+", source.lower()))
    out = []
    for entry in entries:
        ne = _norm(entry)
        if not ne:
            continue
        for cand in ALIASES.get(ne, (ne,)):
            # Short names (SEC, FDA) must be a whole word of the source, not part of one.
            if (cand in tokens or cand == ns) if len(cand) <= 4 else cand in ns:
                out.append(entry)
                break
    return out


def include(match: str, sources: list[str], keywords: list[str]) -> bool:
    """Apply the Settings matching rule (any / both / sources / keywords) to one headline."""
    if match == "both":
        return bool(sources) and bool(keywords)
    if match == "sources":
        return bool(sources)
    if match == "keywords":
        return bool(keywords)
    return bool(sources) or bool(keywords)


def cashtags(text: str) -> list[str]:
    """The $TICKER symbols in a post, upper-cased, first 8, no repeats."""
    seen = []
    for t in re.findall(r"(?<![A-Za-z0-9$])\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)(?![A-Za-z0-9])", text or ""):
        t = t.upper()
        if t not in seen:
            seen.append(t)
    return seen[:8]
