"""Finviz Elite export API -> the JSON shapes the FlashFeed page reads.

Three calls, all plain HTTPS GETs that return CSV (see the Finviz "Screener /
Stock / News API" pages):

    /export/screener?<filters>&auth=TOKEN   -> screener()   -> /api/screener
    /export/stock?t=MSFT&p=d&auth=TOKEN     -> chart()      -> /api/chart
    /export/news?v=3&t=MSFT&auth=TOKEN      -> news()       -> /api/news

Columns are matched by header name, not position, so a different column
order or a missing column just leaves that field as null on the page.
"""
from __future__ import annotations

import csv
import io
import statistics
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone, tzinfo

import config
from sources.web import SourceError


class _USEastern(tzinfo):
    """US Eastern time with the post-2007 daylight-saving rules.

    Used only when the system has no time zone database: Windows ships without
    one, and zoneinfo then needs the optional `tzdata` package. DST runs from
    2:00 on the second Sunday of March to 2:00 on the first Sunday of November.
    """

    @staticmethod
    def _sunday(year: int, month: int, nth: int) -> datetime:
        """2:00 on the nth Sunday of the month (when US clocks change)."""
        first = datetime(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1), hours=2)

    def dst(self, dt):
        if dt is None:
            return timedelta(0)
        naive = dt.replace(tzinfo=None)
        start, end = self._sunday(dt.year, 3, 2), self._sunday(dt.year, 11, 1)
        return timedelta(hours=1) if start <= naive < end else timedelta(0)

    def utcoffset(self, dt):
        return timedelta(hours=-5) + self.dst(dt)

    def tzname(self, dt):
        return "EDT" if self.dst(dt) else "EST"


def _eastern() -> tzinfo:
    """America/New_York from the system database, or the built-in fallback above."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception:                        # ZoneInfoNotFoundError on Windows without tzdata
        return _USEastern()


EASTERN = _eastern()                         # Finviz timestamps are US Eastern
TIMEOUT = 20
# The screener's Charts tab asks for up to 20 charts at once. The cache keeps
# that to one Finviz call per ticker, and this gate keeps those calls from all
# going out together, which Finviz can answer with 429.
_GATE = threading.BoundedSemaphore(config.FINVIZ_PARALLEL)


class FinvizError(SourceError):
    """A Finviz problem worth showing on the page as-is."""


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def _get_csv(path: str, params: dict) -> list[dict]:
    """Call one Finviz export endpoint and return its CSV rows as dicts.

    The token is added here and never logged or sent to the browser. At most
    FINVIZ_PARALLEL calls run at once (the _GATE semaphore)."""
    if not config.FINVIZ_TOKEN:
        raise FinvizError("FINVIZ_TOKEN is not set. Copy .env.example to .env and paste your Finviz API token.")
    query = urllib.parse.urlencode({**params, "auth": config.FINVIZ_TOKEN}, safe=",")
    url = f"{config.FINVIZ_BASE}{path}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "FlashFeed-local/1.0", "Accept": "text/csv"})
    try:
        with _GATE, urllib.request.urlopen(req, timeout=TIMEOUT) as res:   # follows the 301 from legacy .ashx URLs
            body = res.read().decode("utf-8-sig", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise FinvizError(f"Finviz refused the request ({e.code}). Check FINVIZ_TOKEN and your Elite subscription.") from None
        if e.code == 429:
            raise FinvizError("Finviz rate limit hit (429). Raise the CACHE_* seconds in .env.") from None
        raise FinvizError(f"Finviz responded {e.code} for {path}.") from None
    except urllib.error.URLError as e:
        raise FinvizError(f"Couldn't reach Finviz: {e.reason}") from None

    if body.lstrip().startswith("<"):
        # An invalid or expired token gets the login page back with status 200.
        raise FinvizError("Finviz sent a web page instead of CSV. The API token is probably wrong or expired.")
    return list(csv.DictReader(io.StringIO(body)))


# --------------------------------------------------------------------------
# value parsing
# --------------------------------------------------------------------------
def _key(header: str) -> str:
    """Normalize a CSV header for lookup: "P/E" -> "pe", "52W High" -> "52whigh"."""
    return "".join(ch for ch in header.lower() if ch.isalnum())


def _num(value) -> float | None:
    """"1,234.5" or "12.3%" -> float; blanks, "-" and "N/A" -> None."""
    if value is None:
        return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if s in ("", "-", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_time(s: str) -> datetime | None:
    """Parse the date formats Finviz uses, as US Eastern time."""
    s = (s or "").strip()
    for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=EASTERN)
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------
# screener -> /api/screener
# --------------------------------------------------------------------------
# Finviz custom-view column ids for every field the dashboard shows.
COLUMNS = "1,2,3,4,6,7,8,9,10,11,13,17,18,21,48,49,52,53,54,57,58,59,60,61,63,64,65,66,67"

# normalized header -> dashboard field. Long and short Finviz labels both listed.
FIELDS = {
    "ticker": "ticker", "company": "company", "sector": "sector", "industry": "industry",
    "marketcap": "marketCap", "pe": "pe", "forwardpe": "fwdPe", "fwdpe": "fwdPe", "peg": "peg",
    "ps": "ps", "pb": "pb", "pfreecashflow": "pfcf", "pfcf": "pfcf",
    "epsgrowththisyear": "epsThisY", "epsthisy": "epsThisY",
    "epsgrowthnextyear": "epsNextY", "epsnexty": "epsNextY",
    "salesgrowthpast5years": "sales5y", "salespast5y": "sales5y",
    "beta": "beta", "averagetruerange": "atr", "atr": "atr", "atr14": "atr",
    "20daysimplemovingaverage": "sma20", "sma20": "sma20",
    "50daysimplemovingaverage": "sma50", "sma50": "sma50",
    "200daysimplemovingaverage": "sma200", "sma200": "sma200",
    "52weekhigh": "high52", "52whigh": "high52", "52weeklow": "low52", "52wlow": "low52",
    "relativestrengthindex14": "rsi", "rsi14": "rsi", "rsi": "rsi",
    "changefromopen": "fromOpen", "fromopen": "fromOpen", "gap": "gap",
    "averagevolume": "avgVolume", "avgvolume": "avgVolume",
    "relativevolume": "relVolume", "relvolume": "relVolume",
    "price": "price", "change": "change", "volume": "volume",
}
TEXT_FIELDS = {"ticker", "company", "sector", "industry"}


def _screener_params() -> dict:
    """The configured screener, forced to the custom view with our columns."""
    params = dict(urllib.parse.parse_qsl(config.FINVIZ_SCREENER.lstrip("?")))
    params.pop("auth", None)                 # never trust a token pasted into the config URL
    params.update({"v": "152", "c": COLUMNS})
    return params


def screener(tickers: list[str] | None = None) -> list[dict]:
    """The configured screener, or, given tickers, just those tickers whatever
    the screener's filters say (the Portfolio page's quotes)."""
    params = {"v": "152", "c": COLUMNS, "t": ",".join(tickers)} if tickers else _screener_params()
    rows = _get_csv("/export/screener", params)
    docs = []
    for raw in rows:
        doc = {}
        for header, value in raw.items():
            field = FIELDS.get(_key(header or ""))
            if field:
                doc[field] = (value or "").strip() if field in TEXT_FIELDS else _num(value)
        if not doc.get("ticker"):
            continue
        docs.append(doc)

    _fix_units(docs)
    for d in docs:
        price, change = d.get("price"), d.get("change")
        # The page derives change from prevClose, so hand it prevClose.
        d["prevClose"] = price / (1 + change / 100) if price and change is not None else None
        for f in ("avgSentiment", "socialSentiment", "messages"):   # filled by StockTwits later
            d.setdefault(f, None)
    return docs


def _fix_units(docs: list[dict]) -> None:
    """Finviz CSV gives Market Cap in millions and Average Volume in thousands.
    Check against the data itself so a format change can't silently break it."""
    caps = [d["marketCap"] for d in docs if d.get("marketCap")]
    if caps and statistics.median(caps) < 1e7:
        for d in docs:
            if d.get("marketCap") is not None:
                d["marketCap"] *= 1e6
    ratios = [d["avgVolume"] / d["volume"] for d in docs if d.get("avgVolume") and d.get("volume")]
    if ratios and statistics.median(ratios) < 0.05:
        for d in docs:
            if d.get("avgVolume") is not None:
                d["avgVolume"] *= 1e3


