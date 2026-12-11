"""Offline tests for FlashFeed. Standard library only; no network calls, no API keys.

Run from the project folder:

    python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

# Make the project folder importable no matter where the tests are started from.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import alerts  # noqa: E402
import config  # noqa: E402
import portfolio  # noqa: E402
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


class PortfolioTests(unittest.TestCase):
    """Validation of what the Portfolio page saves."""

    def test_holdings_are_cleaned(self):
        p = portfolio.validate({"holdings": ["$aapl", {"ticker": "msft", "shares": "10", "cost": 300}, "AAPL"]})
        self.assertEqual([h["ticker"] for h in p["holdings"]], ["AAPL", "MSFT"])   # duplicate dropped
        self.assertEqual(p["holdings"][1]["shares"], 10.0)
        self.assertEqual(p["rules"], portfolio.DEFAULT_RULES)

    def test_bad_values(self):
        for bad in ({"holdings": ["not a ticker"]},
                    {"holdings": [{"ticker": "AAPL", "shares": -1}]},
                    {"holdings": [{"ticker": "AAPL", "above": 100, "below": 150}]},
                    {"rules": {"dayMove": 99}}):
            with self.assertRaises(portfolio.PortfolioError, msg=bad):
                portfolio.validate(bad)

    def test_zero_turns_a_rule_off(self):
        self.assertEqual(portfolio.validate({"rules": {"relVolume": 0}})["rules"]["relVolume"], 0)


class AlertRuleTests(unittest.TestCase):
    """The alert rules, run on made-up quotes. Nothing is sent anywhere."""

    def setUp(self):
        self._saved = (config.ALERTS_FILE, config.NTFY_TOPIC, config.ALERT_WEBHOOK, alerts._state)
        self._tmp = tempfile.TemporaryDirectory()
        config.ALERTS_FILE = Path(self._tmp.name) / "alerts.json"
        config.NTFY_TOPIC = config.ALERT_WEBHOOK = ""          # never deliver from tests
        alerts._state = None
        alerts._hist.clear()
        self.rules = dict(portfolio.DEFAULT_RULES, fastMove=0, relVolume=0, newHighLow=False)

    def tearDown(self):
        config.ALERTS_FILE, config.NTFY_TOPIC, config.ALERT_WEBHOOK, alerts._state = self._saved
        self._tmp.cleanup()

    def run_once(self, price, change, holdings=None):
        # The current time matters: saving drops fired-alert records older than 8 days.
        row = {"ticker": "AAPL", "price": price, "change": change, "prevClose": 100.0}
        return alerts.evaluate([row], holdings or [{"ticker": "AAPL"}], self.rules, time.time())

    def test_day_move_fires_once_per_step(self):
        self.assertEqual(len(self.run_once(106, 6.0)), 1)               # crosses 5%
        self.assertEqual(self.run_once(107, 7.0), [])                    # still in the 5% step
        ev = self.run_once(111, 11.0)                                    # crosses 10%
        self.assertEqual(len(ev), 1)
        self.assertIn("up 11.0%", ev[0]["title"])
        self.assertTrue(config.ALERTS_FILE.exists())                     # saved, so a restart won't repeat it

    def test_price_level_rearms_after_crossing_back(self):
        h = [{"ticker": "AAPL", "above": 150}]
        self.assertEqual(len(self.run_once(151, 1.0, h)), 1)
        self.assertEqual(self.run_once(152, 1.0, h), [])                 # still above: no repeat
        self.assertEqual(self.run_once(149, 1.0, h), [])                 # back below: re-armed
        self.assertEqual(len(self.run_once(150.5, 1.0, h)), 1)           # above again: fires again

    def test_muted_stock_is_silent(self):
        self.assertEqual(self.run_once(120, 20.0, [{"ticker": "AAPL", "muted": True}]), [])


class ServerTests(unittest.TestCase):
    """Start the real HTTP server in demo mode on a free port and call it."""

    @classmethod
    def setUpClass(cls):
        cls._saved = (config.DEMO, config.SETTINGS_FILE, config.PORTFOLIO_FILE, config.ALERTS_FILE)
        cls._tmp = tempfile.TemporaryDirectory()
        config.DEMO = True                                          # never call Finviz from tests
        config.SETTINGS_FILE = Path(cls._tmp.name) / "settings.json"     # keep test files out of the project
        config.PORTFOLIO_FILE = Path(cls._tmp.name) / "portfolio.json"
        config.ALERTS_FILE = Path(cls._tmp.name) / "alerts.json"
        alerts._state = None
        settings._current = None
        cls.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)   # port 0: any free port
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        config.DEMO, config.SETTINGS_FILE, config.PORTFOLIO_FILE, config.ALERTS_FILE = cls._saved
        alerts._state = None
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
        self.assertIn('"portfolio": false', body)    # and to keep the portfolio in the browser

    def test_finviz_routes_explain_demo_mode(self):
        status, body = self.call("/api/screener")
        self.assertEqual(status, 503)
        self.assertIn("Demo mode", json.loads(body)["detail"])

    def test_portfolio_routes_in_demo_mode(self):
        self.assertEqual(self.call("/api/portfolio")[0], 503)       # quotes need Finviz
        status, body = self.call("/api/alerts?since=0")              # the alert list needs no Finviz
        self.assertEqual(status, 200)
        self.assertIn("events", json.loads(body))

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
