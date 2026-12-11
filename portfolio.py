"""Your portfolio: the stocks you watch, and the alert rules for them.

Saved to portfolio.json on the server (like settings.json), so every browser
sees the same list and the server can watch prices while no page is open.

    {"holdings": [{"ticker": "AAPL", "shares": 10, "cost": 182.5,
                   "above": 250, "below": 200, "muted": false, "note": "",
                   "added": "2026-12-07T21:00:00+00:00"}],
     "rules": {...see DEFAULT_RULES}}

shares, cost, above and below are optional (null). above / below are price
levels for that one stock; the rules apply to every stock in the list.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone

import config

TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")
MAX_HOLDINGS = 100

DEFAULT_RULES = {
    "enabled": True,      # master switch for every alert
    "dayMove": 5.0,       # % up or down on the day; fires again at each further step (5, 10, 15 ...). 0 = off
    "fastMove": 2.0,      # % move inside fastWindow minutes, measured from the low (up) or high (down). 0 = off
    "fastWindow": 15,     # minutes
    "relVolume": 3.0,     # times average volume. 0 = off
    "newHighLow": True,   # at a new 52-week high or low
}
# (low, high) for each number in DEFAULT_RULES; 0 always allowed (= off)
RULE_RANGES = {"dayMove": (0.5, 50), "fastMove": (0.25, 25), "fastWindow": (2, 120), "relVolume": (1.2, 50)}

_lock = threading.Lock()
_current: dict | None = None


class PortfolioError(ValueError):
    """Invalid portfolio data; the message is shown on the Portfolio page."""


def _num(value, what: str, positive: bool = True):
    """An optional number from the form: blank -> None; anything else must be finite (and above 0 if positive)."""
    if value in (None, ""):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise PortfolioError(f"{what} must be a number.") from None
    if n != n or n in (float("inf"), float("-inf")):
        raise PortfolioError(f"{what} must be a number.")
    if positive and n <= 0:
        raise PortfolioError(f"{what} must be more than 0.")
    return round(n, 6)


def _holding(h) -> dict:
    """Check one holding (a ticker string or an object) and fill in every field."""
    if isinstance(h, str):
        h = {"ticker": h}
    if not isinstance(h, dict):
        raise PortfolioError("Each holding must be an object with a ticker.")
    t = str(h.get("ticker", "")).strip().upper().lstrip("$")
    if not TICKER_RE.match(t):
        raise PortfolioError(f'"{t[:12]}" isn\'t a ticker (1 to 10 letters, digits, dots or dashes).')
    out = {
        "ticker": t,
        "shares": _num(h.get("shares"), f"{t} shares"),
        "cost": _num(h.get("cost"), f"{t} cost per share"),
        "above": _num(h.get("above"), f"{t} alert above"),
        "below": _num(h.get("below"), f"{t} alert below"),
        "muted": bool(h.get("muted", False)),
        "note": re.sub(r"\s+", " ", str(h.get("note") or "")).strip()[:120],
        "added": str(h.get("added") or datetime.now(timezone.utc).isoformat(timespec="seconds"))[:40],
    }
    if out["above"] is not None and out["below"] is not None and out["below"] >= out["above"]:
        raise PortfolioError(f"{t}: the \"below\" level must be under the \"above\" level.")
    return out


def _rules(r) -> dict:
    """Check the alert rules; missing ones take DEFAULT_RULES, numbers must be 0 (off) or in RULE_RANGES."""
    if r is None:
        return dict(DEFAULT_RULES)
    if not isinstance(r, dict):
        raise PortfolioError("rules must be an object.")
    out = dict(DEFAULT_RULES)
    for key in ("enabled", "newHighLow"):
        if key in r:
            out[key] = bool(r[key])
    for key, (lo, hi) in RULE_RANGES.items():
        if key not in r:
            continue
        n = _num(r[key], key, positive=False) or 0
        if key == "fastWindow":
            n = int(n)
            if not lo <= n <= hi:
                raise PortfolioError(f"The fast-move window must be {lo} to {hi} minutes.")
        elif n and not lo <= n <= hi:
            raise PortfolioError(f"{key} must be 0 (off) or between {lo} and {hi}.")
        out[key] = n
    return out


def validate(data) -> dict:
    """Check a whole portfolio from the page: holdings (duplicates dropped, at most MAX_HOLDINGS) and rules."""
    if not isinstance(data, dict):
        raise PortfolioError("The portfolio must be a JSON object.")
    raw = data.get("holdings", [])
    if not isinstance(raw, list):
        raise PortfolioError("holdings must be a list.")
    holdings, seen = [], set()
    for h in raw:
        h = _holding(h)
        if h["ticker"] in seen:
            continue
        seen.add(h["ticker"])
        holdings.append(h)
    if len(holdings) > MAX_HOLDINGS:
        raise PortfolioError(f"A portfolio can hold up to {MAX_HOLDINGS} stocks.")
    return {"holdings": holdings, "rules": _rules(data.get("rules"))}


def get() -> dict:
    """A copy of the current portfolio (loaded from portfolio.json on first use; empty if missing or invalid)."""
    global _current
    with _lock:
        if _current is None:
            try:
                _current = validate(json.loads(config.PORTFOLIO_FILE.read_text(encoding="utf-8")))
            except FileNotFoundError:
                _current = {"holdings": [], "rules": dict(DEFAULT_RULES)}
            except (ValueError, PortfolioError) as e:
                print(f"portfolio.json ignored ({e}); starting empty", flush=True)
                _current = {"holdings": [], "rules": dict(DEFAULT_RULES)}
        return json.loads(json.dumps(_current))


def save(data) -> dict:
    """Validate and write portfolio.json atomically (temp file, then rename)."""
    global _current
    p = validate(data)
    with _lock:
        tmp = config.PORTFOLIO_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(p, indent=2) + "\n", encoding="utf-8")
        tmp.replace(config.PORTFOLIO_FILE)
        _current = p
    return get()


def tickers() -> list[str]:
    """The portfolio's tickers, in the saved order."""
    return [h["ticker"] for h in get()["holdings"]]
