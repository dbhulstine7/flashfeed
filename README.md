# FlashFeed

[![tests](https://github.com/dbhulstine7/flashfeed/actions/workflows/tests.yml/badge.svg)](https://github.com/dbhulstine7/flashfeed/actions/workflows/tests.yml)

FlashFeed is a stock screener, news and social-sentiment dashboard that runs on
your own computer. One small Python server pulls data from Finviz Elite, SEC
and FDA press releases, StockTwits, X and Reddit when the page asks for it,
filters it by the sources and keywords you choose, and serves the dashboard in
your browser.

* **No installs.** Python standard library only: no `pip install`, no database, no build step.
* **Runs anywhere.** Windows, macOS and Linux, Python 3.9 or newer.
* **Works with no API keys.** Without a Finviz token the server starts in
  **demo mode**: the screener and charts use built-in sample data, while the
  News, Social and Settings pages still pull live from the free sources.

![FlashFeed screener in demo mode](docs/screenshot.png)

## Contents

- [Quick start](#quick-start)
- [Using your own API keys](#using-your-own-api-keys)
- [Command-line options](#command-line-options)
- [Running the tests](#running-the-tests)
- [What each page does](#what-each-page-does)
- [How it works](#how-it-works)
- [Project structure](#project-structure)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting)
- [Security notes](#security-notes)

## Quick start

You need **Python 3.9 or newer** ([python.org/downloads](https://www.python.org/downloads/)).
Check with `python --version` (on macOS and Linux it may be `python3`).

```bash
git clone https://github.com/dbhulstine7/flashfeed.git
cd flashfeed
python server.py
```

Then open **http://127.0.0.1:8000** in your browser. Press `Ctrl+C` in the
terminal to stop the server.

That's all for demo mode. The terminal shows which sources are on:

```
Demo mode (no FINVIZ_TOKEN in .env): the screener and charts use sample data; News, Social and Settings still pull live from the free sources.
FlashFeed running at http://127.0.0.1:8000  (Finviz DEMO, SEC off, FDA on, X off, Reddit on, StockTwits on)  Ctrl+C to stop
```

<details>
<summary>Windows notes</summary>

* Use `python` or `py` in place of `python3`: `py server.py`.
* No time zone package is needed. If you want the official database anyway,
  run `py -m pip install -r requirements.txt` (it installs `tzdata`).
* Copy the settings file with `copy .env.example .env` in place of `cp`.

</details>

## Using your own API keys

Keys live in a file named `.env` in the project folder. It is listed in
`.gitignore`, so it is never committed.

```bash
cp .env.example .env        # Windows: copy .env.example .env
```

Open `.env` in any text editor, fill in the keys you have, and restart the
server. Every key is optional:

| Source | Setting in `.env` | Cost and limits |
|---|---|---|
| Finviz | `FINVIZ_TOKEN` (Finviz > Screener API) | Needs a Finviz Elite subscription. Without it: demo mode. |
| SEC press releases | `SEC_USER_AGENT="Your Name your@email.com"` | Free. The SEC refuses requests that don't name you. |
| FDA press releases | none | Free. |
| StockTwits | none | Free public stream, about 200 calls an hour. The server stays under `STOCKTWITS_HOURLY` (180). |
| X (Twitter) | `X_BEARER_TOKEN` from console.x.com | Pay-per-use, about $0.005 per post read. The server stops after `X_DAILY_READS` posts a UTC day (500, about $2.50). |
| Reddit | optional `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` (free "script" app at reddit.com/prefs/apps) | Free. Without keys it uses Reddit's public search, which allows fewer requests. |

With a Finviz token in place, `python server.py --check` makes one call of each
kind and prints the results, which is a quick way to confirm the token works.

## Command-line options

```
python server.py                 start on http://127.0.0.1:8000
python server.py --demo          force demo mode even if FINVIZ_TOKEN is set
python server.py --port 8080     use another port (if 8000 is taken)
python server.py --host 0.0.0.0  listen on your network, not just this computer (see Security notes)
python server.py --check         call each Finviz export once, print the results, exit
python server.py --help          list the options
```

## Running the tests

The tests need no network and no keys. They check keyword matching, settings
validation, the Finviz parsers, and start the real server in demo mode to call
its routes:

```bash
python -m unittest discover -s tests -v
```

GitHub Actions runs the same tests on fresh Linux, Windows and macOS machines
on every push (Python 3.9 and 3.13 on Windows and macOS, 3.10 and 3.13 on Linux) (see `.github/workflows/tests.yml`).

## What each page does

| Page | What it shows |
|---|---|
| **Screener** | One result set in five views, like Finviz's screener: **Overview, Valuation, Technical, Sentiment** (tables) and **Charts** (a grid of small charts). Presets, Signal, Order, search and Filters apply to every view, so sorting or filtering anywhere is mirrored everywhere. A pasted Finviz screener link becomes a preset. Click a row for the ticker drawer, a chart for the full chart. |
| **Charts** | The full chart, laid out like Finviz's quote page: candles and volume, timeframes from 1 minute to monthly, simple moving averages (5 to 250), StockTwits sentiment and watcher lines, and a snapshot table. `[` and `]` step through the screener's current order. |
| **News** | Every headline from a listed source or with a keyword, newest first, grouped by day, no older than the age limit (3 days by default). Keywords are highlighted. |
| **Social > Keyword posts** | X and Reddit posts that contain a keyword, with each platform's status and the X budget. |
| **Social > Stocktwits density** | Messages per bar for any ticker, split bullish / bearish / untagged, with pace, authors and the latest messages. |
| **Settings** | Edit news sources, keywords, the matching rule, age limit and subreddits. Saved to `settings.json` on the server, so every browser sees the same lists. Also shows which connections are on. |

### How keyword and source matching works

* **Sources** match the provider name loosely: case, spaces and punctuation are
  ignored, so `GlobeNewswire` also catches `Globe Newswire`, and `ACCESSWIRE`
  catches its new name `ACCESS Newswire`. `SEC` and `FDA` also turn on the
  agencies' own press-release feeds.
* **Keywords** match whole words, case-insensitively, plurals included
  (`Merger` finds `Mergers`). Short all-capital keywords (`SEC`, `FDA`, `IPO`)
  match only in capitals. A capital inside a word splits it: `BuyBack` finds
  `buyback`, `buy-back` and `buy back`.
* **Show headlines that have**: a listed source *or* a keyword (default), a
  source *and* a keyword, a source only, or a keyword only.

## How it works

![Architecture](docs/architecture.png)

1. The browser loads `static/index.html` from the server. The server adds two
   lines telling the page that it is being served locally and which sources are on.
2. The page calls the server's JSON routes (`/api/screener`, `/api/chart`, ...).
3. The server calls the provider, turns its CSV, RSS or JSON into the shape the
   page reads, and keeps the answer in an in-memory cache for a few seconds to
   minutes, so many open tabs still cost one upstream call.
4. If a provider fails, the server keeps serving its last good answer for up to
   10 minutes and the page shows why.

| Route | What it returns |
|---|---|
| `GET /` | the dashboard page |
| `GET /api/screener` | Finviz screener rows, plus StockTwits sentiment and news counts |
| `GET /api/chart?ticker=MSFT&tf=d[&bars=N]` | price bars, plus per-bar StockTwits counts and watcher readings |
| `GET /api/news?ticker=MSFT` | Finviz headlines for one ticker |
| `GET /api/stream?ticker=MSFT[&since=ID]` | StockTwits messages for one ticker |
| `GET /api/feed` | News page: Finviz news + SEC/FDA RSS, filtered by Settings |
| `GET /api/posts` | X recent search + Reddit search, filtered by Settings |
| `GET /api/settings`, `POST /api/settings` | read or save the Settings lists (JSON, same origin only) |
| `GET /api/health` | which sources are configured |

In demo mode the three Finviz routes answer `503` with an explanation, and the
page uses its built-in sample data for them.

## Project structure

```
flashfeed/
├── server.py              HTTP server, routes, cache, command-line options
├── config.py              settings read from .env / environment variables
├── settings.py            the Settings-page lists, saved to settings.json
├── sources/
│   ├── finviz.py          Finviz Elite CSV exports -> page JSON
│   ├── agencies.py        SEC and FDA press-release RSS
│   ├── stocktwits.py      StockTwits symbol stream, hourly call budget, watcher history
│   ├── xposts.py          X recent search, since_id, daily read budget
│   ├── reddit.py          Reddit search (app sign-in or public)
│   ├── keywords.py        keyword and source matching
│   └── web.py             shared HTTPS helper and SourceError
├── static/index.html      the whole front end (HTML, CSS and JavaScript, no libraries)
├── tests/                 offline unit and server tests
├── docs/                  architecture diagram and screenshot
├── .env.example           every setting, documented; copy to .env
├── requirements.txt       empty on purpose (optional tzdata on Windows)
└── .github/workflows/     CI on Linux, Windows and macOS
```

Files the server creates while running (all git-ignored): `.env`,
`settings.json`, `x_usage.json`, `stocktwits_watchers.json`.

## Configuration reference

Every setting is documented in [`.env.example`](.env.example). The ones you're
most likely to change:

| Setting | Default | Meaning |
|---|---|---|
| `FLASHFEED_HOST` / `FLASHFEED_PORT` | `127.0.0.1` / `8000` | where the server listens |
| `FLASHFEED_DEMO` | `0` | `1` forces demo mode |
| `FINVIZ_SCREENER` | `v=111&f=cap_midover&o=-change` | which tickers load: the part after `?` in a Finviz screener URL |
| `FINVIZ_NEWS` | `v=3` | which Finviz news export feeds the News page |
| `CACHE_SCREENER`, `CACHE_CHART`, `CACHE_NEWS` | 30, 30, 300 s | how long Finviz answers are reused |
| `FINVIZ_PARALLEL` | `4` | most Finviz calls at once |
| `STOCKTWITS_ENABLED` | `1` | `0` turns StockTwits off |
| `X_POLL`, `X_DAILY_READS` | 900 s, 500 | how often X is searched and the daily post budget |
| `REDDIT_ENABLED` | `1` | `0` turns Reddit off |

Real environment variables override `.env`, and command-line options override both.

## Troubleshooting

| Problem | Fix |
|---|---|
| `python: command not found` | Use `python3` (macOS/Linux) or `py` (Windows), or install Python 3.9+. |
| `Couldn't listen on 127.0.0.1:8000` | Another program uses the port: `python server.py --port 8080`. |
| The screener says "Demo data" | No `FINVIZ_TOKEN` in `.env` (or `--demo`). Add the token and restart. |
| "Finviz sent a web page instead of CSV" | The Finviz token is wrong or expired; regenerate it on Finviz. |
| A news wire seems to be missing | Run `python server.py --check` and copy the source name exactly as Finviz spells it into Settings. |
| StockTwits shows 403 or 429 | Its public API is busy or refusing scripts; the price chart still works. Try later, or set `STOCKTWITS_USER_AGENT`. |
| Reddit is refused | Add a free script app's `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`. |
| SEC feed is off | Set `SEC_USER_AGENT="Your Name your@email.com"`. |

## Security notes

* API keys live only in `.env`, which is never committed. The server strips any
  `auth=` pasted into `FINVIZ_SCREENER` or `FINVIZ_NEWS` and never sends a key
  to the browser. If a token has ever appeared in a screenshot, regenerate it.
* The server listens on `127.0.0.1`, so only your computer can reach it. Anyone
  who can reach it can change the Settings lists, so before using `--host 0.0.0.0`
  or putting it online, put it behind a login (for example a reverse proxy with
  basic auth).
* Showing third-party headlines and posts publicly may need the providers'
  permission; check Finviz's, X's and Reddit's terms.
