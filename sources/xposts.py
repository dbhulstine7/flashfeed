"""X (Twitter) recent search for the Settings keywords -> Social > Keyword posts.

X bills pay-per-use (about $0.005 per post read), so this module is careful:
  * it searches at most every X_POLL seconds, and only while the page asks;
  * after the first search it asks only for posts newer than the newest it holds (since_id);
  * it counts posts read per UTC day in x_usage.json and stops at X_DAILY_READS.
Posts it already has stay in memory until they pass the age limit.

Endpoint: GET /2/tweets/search/recent (last 7 days), app bearer token.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import config
from sources import keywords as kw
from sources.web import SourceError, get_json

USAGE_FILE = config.ROOT / "x_usage.json"
_lock = threading.Lock()
_state = {"key": None, "posts": {}, "since_id": None, "polled": 0.0, "error": None,
          "note": None, "retry_at": 0.0, "query": None, "dropped": []}


# --------------------------------------------------------------------------
# daily read budget
# --------------------------------------------------------------------------
def _today() -> str:
    """Today's date in UTC, the day X's read budget is counted against."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def usage() -> dict:
    """Posts read so far today -> {used, limit}. A new UTC day starts at 0."""
    try:
        u = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        u = {}
    used = u.get("reads", 0) if u.get("day") == _today() else 0
    return {"used": used, "limit": config.X_DAILY_READS}


