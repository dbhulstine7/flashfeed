"""Settings for the local FlashFeed server.

Everything comes from environment variables, or from a .env file next to this
one (copy .env.example to .env and fill it in). Nothing secret lives in code.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Tiny .env reader: KEY=value lines, # comments. Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


def _flag(name: str, default: bool) -> bool:
    """Read an on/off environment variable: 1, true, yes or on count as on."""
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# --- server ---------------------------------------------------------------
HOST = os.environ.get("FLASHFEED_HOST", "127.0.0.1")
PORT = int(os.environ.get("FLASHFEED_PORT", "8000"))

# Demo mode: the screener and charts run on the page's built-in sample data, so
# the dashboard works on a fresh machine with no Finviz subscription. It is also
# switched on automatically when FINVIZ_TOKEN is empty (see server.py).
DEMO = _flag("FLASHFEED_DEMO", False)

# --- Finviz ---------------------------------------------------------------
FINVIZ_TOKEN = os.environ.get("FINVIZ_TOKEN", "").strip()
if FINVIZ_TOKEN.lower().startswith("paste-your"):     # the old .env.example placeholder counts as no token
    FINVIZ_TOKEN = ""
FINVIZ_BASE = os.environ.get("FINVIZ_BASE", "https://elite.finviz.com").rstrip("/")

# The screener universe the dashboard loads. Paste the part after "?" from any
# Finviz screener URL. Presets on the page then filter this list in the browser.
FINVIZ_SCREENER = os.environ.get("FINVIZ_SCREENER", "v=111&f=cap_midover&o=-change")

# Seconds to reuse a Finviz response before asking again. The page can auto-
# refresh every 10s; the cache keeps that from turning into 6 calls a minute.
CACHE_SCREENER = int(os.environ.get("CACHE_SCREENER", "30"))
CACHE_CHART = int(os.environ.get("CACHE_CHART", "30"))
CACHE_NEWS = int(os.environ.get("CACHE_NEWS", "300"))

# Most Finviz calls in flight at once. The screener's Charts tab loads a page of
# charts together; this spreads them out so Finviz doesn't rate-limit them.
FINVIZ_PARALLEL = max(1, int(os.environ.get("FINVIZ_PARALLEL", "4")))

# --- News page ------------------------------------------------------------
# Which Finviz news exports feed the News page: the part after "?" in a Finviz
# news URL. Separate several with "|" to merge them (duplicates are dropped).
# v=3 is stock news, which carries the press-release wires and a Ticker column.
FINVIZ_NEWS = os.environ.get("FINVIZ_NEWS", "v=3")
CACHE_FEED = int(os.environ.get("CACHE_FEED", "60"))          # News page refresh from Finviz

# SEC and FDA press releases (free RSS). The SEC blocks requests without a
# User-Agent naming you: "Your Name your@email.com". Left empty, the SEC feed is skipped.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()
SEC_RSS = os.environ.get("SEC_RSS", "https://www.sec.gov/news/pressreleases.rss")
FDA_RSS = os.environ.get("FDA_RSS", "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml")
CACHE_AGENCY = int(os.environ.get("CACHE_AGENCY", "600"))

# --- X (Twitter) ----------------------------------------------------------
# App bearer token from console.x.com. X bills pay-per-use, about $0.005 per
# post read, so the server polls slowly, asks only for posts newer than the
# last one it has, and stops for the day at X_DAILY_READS posts.
X_BEARER_TOKEN = os.environ.get("X_BEARER_TOKEN", "").strip()
X_API_BASE = os.environ.get("X_API_BASE", "https://api.x.com").rstrip("/")
X_POLL = int(os.environ.get("X_POLL", "900"))                 # seconds between X searches
X_MAX_RESULTS = max(10, min(100, int(os.environ.get("X_MAX_RESULTS", "25"))))
X_DAILY_READS = int(os.environ.get("X_DAILY_READS", "500"))   # posts per UTC day; 500 is about $2.50
X_QUERY_MAX = int(os.environ.get("X_QUERY_MAX", "512"))       # X's query length limit for your plan

# --- Reddit ---------------------------------------------------------------
# A free "script" app from reddit.com/prefs/apps gives REDDIT_CLIENT_ID and
# REDDIT_CLIENT_SECRET (100 requests a minute). Without them the server tries
# Reddit's public JSON, which allows about 10 a minute and is sometimes refused.
REDDIT_CLIENT_ID = os.environ.get("REDDIT_CLIENT_ID", "").strip()
REDDIT_CLIENT_SECRET = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
REDDIT_USER_AGENT = os.environ.get("REDDIT_USER_AGENT", "").strip() or "script:flashfeed-local:1.1"
REDDIT_ENABLED = _flag("REDDIT_ENABLED", True)
REDDIT_POLL = int(os.environ.get("REDDIT_POLL", "120"))
REDDIT_AUTH_BASE = os.environ.get("REDDIT_AUTH_BASE", "https://www.reddit.com").rstrip("/")
REDDIT_API_BASE = os.environ.get("REDDIT_API_BASE", "https://oauth.reddit.com").rstrip("/")
REDDIT_PUBLIC_BASE = os.environ.get("REDDIT_PUBLIC_BASE", "https://www.reddit.com").rstrip("/")

# Keyword lists and other filters you edit on the Settings page are saved here.
SETTINGS_FILE = ROOT / os.environ.get("FLASHFEED_SETTINGS", "settings.json")

# --- Portfolio and alerts -----------------------------------------------------
# Your watched stocks and alert rules (edited on the Portfolio page), and the
# alerts already sent, so a restart doesn't send them again.
PORTFOLIO_FILE = ROOT / os.environ.get("FLASHFEED_PORTFOLIO", "portfolio.json")
ALERTS_FILE = ROOT / os.environ.get("FLASHFEED_ALERTS", "alerts.json")
# Seconds between the server's price checks of your portfolio: one Finviz call
# for all your tickers. Only while the market is open (9:30 to 16:00 ET,
# weekdays) unless ALERTS_ANYTIME=1.
PORTFOLIO_POLL = int(os.environ.get("PORTFOLIO_POLL", "60"))
ALERTS_ANYTIME = _flag("ALERTS_ANYTIME", False)
# Phone push through ntfy (free app for iOS and Android, no account): pick a
# long, hard-to-guess topic name, subscribe to it in the app, put it here.
# Anyone who knows the topic can read it, so treat it like a password.
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip().strip("/")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
# A Discord or Slack incoming-webhook URL; alerts are posted there too.
ALERT_WEBHOOK = os.environ.get("ALERT_WEBHOOK", "").strip()

# --- StockTwits -------------------------------------------------------------
# The public symbol stream (the messages on stocktwits.com/symbol/TICKER). No
# key. StockTwits allows about 200 unauthenticated calls an hour, so the server
# asks each ticker at most every STOCKTWITS_POLL seconds, only for new messages,
# and stops at STOCKTWITS_HOURLY calls an hour. Set STOCKTWITS_ENABLED=0 to turn
# it off; the Social page then runs its sample feed.
STOCKTWITS_ENABLED = _flag("STOCKTWITS_ENABLED", True)
STOCKTWITS_BASE = os.environ.get("STOCKTWITS_BASE", "https://api.stocktwits.com/api/2").rstrip("/")
STOCKTWITS_USER_AGENT = (os.environ.get("STOCKTWITS_USER_AGENT", "").strip()
                         or "Mozilla/5.0 (compatible; FlashFeed-local/1.2)")
STOCKTWITS_POLL = int(os.environ.get("STOCKTWITS_POLL", "30"))            # seconds between asks for one ticker
STOCKTWITS_HOURLY = int(os.environ.get("STOCKTWITS_HOURLY", "180"))       # calls per rolling hour, all tickers
STOCKTWITS_BACKFILL_PAGES = max(1, int(os.environ.get("STOCKTWITS_BACKFILL_PAGES", "8")))   # 30 messages a page
STOCKTWITS_BACKFILL_MAX = int(os.environ.get("STOCKTWITS_BACKFILL_MAX", "24"))  # most pages read back per ticker, ever
# The chart's sentiment line pages further back, toward the chart's first bar.
STOCKTWITS_CHART_PAGES = max(1, int(os.environ.get("STOCKTWITS_CHART_PAGES", "12")))           # per chart refresh
STOCKTWITS_CHART_BACKFILL_MAX = int(os.environ.get("STOCKTWITS_CHART_BACKFILL_MAX", "150"))   # pages per ticker, ever
STOCKTWITS_KEEP_DAYS = max(1, int(os.environ.get("STOCKTWITS_KEEP_DAYS", "400")))             # message history kept in memory
STOCKTWITS_SCREENER_TOP = int(os.environ.get("STOCKTWITS_SCREENER_TOP", "10"))  # screener rows kept fresh in the background
STOCKTWITS_SCREENER_POLL = int(os.environ.get("STOCKTWITS_SCREENER_POLL", "900"))
