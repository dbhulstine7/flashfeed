"""StockTwits: the public symbol stream, the same messages stocktwits.com/symbol/TICKER shows.

    GET https://api.stocktwits.com/api/2/streams/symbol/{TICKER}.json
        ?limit=30            newest 30 messages
        &max=<id>            older than id (page back)
        &since=<id>          newer than id (catch up)

No key. StockTwits allows about 200 unauthenticated calls an hour per IP, so
this module is careful with them:

  * one in-memory store per ticker; a ticker is asked again at most every
    STOCKTWITS_POLL seconds however many tabs or charts want it;
  * after the first fill it only asks for messages newer than the newest it
    holds (since=), paging back only to close a gap;
  * a sliding one-hour counter stops at STOCKTWITS_HOURLY calls and serves
    what it already has until the hour frees up;
  * the screener's sentiment columns are filled from tickers already held,
    plus a slow background refresh of the top STOCKTWITS_SCREENER_TOP rows.

Chart history: the sentiment line is a rolling window over the price bars,
so the chart asks refresh() to page back toward its first bar (back_to), up to
STOCKTWITS_CHART_PAGES calls a refresh and STOCKTWITS_CHART_BACKFILL_MAX pages
per ticker. Each chart reload pages a little further, so the line reaches back
over successive loads as far as the hourly budget allows. A quiet ticker reaches
months back; a busy one (30 messages a page) only hours. Messages are kept
STOCKTWITS_KEEP_DAYS days; bodies older than two days are dropped to save memory.

Watchers: the API gives only today's watchlist count, not its history, so
every fetch records a reading in stocktwits_watchers.json. The watchers line
on the chart grows from the first time the server sees a ticker.

Where the data shows up on the page:
  * Social > Stocktwits density (messages and pace)    <- stream()
  * Charts: sentiment and watchers lines                <- chart_social()
  * Screener Sentiment view, Social bullish/bearish     <- enrich_screener()
"""
from __future__ import annotations

import bisect
import json
import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from datetime import datetime, timezone

import config
from sources.web import SourceError, get_json

PAGE = 30                                   # the most the public stream returns per call
DAY = 86400
KEEP = config.STOCKTWITS_KEEP_DAYS * DAY    # messages older than this are dropped
BODY_DAYS = 2 * DAY                         # older messages keep their counts but not their text
MAX_MSGS = 20000                            # per ticker
MAX_TICKERS = 150                           # least recently used tickers are forgotten past this
WATCH_FILE = config.ROOT / "stocktwits_watchers.json"
TF_SECONDS = {"i1": 60, "i3": 180, "i5": 300, "i15": 900, "i30": 1800, "h": 3600,
              "d": DAY, "w": 7 * DAY, "m": 31 * DAY}

_store: OrderedDict[str, dict] = OrderedDict()
_store_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_calls: deque[float] = deque()              # times of calls in the last hour
_calls_lock = threading.Lock()
_status = {"error": None, "errorAt": None, "lastOk": None}
_warming = threading.Lock()
_watch: dict[str, list] | None = None
_watch_lock = threading.Lock()
_watch_saved = 0.0


# --------------------------------------------------------------------------
# call budget
# --------------------------------------------------------------------------
def usage() -> dict:
    """StockTwits calls made in the last hour -> {used, limit}."""
    with _calls_lock:
        cut = time.time() - 3600
        while _calls and _calls[0] < cut:
            _calls.popleft()
        return {"used": len(_calls), "limit": config.STOCKTWITS_HOURLY}


def _spend() -> bool:
    """Reserve one call from the hourly budget; False if it's used up."""
    with _calls_lock:
        cut = time.time() - 3600
        while _calls and _calls[0] < cut:
            _calls.popleft()
        if len(_calls) >= config.STOCKTWITS_HOURLY:
            return False
        _calls.append(time.time())
        return True


def status() -> dict:
    """Budget, number of tickers held and the last error, for the Settings page."""
    return {"enabled": config.STOCKTWITS_ENABLED, "budget": usage(), "tickers": len(_store),
            "error": _status["error"], "errorAt": _status["errorAt"], "lastOk": _status["lastOk"]}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def symbol_of(ticker: str) -> str:
    """Finviz writes class shares BRK-B; StockTwits writes BRK.B."""
    return ticker.upper().replace("-", ".")