def _add_usage(n: int) -> None:
    """Add n posts to today's count in x_usage.json."""
    used = usage()["used"] + n
    USAGE_FILE.write_text(json.dumps({"day": _today(), "reads": used}) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# query
# --------------------------------------------------------------------------
def _term(word: str) -> str:
    """One keyword as an X search term; phrases and dashed words are quoted."""
    word = word.replace('"', "")
    return f'"{word}"' if " " in word or "-" in word else word


def build_query(words: list[str], cashtags_only: bool, limit: int | None = None) -> tuple[str, list[str]]:
    """-> (query, keywords left out because the query hit X's length limit).
    X doesn't stem, so plural forms are added while there's room."""
    limit = limit or config.X_QUERY_MAX
    tail = (" has:cashtags" if cashtags_only else "") + " -is:retweet lang:en"
    base, dropped = [], []
    for w in words:
        terms = [_term(w)]
        lower = w.lower()
        if " " not in w and "buyback" == lower.replace("-", ""):
            terms = ["buyback", '"buy back"']
        cand = base + terms
        if len("(" + " OR ".join(cand) + ")" + tail) <= limit:
            base = cand
        else:
            dropped.append(w)
    for w in words:                                        # plurals, if they fit
        if w in dropped or " " in w or (w.lower().endswith("s") and not w.lower().endswith("ss")):
            continue
        lw = w.lower()
        if lw.endswith("y") and lw[-2:-1] not in "aeiou":
            plural = w[:-1] + "ies"                         # Bankruptcy -> Bankruptcies
        else:
            plural = w + ("es" if lw.endswith(("sh", "ch", "x", "ss")) else "s")
        cand = base + [_term(plural)]
        if len("(" + " OR ".join(cand) + ")" + tail) <= limit:
            base = cand
    if not base:
        return "", dropped
    return "(" + " OR ".join(base) + ")" + tail, dropped


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------
def _search(query: str, since_id: str | None, max_results: int, max_age_days: int) -> dict:
    """One call to X recent search. With since_id only newer posts come back;
    otherwise it starts max_age_days ago. HTTP errors become readable messages."""
    params = {"query": query, "max_results": str(max_results),
              "tweet.fields": "created_at,author_id,public_metrics,entities,lang",
              "expansions": "author_id", "user.fields": "username,name"}
    if since_id:
        params["since_id"] = since_id
    else:
        start = datetime.now(timezone.utc) - timedelta(days=max_age_days) + timedelta(minutes=1)
        params["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"{config.X_API_BASE}/2/tweets/search/recent?" + urllib.parse.urlencode(params)
    try:
        return get_json(url, headers={"Authorization": f"Bearer {config.X_BEARER_TOKEN}"}, name="X")
    except SourceError as e:
        code, body = getattr(e, "status", None), (getattr(e, "body", "") or "")
        if code == 401:
            raise SourceError("X refused the bearer token (401). Check X_BEARER_TOKEN.") from None
        if code == 402 or "credit" in body.lower():
            raise SourceError("X says the account is out of credits (402). Add credits at console.x.com.") from None
        if code == 403:
            raise SourceError("X refused the search (403). The app may not have access to recent search on its plan.") from None
        if code == 429:
            reset = (getattr(e, "headers", {}) or {}).get("x-rate-limit-reset")
            err = SourceError("X rate limit hit (429); waiting before the next search.")
            err.retry_at = float(reset) if reset and reset.isdigit() else time.time() + 900
            raise err from None
        if code == 400:
            raise SourceError("X rejected the search query (400). Shorten the keyword list on Settings.") from None
        raise


def _to_post(t: dict, users: dict, words: list[str]) -> dict | None:
    """X post -> the page's post shape, or None if no keyword matches whole-word."""
    text = t.get("text") or ""
    found, marks = kw.find_keywords(text, words)
    if not found:
        return None
    u = users.get(t.get("author_id"), {})
    handle = u.get("username") or "i"
    m = t.get("public_metrics") or {}
    tags = [c.get("tag", "").upper() for c in ((t.get("entities") or {}).get("cashtags") or []) if c.get("tag")]
    return {
        "id": "x_" + t["id"], "platform": "x", "author": handle, "name": u.get("name") or "",
        "community": None, "title": None, "titleMarks": [],
        "text": text, "textMarks": marks,
        "url": f"https://x.com/{handle}/status/{t['id']}",
        "published": t.get("created_at"),
        "metrics": {"likes": m.get("like_count"), "reposts": m.get("retweet_count"), "replies": m.get("reply_count")},
        "tickers": list(dict.fromkeys(tags or kw.cashtags(text)))[:8],
        "match": {"keywords": found},
    }


def posts(s: dict) -> tuple[list[dict], dict]:
    """-> (posts newest first, status for the page)."""
    status = {"enabled": bool(config.X_BEARER_TOKEN), "ok": False, "error": None, "note": None,
              "count": 0, "budget": usage(), "nextPoll": None, "query": None}
    if not config.X_BEARER_TOKEN:
        status["note"] = "Add X_BEARER_TOKEN to .env to search X."
        return [], status

    key = json.dumps([s["keywords"], s["xCashtagsOnly"], s["maxAgeDays"]])
    with _lock:
        st = _state
        if st["key"] != key:                                # keywords changed: start over
            st.update(key=key, posts={}, since_id=None, polled=0.0, error=None, note=None, retry_at=0.0)
            st["query"], st["dropped"] = build_query(s["keywords"], s["xCashtagsOnly"])
        now = time.time()
        due = now - st["polled"] >= config.X_POLL and now >= st["retry_at"]
        if not st["query"]:
            st["error"] = "No keywords to search for. Add some on Settings."
        elif due:
            left = config.X_DAILY_READS - usage()["used"]
            if left < 10:
                st["note"] = (f"Daily X budget reached: {config.X_DAILY_READS - left} of {config.X_DAILY_READS} posts read "
                              f"today, and a search needs room for 10. Searching again after midnight UTC.")
                st["polled"] = now
            else:
                try:
                    res = _search(st["query"], st["since_id"], min(config.X_MAX_RESULTS, left), s["maxAgeDays"])
                    data = res.get("data") or []
                    _add_usage(len(data))
                    users = {u["id"]: u for u in (res.get("includes") or {}).get("users", [])}
                    for t in data:
                        p = _to_post(t, users, s["keywords"])
                        if p:
                            st["posts"][p["id"]] = p
                    newest = (res.get("meta") or {}).get("newest_id")
                    if newest:
                        st["since_id"] = newest
                    st["error"], st["note"] = None, None
                    if len(data) >= min(config.X_MAX_RESULTS, left) and st["since_id"]:
                        st["note"] = (f"More than {len(data)} new posts since the last search; only the newest "
                                      f"{len(data)} were read. Raise X_MAX_RESULTS or lower X_POLL to read more.")
                except SourceError as e:
                    st["error"] = str(e)
                    st["retry_at"] = getattr(e, "retry_at", 0.0)
                st["polled"] = now

        cutoff = datetime.now(timezone.utc) - timedelta(days=s["maxAgeDays"])
        for pid, p in list(st["posts"].items()):
            when = _parse(p["published"])
            if not when or when < cutoff:
                del st["posts"][pid]
        out = sorted(st["posts"].values(), key=lambda p: p["published"] or "", reverse=True)
        status.update(ok=st["error"] is None, error=st["error"], note=st["note"], count=len(out),
                      budget=usage(), query=st["query"],
                      nextPoll=max(st["polled"] + config.X_POLL, st["retry_at"]) if st["polled"] else None)
        if st["dropped"]:
            extra = "Left out of the X search to fit its length limit: " + ", ".join(st["dropped"]) + "."
            status["note"] = (status["note"] + " " if status["note"] else "") + extra
        return out, status


def _parse(s: str | None):
    """ISO time string -> datetime, or None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
