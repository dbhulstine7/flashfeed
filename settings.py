"""The filters you edit on the Settings page, saved to settings.json.

Kept on the server, not in the browser, so every browser (and every visitor,
if you put FlashFeed on your website) sees the same news and social filters.
"""
from __future__ import annotations

import json
import re
import threading

import config

DEFAULTS = {
    # A headline from any of these sources is shown (see "match" below).
    "sources": ["PR Newswire", "GlobeNewswire", "ACCESSWIRE", "Benzinga", "SEC", "FDA"],
    # Whole words in a headline or post. Plurals match too.
    "keywords": ["SEC", "FDA", "Acquisition", "BuyBack", "Contract", "Listing", "Delisting",
                 "Compliance", "IPO", "Merger", "Partnership", "Earning", "Beat", "Miss",
                 "Investigation", "Probe", "Approval", "Bankruptcy"],
    # any: listed source OR keyword. both: listed source AND keyword.
    # sources: listed source only. keywords: keyword only.
    "match": "any",
    "maxAgeDays": 3,
    "subreddits": ["stocks", "wallstreetbets", "investing", "StockMarket", "pennystocks",
                   "biotechplays", "Shortsqueeze"],
    "xCashtagsOnly": True,
}
MATCH_MODES = ("any", "both", "sources", "keywords")
SUB_RE = re.compile(r"^[A-Za-z0-9_]{2,21}$")

_lock = threading.Lock()
_current: dict | None = None


class SettingsError(ValueError):
    """Invalid settings; the message is shown on the Settings page."""


def _clean_list(value, name: str, limit: int, max_len: int = 60) -> list[str]:
    """Trim, de-duplicate (case-insensitively) and length-check one list from the Settings form."""
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list):
        raise SettingsError(f"{name} must be a list.")
    out, seen = [], set()
    for item in value:
        s = re.sub(r"\s+", " ", str(item)).strip()
        if not s or s.lower() in seen:
            continue
        if len(s) > max_len:
            raise SettingsError(f'"{s[:30]}…" in {name} is longer than {max_len} characters.')
        seen.add(s.lower())
        out.append(s)
    if len(out) > limit:
        raise SettingsError(f"{name} can hold up to {limit} entries.")
    return out


def validate(data: dict) -> dict:
    """Check a settings object from the page; missing keys take their defaults. Raises SettingsError."""
    if not isinstance(data, dict):
        raise SettingsError("Settings must be a JSON object.")
    s = dict(DEFAULTS)
    if "sources" in data:
        s["sources"] = _clean_list(data["sources"], "Sources", 40)
    if "keywords" in data:
        s["keywords"] = _clean_list(data["keywords"], "Keywords", 60)
    if "match" in data:
        if data["match"] not in MATCH_MODES:
            raise SettingsError("match must be one of " + ", ".join(MATCH_MODES) + ".")
        s["match"] = data["match"]
    if "maxAgeDays" in data:
        try:
            days = int(data["maxAgeDays"])
        except (TypeError, ValueError):
            raise SettingsError("maxAgeDays must be a whole number of days.") from None
        if not 1 <= days <= 7:                     # X recent search only reaches back 7 days
            raise SettingsError("maxAgeDays must be between 1 and 7.")
        s["maxAgeDays"] = days
    if "subreddits" in data:
        subs = [x.removeprefix("r/").removeprefix("/r/") for x in _clean_list(data["subreddits"], "Subreddits", 25, 24)]
        bad = [x for x in subs if not SUB_RE.match(x)]
        if bad:
            raise SettingsError(f'"{bad[0]}" isn\'t a subreddit name (letters, digits and _ only).')
        s["subreddits"] = subs
    if "xCashtagsOnly" in data:
        s["xCashtagsOnly"] = bool(data["xCashtagsOnly"])
    return s


def get() -> dict:
    """The current settings (loaded from settings.json on first use, defaults if missing or invalid)."""
    global _current
    with _lock:
        if _current is None:
            try:
                _current = validate(json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8")))
            except FileNotFoundError:
                _current = dict(DEFAULTS)
            except (ValueError, SettingsError) as e:
                print(f"settings.json ignored ({e}); using defaults", flush=True)
                _current = dict(DEFAULTS)
        return json.loads(json.dumps(_current))     # a copy callers can't mutate


def save(data: dict) -> dict:
    """Validate and write settings.json atomically (temp file, then rename)."""
    global _current
    s = validate(data)
    with _lock:
        tmp = config.SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
        tmp.replace(config.SETTINGS_FILE)
        _current = s
    return get()