def _get(ticker: str, **params) -> dict:
    """One call to the symbol stream (limit, since, max), counted against the budget."""
    if not _spend():
        raise SourceError(f"StockTwits hourly budget reached ({config.STOCKTWITS_HOURLY} calls); "
                          "showing what's already loaded until it frees up.")
    q = {"limit": str(PAGE), **{k: str(v) for k, v in params.items() if v is not None}}
    url = f"{config.STOCKTWITS_BASE}/streams/symbol/{urllib.parse.quote(symbol_of(ticker))}.json?" + urllib.parse.urlencode(q)
    headers = {"Accept": "application/json", "User-Agent": config.STOCKTWITS_USER_AGENT}
    try:
        data = get_json(url, headers=headers, name="StockTwits")
    except SourceError as e:
        code = getattr(e, "status", None)
        if code == 404:
            err = SourceError(f"StockTwits has no symbol {symbol_of(ticker)}.")
            err.status = 404
            raise err from None
        if code == 429:
            msg = "StockTwits rate limit hit (429); waiting before asking again."
        elif code == 403:
            msg = ("StockTwits refused the request (403). Its public API sometimes blocks scripts; "
                   "try again later, or set STOCKTWITS_USER_AGENT in .env.")
        else:
            msg = str(e)
        _status.update(error=msg, errorAt=datetime.now(timezone.utc).isoformat())
        err = SourceError(msg)
        err.status = code
        raise err from None
    status_code = ((data.get("response") or {}).get("status")) if isinstance(data, dict) else None
    if status_code and status_code != 200:
        errs = "; ".join(e.get("message", "") for e in data.get("errors") or []) or f"status {status_code}"
        raise SourceError(f"StockTwits: {errs}")
    _status.update(error=None, lastOk=datetime.now(timezone.utc).isoformat())
    return data


# --------------------------------------------------------------------------
# per-ticker store
# --------------------------------------------------------------------------
def _ts(s: str | None) -> float | None:
    """ISO time -> epoch seconds, or None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _slim(m: dict) -> dict | None:
    """Keep the fields the page reads, in StockTwits' own shape."""
    t = _ts(m.get("created_at"))
    if m.get("id") is None or t is None:
        return None
    sent = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
    return {"id": int(m["id"]), "created_at": m["created_at"], "body": (m.get("body") or "")[:1000],
            "user": {"username": (m.get("user") or {}).get("username") or "unknown"},
            "entities": {"sentiment": {"basic": sent} if sent in ("Bullish", "Bearish") else None},
            "_t": t, "_s": 1 if sent == "Bullish" else -1 if sent == "Bearish" else 0}


def _entry(ticker: str) -> dict:
    """The store entry for a ticker, created if new; the least recently used are evicted past MAX_TICKERS."""
    with _store_lock:
        e = _store.get(ticker)
        if e is None:
            e = {"msgs": {}, "newest": None, "oldest": None, "from": None, "title": "", "watchers": None,
                 "fetched": 0.0, "error": None, "missing": False, "sorted": None, "backfilled": 0}
            _store[ticker] = e
            _locks[ticker] = threading.Lock()
            while len(_store) > MAX_TICKERS:
                old, _ = _store.popitem(last=False)
                _locks.pop(old, None)
        else:
            _store.move_to_end(ticker)
        return e


def _absorb(e: dict, data: dict) -> list[dict]:
    """Merge one API page into a ticker's entry; returns the messages it contained."""
    sym = data.get("symbol") or {}
    if sym.get("title"):
        e["title"] = sym["title"]
    if sym.get("watchlist_count") is not None:
        e["watchers"] = int(sym["watchlist_count"])
    got = [m for m in (_slim(x) for x in data.get("messages") or []) if m]
    for m in got:
        e["msgs"][m["id"]] = m
    if got:
        ids = [m["id"] for m in got]
        e["newest"] = max(ids + ([e["newest"]] if e["newest"] else []))
        e["oldest"] = min(ids + ([e["oldest"]] if e["oldest"] else []))
    e["sorted"] = None
    return got


