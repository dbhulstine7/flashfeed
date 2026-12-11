"""Price-activity alerts for the portfolio.

The server checks the portfolio every PORTFOLIO_POLL seconds while the market
is open (one Finviz screener call for all your tickers), whether or not a page
is open, and the page asks for new alerts every 30 seconds. Each alert goes:

  * to every open FlashFeed page: a toast, a browser notification if you
    allowed them, the bell count, and the list on the Portfolio page;
  * to your phone through ntfy (NTFY_TOPIC), and/or to a Discord or Slack
    webhook (ALERT_WEBHOOK), if set in .env.

Rules (Portfolio page > Alert rules, saved in portfolio.json):
  day     up or down dayMove % on the day, again at each further step
  fast    fastMove % inside fastWindow minutes (from the window's low or high)
  volume  relative volume at relVolume x or more
  high/low  a new 52-week high or low
  above/below  a stock's own price levels; fires once, then again only after
               the price has gone back to the other side of the level

"Once a day" means once per trading session: the key carries the previous
close, which only changes when a new session starts, so a restart, a weekend
or a holiday can't repeat yesterday's alert.
"""
from __future__ import annotations

import json
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
import config
import portfolio
from sources.finviz import EASTERN          # US Eastern, with a fallback for Windows without tzdata
from sources.web import SourceError, request

KEEP_EVENTS = 300
KEEP_FIRED_S = 8 * 86400

_lock = threading.RLock()
_state: dict | None = None             # {"events": [...], "fired": {key: ts}, "disarmed": [key], "nextId": int}
_hist: defaultdict[str, deque] = defaultdict(lambda: deque(maxlen=400))   # ticker -> (ts, price)
_last_quote_at = 0.0
_push = {"ntfy": None, "webhook": None}  # last delivery result per channel
_watch = {"running": False, "lastCheck": None, "lastError": None}


def market_open(now: datetime | None = None) -> bool:
    """True during NYSE regular hours: weekdays 9:30 to 16:00 Eastern (holidays not counted)."""
    d = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    mins = d.hour * 60 + d.minute
    return d.weekday() < 5 and 570 <= mins < 960


def checking_now() -> bool:
    """Should prices be checked now? Market hours, or any time with ALERTS_ANYTIME=1."""
    return config.ALERTS_ANYTIME or market_open()


# --------------------------------------------------------------------------
# saved state
# --------------------------------------------------------------------------
def _load() -> dict:
    """The saved alert state from alerts.json, loaded once; empty if the file is missing or unreadable."""
    global _state
    if _state is None:
        try:
            s = json.loads(config.ALERTS_FILE.read_text(encoding="utf-8"))
            _state = {"events": list(s.get("events", []))[-KEEP_EVENTS:], "fired": dict(s.get("fired", {})),
                      "disarmed": list(s.get("disarmed", [])), "nextId": int(s.get("nextId", 1))}
        except FileNotFoundError:
            _state = {"events": [], "fired": {}, "disarmed": [], "nextId": 1}
        except (ValueError, TypeError, AttributeError) as e:
            print(f"alerts.json ignored ({e})", flush=True)
            _state = {"events": [], "fired": {}, "disarmed": [], "nextId": 1}
    return _state


def _save() -> None:
    """Write alerts.json atomically, dropping fired keys older than 8 days and old events."""
    s = _load()
    cutoff = time.time() - KEEP_FIRED_S
    s["fired"] = {k: v for k, v in s["fired"].items() if v >= cutoff}
    s["events"] = s["events"][-KEEP_EVENTS:]
    try:
        tmp = config.ALERTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, separators=(",", ":")), encoding="utf-8")
        tmp.replace(config.ALERTS_FILE)
    except OSError as e:
        print(f"alerts.json not saved: {e}", flush=True)