# --------------------------------------------------------------------------
# stock -> /api/chart
# --------------------------------------------------------------------------
TIMEFRAMES = {"i1", "i3", "i5", "i15", "i30", "h", "d", "w", "m"}


def chart(ticker: str, tf: str = "d") -> list[dict]:
    """/export/stock -> OHLCV bars [{t (ms), o, h, l, c, v}], oldest first."""
    if tf not in TIMEFRAMES:
        tf = "d"
    bars = []
    for raw in _get_csv("/export/stock", {"t": ticker, "p": tf}):
        row = {_key(k or ""): v for k, v in raw.items()}
        when = _parse_time(row.get("date") or row.get("datetime") or row.get("time") or "")
        close = _num(row.get("close"))
        if when is None or close is None:
            continue
        bars.append({
            "t": int(when.timestamp() * 1000),
            "o": _num(row.get("open")) or close, "h": _num(row.get("high")) or close,
            "l": _num(row.get("low")) or close, "c": close, "v": _num(row.get("volume")) or 0,
        })
    bars.sort(key=lambda b: b["t"])
    return bars


# --------------------------------------------------------------------------
# news -> /api/news (drawer) and article counts (top bar)
# --------------------------------------------------------------------------
def news(ticker: str | None = None, params: dict | None = None) -> list[dict]:
    """/export/news -> [{title, url, source, published, tickers}], for one ticker or all."""
    params = dict(params or {"v": "3"})       # v=3 is the stock-news view, which has a Ticker column
    if ticker:
        params["t"] = ticker
    items = []
    for raw in _get_csv("/export/news", params):
        row = {_key(k or ""): (v or "").strip() for k, v in raw.items()}
        tickers = [t.strip().upper() for t in row.get("ticker", "").split(",") if t.strip()]
        if ticker and tickers and ticker.upper() not in tickers:
            continue
        when = _parse_time(row.get("date", ""))
        items.append({
            "title": row.get("title", ""),
            "url": row.get("url", ""),
            "source": row.get("source") or "Finviz",
            "published": when.isoformat() if when else None,
            "tickers": tickers,
        })
    return [n for n in items if n["title"] and n["url"]]


def news_feed() -> list[dict]:
    """Every export listed in FINVIZ_NEWS ("v=3|v=1"), merged, newest first, one row per URL."""
    seen, out = set(), []
    for chunk in config.FINVIZ_NEWS.split("|"):
        params = dict(urllib.parse.parse_qsl(chunk.strip().lstrip("?")))
        params.pop("auth", None)
        params.setdefault("v", "3")
        for n in news(params=params):
            if n["url"] in seen:
                continue
            seen.add(n["url"])
            out.append(n)
    out.sort(key=lambda n: n["published"] or "", reverse=True)
    return out
