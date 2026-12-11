"""Reddit search across the Settings subreddits -> Social > Keyword posts.

With REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET (a free "script" app from
reddit.com/prefs/apps) the server signs in app-only and searches through
oauth.reddit.com, 100 requests a minute. Without them it tries Reddit's
public JSON, which allows about 10 a minute and refuses some networks.

Reddit's search is loose (it stems and ranks), so every result is checked
again here against the keyword rules before it's shown.
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import config
from sources import keywords as kw
from sources.web import SourceError, get_json

_lock = threading.Lock()
_token = {"value": None, "expires": 0.0}
_state = {"key": None, "posts": {}, "polled": 0.0, "error": None, "retry_at": 0.0}


def _authed() -> bool:
    """True when app credentials are configured (OAuth search instead of public JSON)."""
    return bool(config.REDDIT_CLIENT_ID and config.REDDIT_CLIENT_SECRET)


def _get_token() -> str:
    """An app-only OAuth token, reused until a minute before it expires."""
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    basic = base64.b64encode(f"{config.REDDIT_CLIENT_ID}:{config.REDDIT_CLIENT_SECRET}".encode()).decode()
    try:
        res = get_json(f"{config.REDDIT_AUTH_BASE}/api/v1/access_token",
                       data=b"grant_type=client_credentials",
                       headers={"Authorization": f"Basic {basic}", "User-Agent": config.REDDIT_USER_AGENT,
                                "Content-Type": "application/x-www-form-urlencoded"},
                       name="Reddit sign-in")
    except SourceError as e:
        if getattr(e, "status", None) in (400, 401, 403):
            raise SourceError("Reddit refused the app credentials. Check REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET.") from None
        raise
    if not res.get("access_token"):
        raise SourceError("Reddit sign-in didn't return a token: " + str(res.get("error", "unknown error")))
    _token.update(value=res["access_token"], expires=time.time() + float(res.get("expires_in", 3600)))
    return _token["value"]


def build_query(words: list[str], limit: int = 512) -> str:
    """Join keywords with OR (phrases quoted), stopping before Reddit's query length limit."""
    terms = []
    for w in words:
        t = f'"{w}"' if " " in w else w
        if len(" OR ".join(terms + [t])) > limit:
            break
        terms.append(t)
    return " OR ".join(terms)


def _search(subs: list[str], query: str) -> dict:
    """One search across all subreddits (r/a+b+c), newest first, past week; maps HTTP errors to readable messages."""
    params = {"q": query, "restrict_sr": "1", "sort": "new", "t": "week", "limit": "100",
              "raw_json": "1", "type": "link"}
    path = "/r/" + "+".join(subs) + "/search"
    headers = {"User-Agent": config.REDDIT_USER_AGENT, "Accept": "application/json"}
    if _authed():
        headers["Authorization"] = f"Bearer {_get_token()}"
        url = f"{config.REDDIT_API_BASE}{path}?" + urllib.parse.urlencode(params)
    else:
        url = f"{config.REDDIT_PUBLIC_BASE}{path}.json?" + urllib.parse.urlencode(params)
    try:
        return get_json(url, headers=headers, name="Reddit")
    except SourceError as e:
        code = getattr(e, "status", None)
        if code == 401 and _authed():
            _token["value"] = None
            raise SourceError("Reddit sign-in expired; it will renew on the next search.") from None
        if code in (403, 429) and not _authed():
            err = SourceError(f"Reddit refused the public search ({code}). Add a free script app's "
                              "REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET to .env.")
            err.retry_at = time.time() + 300
            raise err from None
        if code == 429:
            err = SourceError("Reddit rate limit hit (429); waiting a few minutes.")
            err.retry_at = time.time() + 300
            raise err from None
        if code == 404:
            raise SourceError("Reddit couldn't find one of the subreddits on Settings (404).") from None
        raise


def _to_post(d: dict, words: list[str]) -> dict | None:
    """Reddit listing item -> the page's post shape, or None if no keyword really matches (or it's removed / NSFW)."""
    title = (d.get("title") or "").strip()
    body = (d.get("selftext") or "").strip()
    if len(body) > 600:
        body = body[:600].rsplit(" ", 1)[0] + "…"
    found_t, marks_t = kw.find_keywords(title, words)
    found_b, marks_b = kw.find_keywords(body, words)
    found = list(dict.fromkeys(found_t + found_b))
    if not found or d.get("removed_by_category") or d.get("over_18"):
        return None
    created = d.get("created_utc")
    when = datetime.fromtimestamp(float(created), timezone.utc) if created else None
    link = d.get("url_overridden_by_dest") or ""
    return {
        "id": "rd_" + str(d.get("id")), "platform": "reddit", "author": d.get("author") or "[deleted]",
        "name": "", "community": "r/" + (d.get("subreddit") or ""),
        "title": title, "titleMarks": marks_t, "text": body, "textMarks": marks_b,
        "url": "https://www.reddit.com" + (d.get("permalink") or ""),
        "link": link if link.startswith("http") and "reddit.com" not in link and "redd.it" not in link else None,
        "published": when.isoformat().replace("+00:00", "Z") if when else None,
        "metrics": {"score": d.get("score"), "comments": d.get("num_comments")},
        "tickers": kw.cashtags(title + " " + body),
        "match": {"keywords": found},
    }


def posts(s: dict) -> tuple[list[dict], dict]:
    """-> (matching posts newest first, status for the page).

    Searches at most every REDDIT_POLL seconds; in between, the posts already
    held are returned. Changing keywords or subreddits starts a fresh list."""
    status = {"enabled": config.REDDIT_ENABLED, "ok": False, "error": None, "note": None, "count": 0,
              "signedIn": _authed(), "nextPoll": None}
    if not config.REDDIT_ENABLED:
        status["note"] = "Reddit is off (REDDIT_ENABLED=0)."
        return [], status
    if not _authed():
        status["note"] = "Using Reddit's public search. Add a script app's ID and secret to .env for a steadier feed."

    key = json.dumps([s["keywords"], s["subreddits"], s["maxAgeDays"]])
    with _lock:
        st = _state
        if st["key"] != key:
            st.update(key=key, posts={}, polled=0.0, error=None, retry_at=0.0)
        now = time.time()
        query = build_query(s["keywords"])
        if not query or not s["subreddits"]:
            st["error"] = "Add keywords and at least one subreddit on Settings."
        elif now - st["polled"] >= config.REDDIT_POLL and now >= st["retry_at"]:
            try:
                res = _search(s["subreddits"], query)
                for child in (res.get("data") or {}).get("children", []):
                    p = _to_post(child.get("data") or {}, s["keywords"])
                    if p:
                        st["posts"][p["id"]] = p
                st["error"] = None
            except SourceError as e:
                st["error"] = str(e)
                st["retry_at"] = getattr(e, "retry_at", 0.0)
            st["polled"] = now

        cutoff = datetime.now(timezone.utc) - timedelta(days=s["maxAgeDays"])
        for pid, p in list(st["posts"].items()):
            when = datetime.fromisoformat(p["published"].replace("Z", "+00:00")) if p["published"] else None
            if not when or when < cutoff:
                del st["posts"][pid]
        out = sorted(st["posts"].values(), key=lambda p: p["published"] or "", reverse=True)
        status.update(ok=st["error"] is None, error=st["error"], count=len(out),
                      nextPoll=max(st["polled"] + config.REDDIT_POLL, st["retry_at"]) if st["polled"] else None)
        return out, status