# --------------------------------------------------------------------------
# rules
# --------------------------------------------------------------------------
def _money(v) -> str:
    """182.5 -> "$182.50"; None -> a dash."""
    return f"${v:,.2f}" if v is not None else "–"


def _pct(v) -> str:
    """5 -> "+5.00%"."""
    return f"{v:+.2f}%"


def evaluate(rows: list[dict], holdings: list[dict], rules: dict, now: float | None = None) -> list[dict]:
    """Check one fresh set of quotes. Returns the new events (already stored)."""
    now = now or time.time()
    by = {r.get("ticker"): r for r in rows}
    new = []
    with _lock:
        s = _load()
        fired, disarmed = s["fired"], set(s["disarmed"])

        def fire(key, ticker, kind, direction, title, body, r):
            """Record and queue one alert, unless this key already fired."""
            if key in fired:
                return
            fired[key] = now
            ev = {"id": s["nextId"], "t": now, "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
                  "ticker": ticker, "kind": kind, "dir": direction, "title": title, "body": body,
                  "price": r.get("price"), "change": r.get("change")}
            s["nextId"] += 1
            s["events"].append(ev)
            new.append(ev)

        for h in holdings:
            t = h["ticker"]
            day_dir = None
            r = by.get(t)
            if not r or r.get("price") is None:
                continue
            price, chg = r["price"], r.get("change")
            hist = _hist[t]
            hist.append((now, price))
            if h.get("muted") or not rules.get("enabled", True):
                continue
            pc = r.get("prevClose")
            session = f"{pc:.4f}" if pc else datetime.fromtimestamp(now, EASTERN).strftime("%Y-%m-%d")

            # 1. day move, at each step
            step = rules.get("dayMove") or 0
            if step and chg is not None and abs(chg) >= step:
                d = "up" if chg > 0 else "down"
                level = int(abs(chg) // step) * step
                key = f"{t}:day:{d}:{level:g}:{session}"
                if key not in fired:
                    day_dir = d
                    for lower in range(1, int(abs(chg) // step)):        # skipping straight to 10% shouldn't also send 5%
                        fired.setdefault(f"{t}:day:{d}:{lower * step:g}:{session}", now)
                    fire(key, t, "day", d, f"{t} {'up' if d == 'up' else 'down'} {abs(chg):.1f}% today",
                         f"{_money(price)}, {_pct(chg)} on the day (alert every {step:g}%).", r)

            # 2. fast move inside the window
            fast, win = rules.get("fastMove") or 0, (rules.get("fastWindow") or 15) * 60
            if fast and (config.ALERTS_ANYTIME or market_open(datetime.fromtimestamp(now, timezone.utc))):
                pts = [(ts, p) for ts, p in hist if now - ts <= win]
                if len(pts) >= 2:
                    lo_t, lo = min(pts, key=lambda x: x[1])
                    hi_t, hi = max(pts, key=lambda x: x[1])
                    for d, base, base_t in (("up", lo, lo_t), ("down", hi, hi_t)):
                        move = (price / base - 1) * 100 if base else 0
                        if d == day_dir:                  # the day alert just said it; count it as this window's fast alert too
                            fired.setdefault(f"{t}:fast:{d}:{int(now)}", now)
                            continue
                        if (d == "up" and move >= fast) or (d == "down" and move <= -fast):
                            last = max((v for k, v in fired.items() if k.startswith(f"{t}:fast:{d}:")), default=0)
                            if now - last >= win:                            # once per window, per direction
                                mins = max(1, round((now - base_t) / 60))
                                fire(f"{t}:fast:{d}:{int(now)}", t, "fast", d,
                                     f"{t} {'jumped' if d == 'up' else 'dropped'} {abs(move):.1f}% in {mins} min",
                                     f"{_money(price)}, from {_money(base)}. Day change {_pct(chg) if chg is not None else '–'}.", r)

            # 3. unusual volume
            rv, rvol = rules.get("relVolume") or 0, r.get("relVolume")
            if rvol is None and r.get("volume") and r.get("avgVolume"):
                rvol = r["volume"] / r["avgVolume"]
            if rv and rvol is not None and rvol >= rv:
                fire(f"{t}:vol:{session}", t, "volume", "up" if (chg or 0) >= 0 else "down",
                     f"{t} trading at {rvol:.1f}× its average volume",
                     f"{_money(price)}, {_pct(chg) if chg is not None else '–'} on the day.", r)

            # 4. new 52-week high / low (Finviz gives the distance from each, in %)
            if rules.get("newHighLow", True):
                if r.get("high52") is not None and r["high52"] >= -0.05:
                    fire(f"{t}:high:{session}", t, "high", "up", f"{t} at a new 52-week high", f"{_money(price)}, {_pct(chg) if chg is not None else '–'} today.", r)
                if r.get("low52") is not None and r["low52"] <= 0.05:
                    fire(f"{t}:low:{session}", t, "low", "down", f"{t} at a new 52-week low", f"{_money(price)}, {_pct(chg) if chg is not None else '–'} today.", r)

            # 5. the stock's own price levels, re-armed once the price is back on the other side
            for kind, level in (("above", h.get("above")), ("below", h.get("below"))):
                if level is None:
                    continue
                key = f"{t}:{kind}:{level:g}"
                hit = price >= level if kind == "above" else price <= level
                if hit and key not in disarmed:
                    disarmed.add(key)
                    fired.pop(key, None)
                    fire(key, t, kind, "up" if kind == "above" else "down",
                         f"{t} {'rose above' if kind == 'above' else 'fell below'} {_money(level)}",
                         f"Now {_money(price)}, {_pct(chg) if chg is not None else '–'} on the day.", r)
                elif not hit:
                    disarmed.discard(key)

        s["disarmed"] = sorted(disarmed)
        if new:
            _save()
    if new:
        deliver(new)
    return new


def add_test_event() -> dict:
    """Store a test alert and send it through every channel (the Portfolio page's test button)."""
    with _lock:
        s = _load()
        now = time.time()
        ev = {"id": s["nextId"], "t": now, "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
              "ticker": "", "kind": "test", "dir": "up", "title": "Test alert from FlashFeed",
              "body": "If you can read this, portfolio alerts reach you here.", "price": None, "change": None}
        s["nextId"] += 1
        s["events"].append(ev)
        _save()
    deliver([ev])
    return ev


def events(since: int = 0, limit: int = 100) -> dict:
    """Alerts with id above `since` (at most `limit`, newest kept) and the latest id."""
    with _lock:
        s = _load()
        evs = [e for e in s["events"] if e["id"] > since][-limit:]
        return {"events": evs, "lastId": s["nextId"] - 1}


def clear() -> None:
    """Empty the alert list. Fired keys stay, so cleared alerts don't fire again today."""
    with _lock:
        s = _load()
        s["events"] = []
        _save()


# --------------------------------------------------------------------------
# delivery: ntfy (phone push) and a Discord / Slack webhook
# --------------------------------------------------------------------------
def channels() -> dict:
    """Which outside channels are set up (ntfy, webhook) and how their last delivery went."""
    return {"ntfy": bool(config.NTFY_TOPIC), "ntfyServer": config.NTFY_SERVER if config.NTFY_TOPIC else None,
            "webhook": bool(config.ALERT_WEBHOOK), "last": dict(_push)}


def deliver(evs: list[dict]) -> None:
    """Send alerts to ntfy and the webhook on a background thread, so a slow service never holds up a check."""
    if not evs or not (config.NTFY_TOPIC or config.ALERT_WEBHOOK):
        return
    threading.Thread(target=_send, args=(evs,), daemon=True).start()


def _send(evs: list[dict]) -> None:
    """Post up to 5 alerts to ntfy (one message each) and the webhook (one message for all)."""
    shown = evs[:5]
    extra = len(evs) - len(shown)
    if config.NTFY_TOPIC:
        for i, e in enumerate(shown):
            # ntfy's JSON publishing (POST to the server root) keeps titles UTF-8; headers would be ASCII only
            msg = {"topic": config.NTFY_TOPIC, "title": e["title"],
                   "message": e["body"] + (f"\n+{extra} more alerts on the Portfolio page." if extra and i == len(shown) - 1 else ""),
                   "priority": 4 if e["kind"] in ("above", "below", "fast") else 3,
                   "tags": ["chart_with_upwards_trend" if e["dir"] == "up" else "chart_with_downwards_trend"]}
            if e["ticker"]:
                msg["click"] = f"https://finviz.com/quote.ashx?t={e['ticker']}"
            try:
                request(config.NTFY_SERVER + "/", data=json.dumps(msg).encode("utf-8"),
                        headers={"Content-Type": "application/json"}, name="ntfy")
                _push["ntfy"] = {"ok": True, "at": e["at"], "error": None}
            except SourceError as err:
                _push["ntfy"] = {"ok": False, "at": e["at"], "error": str(err)}
                print(time.strftime("%H:%M:%S"), f"ntfy: {err}", flush=True)
                break
    if config.ALERT_WEBHOOK:
        text = "\n".join(f"**{e['title']}** {e['body']}" for e in shown) + (f"\n+{extra} more" if extra else "")
        try:
            # "content" is what Discord reads, "text" what Slack reads; each ignores the other
            request(config.ALERT_WEBHOOK, data=json.dumps({"content": text[:1900], "text": text.replace("**", "*")}).encode(),
                    headers={"Content-Type": "application/json"}, name="The alert webhook")
            _push["webhook"] = {"ok": True, "at": shown[-1]["at"], "error": None}
        except SourceError as err:
            _push["webhook"] = {"ok": False, "at": shown[-1]["at"], "error": str(err)}
            print(time.strftime("%H:%M:%S"), f"alert webhook: {err}", flush=True)


# --------------------------------------------------------------------------
# the background check
# --------------------------------------------------------------------------
def check(quotes) -> list[dict]:
    """quotes() -> (fetched_at, rows). Evaluates only quotes newer than the last ones seen,
    so a page refresh served from the cache doesn't count as a new reading."""
    global _last_quote_at
    p = portfolio.get()
    if not p["holdings"] or not checking_now():
        return []
    fetched_at, rows = quotes()
    with _lock:
        if fetched_at <= _last_quote_at:
            return []
        _last_quote_at = fetched_at
    return evaluate(rows, p["holdings"], p["rules"], fetched_at)


def start_watcher(quotes, log) -> None:
    """Start the background thread that checks the portfolio every PORTFOLIO_POLL seconds (at least 15)."""
    def loop():
        """Check forever; an error is logged and shown on the page, never allowed to stop the thread."""
        _watch["running"] = True
        while True:
            try:
                if portfolio.tickers() and checking_now():
                    n = check(quotes)
                    _watch["lastCheck"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    _watch["lastError"] = None
                    for e in n:
                        log(f"alert: {e['title']}")
            except SourceError as e:
                _watch["lastError"] = str(e)
                log(f"portfolio watcher: {e}")
            except Exception as e:                       # never let the watcher die
                _watch["lastError"] = f"{type(e).__name__}: {e}"
                log(f"portfolio watcher: {type(e).__name__}: {e}")
            time.sleep(max(15, config.PORTFOLIO_POLL))

    threading.Thread(target=loop, name="portfolio-watcher", daemon=True).start()


def watcher_status() -> dict:
    """The background watcher's state, for the Portfolio and Settings pages."""
    return {**_watch, "poll": config.PORTFOLIO_POLL, "marketOpen": market_open(), "checking": checking_now(),
            "anytime": config.ALERTS_ANYTIME}
