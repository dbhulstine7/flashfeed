"""Offline tests for FlashFeed. Standard library only; no network calls, no API keys.

Run from the project folder:

    python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

# Make the project folder importable no matter where the tests are started from.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import server  # noqa: E402
import settings  # noqa: E402
from sources import finviz, xposts  # noqa: E402
from sources import keywords as kw  # noqa: E402


class KeywordTests(unittest.TestCase):
    """Whole-word keyword matching with plurals, split words and caps-only acronyms."""

    def test_plural_and_case(self):
        found, marks = kw.find_keywords("Two mergers announced; merger talk heats up", ["Merger"])
        self.assertEqual(found, ["Merger"])
        self.assertEqual(len(marks), 2)

    def test_split_word(self):
        for text in ("Board approves buyback", "New buy-back plan", "A buy back of shares"):
            self.assertEqual(kw.find_keywords(text, ["BuyBack"])[0], ["BuyBack"], text)

    def test_whole_words_only(self):
        self.assertEqual(kw.find_keywords("Mergerstown news", ["Merger"])[0], [])

    def test_short_acronyms_need_capitals(self):
        self.assertEqual(kw.find_keywords("SEC opens probe", ["SEC"])[0], ["SEC"])
        self.assertEqual(kw.find_keywords("a 10 sec delay", ["SEC"])[0], [])
        self.assertEqual(kw.find_keywords("Three IPOs this week", ["IPO"])[0], ["IPO"])

    def test_source_aliases(self):
        self.assertEqual(kw.match_source("ACCESS Newswire", ["ACCESSWIRE"]), ["ACCESSWIRE"])
        self.assertEqual(kw.match_source("Globe Newswire", ["GlobeNewswire"]), ["GlobeNewswire"])
        self.assertEqual(kw.match_source("Secure Wire", ["SEC"]), [])   # SEC must be a whole word

    def test_match_modes(self):
        self.assertTrue(kw.include("any", ["PR Newswire"], []))
        self.assertFalse(kw.include("both", ["PR Newswire"], []))
        self.assertTrue(kw.include("keywords", [], ["FDA"]))
        self.assertFalse(kw.include("sources", [], ["FDA"]))

    def test_cashtags(self):
        self.assertEqual(kw.cashtags("$aapl up, $BRK.B flat, $AAPL again"), ["AAPL", "BRK.B"])


class SettingsTests(unittest.TestCase):
    """Validation of what the Settings page sends."""

    def test_defaults_are_valid(self):
        self.assertEqual(settings.validate({})["match"], "any")

    def test_age_limit(self):
        with self.assertRaises(settings.SettingsError):
            settings.validate({"maxAgeDays": 30})       # X search reaches back only 7 days

    def test_lists_are_cleaned(self):
        s = settings.validate({"keywords": ["Merger", "merger", "  IPO  "], "subreddits": ["r/stocks"]})
        self.assertEqual(s["keywords"], ["Merger", "IPO"])
        self.assertEqual(s["subreddits"], ["stocks"])

    def test_bad_subreddit(self):
        with self.assertRaises(settings.SettingsError):
            settings.validate({"subreddits": ["not a sub!"]})


class ParsingTests(unittest.TestCase):
    """Finviz value parsing and the X query builder."""

    def test_numbers(self):
        self.assertEqual(finviz._num("1,234.5"), 1234.5)
        self.assertEqual(finviz._num("-12.3%"), -12.3)
        self.assertIsNone(finviz._num("-"))

    def test_eastern_fallback_matches_dst_rules(self):
        tz = finviz._USEastern()
        self.assertEqual(datetime(2026, 1, 15, 12, tzinfo=tz).utcoffset().total_seconds(), -5 * 3600)
        self.assertEqual(datetime(2026, 7, 15, 12, tzinfo=tz).utcoffset().total_seconds(), -4 * 3600)

    def test_parse_time(self):
        t = finviz._parse_time("12/10/2026 09:30 AM")
        self.assertEqual((t.hour, t.minute), (9, 30))

    def test_x_query_fits_limit(self):
        words = ["Keyword%02d" % i for i in range(80)]
        q, dropped = xposts.build_query(words, True, limit=200)
        self.assertLessEqual(len(q), 200)
        self.assertTrue(dropped)
        self.assertIn("has:cashtags", q)


class ServerTests(unittest.TestCase):
    """Start the real HTTP server in demo mode on a free port and call it."""

    @classmethod
    def setUpClass(cls):
        cls._saved = (config.DEMO, config.SETTINGS_FILE)
        cls._tmp = tempfile.TemporaryDirectory()
        config.DEMO = True                                          # never call Finviz from tests
        config.SETTINGS_FILE = Path(cls._tmp.name) / "settings.json"
        settings._current = None
        cls.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)   # port 0: any free port
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        config.DEMO, config.SETTINGS_FILE = cls._saved
        settings._current = None
        cls._tmp.cleanup()

    def call(self, path, data=None, headers=None):
        """-> (status, body as text). HTTP errors are returned, not raised."""
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # ignore any HTTP proxy
        try:
            with opener.open(req, timeout=10) as res:
                return res.status, res.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_page_is_served_in_demo_mode(self):
        status, body = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn("<title>FlashFeed</title>", body)
        self.assertIn('"finviz": false', body)       # tells the page to use its sample screener

    def test_finviz_routes_explain_demo_mode(self):
        status, body = self.call("/api/screener")
        self.assertEqual(status, 503)
        self.assertIn("Demo mode", json.loads(body)["detail"])

    def test_bad_ticker(self):
        self.assertEqual(self.call("/api/stream?ticker=NOT%20VALID!")[0], 400)

    def test_unknown_route(self):
        self.assertEqual(self.call("/api/nope")[0], 404)

    def test_settings_round_trip(self):
        status, body = self.call("/api/settings")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["connections"]["demo"])

        new = json.dumps({"keywords": ["Merger", "IPO"], "maxAgeDays": 2}).encode()
        status, body = self.call("/api/settings", new, {"Content-Type": "application/json"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["settings"]["keywords"], ["Merger", "IPO"])
        self.assertTrue(config.SETTINGS_FILE.exists())

    def test_settings_need_json(self):
        status, _ = self.call("/api/settings", b"keywords=x", {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)


if __name__ == "__main__":
    unittest.main()