def _trim(e: dict) -> None:
    """Drop messages older than KEEP (7 days) or beyond MAX_MSGS, and move the coverage start up."""
    cut = time.time() - KEEP
    msgs = e["msgs"]
    old = time.time() - BODY_DAYS
    for m in msgs.values():                               # only the Social page reads text, and only the last day
        if m["_t"] < old and m["body"]:
            m["body"] = ""
    if len(msgs) > MAX_MSGS or any(m["_t"] < cut for m in msgs.values()):
        keep = sorted((m for m in msgs.values() if m["_t"] >= cut), key=lambda m: m["id"])
        e["from"] = max(e["from"] or 0, cut)
        if len(keep) > MAX_MSGS:
            keep = keep[-MAX_MSGS:]
            e["from"] = max(e["from"], keep[0]["_t"])
        e["msgs"] = {m["id"]: m for m in keep}
        e["oldest"] = keep[0]["id"] if keep else e["oldest"]
        e["sorted"] = None


def _sorted(e: dict) -> list[dict]:
    """The entry's messages by time, cached until the entry changes."""
    if e["sorted"] is None:
        e["sorted"] = sorted(e["msgs"].values(), key=lambda m: m["_t"])
    return e["sorted"]


def refresh(ticker: str, pages: int | None = None, back_to: float | None = None, quiet: bool = False,
            backfill_max: int | None = None) -> dict:
    """Bring one ticker up to date, within the poll interval and the hourly budget.

    pages         most calls this refresh may make
    back_to       page back until the held history reaches this time (epoch s; default 24h ago)
    quiet         swallow errors (the store keeps what it had) instead of raising
    backfill_max  most pages ever read back for this ticker (default STOCKTWITS_BACKFILL_MAX)
    """
    backfill_max = config.STOCKTWITS_BACKFILL_MAX if backfill_max is None else backfill_max
    ticker = ticker.upper()
    e = _entry(ticker)
    lock = _locks.get(ticker) or threading.Lock()
    pages = pages or config.STOCKTWITS_BACKFILL_PAGES
    with lock:
        if time.time() - e["fetched"] < config.STOCKTWITS_POLL:
            return e
        if e["missing"] and time.time() - e["fetched"] < 3600:
            return e
        try:
            target = back_to if back_to is not None else time.time() - DAY
            n = 0
            if e["newest"] is None:                                     # first fill: the newest page
                data = _get(ticker)
                got = _absorb(e, data)
                n = 1
                more = (data.get("cursor") or {}).get("more", len(got) >= PAGE)
                held = _sorted(e)
                e["from"] = held[0]["_t"] if held and more else 0.0     # 0: StockTwits had nothing older
            else:                                                       # catch up, closing any gap
                newest_before = e["newest"]
                data = _get(ticker, since=newest_before)
                got = _absorb(e, data)
                n = 1
                while len(got) >= PAGE and n < pages and min(m["id"] for m in got) > newest_before + 1:
                    data = _get(ticker, max=min(m["id"] for m in got) - 1, since=newest_before)
                    got = _absorb(e, data)
                    n += 1
                if len(got) >= PAGE and n >= pages:                    # still a gap: say so by moving coverage up
                    after = [m["_t"] for m in e["msgs"].values() if m["id"] > newest_before]
                    if after:
                        e["from"] = max(e["from"] or 0, min(after))
            # Page back toward target (24h unless asked otherwise), within this refresh's calls.
            while (n < pages and e["from"] and e["from"] > target and e["oldest"]
                   and e["backfilled"] < backfill_max
                   and usage()["used"] < config.STOCKTWITS_HOURLY * 0.6):   # keep the rest of the hour for catching up
                held = _sorted(e)
                if not held or e["from"] > held[0]["_t"] + 1:          # a gap above the oldest message: paging back won't close it
                    break
                data = _get(ticker, max=e["oldest"] - 1)
                got = _absorb(e, data)
                n += 1
                e["backfilled"] += 1
                more = (data.get("cursor") or {}).get("more", len(got) >= PAGE)
                held = _sorted(e)
                e["from"] = held[0]["_t"] if got and more else (0.0 if not more else e["from"])
                if not got:
                    break
            e["error"] = None
            _record_watchers(ticker, e["watchers"])
        except SourceError as err:
            e["error"] = str(err)
            if getattr(err, "status", None) == 404:
                e["missing"] = True
            e["fetched"] = time.time()
            if not quiet:
                raise
            return e
        e["fetched"] = time.time()
        _trim(e)
        return e


