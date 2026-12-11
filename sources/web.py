"""Small HTTPS helper shared by the X, Reddit and SEC/FDA sources."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

TIMEOUT = 20
MAX_BYTES = 5 * 1024 * 1024


class SourceError(Exception):
    """A problem with one provider, worded so it can be shown on the page as-is."""


def request(url: str, *, headers: dict | None = None, data: bytes | None = None,
            name: str = "The source") -> tuple[bytes, dict]:
    """GET (or POST when data is given). Returns (body, response headers)."""
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "FlashFeed-local/1.1", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            body = res.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise SourceError(f"{name} sent more than {MAX_BYTES // 1048576} MB.")
            return body, {k.lower(): v for k, v in res.headers.items()}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read(4000).decode("utf-8", "replace")
        except Exception:
            pass
        err = SourceError(f"{name} responded {e.code}.")
        err.status, err.body, err.headers = e.code, detail, {k.lower(): v for k, v in (e.headers or {}).items()}
        raise err from None
    except urllib.error.URLError as e:
        raise SourceError(f"Couldn't reach {name}: {e.reason}") from None
    except TimeoutError:
        raise SourceError(f"{name} took longer than {TIMEOUT}s to answer.") from None


def get_json(url: str, **kw):
    """GET/POST like request() and decode the body as JSON."""
    body, _ = request(url, **kw)
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError:
        raise SourceError(f"{kw.get('name', 'The source')} sent something that isn't JSON.") from None
