"""FlashFeed local server: pulls Finviz on demand and serves the dashboard.

    python server.py                start, then open http://127.0.0.1:8000
    python server.py --demo         start with sample screener data (no Finviz token needed)
    python server.py --port 8080    use another port (also --host 0.0.0.0 to listen on the LAN)
    python server.py --check        one Finviz call of each kind, printed, then exit

Python 3.9+ standard library only; nothing to pip install.

How a request flows:
    browser -> Handler.do_GET -> ROUTES[path] -> api_*() -> cached() -> sources/*.py -> provider
Each api_* function returns a dict that Handler sends back as JSON. Provider
answers are kept in an in-memory cache for a few seconds to minutes, so many
browser tabs refreshing at once still cost only one upstream call.

Routes (the page's CONFIG reads these):
    GET /                       the FlashFeed page (static/index.html)
    GET /api/screener           {tickers: [...], articles, updatedAt}
    GET /api/chart?ticker&tf[&bars]   {bars: [...], social: [...], socialNote}; bars=N keeps the
                                latest N and skips the StockTwits lines (the screener's
                                Charts tab asks for 300 per card)
    GET /api/news?ticker        {news: [...]}
    GET /api/stream?ticker&since   StockTwits symbol stream (Social > Stocktwits density)
    GET /api/feed               News page: wire and keyword matches, newest first
    GET /api/posts              Social > Keyword posts: X and Reddit matches
    GET /api/settings           the Settings page filters
    POST /api/settings          save them (JSON body) to settings.json
    GET /api/health             which sources are on
    GET /api/portfolio[?since]  your stocks, their quotes, alert rules, alerts after id `since`
    POST /api/portfolio         save stocks and rules (JSON body) to portfolio.json
    GET /api/alerts?since       alerts after id `since` (no Finviz call)
    POST /api/alerts/test       send a test alert through every channel
    POST /api/alerts/clear      empty the alert list
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import alerts
import config
import portfolio
import settings
# Each provider lives in its own module under sources/; they all raise SourceError
# with a message that is safe to show on the page.
from sources import agencies, finviz, reddit, stocktwits, xposts
from sources import keywords as kw
from sources.web import SourceError

INDEX = config.ROOT / "static" / "index.html"
TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")
STALE_OK = 600          # on a source error, keep serving the last good answer this many seconds
MAX_BODY = 64 * 1024


# --------------------------------------------------------------------------
# in-memory cache: the only "database" this build needs
# --------------------------------------------------------------------------
_cache: dict[str, tuple[float, object]] = {}
_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


def cached(key: str, ttl: int, fetch):
    """Return fetch() for this key, reusing an answer younger than ttl seconds.

    A per-key lock makes concurrent callers wait for the one call in flight
    instead of all calling the provider. If the provider fails, an older copy
    (up to STALE_OK seconds) is served instead, so a brief outage doesn't blank
    the page.
    """
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    with _locks[key]:                          # one Finviz call per key, however many tabs ask
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            value = fetch()
        except SourceError as e:
            if hit and time.time() - hit[0] < STALE_OK:
                log(f"{key}: {e} (serving the copy from {int(time.time() - hit[0])}s ago)")
                return hit[1]
            raise
        _cache[key] = (time.time(), value)
        return value


def log(msg: str) -> None:
    """Print one timestamped line to the console."""
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def demo_mode() -> bool:
    """True when the screener and charts should use the page's sample data:
    --demo on the command line, FLASHFEED_DEMO=1, or no FINVIZ_TOKEN at all."""
    return config.DEMO or not config.FINVIZ_TOKEN


def _need_finviz() -> None:
    """Refuse a Finviz-only route in demo mode with a message the page can show."""
    if demo_mode():
        raise ApiError(503, "Demo mode: no FINVIZ_TOKEN is set, so the screener uses sample data. "
                            "Add the token to .env and restart the server.")


# --------------------------------------------------------------------------
# API: one function per route. Each takes the parsed query string (a dict of
# lists, as urllib.parse.parse_qs returns it) and returns a JSON-ready dict.
# --------------------------------------------------------------------------
def api_screener(_q) -> dict:
    """/api/screener: the Finviz screener rows, plus news counts and StockTwits sentiment."""
    _need_finviz()
    rows = [dict(r) for r in cached("screener", config.CACHE_SCREENER, finviz.screener)]

    # Headline counts per ticker from one general news export (top bar + drawer).
    try:
        headlines = cached("news:all", config.CACHE_NEWS, finviz.news)
    except finviz.FinvizError as e:
        log(f"news counts skipped: {e}")
        headlines = []
    counts = Counter(t for n in headlines for t in n["tickers"])
    for r in rows:
        r["newsCount"] = counts.get(r["ticker"], 0)

    if config.STOCKTWITS_ENABLED:
        try:
            stocktwits.enrich_screener(rows)
        except Exception as e:                                    # sentiment columns stay "–"; the screener still loads
            log(f"stocktwits screener: {type(e).__name__}: {e}")

    return {"tickers": rows, "articles": len(headlines),
            "updatedAt": datetime.now(timezone.utc).isoformat()}


def api_chart(q) -> dict:
    """/api/chart: price bars for one ticker and timeframe, plus StockTwits lines."""
    _need_finviz()
    # Intraday charts change quickly; daily, weekly and monthly can be cached longer.
    ticker, tf = _ticker(q), (q.get("tf") or ["d"])[0]
    ttl = config.CACHE_CHART if tf.startswith("i") or tf == "h" else max(config.CACHE_CHART, 300)
    bars = cached(f"chart:{ticker}:{tf}", ttl, lambda: finviz.chart(ticker, tf))
    keep = (q.get("bars") or [""])[0]
    if keep.isdigit():                       # the cache holds the full history; a Charts-tab card only needs the tail
        bars = bars[-max(20, min(int(keep), 5000)):]
    # Social lines only for the full chart: a page of Charts-tab cards (bars=N)
    # doesn't draw them, and asking StockTwits for 20 tickers at once would spend
    # a tenth of its hourly allowance.
    social, note, since = [], None, None
    if config.STOCKTWITS_ENABLED and not keep.isdigit():
        try:
            social = stocktwits.chart_social(ticker, tf, bars)
            note, since = stocktwits.note(ticker), stocktwits.chart_from(ticker)
        except Exception as e:
            log(f"stocktwits chart {ticker}: {type(e).__name__}: {e}")
            note = f"Stocktwits lines unavailable: {e}"
    # socialFrom: when the held Stocktwits messages start; the page names it under the legend.
    return {"bars": bars, "social": social, "socialNote": note, "socialFrom": since}


def api_news(q) -> dict:
    """/api/news: the latest Finviz headlines for one ticker (the detail drawer)."""
    _need_finviz()
    ticker = _ticker(q)
    return {"news": cached(f"news:{ticker}", config.CACHE_NEWS, lambda: finviz.news(ticker))[:12]}


def api_stream(q):
    """/api/stream: StockTwits messages for one ticker; since=<id> returns only newer ones."""
    if not config.STOCKTWITS_ENABLED:
        raise ApiError(404, "StockTwits is turned off. Set STOCKTWITS_ENABLED=1 in .env.")
    since = (q.get("since") or [None])[0]
    return stocktwits.stream(_ticker(q), int(since) if since and since.isdigit() else None)


def _when(s: str | None):
    """Parse an ISO time string to an aware datetime (UTC if no zone is given), or None."""
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def api_feed(_q) -> dict:
    """News page: every headline from a listed source or with a keyword, no older than maxAgeDays."""
    s = settings.get()
    status, raw = {}, []
    # 1. Finviz news export (needs the Elite token; skipped quietly in demo mode).
    if demo_mode():
        status["finviz"] = {"ok": False, "count": 0, "error": None,
                            "note": "Demo mode: add FINVIZ_TOKEN to .env for the Finviz wires."}
    else:
        try:
            items = cached("feed:finviz", config.CACHE_FEED, finviz.news_feed)
            raw += items
            status["finviz"] = {"ok": True, "count": len(items), "error": None}
        except SourceError as e:
            log(f"feed finviz: {e}")
            status["finviz"] = {"ok": False, "count": 0, "error": str(e)}
    # 2. Agency press releases (free RSS).
    for name in agencies.FEEDS:                    # SEC / FDA press releases, when listed as sources
        if not kw.match_source(name, s["sources"]):
            continue
        ok, why = agencies.available(name)
        if not ok:
            status[name.lower()] = {"ok": False, "count": 0, "error": None, "note": why}
            continue
        try:
            items = cached(f"feed:{name}", config.CACHE_AGENCY, lambda n=name: agencies.press_releases(n))
            raw += items
            status[name.lower()] = {"ok": True, "count": len(items), "error": None}
        except SourceError as e:
            log(f"feed {name}: {e}")
            status[name.lower()] = {"ok": False, "count": 0, "error": str(e)}

    # 3. Keep only recent headlines that pass the Settings filters, one per URL.
    cutoff = datetime.now(timezone.utc) - timedelta(days=s["maxAgeDays"])
    out, seen = [], set()
    for n in raw:
        when = _when(n.get("published"))
        if not when or when < cutoff or n["url"] in seen:   # undated counts as too old
            continue
        srcs = kw.match_source(n.get("source", ""), s["sources"])
        words, marks = kw.find_keywords(n["title"], s["keywords"])
        if not kw.include(s["match"], srcs, words):
            continue
        seen.add(n["url"])
        out.append({**n, "id": hashlib.sha1(n["url"].encode()).hexdigest()[:12], "published": when.isoformat(), "t": when.timestamp(),
                    "match": {"sources": srcs, "keywords": words}, "marks": marks})
    out.sort(key=lambda n: n.pop("t"), reverse=True)
    return {"news": out[:500], "scanned": len(raw), "maxAgeDays": s["maxAgeDays"], "match": s["match"],
            "status": status, "updatedAt": datetime.now(timezone.utc).isoformat()}


def api_posts(_q) -> dict:
    """Social > Keyword posts: X and Reddit posts with a keyword, no older than maxAgeDays."""
    s = settings.get()
    xs, xstat = xposts.posts(s)
    rs, rstat = reddit.posts(s)
    merged = sorted(xs + rs, key=lambda p: _when(p["published"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return {"posts": merged[:400], "maxAgeDays": s["maxAgeDays"], "keywords": s["keywords"],
            "status": {"x": xstat, "reddit": rstat}, "updatedAt": datetime.now(timezone.utc).isoformat()}


def portfolio_quotes() -> tuple[float, list[dict]]:
    """(when Finviz answered, rows) for every portfolio ticker, one Finviz call, cached like the screener."""
    ticks = sorted(portfolio.tickers())
    if not ticks:
        return time.time(), []
    key = "portfolio:" + ",".join(ticks)
    ttl = config.CACHE_SCREENER if alerts.checking_now() else max(config.CACHE_SCREENER, 300)   # prices sit still after the close
    rows = cached(key, ttl, lambda: finviz.screener(ticks))
    return _cache[key][0], rows


def _since(q) -> int:
    """The ?since=<alert id> parameter as an int (0 when missing or not a number)."""
    s = (q.get("since") or ["0"])[0]
    return int(s) if s.isdigit() else 0


def api_portfolio(q) -> dict:
    """/api/portfolio: your stocks, their live quotes, the alert rules, and alerts after ?since=<id>.

    Reading the quotes also runs the alert rules on them, so an open page
    catches moves between the background watcher's checks.
    """
    _need_finviz()
    p = portfolio.get()
    quotes, error = [], None
    if p["holdings"]:
        try:
            fetched, rows = portfolio_quotes()
            alerts.check(lambda: (fetched, rows))
            hit = _cache.get("news:all")                       # headline counts, if the screener already pulled them
            counts = Counter(t for n in hit[1] for t in n["tickers"]) if hit else {}
            quotes = [{**r, "newsCount": counts.get(r["ticker"]) if hit else None} for r in rows]
        except SourceError as e:
            log(f"portfolio quotes: {e}")
            error = str(e)
    found = {r["ticker"] for r in quotes}
    return {**p, "quotes": quotes, "error": error,
            "missing": [h["ticker"] for h in p["holdings"] if h["ticker"] not in found] if not error else [],
            "alerts": alerts.events(_since(q)), "push": alerts.channels(), "watcher": alerts.watcher_status(),
            "updatedAt": datetime.now(timezone.utc).isoformat()}


def api_alerts(q) -> dict:
    """/api/alerts: alerts after ?since=<id>; reads only the saved list, no Finviz call."""
    return alerts.events(_since(q))


def api_settings(_q) -> dict:
    """/api/settings (GET): the saved filters, the defaults, and which connections are on."""
    return {"settings": settings.get(), "defaults": settings.DEFAULTS, "connections": connections()}


def connections() -> dict:
    """Which providers are configured; shown on the Settings page."""
    return {
        "finviz": bool(config.FINVIZ_TOKEN),
        "demo": demo_mode(),
        "sec": bool(config.SEC_USER_AGENT),
        "fda": True,
        "x": bool(config.X_BEARER_TOKEN),
        "xBudget": xposts.usage(),
        "xPoll": config.X_POLL,
        "reddit": config.REDDIT_ENABLED,
        "redditSignedIn": bool(config.REDDIT_CLIENT_ID and config.REDDIT_CLIENT_SECRET),
        "stocktwits": config.STOCKTWITS_ENABLED,
        "stocktwitsStatus": stocktwits.status() if config.STOCKTWITS_ENABLED else None,
        "alerts": {**alerts.channels(), "watcher": alerts.watcher_status()},
    }


def api_health(_q) -> dict:
    """/api/health: a quick look at the configuration, handy for troubleshooting."""
    return {**connections(), "screener": config.FINVIZ_SCREENER, "news": config.FINVIZ_NEWS}


# URL path -> handler function. Anything else gets a 404.
ROUTES = {"/api/screener": api_screener, "/api/chart": api_chart, "/api/news": api_news,
          "/api/stream": api_stream, "/api/feed": api_feed, "/api/posts": api_posts,
          "/api/settings": api_settings, "/api/health": api_health,
          "/api/portfolio": api_portfolio, "/api/alerts": api_alerts}


# POST routes: URL path -> handler taking the decoded JSON body.
def post_settings(data) -> dict:
    """POST /api/settings: validate and save the Settings page."""
    saved = settings.save(data)
    log("settings saved")
    return {"settings": saved, "defaults": settings.DEFAULTS, "connections": connections()}


def post_portfolio(data) -> dict:
    """POST /api/portfolio: validate and save holdings and rules, then answer like GET."""
    saved = portfolio.save(data)
    log(f"portfolio saved: {len(saved['holdings'])} stocks")
    return api_portfolio({})


def post_alert_test(_data) -> dict:
    """POST /api/alerts/test: send a test alert to the page, ntfy and the webhook."""
    ev = alerts.add_test_event()
    return {"event": ev, "push": alerts.channels()}


def post_alert_clear(_data) -> dict:
    """POST /api/alerts/clear: empty the alert list (rules and holdings stay)."""
    alerts.clear()
    return alerts.events(0)


POSTS = {"/api/settings": post_settings, "/api/portfolio": post_portfolio,
         "/api/alerts/test": post_alert_test, "/api/alerts/clear": post_alert_clear}


class ApiError(Exception):
    """A request problem (bad ticker, demo mode...) sent back with an HTTP status."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _ticker(q) -> str:
    """The ?ticker= parameter, upper-cased and checked, or a 400 error."""
    t = (q.get("ticker") or [""])[0].strip().upper()
    if not TICKER_RE.match(t):
        raise ApiError(400, "ticker must be 1 to 10 letters, digits, dots or dashes")
    return t


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def page_html() -> bytes:
    """The FlashFeed page with two lines telling it where its data lives."""
    # window.FLASHFEED_API = '' means "same origin": the page calls /api/... on this server.
    # In demo mode finviz and portfolio are off: the page then uses its sample data, and
    # keeps the portfolio in the browser, running the same alert rules on the sample prices.
    sources = {"finviz": not demo_mode(), "stocktwits": config.STOCKTWITS_ENABLED, "news": True,
               "x": bool(config.X_BEARER_TOKEN), "reddit": config.REDDIT_ENABLED, "portfolio": not demo_mode()}
    boot = (f"<script>window.FLASHFEED_API = '';"
            f"window.FLASHFEED_SOURCES = {json.dumps(sources)};</script>\n</head>")
    return INDEX.read_text(encoding="utf-8").replace("</head>", boot, 1).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    """Serves the page at / and the JSON routes; one thread per request (ThreadingHTTPServer)."""

    server_version = "FlashFeed/1.1"

    def do_GET(self):
        """The page itself, or one of the JSON routes in ROUTES."""
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, page_html(), "text/html; charset=utf-8")
        route = ROUTES.get(url.path)
        if not route:
            return self._json(404, {"detail": "Not found"})
        try:
            self._json(200, route(parse_qs(url.query)))
        except ApiError as e:
            self._json(e.status, {"detail": e.detail})
        except SourceError as e:
            log(f"{url.path}: {e}")
            self._json(502, {"detail": str(e)})
        except Exception as e:                                   # keep the server up, show why
            log(f"{url.path}: {type(e).__name__}: {e}")
            self._json(500, {"detail": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        """Only POST /api/settings is accepted: it saves the Settings page."""
        url = urlparse(self.path)
        if url.path not in POSTS:
            return self._json(404, {"detail": "Not found"})
        # Only this page may save: JSON content type (a cross-site form can't send it
        # without a CORS preflight, which this server never answers) and, when the
        # browser says where the request came from, the same host.
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._json(415, {"detail": "Send JSON (application/json)."})
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self._json(403, {"detail": "Changes can only be saved from the FlashFeed page."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= MAX_BODY:
            return self._json(400, {"detail": "Body is empty or too large."})
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return self._json(400, {"detail": "Body isn't valid JSON."})
        try:
            self._json(200, POSTS[url.path](data))
        except (settings.SettingsError, portfolio.PortfolioError) as e:
            return self._json(400, {"detail": str(e)})
        except OSError as e:
            log(f"{url.path}: {e}")
            return self._json(500, {"detail": f"Couldn't write the file: {e.strerror}"})

    def _json(self, status, obj):
        """Send obj as compact JSON."""
        self._send(status, json.dumps(obj, separators=(",", ":")).encode("utf-8"), "application/json")

    def _send(self, status, body: bytes, ctype: str):
        """Send a complete response. no-store keeps browsers from caching live data."""
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):            # quiet: only errors are logged, via log()
        pass


def check() -> None:
    """Print one of each Finviz call so you can eyeball the numbers."""
    rows = finviz.screener()
    print(f"screener: {len(rows)} tickers")
    for r in rows[:3]:
        print("  ", json.dumps(r))
    bars = finviz.chart("MSFT", "d")
    print(f"chart MSFT d: {len(bars)} bars, last {bars[-1] if bars else None}")
    items = finviz.news("MSFT")
    print(f"news MSFT: {len(items)} headlines, first {items[0] if items else None}")
    feed = finviz.news_feed()
    names = Counter(n["source"] for n in feed)
    print(f"news feed ({config.FINVIZ_NEWS}): {len(feed)} headlines. Source names Finviz uses,")
    print("  (copy these spellings into Settings > News sources if a wire is missing):")
    for name, n in names.most_common(40):
        print(f"   {n:4d}  {name}")
    s = settings.get()
    shown = api_feed({})
    print(f"News page with your settings: {len(shown['news'])} of {shown['scanned']} headlines, status {shown['status']}")
    if config.X_BEARER_TOKEN:
        q, dropped = xposts.build_query(s["keywords"], s["xCashtagsOnly"])
        print(f"X query ({len(q)} chars): {q}" + (f"  dropped: {dropped}" if dropped else ""))
        print("  (not searched by --check, to save X credits; open Social > Keyword posts)")
    rs, rstat = reddit.posts(s)
    print(f"Reddit: {len(rs)} matching posts, status {rstat}")
    if config.STOCKTWITS_ENABLED:
        try:
            st = stocktwits.stream("MSFT")
            m = st["messages"]
            print(f"StockTwits MSFT: {len(m)} messages since {st['covered_from']}, "
                  f"{st['symbol']['watchlist_count']} watching, first {m[0]['body'][:80] if m else None!r}")
        except SourceError as e:
            print(f"StockTwits: {e}")
        print(f"  StockTwits calls this hour: {stocktwits.usage()}")


def parse_args(argv=None):
    """Command-line options; each one overrides the matching .env setting."""
    import argparse
    ap = argparse.ArgumentParser(description="FlashFeed local server")
    ap.add_argument("--check", action="store_true", help="call each Finviz export once, print the results, and exit")
    ap.add_argument("--demo", action="store_true", help="use sample screener and chart data (no Finviz token needed)")
    ap.add_argument("--host", default=None, help=f"address to listen on (default {config.HOST})")
    ap.add_argument("--port", type=int, default=None, help=f"port to listen on (default {config.PORT})")
    return ap.parse_args(argv)


def main(argv=None) -> None:
    """Entry point: parse options, then run --check or start the web server."""
    args = parse_args(argv)
    if args.demo:
        config.DEMO = True
    host = args.host or config.HOST
    port = args.port or config.PORT
    if args.check:
        if not config.FINVIZ_TOKEN:
            sys.exit("--check needs FINVIZ_TOKEN in .env (see .env.example).")
        return check()
    if demo_mode():
        why = "--demo / FLASHFEED_DEMO" if config.DEMO and config.FINVIZ_TOKEN else "no FINVIZ_TOKEN in .env"
        print(f"Demo mode ({why}): the screener and charts use sample data; "
              "News, Social and Settings still pull live from the free sources.")
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:                                         # usually: the port is already taken
        sys.exit(f"Couldn't listen on {host}:{port} ({e.strerror}). Try another port: python server.py --port 8080")
    if not demo_mode():
        alerts.start_watcher(portfolio_quotes, log)              # background price checks for portfolio alerts
    on = lambda b: "on" if b else "off"
    print(f"FlashFeed running at http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}  "
          f"(Finviz {'DEMO' if demo_mode() else 'on'}, SEC {on(config.SEC_USER_AGENT)}, FDA on, "
          f"X {on(config.X_BEARER_TOKEN)}, Reddit {on(config.REDDIT_ENABLED)}"
          f"{' (signed in)' if config.REDDIT_CLIENT_ID and config.REDDIT_CLIENT_SECRET else ''}, "
          f"StockTwits {on(config.STOCKTWITS_ENABLED)})  Ctrl+C to stop")
    n = len(portfolio.tickers())
    if demo_mode():
        print("Portfolio: kept in your browser in demo mode, with alerts on the sample prices")
    else:
            print(f"Portfolio: {n} stocks, checked every {config.PORTFOLIO_POLL}s "
              f"{'at any hour' if config.ALERTS_ANYTIME else 'while the market is open'}; alerts to the page"
              f"{', ntfy' if config.NTFY_TOPIC else ''}{', webhook' if config.ALERT_WEBHOOK else ''}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