# --------------------------------------------------------------------------
# watcher history (the API only gives today's count)
# --------------------------------------------------------------------------
def _load_watch() -> dict:
    """Watcher readings {ticker: [[epoch, count], ...]}, loaded from disk once."""
    global _watch
    if _watch is None:
        try:
            _watch = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
            if not isinstance(_watch, dict):
                _watch = {}
        except (FileNotFoundError, ValueError):
            _watch = {}
    return _watch


def _record_watchers(ticker: str, count: int | None) -> None:
    """Append a watcher reading; saved to disk at most once a minute."""
    global _watch_saved
    if count is None:
        return
    with _watch_lock:
        w = _load_watch()
        rows = w.setdefault(ticker, [])
        now = int(time.time())
        # An unchanged count keeps two rows, when it was first seen and when it was last seen,
        # so a steady count still spans bars and draws a flat line. (Moving a single row's time
        # left one reading forever while the count held, and the watchers line never drew.)
        if (len(rows) >= 2 and rows[-1][1] == count and rows[-2][1] == count
                and now - rows[-1][0] < 300):
            rows[-1][0] = now
        else:
            rows.append([now, count])
        del rows[:-3000]
        if time.time() - _watch_saved > 60:
            try:
                tmp = WATCH_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(w, separators=(",", ":")), encoding="utf-8")
                tmp.replace(WATCH_FILE)
                _watch_saved = time.time()
            except OSError:
                pass


def _watch_rows(ticker: str) -> list:
    """A copy of one ticker's watcher readings."""
    with _watch_lock:
        return list(_load_watch().get(ticker, []))


# --------------------------------------------------------------------------
# the three functions the server calls
# --------------------------------------------------------------------------
def _public(m: dict) -> dict:
    """A message without the private _t/_s helper fields."""
    return {k: v for k, v in m.items() if not k.startswith("_")}


def stream(ticker: str, since: int | None = None) -> dict:
    """-> /api/stream: StockTwits' own stream JSON for the Social page.

        {"symbol":   {"symbol", "title", "watchlist_count"},
         "messages": [{id, created_at, body, user: {username}, entities: {sentiment}}],
         "covered_from": ISO time the held history starts}

    With since, only messages with id > since. Without it, the last 25 hours.
    """
    e = refresh(ticker, back_to=time.time() - DAY, quiet=bool(e_held(ticker)))
    if e["missing"]:
        raise SourceError(e["error"] or f"StockTwits has no symbol {symbol_of(ticker)}.")
    if e["error"] and not e["msgs"]:                           # nothing to show: let the page say why
        raise SourceError(e["error"])
    held = _sorted(e)
    if since is not None:
        out = [m for m in held if m["id"] > since]
    else:
        cut = time.time() - DAY - 3600
        out = [m for m in held if m["_t"] >= cut]
    out = out[-3000:]
    frm = e["from"]
    return {"symbol": {"symbol": symbol_of(ticker), "title": e["title"], "watchlist_count": e["watchers"]},
            "messages": [_public(m) for m in reversed(out)],
            "covered_from": datetime.fromtimestamp(frm, timezone.utc).isoformat() if frm else None,
            "note": e["error"]}


def note(ticker: str) -> str | None:
    """The last StockTwits problem for this ticker, if its latest refresh failed."""
    e = _store.get(ticker.upper())
    return e["error"] if e else None


def e_held(ticker: str) -> bool:
    """True if any messages are already held for this ticker."""
    e = _store.get(ticker.upper())
    return bool(e and e["msgs"])


def chart_social(ticker: str, tf: str, bars: list[dict]) -> list[dict]:
    """-> the "social" half of /api/chart. One row per price bar, same t:

        [{"t": bar_t, "bull": n | None, "bear": n | None, "messages": n | None, "watchers": n | None}]

    Pages back toward the first bar so the rolling window can run over the
    price history. Bars older than the held history get None (a gap), not zero.
    The last bar runs to now: posts and watcher readings after the close (a
    weekend, overnight) count for the latest bar instead of falling outside
    every bar. Errors are swallowed so a StockTwits problem never blanks the
    price chart.
    """
    if not bars:
        return []
    first = bars[0]["t"] / 1000
    e = refresh(ticker, quiet=True, back_to=first,
                pages=max(config.STOCKTWITS_BACKFILL_PAGES, config.STOCKTWITS_CHART_PAGES),
                backfill_max=max(config.STOCKTWITS_BACKFILL_MAX, config.STOCKTWITS_CHART_BACKFILL_MAX))
    step = TF_SECONDS.get(tf, DAY) * 1000
    now_ms = time.time() * 1000
    starts = [b["t"] for b in bars]
    ends = starts[1:] + [max(starts[-1] + step, now_ms + 1)]
    held = _sorted(e)
    times = [m["_t"] * 1000 for m in held]
    covered = (e["from"] or 0) * 1000 if held or e["from"] is not None else None
    wrows = _watch_rows(ticker.upper())
    wt = [r[0] * 1000 for r in wrows]
    out = []
    for t0, t1 in zip(starts, ends):
        row = {"t": t0, "bull": None, "bear": None, "messages": None, "watchers": None}
        if covered is not None and t1 > covered and t0 <= time.time() * 1000:
            a, b = bisect.bisect_left(times, t0), bisect.bisect_left(times, t1)
            chunk = held[a:b]
            row["bull"] = sum(1 for m in chunk if m["_s"] > 0)
            row["bear"] = sum(1 for m in chunk if m["_s"] < 0)
            row["messages"] = len(chunk)
        j = bisect.bisect_left(wt, t1) - 1                    # the last reading taken inside this bar
        if j >= 0 and wt[j] >= t0:
            row["watchers"] = wrows[j][1]
        out.append(row)
    return out


def chart_from(ticker: str) -> str | None:
    """When the held message history for ticker starts: an ISO time, "all" when
    StockTwits had nothing older, None before the first load."""
    e = _store.get(ticker.upper())
    if not e or e["from"] is None:
        return None
    return datetime.fromtimestamp(e["from"], timezone.utc).isoformat() if e["from"] else "all"


def _scores(e: dict) -> dict:
    """Sentiment scores for the screener: (bullish - bearish) / tagged messages,
    for the last 24h and for everything held, plus messages per day."""
    if e["from"] is None:                                     # never loaded
        return {}
    held = _sorted(e)
    now = time.time()
    frm = e["from"]
    day = [m for m in held if m["_t"] >= now - DAY]
    span = now - max(frm, now - DAY)
    if span >= DAY - 60:
        per_day = len(day)
    elif span > 600 and day:
        per_day = round(len(day) * DAY / span)                # held less than a day: scale the pace up
    else:
        per_day = None

    def score(ms, need):
        # -1 (all bearish) .. +1 (all bullish); None until `need` tagged messages exist
        bull = sum(1 for m in ms if m["_s"] > 0)
        bear = sum(1 for m in ms if m["_s"] < 0)
        return round((bull - bear) / (bull + bear), 2) if bull + bear >= need else None

    return {"socialSentiment": score(day, 3), "avgSentiment": score(held, 5), "messages": per_day,
            "watchers": e["watchers"]}


def enrich_screener(rows: list[dict]) -> None:
    """Fill socialSentiment (-1..1, last 24h), avgSentiment (-1..1, all held,
    up to 7 days) and messages (per 24h) from tickers already held, and refresh
    the top STOCKTWITS_SCREENER_TOP rows in the background, slowly."""
    for r in rows:
        e = _store.get(str(r.get("ticker", "")).upper())
        if e and (e["msgs"] or e["from"] is not None):
            for k, v in _scores(e).items():
                if v is not None:
                    r[k] = v
    top = [r["ticker"] for r in rows[:config.STOCKTWITS_SCREENER_TOP] if r.get("ticker")]
    if top and _warming.acquire(blocking=False):
        threading.Thread(target=_warm, args=(top,), daemon=True).start()


def _warm(tickers: list[str]) -> None:
    """Background thread: refresh the top screener tickers, using at most half the hourly budget."""
    try:
        for t in tickers:
            u = usage()
            if u["used"] >= u["limit"] * 0.5:                  # leave the rest of the hour for pages you open
                return
            e = _store.get(t.upper())
            if e and time.time() - e["fetched"] < config.STOCKTWITS_SCREENER_POLL:
                continue
            refresh(t, pages=2, quiet=True)
            time.sleep(1.0)
    finally:
        _warming.release()
