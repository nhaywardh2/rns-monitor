"""
h2Radnor RNS Monitor, web deployment v2.2
Combined API + Frontend, with optional password gate.
"""

from datetime import timezone
from functools import lru_cache
from urllib.parse import urljoin
from lxml import html as lxml_html
from fastapi.responses import StreamingResponse
from market import Market
from history import History
import re
import json
import asyncio
import os
import logging
import hmac
import hashlib
import time
from contextlib import asynccontextmanager
from datetime import datetime, date, timedelta
from typing import Optional
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from pydantic import BaseModel

# ── Configuration via environment variables ──────────────────────────────────
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")  # Empty = no password required
# Secret used to derive the auth cookie token. Set this in Render for a stable, private secret.
# Falls back to the password so the app still works without extra config, but setting it is better.
SECRET_KEY = os.environ.get("SECRET_KEY", "")
PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "0.0.0.0")
# How often the background task re-scrapes Investegate, in seconds.
# 120s (2 min) is a good balance between freshness and load on Investegate.
SCRAPE_INTERVAL_SECONDS = int(os.environ.get("SCRAPE_INTERVAL_SECONDS", "120"))
# How long fetched announcement bodies stay cached, in seconds. Bodies don't change once published.
DETAIL_CACHE_TTL = int(os.environ.get("DETAIL_CACHE_TTL", "900"))  # 15 min
DETAIL_CACHE_MAX = int(os.environ.get("DETAIL_CACHE_MAX", "600"))  # cap entries to bound memory
# Maximum pages followed per paginated listing (50 rows each). 20 pages is 1,000 rows,
# enough to rebuild a full RNS day after a restart. Steady-state scrapes stop far sooner.
MAX_LISTING_PAGES = int(os.environ.get("MAX_LISTING_PAGES", "20"))
# Postgres connection string. When set, the watchlist is stored in the database and
# survives Render restarts, redeploys and spin-downs. When empty, watchlist.json is used,
# which Render's free tier wipes on every restart. Use the database's Internal URL.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
# Login lifetime. The cookie is an HMAC of SECRET_KEY, so rotating SECRET_KEY still
# signs everyone out immediately regardless of this value.
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "30"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("rns-monitor")
# httpx and httpcore log every request at INFO, around 60 lines per scrape cycle, which
# buries genuine warnings in the Render logs. Only their warnings and errors are kept.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ── London-time "today" ──────────────────────────────────────────────────────
# Render dynos run UTC. During BST, UTC's date lags London by an hour around
# midnight: the daily cache would reset at 1am London and announcements stamped
# with the new London date before UTC midnight would fail the is_today check.
# All date logic therefore uses London's calendar day, matching Investegate.
try:
    from zoneinfo import ZoneInfo
    _LONDON_TZ = ZoneInfo("Europe/London")
except Exception:  # tz database unavailable — fall back to server-local date
    _LONDON_TZ = None

def today_london() -> date:
    return datetime.now(_LONDON_TZ).date() if _LONDON_TZ else date.today()

# Background scraper task handle, populated in the lifespan handler
_background_task: Optional[asyncio.Task] = None

market = Market()
_pool = None
_updates = set()


def notify_clients(kind="feed"):
    for queue in tuple(_updates):
        if queue.empty():
            queue.put_nowait(kind)


@asynccontextmanager
async def provider_client():
    if _pool is not None:
        yield _pool
    else:
        async with httpx.AsyncClient(headers=HEADERS, timeout=30, limits=HTTP_LIMITS,
                                     follow_redirects=True) as local:
            yield local


def interval():
    now = datetime.now(_LONDON_TZ)
    if is_non_trading_day(now.date()) or not 6 <= now.hour < 19:
        return max(SCRAPE_INTERVAL_SECONDS, 900)
    return max(1, SCRAPE_INTERVAL_SECONDS)


async def _periodic_scrape_loop():
    while True:
        try:
            await asyncio.wait_for(scrape_investegate(), timeout=240)
        except Exception as exc:
            daily_cache.last_errors = [f"Collection interrupted ({type(exc).__name__})"]
            daily_cache.complete.clear()
            notify_clients()
            log.exception("Background collection failed")
        await asyncio.sleep(interval())


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _background_task, _pool
    async with httpx.AsyncClient(headers=HEADERS, timeout=30, follow_redirects=True,
                                 limits=HTTP_LIMITS) as _pool:
        _background_task = asyncio.create_task(_periodic_scrape_loop())
        tasks = [_background_task, asyncio.create_task(market.run(notify_clients))]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            _pool = None


class FeedCompression(GZipMiddleware):
    # The pinned Starlette version buffers compressed event streams.
    async def __call__(self, scope, receive, send):
        if scope.get("path") == "/api/events":
            return await self.app(scope, receive, send)
        return await super().__call__(scope, receive, send)

app = FastAPI(title="h2Radnor RNS Monitor", version="2.2.0", lifespan=lifespan)
# Compress responses. A full day's feed is roughly 300 KB of JSON and shrinks by an order
# of magnitude, which matters for Render's bandwidth allowance with tabs polling all day.
app.add_middleware(FeedCompression, minimum_size=1024)

# No CORS middleware: the frontend is served same-origin from this app, so
# cross-origin headers are unnecessary. The previous allow_origins=["*"] with
# allow_credentials=True was an invalid combination browsers reject anyway.

# ── Password Gate ────────────────────────────────────────────────────────────

LOGIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>h2Radnor · Login</title>
<link rel="stylesheet" href="/fonts/plex.css">
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#0a0f0d;color:#e8ede9;font-family:'IBM Plex Sans',Arial,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center}
.login{background:#111a15;border:1px solid #1e2e24;border-radius:14px;padding:40px;width:100%;max-width:380px;margin:20px}
h1{font-size:22px;font-weight:700;margin-bottom:6px;letter-spacing:-0.02em}
h1 span{color:#3db86a}
.sub{font-size:13px;color:#5a6e5f;margin-bottom:28px}
input{width:100%;background:#0e1511;border:1px solid #1e2e24;border-radius:8px;padding:12px 16px;color:#e8ede9;font-family:'IBM Plex Sans',Arial,sans-serif;font-size:14px;outline:none;margin-bottom:16px}
input:focus{border-color:#2d4a36}
button{width:100%;background:#3db86a;color:#0a0f0d;border:none;border-radius:8px;padding:12px;font-family:'IBM Plex Sans',Arial,sans-serif;font-size:14px;font-weight:600;cursor:pointer}
button:hover{background:#2a7d49}
.err{color:#ef4444;font-size:12px;margin-bottom:12px}
</style>
</head>
<body>
<div class="login">
<h1><span>h2</span>Radnor</h1>
<p class="sub">RNS Monitor · Enter password to continue</p>
<form method="POST" action="/login">
<div class="err" id="err"></div>
<input type="password" name="password" placeholder="Password" autofocus>
<button type="submit">Enter</button>
</form>
</div>
<script>
if(new URLSearchParams(location.search).get('error')){document.getElementById('err').textContent='Incorrect password'}
</script>
</body>
</html>"""

AUTH_COOKIE = "rns_auth"

def _auth_token() -> str:
    """Derive the auth-cookie value from a server secret rather than storing the password itself.
    Stable across restarts as long as SECRET_KEY (or APP_PASSWORD) is stable."""
    secret = (SECRET_KEY or APP_PASSWORD or "rns-monitor").encode()
    return hmac.new(secret, b"rns-monitor-auth-v1", hashlib.sha256).hexdigest()

def _cookie_ok(token: Optional[str]) -> bool:
    """Constant-time comparison of the presented cookie against the expected token."""
    return bool(token) and hmac.compare_digest(token, _auth_token())

@app.get("/login", response_class=HTMLResponse)
async def login_page():
    if not APP_PASSWORD:
        return RedirectResponse("/")
    return HTMLResponse(content=LOGIN_HTML, headers=NO_CACHE)

@app.post("/login")
async def login(request: Request):
    form = await request.form()
    password = form.get("password", "")
    # Compare the submitted password against the real password in constant time.
    if APP_PASSWORD and hmac.compare_digest(password, APP_PASSWORD):
        response = RedirectResponse("/", status_code=302)
        # Store a derived token, never the password itself.
        response.set_cookie(AUTH_COOKIE, _auth_token(), httponly=True, secure=True, samesite="lax", max_age=SESSION_DAYS * 86400)
        return response
    return RedirectResponse("/login?error=1", status_code=302)

# ── Serve Frontend ───────────────────────────────────────────────────────────

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/fonts", StaticFiles(directory=STATIC_DIR / "fonts"), name="fonts")
NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}

# The frontend's version is a short hash of static/index.html. It is stamped into the
# page as it is served and sent with every feed response (X-App-Version). A tab left open
# all day keeps running the code it loaded, because auto-refresh fetches data, not the
# page, so deploys never reached it. Comparing the two lets the page say an update exists.
_frontend_cache: dict = {"mtime": None, "html": "", "version": ""}

def frontend_page() -> tuple[str, str]:
    """(html with version stamp, version). Re-read only when the file changes."""
    html_path = STATIC_DIR / "index.html"
    try:
        mtime = html_path.stat().st_mtime
    except OSError:
        return "", ""
    if _frontend_cache["mtime"] != mtime:
        raw = html_path.read_text(encoding="utf-8")
        version = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
        stamp = f'<meta name="app-version" content="{version}">'
        html = raw.replace("<head>", "<head>\n" + stamp, 1) if "<head>" in raw else stamp + raw
        _frontend_cache.update(mtime=mtime, html=html, version=version)
    return _frontend_cache["html"], _frontend_cache["version"]

@app.get("/", response_class=HTMLResponse)
async def serve_frontend(request: Request):
    if APP_PASSWORD and not _cookie_ok(request.cookies.get(AUTH_COOKIE)):
        return RedirectResponse("/login")
    html, _ = frontend_page()
    # no-cache means the browser revalidates on every load, so a deploy shows up on the
    # next refresh instead of an old copy of the frontend lingering in the cache.
    return HTMLResponse(content=html, headers=NO_CACHE)

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Protect API routes with password if APP_PASSWORD is set."""
    path = request.url.path
    # Skip auth for login routes, health check, and static assets
    if not APP_PASSWORD or path in ("/login", "/api/health") or not path.startswith("/api/"):
        return await call_next(request)
    if not _cookie_ok(request.cookies.get(AUTH_COOKIE)):
        return Response(content='{"detail":"Not authenticated"}', status_code=401, media_type="application/json")
    return await call_next(request)

# ── Watchlist (persistent) ───────────────────────────────────────────────────

WATCHLIST_FILE = Path(os.environ.get("WATCHLIST_FILE") or Path(__file__).parent / "watchlist.json")

# Tickers tracked as read-across signals to the core watchlist.
# All other watchlist tickers are treated as core by default.
# Investegate sometimes files a company's announcements under a different company code
# from its LSE ticker. I-RES is admitted on Euronext Dublin, and Investegate lists its
# EQS announcements under company code 0QT8 at /company/0QT8, not /company/IRES. Without
# this map, those announcements were never fetched from a company page, their index-page
# rows extracted ticker 0QT8 (not on the watchlist) so they were never flagged, and the
# company-page slug check would have discarded them anyway. Keys are Investegate codes,
# values are the watchlist ticker they belong to. Add an entry whenever a watchlist
# company's announcement URLs show a different "--code/" slug.
TICKER_ALIASES = {
    "0QT8": "IRES",   # Irish Residential Properties REIT (Euronext Dublin line)
}

def canonical_ticker(ticker):
    """Map an Investegate company code onto its watchlist ticker, if aliased."""
    if not ticker:
        return ticker
    return TICKER_ALIASES.get(ticker.upper(), ticker)

def company_codes(ticker):
    """Every Investegate company code whose page should be fetched for this ticker."""
    return [ticker] + [code for code, t in TICKER_ALIASES.items() if t == ticker]

READ_ACROSS_TICKERS = {
    "CRST", "BTRW", "TW.", "GRI", "KNOS", "BBOX", "SAVS", "LSL",
    "ALFA", "WTB", "JET2", "SUS", "SGRO", "SAFE", "FTC",
    "IQE", "TTG", "DSCV", "ABDP", "KEYS", "TPX", "ENSI",
}

DEFAULT_WATCHLIST = {
    # Core watchlist: h2Radnor clients (updated November 2026).
    # Sun International was requested but is not included: it is listed in Johannesburg
    # and announces through the JSE's news service, not RNS, so Investegate carries none
    # of its announcements.
    "ALU": {"name": "Alumasc Group",                    "sector": "Building products / construction",       "tier": "core"},
    "BYG": {"name": "Big Yellow Group",                 "sector": "Self-storage REIT",                      "tier": "core"},
    "BMY": {"name": "Bloomsbury Publishing",            "sector": "Publishing",                             "tier": "core"},
    "CML": {"name": "CML Microsystems",                 "sector": "Semiconductors / RF technology",         "tier": "core"},
    "DVNO":{"name": "Develop North",                    "sector": "North East property lending / investment company","tier": "core"},
    "FNTL":{"name": "Fintel",                           "sector": "Fintech / financial services distribution","tier": "core"},
    "FOXT":{"name": "Foxtons Group",                    "sector": "Estate agency / lettings",               "tier": "core"},
    "GTLY":{"name": "Gateley Holdings",                 "sector": "Legal / professional services",          "tier": "core"},
    "HFG": {"name": "Hilton Food Group",                "sector": "Food production / FMCG",                 "tier": "core"},
    "HSW": {"name": "Hostelworld Group",                "sector": "Online travel / hostels",                "tier": "core"},
    "MTEC":{"name": "Made Tech Group",                  "sector": "Technology / digital services",          "tier": "core"},
    "NRR": {"name": "NewRiver REIT",                    "sector": "Retail property REIT",                   "tier": "core"},
    "PSN": {"name": "Persimmon",                        "sector": "Housebuilding",                          "tier": "core"},
    "PPH": {"name": "PPHE Hotel Group",                 "sector": "Hospitality / hotels",                   "tier": "core"},
    "PHP": {"name": "Primary Health Properties",        "sector": "Healthcare REIT",                        "tier": "core"},
    "REC": {"name": "Record",                           "sector": "Currency management / financial services","tier": "core"},
    "ROSE":{"name": "Rosebank Industries",              "sector": "Industrials / acquisition vehicle",      "tier": "core"},
    "RS1": {"name": "RS Group",                         "sector": "Industrial and electronics distribution","tier": "core"},
    "SEE": {"name": "Seeing Machines",                  "sector": "Driver monitoring / AI technology",      "tier": "core"},
    "TRI": {"name": "Trifast",                          "sector": "Industrial fasteners / manufacturing",   "tier": "core"},
    "VEIL":{"name": "Vietnam Enterprise Investments",   "sector": "Emerging markets investment trust",      "tier": "core"},
    # Read-across: tracked for read-through signals to core watchlist
    "CRST": {"name": "Crest Nicholson",                  "sector": "Housebuilding",                        "tier": "read_across"},
    "BTRW": {"name": "Barratt Redrow",                   "sector": "Housebuilding",                        "tier": "read_across"},
    "TW.":  {"name": "Taylor Wimpey",                    "sector": "Housebuilding",                        "tier": "read_across"},
    "GRI":  {"name": "Grainger",                         "sector": "Residential property / REIT",          "tier": "read_across"},
    "KNOS": {"name": "Kainos Group",                     "sector": "GovTech / digital transformation",     "tier": "read_across"},
    "BBOX": {"name": "Tritax Big Box REIT",              "sector": "Logistics REIT",                       "tier": "read_across"},
    "SAVS": {"name": "Savills",                          "sector": "Property services / estate agency",    "tier": "read_across"},
    "LSL":  {"name": "LSL Property Services",            "sector": "Estate agency / surveying",            "tier": "read_across"},
    "ALFA": {"name": "Alfa Financial Software",          "sector": "Specialist software",                  "tier": "read_across"},
    "WTB":  {"name": "Whitbread",                        "sector": "Hospitality / hotels",                 "tier": "read_across"},
    "JET2": {"name": "Jet2",                             "sector": "Leisure travel / airline",             "tier": "read_across"},
    "SUS":  {"name": "S&U",                              "sector": "Consumer finance / motor lending",     "tier": "read_across"},
    "SGRO": {"name": "SEGRO",                            "sector": "Industrial REIT",                      "tier": "read_across"},
    "SAFE": {"name": "Safestore Holdings",               "sector": "Self-storage REIT",                    "tier": "read_across"},
    "FTC":  {"name": "Filtronic",                        "sector": "RF / microwave components",            "tier": "read_across"},
    "IQE":  {"name": "IQE",                               "sector": "Compound semiconductors / RF materials", "tier": "read_across"},
    "TTG":  {"name": "TT Electronics",                    "sector": "Electronic components / manufacturing", "tier": "read_across"},
    "DSCV": {"name": "discoverIE Group",                  "sector": "Specialist electronic components",      "tier": "read_across"},
    "ABDP": {"name": "AB Dynamics",                       "sector": "Automotive test / simulation",          "tier": "read_across"},
    "KEYS": {"name": "Keystone Law Group",                "sector": "Legal / professional services",         "tier": "read_across"},
    "TPX": {"name": "TPXimpact",                        "sector": "Digital transformation / public sector", "tier": "read_across"},
    "ENSI":{"name": "EnSilica",                         "sector": "Semiconductors / ASIC design",           "tier": "read_across"},
}

def _ensure_tiers(wl: dict) -> dict:
    """Ensure every watchlist entry has a 'tier' field (backward compat for old JSON files)."""
    for ticker, info in wl.items():
        if "tier" not in info:
            info["tier"] = "read_across" if ticker in READ_ACROSS_TICKERS else "core"
    return wl

class WatchlistStore:
    """Where the watchlist lives.

    Postgres when DATABASE_URL is set, so additions and removals made in the app survive
    Render restarts, redeploys and spin-downs. Otherwise watchlist.json, which Render's
    free tier wipes on every restart (fine for local use).

    Names removed in the app are remembered in a separate list. That lets new defaults
    added to DEFAULT_WATCHLIST in code appear automatically on the next deploy, without
    bringing back a company someone deliberately removed.

    Every method is safe to call if the database is unreachable: the in-memory watchlist
    keeps working, and the failure is reported through status() and /api/health.
    """

    def __init__(self):
        self.backend = "json"
        self.last_error: Optional[str] = None
        self._pg = None
        if DATABASE_URL:
            try:
                import psycopg
                self._pg = psycopg
                with self._conn() as c:
                    c.execute("""CREATE TABLE IF NOT EXISTS watchlist (
                        ticker TEXT PRIMARY KEY,
                        name   TEXT NOT NULL,
                        sector TEXT NOT NULL DEFAULT '',
                        tier   TEXT NOT NULL DEFAULT 'core')""")
                    c.execute("CREATE TABLE IF NOT EXISTS watchlist_removed (ticker TEXT PRIMARY KEY)")
                self.backend = "postgres"
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {str(e)[:200]}"
                log.error(f"DATABASE_URL is set but Postgres is unavailable; using watchlist.json. {self.last_error}")

    def _conn(self):
        return self._pg.connect(DATABASE_URL, autocommit=True, connect_timeout=10)

    # ── JSON helpers ────────────────────────────────────────────────────────
    def _read_json(self):
        """Returns (watchlist, removed). Accepts the old format (a plain dict of names)."""
        if not WATCHLIST_FILE.exists():
            return None, set()
        try:
            with open(WATCHLIST_FILE, "r") as f:
                data = json.load(f)
        except (json.JSONDecodeError, IOError):
            return None, set()
        if isinstance(data, dict) and "watchlist" in data:
            return data.get("watchlist") or {}, set(data.get("removed") or [])
        return data, set()

    def _write_json(self, wl, removed):
        try:
            with open(WATCHLIST_FILE, "w") as f:
                json.dump({"watchlist": wl, "removed": sorted(removed)}, f, indent=2)
        except IOError as e:
            self.last_error = f"could not write watchlist.json: {e}"
            log.warning(self.last_error)

    def _removed_json(self):
        return self._read_json()[1]

    # ── Public API ──────────────────────────────────────────────────────────
    def load(self) -> dict:
        """Current watchlist, with any new code defaults merged in (unless removed)."""
        if self.backend == "postgres":
            try:
                with self._conn() as c:
                    rows = c.execute("SELECT ticker, name, sector, tier FROM watchlist").fetchall()
                    removed = {r[0] for r in c.execute("SELECT ticker FROM watchlist_removed").fetchall()}
                    wl = {t: {"name": n, "sector": sec, "tier": tier} for t, n, sec, tier in rows}
                    for t, info in DEFAULT_WATCHLIST.items():
                        if t not in wl and t not in removed:
                            c.execute("INSERT INTO watchlist (ticker, name, sector, tier) VALUES (%s,%s,%s,%s) "
                                      "ON CONFLICT (ticker) DO NOTHING",
                                      (t, info["name"], info.get("sector", ""), info.get("tier", "core")))
                            wl[t] = dict(info)
                self.last_error = None
                return _ensure_tiers(wl)
            except Exception as e:
                self.last_error = f"load failed: {type(e).__name__}: {str(e)[:200]}"
                log.error(f"Watchlist load from Postgres failed; using defaults. {self.last_error}")
                return _ensure_tiers({t: dict(i) for t, i in DEFAULT_WATCHLIST.items()})
        wl, removed = self._read_json()
        wl = dict(wl) if wl else {}
        for t, info in DEFAULT_WATCHLIST.items():
            if t not in wl and t not in removed:
                wl[t] = dict(info)
        wl = _ensure_tiers(wl)
        self._write_json(wl, removed)
        return wl

    def upsert(self, ticker: str, info: dict) -> Optional[str]:
        """Add or update one company. Returns an error string, or None on success."""
        if self.backend == "postgres":
            try:
                with self._conn() as c:
                    c.execute("INSERT INTO watchlist (ticker, name, sector, tier) VALUES (%s,%s,%s,%s) "
                              "ON CONFLICT (ticker) DO UPDATE SET name=EXCLUDED.name, "
                              "sector=EXCLUDED.sector, tier=EXCLUDED.tier",
                              (ticker, info["name"], info.get("sector", ""), info.get("tier", "core")))
                    c.execute("DELETE FROM watchlist_removed WHERE ticker=%s", (ticker,))
                self.last_error = None
                return None
            except Exception as e:
                self.last_error = f"save failed: {type(e).__name__}: {str(e)[:200]}"
                log.error(self.last_error)
                return self.last_error
        removed = self._removed_json()
        removed.discard(ticker)
        self._write_json(WATCHLIST, removed)
        return None

    def remove(self, ticker: str) -> Optional[str]:
        if self.backend == "postgres":
            try:
                with self._conn() as c:
                    c.execute("DELETE FROM watchlist WHERE ticker=%s", (ticker,))
                    c.execute("INSERT INTO watchlist_removed (ticker) VALUES (%s) ON CONFLICT DO NOTHING", (ticker,))
                self.last_error = None
                return None
            except Exception as e:
                self.last_error = f"remove failed: {type(e).__name__}: {str(e)[:200]}"
                log.error(self.last_error)
                return self.last_error
        removed = self._removed_json()
        removed.add(ticker)
        self._write_json(WATCHLIST, removed)
        return None

    def reset(self) -> Optional[str]:
        """Back to DEFAULT_WATCHLIST, forgetting every removal."""
        if self.backend == "postgres":
            try:
                with self._conn() as c:
                    c.execute("DELETE FROM watchlist")
                    c.execute("DELETE FROM watchlist_removed")
                    for t, info in DEFAULT_WATCHLIST.items():
                        c.execute("INSERT INTO watchlist (ticker, name, sector, tier) VALUES (%s,%s,%s,%s)",
                                  (t, info["name"], info.get("sector", ""), info.get("tier", "core")))
                self.last_error = None
                return None
            except Exception as e:
                self.last_error = f"reset failed: {type(e).__name__}: {str(e)[:200]}"
                log.error(self.last_error)
                return self.last_error
        self._write_json({t: dict(i) for t, i in DEFAULT_WATCHLIST.items()}, set())
        return None

    def status(self) -> dict:
        durable = self.backend == "postgres"
        return {
            "backend": self.backend,
            "durable": durable,
            "note": ("Watchlist changes are saved to Postgres and survive restarts."
                     if durable else
                     "Watchlist changes are saved to watchlist.json, which Render's free tier "
                     "wipes on every restart. Set DATABASE_URL to keep them."),
            "database_url_set": bool(DATABASE_URL),
            "last_error": self.last_error,
        }

watchlist_store = WatchlistStore()
WATCHLIST = watchlist_store.load()

# ── Read-Across Matrix ───────────────────────────────────────────────────────
# When a read-across company announces something, these are the core watchlist
# companies affected, the type of relationship, and why it matters.

REL_TYPES = {
    "DIRECT":   {"label": "Direct peer",   "short": "D", "color": "#3db86a", "bg": "rgba(61,184,106,0.18)",  "border": "rgba(61,184,106,0.35)"},
    "SUPPLY":   {"label": "Supply chain",  "short": "S", "color": "#f0c040", "bg": "rgba(240,192,64,0.18)",  "border": "rgba(240,192,64,0.35)"},
    "MACRO":    {"label": "Macro / rates", "short": "M", "color": "#5ba8f7", "bg": "rgba(91,168,247,0.18)",  "border": "rgba(91,168,247,0.35)"},
    "THEMATIC": {"label": "Thematic",      "short": "T", "color": "#c084fc", "bg": "rgba(192,132,252,0.18)", "border": "rgba(192,132,252,0.35)"},
}

READ_ACROSS_MATRIX = {
    "CRST": {
        "PSN":  {"type": "DIRECT",   "strength": 3, "note": "Direct housebuilding peer — completions volume, ASP, and margin commentary all read directly across to PSN"},
        "ALU":  {"type": "SUPPLY",   "strength": 2, "note": "Alumasc supplies building products to volume housebuilders; CRST build rates affect ALU demand pipeline"},
        "FOXT": {"type": "MACRO",    "strength": 2, "note": "Shared housing market exposure — transaction volumes, Help to Buy withdrawal, mortgage rate sensitivity"},
        "GTLY": {"type": "SUPPLY",   "strength": 1, "note": "Gateley provides legal and conveyancing services to housebuilders and homebuyers; CRST volumes signal workload"},
    },
    "BTRW": {
        "PSN":  {"type": "DIRECT",   "strength": 3, "note": "Largest UK housebuilder post-merger — BTRW is the primary benchmark for PSN on completions, ASP, margin, and land bank"},
        "ALU":  {"type": "SUPPLY",   "strength": 2, "note": "Alumasc building products; BTRW is one of the largest volume purchasers in the sector"},
        "FOXT": {"type": "MACRO",    "strength": 2, "note": "Housing market transaction volumes and pricing sentiment — Foxtons mortgage completions directly linked"},
        "GTLY": {"type": "SUPPLY",   "strength": 1, "note": "Conveyancing and development legal work reads through to Gateley pipeline"},
    },
    "TW.": {
        "PSN":  {"type": "DIRECT",   "strength": 3, "note": "Large-cap housebuilding benchmark — TW. guidance and ASP commentary is the clearest read-across for PSN"},
        "ALU":  {"type": "SUPPLY",   "strength": 2, "note": "Building products demand linked to Taylor Wimpey build volumes"},
        "FOXT": {"type": "MACRO",    "strength": 2, "note": "Shared housing market conditions — both sensitive to Help to Buy, mortgage affordability, land availability"},
        "GTLY": {"type": "SUPPLY",   "strength": 1, "note": "Legal services for housebuilding transactions and land acquisition"},
    },
    "GRI": {
        "FOXT": {"type": "MACRO",    "strength": 2, "note": "Both exposed to London and regional rental market dynamics — GRI occupancy and rental reversion signals Foxtons lettings pipeline"},
        "BYG":  {"type": "MACRO",    "strength": 1, "note": "Shared REIT sector sensitivity to interest rates and cost of capital"},
        "PHP":  {"type": "MACRO",    "strength": 1, "note": "REIT sector — rate environment affects all listed property companies"},
        "NRR":  {"type": "MACRO",    "strength": 1, "note": "REIT sector rate and refinancing read-across"},
        "PSN":  {"type": "MACRO",    "strength": 1, "note": "Residential supply pipeline; new build starts affect PRS demand trajectory"},
    },
    "KNOS": {
        "MTEC": {"type": "DIRECT",   "strength": 3, "note": "Direct peer — both are UK government digital delivery partners; Kainos results signal public sector IT spend environment for Made Tech"},
    },
    "BBOX": {
        "NRR":  {"type": "MACRO",    "strength": 2, "note": "REIT sector — cost of capital, yield movements, and refinancing conditions affect all listed property vehicles"},
        "BYG":  {"type": "MACRO",    "strength": 2, "note": "REIT sector rate sensitivity; BBOX commentary on financing conditions reads across"},
        "PHP":  {"type": "MACRO",    "strength": 1, "note": "Long-income REIT sector — interest rate and inflation-linked income read-across"},
    },
    "SAVS": {
        "FOXT": {"type": "DIRECT",   "strength": 3, "note": "Property services peer — SAVS is higher-end and global vs Foxtons London residential, but UK transaction volume commentary reads directly across"},
        "PSN":  {"type": "MACRO",    "strength": 2, "note": "UK housing market — Savills residential transaction volumes and buyer sentiment signal housebuilder demand"},
        "NRR":  {"type": "MACRO",    "strength": 1, "note": "Commercial property market sentiment affects retail REIT asset valuations"},
        "GTLY": {"type": "THEMATIC", "strength": 1, "note": "Both benefit from property market activity — legal services (GTLY) and advisory services (SAVS) move together"},
    },
    "LSL": {
        "FOXT": {"type": "DIRECT",   "strength": 3, "note": "Direct estate agency peer — both UK residential sales and lettings; LSL includes Your Move and Reeds Rains, overlapping Foxtons geography in London"},
        "PSN":  {"type": "MACRO",    "strength": 2, "note": "UK housing market transaction volumes — LSL completions data is a live indicator for housebuilder demand"},
        "GTLY": {"type": "MACRO",    "strength": 1, "note": "Property transaction volumes drive both legal and agency revenue"},
    },
    "ALFA": {
        "FNTL": {"type": "THEMATIC", "strength": 2, "note": "B2B financial services technology — ALFA serves asset finance software, Fintel serves IFA distribution tech; both are niche fintech platforms with sticky recurring revenue"},
    },
    "WTB": {
        "PPH":  {"type": "DIRECT",   "strength": 3, "note": "Premier Inn is the UK hotel sector benchmark — WTB RevPAR, occupancy, and cost commentary reads directly across to PPHE despite PPHE's upscale positioning"},
        "HSW":  {"type": "THEMATIC", "strength": 2, "note": "Both exposed to leisure and business travel demand cycles — WTB UK occupancy trends signal broader accommodation booking environment for Hostelworld"},
        "NRR":  {"type": "MACRO",    "strength": 1, "note": "Consumer-facing leisure and hospitality spending trends affect retail/leisure property"},
    },
    "JET2": {
        "HSW":  {"type": "THEMATIC", "strength": 3, "note": "Leisure travel demand — JET2 forward booking data and customer pricing trends are the strongest read-across for Hostelworld accommodation demand; same traveller cohort"},
        "PPH":  {"type": "THEMATIC", "strength": 2, "note": "Both exposed to UK outbound and domestic leisure travel; JET2 passenger volumes signal PPHE city and resort occupancy"},
    },
    "SUS": {
        "FNTL": {"type": "THEMATIC", "strength": 1, "note": "Financial services distribution and regulatory read-across"},
    },
    "SGRO": {
        "NRR":  {"type": "MACRO",    "strength": 2, "note": "REIT sector — cost of capital, debt refinancing, and yield compression all read across from SEGRO's financing disclosures"},
        "BYG":  {"type": "MACRO",    "strength": 2, "note": "REIT sector rate sensitivity — SGRO is a large-cap REIT bellwether"},
        "PHP":  {"type": "MACRO",    "strength": 1, "note": "Long-income REIT sector financing conditions"},
    },
    "SAFE": {
        "BYG":  {"type": "DIRECT",   "strength": 3, "note": "Direct peer — Safestore and Big Yellow are the two main listed UK self-storage REITs; RevPASF, occupancy, and rate commentary reads directly across"},
        "NRR":  {"type": "MACRO",    "strength": 1, "note": "REIT sector rates and refinancing environment"},
    },
    "FTC": {
        "CML":  {"type": "THEMATIC", "strength": 2, "note": "Shared RF, microwave and wireless end markets — Filtronic demand across telecoms infrastructure, aerospace/defence and space reads through to CML's RF and mixed-signal semiconductor exposure"},
    },
    "IQE": {
        "CML":  {"type": "THEMATIC", "strength": 2, "note": "Shared RF, wireless and photonics semiconductor end markets — IQE compound-semiconductor demand reads across to CML's RF and mixed-signal exposure; with Filtronic this forms an RF/semiconductor cluster"},
    },
    "TTG": {
        "TRI":  {"type": "THEMATIC", "strength": 2, "note": "Electronic components and manufacturing into shared industrial, aerospace/defence and medical OEM end markets — TT Electronics order-book and demand commentary reads across to Trifast's components-into-OEM supply chain"},
    },
    "DSCV": {
        "TRI":  {"type": "THEMATIC", "strength": 2, "note": "Specialist electronic components for industrial OEMs — discoverIE end-market demand across renewables, transportation, medical and industrial overlaps Trifast's OEM supply-chain exposure"},
    },
    "ABDP": {
        "SEE":  {"type": "THEMATIC", "strength": 2, "note": "Automotive test and driving-simulation adjacency — AB Dynamics demand tracks ADAS and vehicle-autonomy development spend, the same end market driving Seeing Machines' driver-monitoring systems"},
    },
    "KEYS": {
        "GTLY": {"type": "DIRECT",   "strength": 3, "note": "Direct listed legal-services peer to Gateley — fee income, fee-earner recruitment, realisation rates and chargeable-hours commentary read straight across"},
    },
    "TPX": {
        "MTEC": {"type": "DIRECT",   "strength": 3, "note": "Closest listed peer: both deliver digital transformation for UK public sector clients, so TPX commentary on government spending, contract awards and utilisation reads directly across to MTEC"},
    },
    "ENSI": {
        "CML":  {"type": "DIRECT",   "strength": 2, "note": "UK-listed small-cap chip designers with overlapping communications and space exposure; EnSilica's order flow and supply commentary is a useful read on CML's markets"},
    },
}

# ── Daily Announcement Cache ─────────────────────────────────────────────────
# Stores all announcements seen today. Merges with fresh scrapes so earlier
# announcements that fall off index pages are preserved all day.

class DailyCache:
    def __init__(self, cache_file: Path):
        self.cache_file = cache_file
        self.announcements: dict[str, dict] = {}
        self.cache_date: Optional[str] = None
        self.last_scrape: Optional[datetime] = None
        self.last_errors: list[str] = []
        self.last_stats: dict = {}
        self.last_success = None
        self.company_list = None
        self.company_check = 0
        self.complete = {}
        self.archived = {}
        self.revision = 0
        self.responses = {}
        self._load()

    def _load(self):
        """Load cache from disk if it exists and is from today (London calendar day)."""
        if self.cache_file.exists():
            try:
                with open(self.cache_file, "r") as f:
                    data = json.load(f)
                if data.get("date") == today_london().isoformat():
                    for row in data.get("announcements", {}).values():
                        key = make_dedup_key(row.get("ticker"), row["company"], row["headline"], row.get("url"))
                        self.announcements[key] = row
                    self.cache_date = data["date"]
                    return
            except (json.JSONDecodeError, IOError, KeyError, TypeError):
                pass
        self.announcements = {}
        self.cache_date = today_london().isoformat()

    def _save(self):
        """Save cache to disk."""
        try:
            temp = self.cache_file.with_suffix(".tmp")
            temp.write_text(json.dumps({"date": self.cache_date, "announcements": self.announcements}), encoding="utf-8")
            temp.replace(self.cache_file)
        except IOError as exc:
            log.warning("Daily snapshot write failed: %s", exc)

    def _check_date(self):
        """Reset cache at midnight (London time, matching Investegate's date stamps)."""
        today = today_london().isoformat()
        if self.cache_date != today:
            self.announcements = {}
            self.complete.clear()
            self.archived.clear()
            self.responses.clear()
            self.company_list = None
            self.last_scrape = self.last_success = None
            self.last_errors = []
            self.cache_date = today
            self._save()

    def stage(self, items):
        self._check_date()
        changed = False
        for ann in items:
            key = key_for(ann)
            row = ann.model_dump()
            if self.announcements.get(key) != row:
                self.announcements[key] = row
                changed = True
        if changed:
            self.revision += 1
            self.responses.clear()
            notify_clients()

    def merge(self, new_announcements):
        self.stage(new_announcements)
        self.last_scrape = datetime.now()
        self._save()
        return self.get_today()

    def get_today(self) -> list:
        """Return cached announcements for TODAY only. This is the serve-time gate:
        endpoints must read through this, never through .announcements directly.
        Two layers: _check_date wipes the cache if the calendar day has rolled over,
        and the date_str filter drops any individual entry stamped with another day.
        Between them, yesterday's announcements cannot reach the frontend even if
        the background scraper stalls overnight and the midnight wipe never runs."""
        self._check_date()
        # Accept every day in the current session (today plus a preceding weekend),
        # so a Sunday takeover statement is served on Monday rather than filtered out.
        window = {d.strftime("%d/%m/%Y") for d in trading_window()}
        out = []
        for v in self.announcements.values():
            ann = Announcement(**v)
            if ann.date_str and ann.date_str not in window:
                continue
            out.append(ann)
        return out

    @property
    def count(self):
        self._check_date()
        return len(self.announcements)

CACHE_FILE = Path(os.environ.get("CACHE_FILE") or Path(__file__).parent / "cache_today.json")
history = History(DATABASE_URL, CACHE_FILE.with_name("rns_history.sqlite3"))

RELEVANT_SECTORS = [
    "travel", "hospitality", "leisure", "hotel", "hostel", "tourism",
    "housebuilding", "housebuilder", "property", "estate", "real estate",
    "reit", "self-storage", "storage", "lettings", "residential",
    "healthcare", "health", "pharma", "medical",
    "technology", "semiconductor", "ai", "driver", "adas", "software",
    "govtech", "digital services", "saas", "regtech",
    "professional services", "legal",
    "fintech", "financial services", "insurance", "wealth",
    "consumer finance", "lending", "currency", "fx",
    "publishing", "media", "content", "marketing", "communications",
    "advertising", "pr",
    "industrial", "engineering", "acquisition", "manufacturing",
    "fastener", "building products", "construction",
    "emerging market", "investment trust",
    "fmcg", "consumer", "food", "beverage", "consumer goods",
    # Energy, added September 2026: oil and gas, power and renewables names now appear
    # in the feed and rank as sector relevant rather than being excluded.
    "energy", "oil", "gas", "petroleum", "power", "renewable*", "utilities", "utility",
    "hydrogen", "solar", "wind", "nuclear",
]

# Mining and metals. These are no longer dropped by the server: they are flagged with
# excluded_sector=True and the frontend hides them behind a switch you can turn off, so
# nothing is ever invisible. M&A announcements are never flagged.
# Oil, gas and energy names were removed from this list in September 2026.
EXCLUDED_KEYWORDS = [
    "mining", "resources", "metals",
    "gold", "silver", "copper", "lithium", "coal", "diamond", "exploration",
]
EXCLUDED_COMPANIES = {
    "anglo american", "glencore", "antofagasta", "fresnillo",
    "rio tinto", "bhp", "endeavour mining",
    "centamin", "hochschild", "ferrexpo", "kenmare", "central asia metals",
    "greatland gold", "pan african", "thungela",
}
# A company whose name contains one of these is an energy name and is never excluded,
# even if it also contains a mining word (for example "Pantheon Resources", an oil
# explorer, is excluded because nothing in its name says energy, but "Europa Oil & Gas
# Resources" would not be).
ENERGY_TERMS = [
    "energy", "oil", "gas", "petroleum", "power", "renewable*", "utilities",
    "hydrogen", "solar", "wind", "nuclear",
]

EXCLUDED_TYPES = [
    # Only used by the API's filtered mode (include_all=false); the app shows everything
    # and filters by category. Fund reporting (factsheets, portfolio and monthly updates)
    # used to be dropped here; it is now its own visible category, Fund Update, so only
    # daily and weekly NAV figures remain excluded.
    "net asset value", "weekly nav", "daily nav",
    # Re-issues / corrections — same content as the original announcement, just reposted
    "replacement:", "amendment:", "correction:", "additional information:",
    "re:", "re :",
    # Calendar admin where no actual announcement is being made
    "notice of results", "notice of agm", "notice of meeting", "financial calendar",
    # Confirmation of cancellation / redemption of shares (different from delisting itself)
    "cancellation of shares", "redemption",
]


# ── Models ───────────────────────────────────────────────────────────────────

class Announcement(BaseModel):
    time: str
    company: str
    ticker: Optional[str] = None
    headline: str
    category: Optional[str] = None
    url: Optional[str] = None
    source_feed: str = "RNS"
    is_watchlist: bool = False
    sector_relevant: bool = False
    source: str = "investegate"
    date_str: str = ""
    # Mining and metals companies. Hidden in the feed by default behind a switch; never
    # set on M&A or watchlist announcements.
    excluded_sector: bool = False
    # Investegate's own Regulatory / Non-Regulatory label for the row; None if not shown.
    is_regulatory: Optional[bool] = None
    # Extra categories when a headline carries several pieces of news (see
    # categorise_with_tags); `category` is the main one.
    tags: list[str] = []

class ScrapeResponse(BaseModel):
    announcements: list[Announcement]
    total_raw: int
    total_filtered: int
    scraped_at: str
    date: str
    source: str
    errors: list[str] = []
    # Categories the UI should default-hide. Client may toggle these on per-category.
    default_hidden_categories: list[str] = []

class DetailResponse(BaseModel):
    url: str
    company: str
    headline: str
    body_text: str
    body_html: str
    key_figures: list[str]
    ai_summary: Optional[str] = None
    rns_number: Optional[str] = None
    fetched_at: str
    error: Optional[str] = None
    # False when the page Investegate served contained no release text, only its own
    # summary, disclaimer, sidebar and footer. Key figures are then left empty rather than
    # being extracted from that page furniture.
    body_available: bool = True

class ShareholdingDetail(BaseModel):
    url: str
    company: str
    holder: Optional[str] = None
    new_pct: Optional[float] = None
    old_pct: Optional[float] = None
    direction: Optional[str] = None
    change_pp: Optional[float] = None
    voting_rights: Optional[str] = None
    date_of_change: Optional[str] = None
    summary: Optional[str] = None
    fetched_at: str
    error: Optional[str] = None

# ── Helpers ──────────────────────────────────────────────────────────────────

_INDEX_PHP = re.compile(r'(investegate\.co\.uk)/index\.php(?=/|$|\?)')
_ANNOUNCEMENT_ID = re.compile(r'/announcement/[^/]+/[^/]+/[^/]+/(\d+)')

def canonical_url(href):
    """One spelling of every Investegate link. Pages that Investegate serves through an
    'index.php' address (its own "next page" links use one) write every announcement link
    as ".../index.php/announcement/...", so the same announcement arrived under two
    different links and appeared twice in the feed (Roadside Real Estate, 25 Nov 2026)."""
    if not href:
        return href
    if not href.startswith("http"):
        href = "https://www.investegate.co.uk" + (href if href.startswith("/") else "/" + href)
    href = href.replace("http://", "https://", 1)
    return _INDEX_PHP.sub(r'\1', href)

def announcement_id(url):
    """Investegate's announcement number (the last part of its link), or None."""
    m = _ANNOUNCEMENT_ID.search(url or "")
    return m.group(1) if m else None

def make_dedup_key(ticker, company, headline, url=None):
    """Build a normalised dedup key so the same announcement can't slip through under
    two slightly-different company-name strings or headline whitespace variants.

    Uses the announcement URL as the primary key when available — it's unique per
    announcement, so two same-day filings with identical headlines (e.g. two TR-1s
    both titled "Holding(s) in Company") are kept as separate rows rather than the
    later one silently overwriting the earlier. The same announcement scraped from
    multiple index pages shares one URL and still collapses to a single row.

    Falls back to ticker (the only stable cross-source signal), then to a
    normalised company name.
    """
    if url:
        # The announcement number identifies the announcement whatever form its link takes.
        aid = announcement_id(url)
        return f"A:{aid}" if aid else f"U:{canonical_url(url)}"
    # Normalise headline: lowercase, collapse all whitespace
    h = re.sub(r'\s+', ' ', (headline or "").strip().lower())
    if ticker:
        return f"T:{ticker.upper()}|{h}"
    # No ticker — strip parenthetical tickers and extra whitespace from company name
    c = re.sub(r'\([A-Z0-9\.]{2,6}\)', '', (company or "")).strip().lower()
    c = re.sub(r'\s+', ' ', c)
    return f"C:{c}|{h}"

daily_cache = DailyCache(CACHE_FILE)

# Word-boundary keyword matching. Naive substring checks caused a family of
# mis-classifications: "deal" matched "Dealings", "director" matched "Directorate",
# "nav" matched "Navigator", "ai" matched "chairman", "gold" matched "Goldman Sachs".
# _kw() anchors keywords at word boundaries. A trailing '*' allows suffixes for
# stems ("fundrais*" matches fundraise/fundraising). Boundaries are only asserted
# where the keyword edge is alphanumeric, so entries like "re:" still work.
_KW_PATTERNS: dict[str, re.Pattern] = {}

_FUNCTION_WORDS = {"of", "in", "on", "the", "to", "for", "and", "by", "at", "re", "a", "an", "with", "from", "own", "our"}

def _kw(text: str, keyword: str) -> bool:
    pat = _KW_PATTERNS.get(keyword)
    if pat is None:
        stem = keyword.endswith("*")
        body = keyword[:-1] if stem else keyword
        # Every content word may also be plural: "board change" must catch "Board Changes",
        # and "transaction in own shares" must catch "Transactions in Own Shares", where the
        # plural is in the middle. Short function words are left exact.
        words = body.split(" ")
        parts = []
        for i, w in enumerate(words):
            esc = re.escape(w)
            last_word = i == len(words) - 1
            if w and w[-1].isalpha() and w not in _FUNCTION_WORDS and not (stem and last_word):
                esc += r'(?:e?s)?'
            parts.append(esc)
        core = r'\ '.join(parts)
        prefix = r'\b' if keyword[0].isalnum() else ''
        if stem:
            suffix = r'\w*'
        else:
            suffix = r'\b' if body[-1].isalnum() else ''
        pat = re.compile(prefix + core + suffix)
        _KW_PATTERNS[keyword] = pat
    return bool(pat.search(text))

def _any_kw(text: str, keywords) -> bool:
    return any(_kw(text, k) for k in keywords)

# Market/venue tokens that appear in parentheses in company cells but are not tickers.
_NON_TICKER_TOKENS = {"AIM", "LSE", "FTSE", "PLC", "AQSE", "NEX", "GBP", "GBX", "USD", "EUR"}

def extract_ticker(company_text):
    matches = re.findall(r'\(([A-Z0-9\.]{2,6})\)', company_text)
    # Take the last parenthesised token that isn't a market/venue label,
    # so "Foo Group (AIM)" doesn't yield ticker "AIM".
    for m in reversed(matches):
        if m not in _NON_TICKER_TOKENS:
            return canonical_ticker(m)
    # Fallback: match a watchlist name only when the company cell starts with it
    # and the name isn't a prefix of a longer word — a bare substring check let
    # short names like "Record" attach to unrelated companies.
    cl = company_text.lower().strip()
    for ticker, info in WATCHLIST.items():
        name = info["name"].lower()
        if cl.startswith(name) and (len(cl) == len(name) or not cl[len(name)].isalnum()):
            return ticker
    return None

def clean_company_name(raw_text):
    return re.sub(r'\s+', ' ', raw_text.replace("Factsheet", "").strip())

def is_excluded_company(company):
    """True for mining and metals companies (see EXCLUDED_KEYWORDS). Energy names are
    never excluded."""
    cl = (company or "").lower()
    if _any_kw(cl, ENERGY_TERMS):
        return False
    return _any_kw(cl, EXCLUDED_COMPANIES) or _any_kw(cl, EXCLUDED_KEYWORDS)

def is_material_type(headline):
    """Include everything by default, only exclude known noise types."""
    hl = headline.lower()
    if _any_kw(hl, EXCLUDED_TYPES): return False
    return True

def is_sector_relevant(company, headline):
    combined = f"{company} {headline}".lower()
    return _any_kw(combined, RELEVANT_SECTORS)

# Takeover dealing disclosures: UK Panel Forms 8 / 8.3 / 8.5 (including market makers'
# "EPT" forms), Irish Panel Forms 38.5, opening position disclosures. Dozens a day during
# any offer, purely procedural, and often headlined as file names such as
# "20261119_SEGRO PLC_8.5 EPT RI_UK_MLI", where word-boundary keywords don't match because
# "_" counts as a word character. Hence regexes rather than _kw.
_DEALING_DISCLOSURE_RES = [
    re.compile(r'\bform\s*(?:8|38)(?:\.\d)?\s*(?:[ab]\b|\(|\b)'),          # Form 8.3, Form 38.5a, Form 8 (OPD)
    # File-name style ("..._8.5 EPT RI_...", "..._38.5 (b)_..."). The number must be joined
    # to the name by "_" or followed by EPT / (a) / (b) and "_", so "revenue up 8.5%" never
    # matches.
    re.compile(r'_(?:8\.[35]|38\.5)\s*(?:\(?[ab]\)?\s*)?(?:_|ept\b)'),
    re.compile(r'(?<![\d.])(?:8\.[35]|38\.5)\s*\(?[ab]\)?\s*_'),
    re.compile(r'\bept\s*/\s*(?:ri|non-ri)\b|\(ept\b|\bept ri\b|\bept non-ri\b'),
    re.compile(r'\b(?:rule|panel)\s*(?:8|38)\.\d\b'),
    re.compile(r'opening position disclosure|dealing disclosure|disclosure under rule 8|^disclosure table$'),
    # "Rule 38.5_A - DCC Energy plc", and squashed forms such as
    # "IrishForm38.5BIRISHRESIDENTIALPROPERTIESREITPLC" where no word boundary exists.
    re.compile(r'\brule\s*(?:8|38)\.\d(?:_|[ab]\b)'),
    re.compile(r'(?:^|[^a-z]|irish)form\s*(?:8|38)\.\d'),
]

def regulatory_label(source_cell):
    """Investegate's own label for a row: the source link's tooltip reads, for example,
    "supplier: GlobeNewswire (Regulatory)" or "supplier: UKNewswire (Non-Regulatory)".
    Returns True, False, or None when the label isn't there."""
    try:
        link = source_cell.find("a")
        title = (link.get("title") if link is not None else "") or source_cell.get("title") or ""
    except AttributeError:
        return None
    if "(Non-Regulatory)" in title:
        return False
    if "(Regulatory)" in title:
        return True
    return None

def is_dealing_disclosure(h: str) -> bool:
    return any(rx.search(h) for rx in _DEALING_DISCLOSURE_RES)

def categorise(headline, source_feed="RNS", regulatory=None):
    """Headline -> category. `regulatory` is Investegate's own label for the announcement
    (True, False, or None when unknown); it decides Non-Reg for anything no rule matched."""
    h = headline.lower()
    # Takeover dealing disclosures first: they mention "takeover" ("Irish Takeover Panel -
    # Form 8.3") and would otherwise show as M&A, or fall to Other.
    if is_dealing_disclosure(h):
        return "Dealing Disclosure"
    # Tender offers are capital returns (usually investment-trust buybacks), not takeovers.
    # Checked early because "Results of Tender Offer" would otherwise tag as Results.
    if _any_kw(h, ["tender offer", "tender offers"]):
        return "Buyback"
    # Takeover Code vocabulary. Checked this early deliberately: it sits above Results,
    # Contract and Regulatory, each of which previously captured M&A headlines first
    # ("Merger Agreement" -> Contract via 'agreement', "Extension of PUSU Deadline" ->
    # Contract via 'extension', "Court Sanction of Scheme" -> Regulatory via 'sanction',
    # "Results of Court Meeting" -> Results via 'results'). A large share of the offer
    # lifecycle had no keyword at all (Rule 2.4 / 2.7 announcements, approaches, press
    # speculation, irrevocables, acceptances, formal sale processes, scheme milestones)
    # and fell through to Other. Bare 'offer' is intentionally absent so Open Offer,
    # Retail Offer and Offer for Subscription stay Fundraise.
    if _any_kw(h, [
        # Code rule references
        "rule 2.4", "rule 2.6", "rule 2.7", "rule 2.8", "rule 2.9", "rule 2.10",
        "rule 2.11", "rule 2.12", "rule 9 waiver", "dispensation from rule 9", "whitewash",
        # Approaches and speculation
        "possible offer", "firm offer", "firm intention to make",
        "statement re approach", "statement regarding approach", "response to approach",
        "approach regarding", "bid approach", "unsolicited approach", "receipt of approach",
        "press speculation", "media speculation", "market speculation",
        "response to speculation", "statement re speculation", "statement regarding speculation",
        # Offers
        "recommended offer", "recommended cash", "recommended final offer", "cash offer",
        "final offer", "revised offer", "increased offer", "improved offer", "competing offer",
        "mandatory offer", "offer update", "update on offer", "offer period",
        "offer unconditional", "offer declared unconditional", "offer lapsed",
        "offer withdrawn", "withdrawal of offer", "termination of offer",
        "no intention to make an offer", "no intention to bid",
        "unconditional in all respects", "wholly unconditional", "unconditional",
        "level of acceptances", "acceptance level", "acceptances",
        "irrevocable undertaking", "irrevocable undertakings", "irrevocables",
        "put up or shut up", "pusu", "formal sale process",
        # Schemes of arrangement
        "scheme of arrangement", "scheme document", "publication of scheme",
        "posting of scheme", "scheme sanctioned", "scheme effective",
        "scheme becomes effective", "sanction of scheme", "court sanction",
        "court meeting", "court hearing",
        # Deal structures
        "merger agreement", "proposed merger", "recommended merger", "all-share merger",
        "combination of", "all-share combination", "recommended combination",
        "proposed combination", "recommended acquisition",
        "sale of business", "sale of subsidiary", "sale of the group", "sale of the company",
        "sale of division", "proposed sale", "conditional sale", "sale and purchase agreement",
        "reverse takeover", "takeover offer", "takeover", "compulsory acquisition",
        "equity purchase", "follow-on investment", "stake in", "increased stake",
    ]):
        return "M&A"
    # Listing status and advisers. Several of these used to sit in Admin, which is hidden by
    # default, so a suspension or a lost nominated adviser could disappear from the feed.
    # Checked before the meeting-results rule so "Result of GM & Update on Proposed Admission
    # to AIM" lands here. Plain "Admission to Trading" (debt notes) stays routine Admin.
    if _any_kw(h, [
        "suspension", "suspended", "temporary suspension", "restoration", "restored to trading",
        "delisting", "de-listing", "cancellation of listing", "cancellation of admission",
        "cancellation of trading", "cancel admission", "intention to cancel", "proposed cancellation",
        "admission to aim", "admission to the main market", "admission to the official list",
        "proposed admission", "transfer to the main market", "move to aim", "listing on",
        "dual listing", "secondary listing", "nasdaq listing",
        "nominated adviser", "nomad", "change of broker", "appointment of broker", "joint broker",
        "corporate broker", "change of auditor", "auditor", "change of name", "name change",
        "administration", "administrators", "liquidation", "liquidator", "insolvency",
        "going concern", "winding up", "wind-up",
    ]):
        return "Listing & Advisers"
    # Early disambiguation: compound phrases that contain keywords from other buckets.
    # "Voting Results" contains 'results' but is admin. "Interim Dividend" contains 'interim'.
    # "Price Monitoring Extension" contains 'extension' (a Contract keyword).
    # "Publication of Annual Report" contains 'annual report' (a Results keyword).
    # Without this pre-check the broad keyword cascade below would mis-tag them.
    if _any_kw(h, [
        "voting results", "result of agm", "result of egm", "result of meeting",
        "result of general meeting", "results of general meeting",
        "result of gm", "results of gm", "result of annual general meeting",
        "results of annual general meeting", "result of extraordinary general meeting",
        "agm voting", "results of agm", "results of egm",
        "price monitoring extension", "second price monitoring",
        "block listing", "block-listing",
        "publication of annual report", "posting of annual report",
        # Checked here, ahead of Director Dealing, which would take it via 'director'.
        "director declaration", "directors' declaration",
    ]):
        return "Admin"
    if _any_kw(h, [
        "interim dividend", "final dividend", "special dividend", "quarterly dividend",
        "dividend declaration", "dividend payment", "dividend timetable", "ex-dividend",
    ]):
        return "Dividend"
    # Results — expanded to catch quarterly reports, half-yearly, interim management statements
    if _any_kw(h, [
        "results", "interim", "half-year", "half year", "half-yearly", "half yearly",
        "preliminary", "prelims", "full year", "full-year", "fy results",
        "quarterly report", "q1 report", "q2 report", "q3 report", "q4 report",
        "first quarter", "second quarter", "third quarter", "fourth quarter",
        "annual report", "annual results",
        "interim management statement", "ims",
    ]): return "Results"
    # Trading Update — expanded to catch shorter-form Q-update headlines
    if _any_kw(h, [
        "trading update", "trading statement", "pre-close", "pre close",
        "q1 trading", "q2 trading", "q3 trading", "q4 trading",
        "q1 update", "q2 update", "q3 update", "q4 update",
        "first quarter trading", "second quarter trading", "third quarter trading", "fourth quarter trading",
        "h1 trading", "h2 trading", "year-end trading", "year end trading",
        # AGM statements usually carry trading commentary; they were Admin, i.e. hidden.
        "agm statement", "agm trading", "agm update",
        "update on trading", "current trading", "trading and outlook",
    ]): return "Trading Update"
    # Fund reporting from investment trusts and funds: monthly and portfolio reports,
    # factsheets, periodic NAV updates, research notes. Daily NAVs are routine (Admin).
    if _any_kw(h, [
        "monthly report", "monthly update", "monthly factsheet", "monthly shareholder report",
        "shareholder report", "factsheet", "fact sheet", "portfolio update", "portfolio report",
        "investment update", "investment report", "investment manager's report", "manager's review",
        "monthly nav", "quarterly nav", "nav update", "nav announcement", "quarterly valuation",
        "new research", "research note", "trust intelligence", "edison research",
    ]): return "Fund Update"
    # Investor events: presentations, conferences, capital markets days. Relevant to IR work;
    # they used to be filed under Company Update or, worded differently, fell to Other.
    if _any_kw(h, [
        "investor presentation", "presentation via", "investor meet", "investor day", "site tour",
        "investor event", "capital markets day", "capital markets event", "cmd",
        "analyst presentation", "analyst day", "site visit", "webinar", "roadshow",
        "fireside chat", "live q&a", "to present", "present at", "presenting at",
        "presentation at", "conference", "investor briefing",
    ]): return "Investor Event"
    # Company Update — broader operational and strategic update phrasings.
    # Includes CMD / investor-event headlines: material for IR work and previously
    # falling through to Other, where hiding Other hid them.
    # Buyback — checked before Company Update so "Expansion of Share Buyback Programme" isn't
    # taken by 'expansion', and before Contract so "Renewal of Buyback Programme" doesn't
    # mis-tag as Contract via 'renewal', and before Fundraise so capital returns
    # aren't lumped with raises
    if _any_kw(h, ["buyback", "buy-back", "buy back", "share purchase", "share repurchase", "repurchase of shares", "transaction in own shares", "purchase of own shares", "own share purchase", "own shares"]): return "Buyback"
    if _any_kw(h, [
        "company update", "operational update", "business update", "operational performance",
        "strategic update", "strategic review", "strategy update", "strategy",
        "outlook", "guidance", "guidance upgrade", "guidance update",
        "ahead of expectations", "ahead of market", "below expectations", "in line with expectations",
        "profit warning", "earnings update", "performance update",
        "year-end update", "year end update", "month-end update", "month end update",
        "interim update", "trading and operational",
        "response to press", "response to media", "response to speculation",
        "business plan", "implementation update", "share consolidation", "capital reorganisation",
        "financial position",
        # Agreed commercial terms are an update on a relationship, not a signed contract
        # (Seeing Machines and Magna, 25 Nov 2026). Checked here, ahead of Admin, so a headline
        # that also mentions the AGM isn't hidden as routine.
        "commercial terms", "terms agreed", "agreed terms",
        # Operational news with no other home: incidents, studies, expansion, requisitions.
        "incident", "cyber", "data breach", "security breach", "outage", "requisition",
        "expansion", "investment in", "feasibility study", "pfs", "dfs", "scoping study",
        "drilling", "drill results", "assay", "mineral resource", "resource estimate",
        "stock split", "circular", "change of domicile",
    ]): return "Company Update"
    # Contract — broadened. Word boundaries stop 'deal' matching "Dealings by PDMR".
    if _any_kw(h, [
        "contract", "partnership", "agreement", "collaboration",
        "awarded", "mandate", "engagement", "deal", "renew", "renewal",
        "new client", "new customer", "framework agreement", "extension",
        "memorandum of understanding", "mou", "letter of intent", "loi",
    ]): return "Contract"
    # Fundraise — runs before M&A so 'open offer' / 'primary bid' phrasing doesn't mis-tag as M&A
    if _any_kw(h, ["placing", "rights issue", "fundrais*", "share issue", "capital raise", "open offer", "subscription agreement", "retail offer", "primary bid", "bookbuild", "equity raise", "intention to float", "ipo", "offering", "offer for subscription", "funding", "capital access",
                   "drawdown", "loan facility", "debt facility", "financing", "convertible bond", "bond issue",
                   "share subscription", "subscription", "prospectus", "fundraising"]): return "Fundraise"
    # M&A
    if _any_kw(h, [
        "acquisition", "merger", "disposal", "takeover", "offer", "bid",
        "scheme of arrangement", "recommended offer", "recommended cash offer",
        "possible offer", "completion of acquisition", "completion of disposal",
    ]): return "M&A"
    # Board Change — "directorate change" listed explicitly; the word-boundary on
    # 'director' below no longer catches it, which is correct (it's a board matter,
    # not a dealing)
    if _any_kw(h, [
        "appointment", "resignation", "board change", "non-executive",
        "chief executive", "cfo", "ceo", "chairman", "chair appointment",
        "boardroom change", "succession", "stepping down", "steps down",
        "joins the board", "leaves the board", "new director",
        "change to the board", "changes to the board", "board update", "board composition",
        "board appointment", "chief financial officer", "chief operating officer", "coo", "new chair",
        "directorate change", "directorate",
    ]): return "Board Change"
    # Shareholding
    if _any_kw(h, ["holding(s) in company", "holdings in company", "tr-1", "notification of major", "major shareholding", "significant shareholding",
                   "shareholding in", "major shareholder", "flags above", "flags below"]): return "Shareholding"
    # Director Dealing
    if _any_kw(h, ["director", "directors", "pdmr", "person discharging", "directors' dealings", "director/pdmr",
                   # Nordic issuers' wording for the same disclosure
                   "mandatory notification of trade", "notification of trade", "managers' transactions"]): return "Director Dealing"
    # Regulatory
    if _any_kw(h, ["regulatory", "fca", "compliance", "sanction", "investigation", "enforcement",
                   "european commission", "competition and markets", "cma", "antitrust", "ofcom", "ofgem", "ofwat",
                   "litigation", "legal proceedings", "court ruling", "judgment"]): return "Regulatory"
    # Dividend
    if _any_kw(h, ["dividend", "distribution"]): return "Dividend"
    # Admin: strictly routine paperwork, hidden by default. Anything that can be news
    # (suspensions, delistings, adviser changes, circulars, prospectuses, AGM statements,
    # compulsory acquisitions) has been moved to a visible category above.
    if _any_kw(h, [
        "block listing", "block-listing",
        "total voting rights", "tvr", "issued share capital", "statement of capital",
        "notification of investments", "notification of holdings",
        "stabilisation notice", "pricing notice", "settlement notice",
        "publication of annual report", "publication of final terms", "publication of agm",
        "publication of notice", "agm date", "notice of agm", "notice of meeting",
        "document available", "documents available", "availability of",
        "result of agm", "result of egm", "result of meeting", "result of general meeting", "voting results", "agm voting",
        "person closely associated", "pca dealing",
        "exercise of warrants", "exercise of options", "exercise of share options",
        "issue of options", "grant of options", "grant of awards", "option grant",
        "share incentive plan", "ltip", "lti award", "rsu award",
        "employee benefit trust", "ebt",
        "issue of equity", "allotment of shares", "allotment",
        "annual financial report",
        "notice of redemption", "notice to noteholders", "noteholder", "noteholders",
        "admission to trading", "final terms", "interest payment", "coupon", "rate fix",
        "director declaration", "directors' declaration", "company secretary",
        "change of registered office", "registered office", "legal entity identifier",
        "net asset value", "net asset values", "daily nav", "nav",
        # Investment-trust and capital housekeeping
        "gearing", "redemption", "zdp", "authority to issue", "block admission",
        "share warrants", "warrant exercise", "restricted shares", "share awards", "psu", "rsu",
        "agm", "egm", "annual general meeting", "extraordinary general meeting",
    ]): return "Admin"
    # Plain "update" / "statement" headlines are the company telling the market something.
    # Checked after every specific category, including routine Admin, so news phrased
    # generically lands in a visible category instead of Other.
    if _any_kw(h, ["update", "statement"]):
        return "Company Update"
    # Non-Reg comes from Investegate's own label on each row ("Regulatory" or
    # "Non-Regulatory"). Guessing from the newswire's name was wrong: GlobeNewswire, PR
    # Newswire, Modular Finance and EQS carry regulatory announcements too. The name-based
    # rule remains only for rows whose label isn't known.
    if regulatory is False:
        return "Non-Reg"
    if regulatory is None and source_feed in ("UKN", "GNW", "PRN", "MFN", "EQS"):
        return "Non-Reg"
    return "Other"

def parse_investegate_time(time_text):
    match = re.match(r'\d{1,2}\s+\w{3}\s+\d{4}\s+(\d{1,2}:\d{2})\s*(AM|PM)', time_text.strip(), re.IGNORECASE)
    if match:
        hour, minute = match.group(1).split(":")
        hour = int(hour)
        ampm = match.group(2).upper()
        if ampm == "PM" and hour != 12: hour += 12
        elif ampm == "AM" and hour == 12: hour = 0
        return f"{hour:02d}:{minute}"
    match2 = re.search(r'(\d{1,2}:\d{2})', time_text)
    return match2.group(1) if match2 else None

_MONTH_NUM = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,"jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12}
_DATE_RE = re.compile(r'\b(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+(\d{4})\b', re.IGNORECASE)


# England and Wales bank holidays, from the GOV.UK list. 2026 and 2027 are published;
# 2028 follows the standard rules (substitute days included). Extend this set each year:
# /api/health reports bank_holidays_listed_until so you can see when it runs out.
UK_BANK_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 4, 3), date(2026, 4, 6), date(2026, 5, 4),
    date(2026, 5, 25), date(2026, 8, 31), date(2026, 12, 25), date(2026, 12, 28),
    date(2027, 1, 1), date(2027, 3, 26), date(2027, 3, 29), date(2027, 5, 3),
    date(2027, 5, 31), date(2027, 8, 30), date(2027, 12, 27), date(2027, 12, 28),
    date(2028, 1, 3), date(2028, 4, 14), date(2028, 4, 17), date(2028, 5, 1),
    date(2028, 5, 29), date(2028, 8, 28), date(2028, 12, 25), date(2028, 12, 26),
}

def is_non_trading_day(d: date) -> bool:
    return d.weekday() >= 5 or d in UK_BANK_HOLIDAYS

def trading_window() -> list:
    """The calendar days that count as 'the current session': today, plus any weekend
    days and bank holidays immediately before it. On a Monday that is Sat, Sun and Mon;
    on the Tuesday after a bank holiday Monday it is Sat, Sun, Mon and Tue. Takeover
    statements are often released on non-trading days, and would otherwise be dropped
    for not being dated today. On an ordinary Tuesday to Friday it is just today."""
    today = today_london()
    days = [today]
    d = today
    while True:
        d = d - timedelta(days=1)
        if is_non_trading_day(d):
            days.append(d)
        else:
            break
    return days

def parse_announcement_date(text):
    """Pull the calendar date out of an Investegate time/date cell, or None."""
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), _MONTH_NUM[m.group(2).lower()[:3]], int(m.group(1)))
    except (ValueError, KeyError):
        return None

def in_window(text):
    """The announcement's date if it falls inside trading_window(), otherwise None."""
    d = parse_announcement_date(text)
    return d if d is not None and d in trading_window() else None

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Cookie": "igConsent=1; Inv_DisplayControl=4,2,3,4",
}

# ── AI Summary Extraction ────────────────────────────────────────────────────

def extract_ai_summary(soup) -> Optional[str]:
    """Extract the Investegate AI summary from a BeautifulSoup-parsed announcement page."""
    page_text = soup.get_text("\n", strip=True)

    patterns = [
        r'Close\s*X\s*\n(.+?)(?:\nDisclaimer|\n\[Disclaimer)',
        r'Summary by AI.*?\n(.+?)(?:\nDisclaimer|\n\[Disclaimer)',
    ]
    for pat in patterns:
        match = re.search(pat, page_text, re.DOTALL | re.IGNORECASE)
        if match:
            candidate = match.group(1).strip()
            lines = [l.strip() for l in candidate.split("\n") if l.strip()]
            good_lines = [l for l in lines if len(l) > 30 and not l.startswith("http") and "cookie" not in l.lower()]
            if good_lines:
                return " ".join(good_lines)

    # Fallback: find a substantial paragraph near the top with financial content
    for el in soup.find_all(["p", "div"]):
        text = el.get_text(strip=True)
        if len(text) > 80 and any(w in text.lower() for w in ["announced", "reported", "notified", "results", "revenue", "trading", "voting"]):
            if "cookie" not in text.lower() and "privacy" not in text.lower():
                return text[:600] + ("..." if len(text) > 600 else "")

    return None

# ── Key Figure Extraction ────────────────────────────────────────────────────

def extract_key_figures(text: str) -> list[str]:
    """Pull out lines/sentences containing financial figures — revenue, profit, EPS, margins, etc."""
    figures = []
    patterns = [
        r'(?i)(revenue|turnover|sales)[\s:]*[£$€]?[\d,]+\.?\d*\s*(m|bn|million|billion|k)?',
        r'(?i)(profit|loss|ebitda|ebit|pbt|pat)[\s:]*[£$€]?[\d,]+\.?\d*\s*(m|bn|million|billion|k)?',
        r'(?i)(eps|earnings per share)[\s:]*[\d,]+\.?\d*\s*p',
        r'(?i)(dividend)[\s:]*[\d,]+\.?\d*\s*p',
        r'(?i)(margin)[\s:]*[\d,]+\.?\d*\s*%',
        r'(?i)(nav|net asset value)[\s:]*[£$€]?[\d,]+\.?\d*',
        r'(?i)(fcf|free cash flow|cash flow|net cash|net debt)[\s:]*[£$€]?[\d,]+\.?\d*\s*(m|bn|million|billion)?',
        r'(?i)(guidance|outlook|expect|forecast).*?[\d,]+',
    ]

    # Split into sentences rather than lines for better context
    # First try splitting by newline, then by period-space for long lines
    raw_lines = text.split('\n')
    sentences = []
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        # If the line is very long, split by sentence boundaries
        if len(line) > 300:
            parts = re.split(r'(?<=[.!])\s+', line)
            sentences.extend(parts)
        else:
            sentences.append(line)

    seen = set()
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence or len(sentence) < 15:
            continue
        for pattern in patterns:
            if re.search(pattern, sentence):
                # Clean up and cap at 400 chars to preserve full sentences
                display = sentence[:400] + ("..." if len(sentence) > 400 else "")
                if display not in seen:
                    seen.add(display)
                    figures.append(display)
                break
        if len(figures) >= 12:
            break

    return figures


# ── TR-1 / Shareholding Parsing ──────────────────────────────────────────────

def parse_shareholding_summary(summary_text: str) -> dict:
    """Parse Investegate's AI summary for TR-1 announcements to extract holder, percentages, direction."""
    result = {
        "holder": None,
        "new_pct": None,
        "old_pct": None,
        "direction": None,
        "change_pp": None,
        "voting_rights": None,
        "date_of_change": None,
    }

    if not summary_text:
        return result

    # Extract holder name — typically the first entity mentioned before "has notified" / "has acquired" / "has disclosed"
    holder_match = re.search(r'^(.+?)\s+has\s+(?:notified|acquired|disclosed|reported|announced|made)', summary_text, re.IGNORECASE)
    if holder_match:
        result["holder"] = holder_match.group(1).strip()
    else:
        # Fallback: first sentence subject before a verb
        holder_match2 = re.search(r'^([A-Z][\w\s&.,\']+?(?:Ltd|Limited|Plc|PLC|Inc|LLC|LLP|Co\.|Group|Management|Capital|Partners|Fund|Investments?)\.?)', summary_text)
        if holder_match2:
            result["holder"] = holder_match2.group(1).strip()

    # A threshold or an instrument component is not a previous holding.
    movement = re.search(r'\bfrom\s+(\d+(?:\.\d+)?)\s*%\s+to\s+(\d+(?:\.\d+)?)\s*%',
                         summary_text, re.I)
    if movement:
        old, new = map(float, movement.groups())
    else:
        current = re.search(r'\b(?:now (?:stands|standing) at|now holds|new holding of)\s+(\d+(?:\.\d+)?)\s*%', summary_text, re.I)
        previous = re.search(r'\b(?:previous(?:ly)?|prior)(?: holding)?(?: of| was| at)?\s+(\d+(?:\.\d+)?)\s*%', summary_text, re.I)
        old = float(previous[1]) if previous else None
        new = float(current[1]) if current else None
    if old is not None and new is not None and max(old, new) <= 100:
        result.update(old_pct=old, new_pct=new, change_pp=round(new - old, 4),
                      direction="increase" if new > old else "decrease" if new < old else "unchanged")

    # Extract voting rights count
    vr_match = re.search(r'([\d,]+)\s+voting\s+rights', summary_text, re.IGNORECASE)
    if vr_match:
        result["voting_rights"] = vr_match.group(1)

    # Extract date of change
    date_match = re.search(r'(?:occurred|changed|took place).*?(?:on\s+)?(\w+\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+\w+\s+\d{4})', summary_text, re.IGNORECASE)
    if date_match:
        result["date_of_change"] = date_match.group(1)

    return result


# URL guard: the detail endpoints take a raw URL from the client and fetch it
# server-side. Without a host check that's an open proxy (SSRF) — anyone with
# access could make this box request arbitrary URLs. Only Investegate
# announcement pages are legitimate targets.
from urllib.parse import urlparse

def _is_investegate_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in ("http", "https") and (
            host == "investegate.co.uk" or host.endswith(".investegate.co.uk")
        )
    except Exception:
        return False

_URL_GUARD_MSG = "URL must be an investegate.co.uk announcement link"

async def fetch_shareholding_detail(url: str) -> ShareholdingDetail:
    detail = await get_rns_detail(url)
    summary = detail.ai_summary
    return ShareholdingDetail(url=url, company=detail.company, fetched_at=detail.fetched_at,
                              summary=summary, **parse_shareholding_summary(summary or ""),
                              error=detail.error or (None if summary else "Could not find AI summary on page"))




# ── Detail Scraping ──────────────────────────────────────────────────────────


# Investegate's own page furniture. Since late 2026 its announcement pages load the
# release text separately in the browser, so what a plain fetch receives is only the AI
# summary, its disclaimer, the sidebar and the footer. These lines identify that material.
_PAGE_CHROME_PHRASES = (
    "AI Summary Disclaimer", "The content you are viewing has been generated or assisted by artificial intelligence",
    "We encourage you to independently verify any information provided", "Latest directors dealings",
    "All directors dealings today", "This website is for Private Investors", "by TradingView",
    "Create your FREE account", "Personalise your experience", "Investor Meet Company",
    "Complete Profile", "I am a Private Investor",
    # Site footer. The plain-text cleaner stops at the first footer marker in its list rather
    # than the earliest on the page, so these lines can survive it.
    "All intraday prices are subject", "Investegate takes no responsibility",
    "The announcements are supplied by the denoted source", "Investegate reserves the right",
    "Please note, this site uses cookies", "Investor Meet Company Ltd",
)
_AGO_LINE = re.compile(r'^\d+\s+(second|minute|hour|day|week)s?\s+ago\b', re.I)

def strip_page_chrome(body_text: str) -> tuple[str, bool]:
    """(text without Investegate's page furniture, whether a release is plausibly present).

    A release is judged absent when, once the furniture is removed, too little text is left
    to be one. Measured on a summary-only page modelled on the live site, nothing substantive
    survives; a short results release keeps over 300 characters. 150 sits between the two.
    A genuinely tiny release could be judged absent; that only suppresses key figures, which
    is a safe failure."""
    kept = []
    skip_next_name = False
    for line in (body_text or "").split("\n"):
        t = line.strip()
        if not t:
            continue
        if any(p in t for p in _PAGE_CHROME_PHRASES):
            continue
        if _AGO_LINE.match(t):          # "5 hours ago" lines in the directors' dealings box
            skip_next_name = len(t) < 20  # the company name sometimes sits on its own line
            continue
        if skip_next_name and len(t) < 60:
            skip_next_name = False
            continue
        skip_next_name = False
        kept.append(t)
    cleaned = "\n".join(kept)
    substantive = sum(len(t) for t in kept if len(t) > 40)
    return cleaned, substantive >= 150


async def fetch_announcement_detail(url: str) -> DetailResponse:
    """Fetch a single Investegate announcement page and extract the RNS body."""
    if not _is_investegate_url(url):
        return DetailResponse(
            url=url, company="", headline="", body_text="", body_html="",
            key_figures=[], fetched_at=datetime.now().isoformat(),
            error=_URL_GUARD_MSG,
        )
    async with provider_client() as client:
        try:
            resp = await client.get(url)
            resp.raise_for_status()
        except httpx.HTTPError as e:
            return DetailResponse(
                url=url, company="", headline="", body_text="", body_html="",
                key_figures=[], fetched_at=datetime.now().isoformat(),
                error=f"Failed to fetch: {e}"
            )

        soup = BeautifulSoup(resp.text, "html.parser")

        # Extract company and headline from the page
        company = ""
        headline = ""

        # Try to get the headline from the page title or h1/h2
        title_tag = soup.find("h1") or soup.find("title")
        if title_tag:
            headline = title_tag.get_text(strip=True)

        # The main RNS body is usually in a specific div
        # Investegate typically uses class="article-body", "announcement-detail",
        # or the main content area
        body_html = ""
        body_text = ""

        # Try multiple selectors for the announcement body
        content_selectors = [
            {"id": "outterContent"},
            {"id": "outterArticle"},
            {"id": "announcementContent"},
            {"class_": "article-body"},
            {"class_": "announcement-detail"},
            {"class_": "articleBody"},
            {"class_": "rns-body"},
            {"id": "dvArticle"},
        ]

        content_div = None
        for selector in content_selectors:
            content_div = soup.find("div", **selector)
            if content_div:
                break

        # Fallback: find the largest text block on the page
        if not content_div:
            all_divs = soup.find_all("div")
            max_text_len = 0
            for div in all_divs:
                text = div.get_text(strip=True)
                # Look for divs that contain typical RNS content
                if len(text) > max_text_len and len(text) > 200:
                    # Skip navigation and header divs
                    div_classes = div.get("class", [])
                    div_id = div.get("id", "")
                    skip_keywords = ["nav", "header", "footer", "menu", "sidebar", "cookie", "consent"]
                    if not any(kw in " ".join(div_classes + [div_id]).lower() for kw in skip_keywords):
                        max_text_len = len(text)
                        content_div = div

        if content_div:
            # Clean up the HTML — remove scripts, styles, ads, nav elements
            for tag in content_div.find_all(["script", "style", "iframe", "noscript", "nav", "header", "footer"]):
                tag.decompose()

            body_text = content_div.get_text("\n", strip=True)

            company_tag = soup.find("h2") or soup.find("h3")
            if company_tag:
                company = company_tag.get_text(strip=True)
        else:
            body_text = "Could not extract announcement body from the page."

        # Aggressively clean body text — remove Investegate navigation and boilerplate
        # Strip everything before the actual RNS content
        start_markers = [
            "Summary by AI",  # AI summary appears before the RNS body
            "Close X\n",      # End of AI summary section
        ]
        for marker in start_markers:
            idx = body_text.find(marker)
            if idx >= 0:
                # Find the end of the AI summary section
                after = body_text[idx:]
                # Look for where the actual RNS body starts (after "Close X" or "Disclaimer")
                for body_start in ["Disclaimer*\n", "Disclaimer\n", "Close X\n"]:
                    bs_idx = after.find(body_start)
                    if bs_idx >= 0:
                        body_text = after[bs_idx + len(body_start):].strip()
                        break

        # Remove common navigation text that leaks into the body
        nav_lines = [
            "Fundraise", "Welcome", "About", "Contact Us", "Help", "Home",
            "Companies", "Advanced search", "Archive", "UK Short Positions",
            "Meetings", "UK Newswire", "New", "Login", "Register",
            "Search the UK's largest", "Advanced Search", "Sponsored By",
            "FTSE 100", "FTSE 250", "AIM", "Aquis", "Asset Match",
            "JP Jenkins", "techMark", "My List", "Category", "Sector",
            "NAVs & Form8's", "Crypto News", "Show 50100200300",
            "Filter by source", "Read More", "Full Archive",
            "All directors dealings today", "I am a Private Investor",
            "Investor Meet Company", "UK 100", "FTSE quotes",
        ]
        cleaned_lines = []
        for line in body_text.split("\n"):
            line_stripped = line.strip()
            if not line_stripped:
                continue
            # Skip known navigation lines
            if line_stripped in nav_lines:
                continue
            # Skip very short lines that look like menu items
            if len(line_stripped) < 4 and line_stripped not in ("", ):
                continue
            # Skip lines that are just a date with day name
            if re.match(r'^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+\d', line_stripped):
                continue
            # Skip "COMPANIES COVERED:" lines
            if line_stripped.startswith("COMPANIES COVERED:"):
                continue
            # Skip lines that are just tickers (2-4 uppercase letters)
            if re.match(r'^[A-Z]{2,5}\.?$', line_stripped):
                continue
            cleaned_lines.append(line_stripped)
        body_text = "\n".join(cleaned_lines)

        # Trim trailing boilerplate
        boilerplate_markers = [
            "This information is provided by RNS",
            "Please note, this site uses cookies",
            "To continue using Investegate",
            "Privacy and Cookie Policy",
            "Terms and conditions relating to",
            "A Private Investor is a recipient",
            "All intraday prices are subject",
            "Investegate takes no responsibility",
            "© 2026 Stockomendation",
        ]
        for marker in boilerplate_markers:
            idx = body_text.find(marker)
            if idx > 100:  # Only trim if marker is not near the start
                body_text = body_text[:idx].rstrip()
                break

        body_text, body_available = strip_page_chrome(body_text)
        if not body_available:
            body_text = ""
        key_figures = extract_key_figures(body_text) if body_available else []
        ai_summary = extract_ai_summary(soup)

        # body_html is no longer produced: the in-app reader was removed and the release is
        # read on Investegate. The field stays (always empty) so the response shape is stable.
        body_html = ""

        return DetailResponse(
            url=url,
            company=company,
            headline=headline,
            body_text=body_text,
            body_html=body_html,
            key_figures=key_figures,
            ai_summary=ai_summary,
            fetched_at=datetime.now().isoformat(),
            body_available=body_available,
        )


# ── Homepage Scraping ────────────────────────────────────────────────────────

# Serialises scrapes: the background loop, a cold-start warm-up, and a force=true
# request could otherwise run full scrapes concurrently, doubling the request
# volume to Investegate for no benefit.
# Listing pages truncate long headlines ("INCREASED RECOMMENDED CASH ..."), so both
# categorisation and search were working from partial text. Full titles are fetched from
# the announcement page itself, a few per cycle, and remembered for the day so each is
# fetched once. After a restart they are refetched gradually.
TRUNCATION_MARKERS = ("...", "\u2026")
TITLE_FETCHES_PER_CYCLE = int(os.environ.get("TITLE_FETCHES_PER_CYCLE", "15"))
_full_titles: dict[str, str] = {}
_full_titles_date: Optional[str] = None

async def fetch_full_title(client, url) -> Optional[str]:
    try:
        resp = await client.get(url)
        if resp.status_code != 200:
            return None
        h1 = BeautifulSoup(resp.text, "html.parser").find("h1")
        title = h1.get_text(" ", strip=True) if h1 else ""
        return title or None
    except httpx.HTTPError:
        return None

async def resolve_truncated_headlines(anns, client) -> int:
    """Replace truncated headlines with the full title, then recategorise. Returns how
    many were newly fetched this cycle."""
    global _full_titles, _full_titles_date
    today = today_london().isoformat()
    if _full_titles_date != today:
        _full_titles, _full_titles_date = {}, today
    todo = []
    for a in anns:
        if not a.url or not a.headline.rstrip().endswith(TRUNCATION_MARKERS):
            continue
        if a.url in _full_titles:
            a.headline = _full_titles[a.url]
            a.category = categorise(a.headline, a.source_feed, a.is_regulatory)
        elif a.url not in {t.url for t in todo}:
            todo.append(a)
    todo = todo[:TITLE_FETCHES_PER_CYCLE]
    if not todo:
        return 0
    sem = asyncio.Semaphore(4)
    async def one(a):
        async with sem:
            return a.url, await fetch_full_title(client, a.url)
    fetched = dict(await asyncio.gather(*[one(a) for a in todo]))
    for a in anns:
        full = fetched.get(a.url)
        if full:
            _full_titles[a.url] = full
            a.headline = full
            a.category = categorise(full, a.source_feed, a.is_regulatory)
            a.sector_relevant = a.sector_relevant or is_sector_relevant(a.company, full)
    return len({u for u, t in fetched.items() if t})

_scrape_lock = asyncio.Lock()
_SCRAPE_FRESHNESS_SECONDS = 60
# Bounded, pooled connections for scraping. COMPANY_PAGE_CONCURRENCY caps how many
# watchlist company pages are requested from Investegate at the same moment.
HTTP_LIMITS = httpx.Limits(max_connections=10, max_keepalive_connections=10)
COMPANY_PAGE_CONCURRENCY = int(os.environ.get("COMPANY_PAGE_CONCURRENCY", "6"))

def parse_listing(content, url, page, window, company=None):
    """Read each document once. Company pages split date and time into separate cells."""
    doc = lxml_html.fromstring(content)
    items, dates, rows = [], [], 0
    for tr in doc.iter("tr"):
        cells = tr.findall("td")
        if len(cells) < 4:
            continue
        rows += 1
        date_text, second, third, headline = (" ".join(c.text_content().split()) for c in cells[:4])
        day = parse_announcement_date(date_text)
        dates.append(day)
        if day not in window:
            continue
        clock = parse_investegate_time(date_text + " " + second if company else date_text)
        link = cells[3].find(".//a[@href]")
        href = canonical_url(link.get("href")) if link is not None else None
        if href and not _is_investegate_url(href):
            href = None
        if company:
            ticker, name, code = company
            if href and f"--{code.lower()}/" not in href.lower():
                continue
            source = third or "RNS"
            for supplier in ("gnw", "ukn", "prn", "mfn", "eqs"):
                if f"/{supplier}/" in (href or "").lower():
                    source = supplier.upper()
        else:
            name = clean_company_name(third)
            ticker, source = extract_ticker(name), second
        if not (clock and name and headline):
            continue
        regulatory = regulatory_label(cells[2 if company else 1])
        category, tags = classified(headline, source, regulatory)
        items.append(Announcement(
            time=clock, date_str=day.strftime("%d/%m/%Y"), company=name, ticker=ticker,
            headline=headline, category=category, tags=tags, url=href, source_feed=source,
            is_regulatory=regulatory, is_watchlist=ticker in WATCHLIST,
            sector_relevant=bool(company) or is_sector_relevant(name, headline),
            source="investegate-company" if company else "investegate"))
    nxt = None
    if not company:
        for el in doc.iter("a"):
            target = el.get("href", "")
            match = re.search(r"[?&]page=(\d+)", target)
            if match and int(match[1]) == page + 1:
                candidate = urljoin(url, target).replace("http://", "https://", 1)
                if _is_investegate_url(candidate):
                    nxt = candidate
                    break
    old = bool(dates) and all(d is not None and d < min(window) for d in dates)
    broken = bool(rows and not any(dates)) or (not rows and not doc.xpath("//table"))
    return items, rows, nxt, old, broken


def key_for(ann):
    return make_dedup_key(ann.ticker, ann.company, ann.headline, ann.url)


async def scrape_investegate(force: bool = False):
    async with _scrape_lock:
        daily_cache._check_date()
        last = daily_cache.last_scrape
        if not force and last and (datetime.now() - last).total_seconds() < min(
                SCRAPE_INTERVAL_SECONDS, _SCRAPE_FRESHNESS_SECONDS):
            cached = daily_cache.get_today()
            return cached, len(cached), list(daily_cache.last_errors)
        async with provider_client() as client:
            return await collect(client, force)


async def collect(client, force):
    started = time.monotonic()
    window = set(trading_window())
    base = "https://www.investegate.co.uk"
    paged = [base + "/today-announcements/" + d.isoformat() for d in sorted(window, reverse=True)]
    paged.append(base + "/category/mergers-acquisitions-and-disposals")
    singles = [base + "/" + p for p in ("", "ftse100", "ftse250", "aim", "aquis", "techmark")]
    known = set(daily_cache.announcements)
    errors, stats, incoming = [], {}, {}
    company_failed = []
    semaphore = asyncio.Semaphore(COMPANY_PAGE_CONCURRENCY)

    def publish(items):
        additions = []
        for a in items:
            key = key_for(a)
            if key in incoming:
                continue
            prior = daily_cache.announcements.get(key)
            if prior and a.headline.endswith(TRUNCATION_MARKERS) and not prior["headline"].endswith(TRUNCATION_MARKERS):
                a.headline = prior["headline"]
                a.category, tags = classified(a.headline, a.source_feed, a.is_regulatory)
                a.tags = list(tags)
            incoming[key] = a
            additions.append(a)
        daily_cache.stage(additions)
        return len(additions)

    async def fetch(url, company=False):
        for attempt in range(2):
            try:
                if company:
                    async with semaphore:
                        response = await client.get(url)
                else:
                    response = await client.get(url)
                response.raise_for_status()
                return response.text
            except httpx.HTTPError as exc:
                if attempt or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500):
                    raise
                await asyncio.sleep(1)

    async def listing(source):
        st = stats[source] = dict(pages=0, rows_in_session=0, table_rows=0, ok=True, error=None)
        url = source
        # A checkpoint is earned only by successfully walking the archive. Pop it
        # before the first await so a cancellation cannot leave a false checkpoint.
        checkpoint = daily_cache.complete.pop(source, None)
        shortcut = checkpoint is not None and started - checkpoint < 3600
        try:
            for page in range(1, MAX_LISTING_PAGES + 1):
                st["pages"] += 1
                content = await fetch(url)
                items, rows, nxt, old, broken = parse_listing(content, url, page, window)
                st["table_rows"] += rows
                st["rows_in_session"] += len(items)
                publish(items)
                if broken or (source in paged and rows and not items and not old):
                    raise ValueError("Unrecognised announcement table or date")
                if source not in paged or old or not nxt:
                    daily_cache.complete[source] = started
                    return
                if shortcut and items and all(key_for(a) in known for a in items):
                    daily_cache.complete[source] = checkpoint
                    return
                url = nxt
                await asyncio.sleep(0.3)
            raise ValueError("Archive page limit reached")
        except Exception as exc:
            st.update(ok=False, error=str(exc)[:160])
            errors.append(f"Failed: {url} ({st['error']})")

    async def company_page(ticker, name, code):
        url = f"{base}/company/{code}"
        try:
            content = await fetch(url, True)
            items, _, _, _, broken = parse_listing(content, url, 1, window, (ticker, name, code))
            if broken:
                raise ValueError("Unrecognised company page")
            return publish(items)
        except Exception as exc:
            errors.append(f"Company page {ticker}: {str(exc)[:120]}")
            company_failed.append(code)
            return 0

    await asyncio.gather(*(listing(s) for s in paged + singles))
    if not incoming and not any(s["table_rows"] for s in stats.values()):
        errors.append("Parser warning: no announcement rows found")
    elif not incoming and datetime.now(_LONDON_TZ).time().isoformat() >= "07:30" and not is_non_trading_day(today_london()):
        errors.append("Parser warning: no matching announcements in this session")
    # Slow secondary checks never hold back publication of the archive.
    companies = [(t, info["name"], code) for t, info in WATCHLIST.items() for code in company_codes(t)]
    now = datetime.now(_LONDON_TZ)
    busy = 6 <= now.hour < 9 or 16 <= now.hour < 18
    check_gap = 0 if busy else 600
    verify = (force or errors or daily_cache.company_list != companies
              or started - daily_cache.company_check >= check_gap)
    if verify:
        counts = await asyncio.gather(*(company_page(*c) for c in companies))
        if not company_failed:
            daily_cache.company_list = companies
            daily_cache.company_check = started
        else:
            daily_cache.company_list = None
        stats["company_pages"] = dict(requested=len(companies), failed=sorted(set(company_failed)),
                                      rows_in_session=sum(counts), checked_at=now.isoformat())
    else:
        stats["company_pages"] = {**daily_cache.last_stats.get("sources", {}).get("company_pages", {}),
                                  "requested": 0, "skipped": True}

    # Include unresolved titles from deeper pages until each has been revisited.
    candidates = [a for a in daily_cache.get_today() if a.headline.endswith(TRUNCATION_MARKERS)]
    resolved = await resolve_truncated_headlines(candidates, client)
    for a in candidates:
        a.category, tags = classified(a.headline, a.source_feed, a.is_regulatory)
        a.tags = list(tags)
    daily_cache.stage(candidates)
    daily_cache.last_scrape = datetime.now()
    daily_cache.last_errors = errors
    if not errors:
        daily_cache.last_success = datetime.now(timezone.utc)
    daily_cache.last_stats = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": round(time.monotonic() - started, 1),
        "session_days": [d.isoformat() for d in trading_window()],
        "rows_scraped": len(incoming), "cached_total": daily_cache.count,
        "truncated_headlines_resolved": resolved, "sources": stats,
    }
    notify_clients()
    daily_cache._save()
    await archive_changes()
    return daily_cache.get_today(), daily_cache.count, errors

# Categories excluded from the default feed (watchlist company announcements in these
# categories are always kept). Keeps the morning feed focused on material news.
# Note: "Other" is intentionally NOT in this set — better to surface uncategorised
# announcements and let the user filter them out via the category pills than to
# silently drop genuine company updates that just didn't match any keyword.
NOISE_CATEGORIES = {
    "Fundraise",         # placings, rights issues, capital raises (mostly noise unless covered)
    "Buyback",           # transactions in own shares (procedural, not material to non-holders)
    "Director Dealing",  # PDMR transactions (hundreds per day, rarely material)
    "Shareholding",      # TR-1 holdings notifications (lots of fund rebalancing noise)
    "Admin",             # routine paperwork only: voting rights, block listings, meeting results, final terms
    "Dividend",          # dividend declarations (usually announced with results anyway)
    "Dealing Disclosure",  # Takeover Panel Forms 8.3 / 8.5 / 38.5: dozens a day in any offer
}

def _date_key(date_str):
    """dd/mm/yyyy -> yyyymmdd so dates sort chronologically."""
    try:
        d, m, y = date_str.split("/")
        return f"{y}{m}{d}"
    except (AttributeError, ValueError):
        return ""

def rank_announcements(anns):
    def sk(a):
        p = 3
        if a.is_watchlist: p = 0
        elif a.sector_relevant: p = 1
        elif a.category in ("M&A", "Results", "Trading Update"): p = 2
        return (p, _date_key(a.date_str), a.time)
    return sorted(anns, key=sk)

# ── Multiple tags ────────────────────────────────────────────────────────────
# A headline such as "Notice of Board Changes, Update on Trading, Financial Position and
# Proposed Equity Raise" carries several pieces of news. Each clause is categorised on its
# own, the most important category becomes the main tag, and the rest become extra tags.
# Only categories that are news in their own right can be extra tags: Admin, Contract and a
# vague "update" match would add noise (Contract would tag "Sale and Purchase Agreement").
TAG_IMPORTANCE = [
    "M&A", "Results", "Trading Update", "Listing & Advisers", "Board Change", "Fundraise",
    "Company Update", "Contract", "Regulatory", "Investor Event", "Fund Update", "Dividend",
    "Buyback", "Shareholding", "Director Dealing", "Non-Reg", "Admin", "Dealing Disclosure", "Other",
]
EXTRA_TAG_CATEGORIES = {
    "M&A", "Results", "Trading Update", "Listing & Advisers", "Board Change", "Fundraise",
    "Investor Event", "Fund Update", "Dividend", "Buyback",
}
# Clause breaks: ", " (not the comma in "130,000"), ";", " & ", " + ", " and ".
_CLAUSE_SPLIT = re.compile(r',\s+|;\s*|\s+&\s+|\s+\+\s+|\s+and\s+', re.I)
_MAX_EXTRA_TAGS = 3

def _importance(cat):
    return TAG_IMPORTANCE.index(cat) if cat in TAG_IMPORTANCE else len(TAG_IMPORTANCE)

def categorise_with_tags(headline, source_feed="RNS", regulatory=None):
    """(main category, [extra tags]) for a headline."""
    whole = categorise(headline, source_feed, regulatory)
    clauses = [c for c in _CLAUSE_SPLIT.split(headline or "") if c.strip()]
    found = {whole}
    if len(clauses) > 1:
        for clause in clauses:
            cat = categorise(clause, source_feed, regulatory)
            if cat in EXTRA_TAG_CATEGORIES:
                found.add(cat)
    main = min(found, key=_importance)
    extras = sorted((c for c in found if c != main and c in EXTRA_TAG_CATEGORIES), key=_importance)
    return main, extras[:_MAX_EXTRA_TAGS]

@lru_cache(maxsize=8192)
def classified(headline, source, regulatory):
    category, tags = categorise_with_tags(headline, source, regulatory)
    return category, tuple(tags)


def apply_live_watchlist(anns):
    """Recompute is_watchlist against the CURRENT watchlist at serve time.
    The flag is set when an announcement is first scraped, so a company added to the
    watchlist later would otherwise stay is_watchlist=False in the cache. Recomputing
    here means manually-added companies are highlighted, filtered, and ranked correctly
    on the next refresh without waiting for the announcement to be re-scraped."""
    for a in anns:
        # Canonicalise first so entries cached under an Investegate alias code
        # (e.g. 0QT8 for I-RES) are recognised as the watchlist company they are.
        a.ticker = canonical_ticker(a.ticker)
        a.is_watchlist = bool(a.ticker) and a.ticker in WATCHLIST
        # Categories are recomputed too, so a change to the rules applies to everything
        # already in today's cache on the next refresh, not just to new announcements.
        a.category, tags = classified(a.headline, a.source_feed, a.is_regulatory)
        a.tags = list(tags)
    return anns

# ── Endpoints ────────────────────────────────────────────────────────────────

@app.get("/api/events")
async def events():
    async def stream():
        queue = asyncio.Queue(maxsize=1)
        _updates.add(queue)
        try:
            yield "retry: 10000\ndata: sync\n\n"
            while True:
                try:
                    kind = await asyncio.wait_for(queue.get(), timeout=20)
                    yield f"data: {kind}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _updates.discard(queue)
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/market")
async def market_news():
    return market.snapshot()


@app.get("/api/history")
async def history_search(q: str = Query("", max_length=120), start: Optional[date] = None,
                         end: Optional[date] = None, offset: int = Query(0, ge=0),
                         category: str = Query("", max_length=60)):
    today = today_london()
    try:
        return await asyncio.to_thread(history.search, q, start or today - timedelta(days=365),
                                       end or today, offset, category)
    except Exception as exc:
        history.error = type(exc).__name__
        return JSONResponse(status_code=503, content={"error": "Archive unavailable. Please retry."})


def coverage():
    last = daily_cache.last_success
    if daily_cache.last_errors:
        return "partial"
    if not last:
        return "starting"
    if (datetime.now(timezone.utc) - last).total_seconds() > 2 * interval() + 60:
        return "stale"
    return "current"


async def archive_changes():
    rows = {}
    for key, v in daily_cache.announcements.items():
        if not v.get("date_str"):
            continue
        day = _date_key(v["date_str"])
        row = (f"{day[:4]}-{day[4:6]}-{day[6:]}", key, v["time"], canonical_ticker(v["ticker"]),
               v["company"], v["headline"], v["url"], v["category"])
        if daily_cache.archived.get(key) != row:
            rows[key] = row
    if not rows and daily_cache.archived:
        return
    try:
        await asyncio.to_thread(history.save, list(rows.values()), today_london())
        daily_cache.archived.update(rows)
    except Exception as exc:
        history.error = type(exc).__name__
        log.warning("Archive update failed (%s). Will retry.", history.error)


@app.get("/api/health")
async def health():
    bg_state = "not_started"
    if _background_task is not None:
        if _background_task.done():
            bg_state = "stopped"
        else:
            bg_state = "running"
    return {
        "status": "ok" if coverage() == "current" and bg_state != "stopped" else "degraded",
        "coverage": coverage(),
        "last_success": daily_cache.last_success,
        "archive": {"backend": history.backend, "error": history.error},
        "timestamp": datetime.now().isoformat(),
        "cache_size": daily_cache.count,
        "last_scrape": daily_cache.last_scrape.isoformat() if daily_cache.last_scrape else None,
        "background_scraper": bg_state,
        "scrape_interval_seconds": SCRAPE_INTERVAL_SECONDS,
        "last_errors_count": len(daily_cache.last_errors),
        "watchlist_size": len(WATCHLIST),
        "app_version": frontend_page()[1],
        "watchlist_storage": watchlist_store.status(),
        "session_days": [d.isoformat() for d in trading_window()],
        "bank_holidays_listed_until": max(UK_BANK_HOLIDAYS).isoformat(),
        "bank_holiday_list_needs_update": today_london().year > max(UK_BANK_HOLIDAYS).year,
        "last_scrape_stats": daily_cache.last_stats,
    }

@app.get("/api/watchlist")
async def get_watchlist():
    return {"watchlist": WATCHLIST}

async def _ensure_cache_warm(force: bool = False):
    """Ensure the daily cache has been populated at least once. The background scraper
    keeps it warm in steady state. Only triggers a synchronous scrape if the server has
    never scraped at all (cold start) or if force=True is passed. A cache that has been
    scraped and legitimately found no announcements is left alone."""
    daily_cache._check_date()
    if force or (daily_cache.last_scrape is None and not daily_cache.count and not _scrape_lock.locked()):
        await asyncio.wait_for(scrape_investegate(force=force), timeout=240)

@app.get("/api/rns", response_model=ScrapeResponse)
async def get_rns(
    request: Request,
    watchlist_only: bool = Query(False),
    include_all: bool = Query(False),
    limit: int = Query(2000),
    include_fundraise: bool = Query(False, description="Legacy alias; noise filtering is client-side"),
    force: bool = Query(False, description="Bypass cache freshness and trigger a fresh scrape"),
    hard: bool = Query(False, description="Deprecated alias for force. It used to wipe the day's cache; it no longer does."),
):
    """Read announcements from the daily cache (kept warm by the background scraper).

    Category filtering is client-side. Mining and metals companies are returned with
    excluded_sector=True so the UI can hide them behind a switch; nothing is dropped
    here, and M&A announcements are never flagged.

    Conditional requests: the response carries an ETag derived from its content (not
    from the scrape timestamp). A client that sends it back in If-None-Match gets a
    bodiless 304 when nothing has changed, which is most polls.

    `include_all=false` additionally drops headlines matching EXCLUDED_TYPES
    (factsheets, NAVs, reissue notices)."""
    # `hard` used to call daily_cache.clear(), destroying every announcement that had
    # scrolled off Investegate's listing pages. It now simply forces a rescrape.
    await _ensure_cache_warm(force=force or hard)
    daily_cache._check_date()
    stamp = daily_cache.last_scrape
    # One snapshot per query shape. The check below runs before any row construction.
    variant = (include_all, watchlist_only, limit)
    signature = (daily_cache.cache_date, daily_cache.revision, daily_cache.count,
                 frozenset(WATCHLIST), tuple(daily_cache.last_errors))
    hit = daily_cache.responses.get(variant)
    if not hit or hit[0] != signature:
        raw = apply_live_watchlist(daily_cache.get_today())
        for a in raw:
            a.excluded_sector = (not a.is_watchlist and a.category != "M&A"
                                 and is_excluded_company(a.company))
        filtered = raw if include_all else [a for a in raw if not a.excluded_sector and is_material_type(a.headline)]
        if watchlist_only:
            filtered = [a for a in filtered if a.is_watchlist]
        body = ScrapeResponse(
            announcements=rank_announcements(filtered)[:limit], total_raw=len(raw), total_filtered=len(filtered),
            scraped_at="", date=today_london().strftime("%A %d %B %Y"), source="investegate",
            errors=list(daily_cache.last_errors), default_hidden_categories=sorted(NOISE_CATEGORIES),
        ).model_dump()
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        etag = '"' + hashlib.sha1(encoded).hexdigest() + '"'
        if len(daily_cache.responses) >= 6:
            daily_cache.responses.clear()
        daily_cache.responses[variant] = (signature, etag, encoded)
    else:
        _, etag, encoded = hit
    headers = {"ETag": etag, "Cache-Control": "no-cache", "X-App-Version": frontend_page()[1],
               "X-Coverage": coverage(), "X-Check-Interval": str(interval()),
               "X-Last-Success": daily_cache.last_success.isoformat() if daily_cache.last_success else ""}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    data = encoded.replace(b'"scraped_at":""', b'"scraped_at":"' + (stamp.isoformat() if stamp else "").encode() + b'"', 1)
    return Response(content=data, media_type="application/json", headers=headers)

@app.get("/api/rns/all", response_model=ScrapeResponse)
async def get_rns_unfiltered(limit: int = Query(2000), force: bool = Query(False)):
    """Like /api/rns but with no headline-level or category-level filtering at all.
    Reads from cache."""
    await _ensure_cache_warm(force=force)
    raw = apply_live_watchlist(daily_cache.get_today())
    total_raw = len(raw)
    scraped_at = daily_cache.last_scrape.isoformat() if daily_cache.last_scrape else datetime.now().isoformat()
    return ScrapeResponse(
        announcements=raw[:limit], total_raw=total_raw, total_filtered=total_raw,
        scraped_at=scraped_at, date=today_london().strftime("%A %d %B %Y"),
        source="investegate", errors=list(daily_cache.last_errors),
        default_hidden_categories=sorted(NOISE_CATEGORIES),
    )

# ── Detail response cache (TTL) ──────────────────────────────────────────────
# Announcement bodies don't change once published, so caching repeat opens avoids
# re-fetching and re-parsing the same Investegate page. Only successful (error-free)
# responses are cached. Cache is in-memory and resets on restart, which is fine.
_detail_cache: dict[str, tuple[float, object]] = {}

def _cache_get(key: str):
    hit = _detail_cache.get(key)
    if hit and (time.monotonic() - hit[0]) < DETAIL_CACHE_TTL:
        return hit[1]
    if hit:
        _detail_cache.pop(key, None)  # expired
    return None

def _cache_put(key: str, value):
    # Evict oldest entries if over the cap.
    if len(_detail_cache) >= DETAIL_CACHE_MAX:
        for old_key in sorted(_detail_cache, key=lambda k: _detail_cache[k][0])[:max(1, DETAIL_CACHE_MAX // 5)]:
            _detail_cache.pop(old_key, None)
    _detail_cache[key] = (time.monotonic(), value)

_detail_locks = [asyncio.Lock() for _ in range(16)]

@app.get("/api/rns/detail", response_model=DetailResponse)
async def get_rns_detail(url: str = Query(..., description="Full Investegate announcement URL")):
    """Fetch and parse a single announcement's full body text. Cached per URL for DETAIL_CACHE_TTL."""
    cache_key = f"detail:{url}"
    async with _detail_locks[hash(url) % len(_detail_locks)]:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
        result = await fetch_announcement_detail(url)
        if result.error is None:
            _cache_put(cache_key, result)
        return result

@app.get("/api/rns/shareholding", response_model=ShareholdingDetail)
async def get_shareholding_detail(url: str = Query(..., description="Full Investegate TR-1/Holdings announcement URL")):
    """Fetch a TR-1/Holdings announcement and return structured shareholding data. Cached per URL."""
    cache_key = f"sh:{url}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    result = await fetch_shareholding_detail(url)
    if result.error is None:
        _cache_put(cache_key, result)
    return result

@app.get("/api/readacross")
async def get_readacross():
    """Return the read-across matrix plus live-triggered read-across companies based on today's cache.
    Routine filings stay in the main feed without triggering peer alerts."""
    # Cold-start safety: if cache is empty, kick off a synchronous scrape so first call returns data
    await _ensure_cache_warm()
    # Pull today's announcements from the daily cache
    today_anns = apply_live_watchlist(daily_cache.get_today())

    # Group triggered read-across announcements by ticker
    triggered: dict[str, list[dict]] = {}
    for ann in today_anns:
        if (ann.ticker in READ_ACROSS_MATRIX and WATCHLIST.get(ann.ticker, {}).get("tier") == "read_across"
                and any(tag not in {"Admin", "Buyback", "Dealing Disclosure"}
                        for tag in [ann.category, *ann.tags])):
            triggered.setdefault(ann.ticker, []).append(ann.model_dump())
    for items in triggered.values():
        items.sort(key=lambda a: (_date_key(a["date_str"]), a["time"]), reverse=True)
    # Split watchlist by tier
    core_list, read_across_list = [], []
    for ticker, info in WATCHLIST.items():
        tier = info.get("tier", "core")
        entry = {"ticker": ticker, **info}
        if tier == "read_across":
            read_across_list.append(entry)
        else:
            core_list.append(entry)

    # Determine which core companies are affected today
    affected_core: dict[str, list[str]] = {}
    for ra_ticker in triggered.keys():
        for core_ticker in READ_ACROSS_MATRIX.get(ra_ticker, {}).keys():
            affected_core.setdefault(core_ticker, []).append(ra_ticker)

    return {
        "matrix": READ_ACROSS_MATRIX,
        "rel_types": REL_TYPES,
        "core": core_list,
        "read_across": read_across_list,
        "triggered": triggered,
        "affected_core": affected_core,
        "cache_date": daily_cache.cache_date,
        "generated_at": datetime.now().isoformat(),
    }

@app.get("/api/rns/{ticker}")
async def get_rns_by_ticker(ticker: str):
    ticker = ticker.upper()
    await _ensure_cache_warm()
    raw = apply_live_watchlist(daily_cache.get_today())
    return {"ticker": ticker, "company": WATCHLIST.get(ticker, {}).get("name", "Unknown"),
            "announcements": [a for a in raw if a.ticker == ticker], "errors": list(daily_cache.last_errors)}

_TICKER_RE = re.compile(r'^[A-Z0-9]{1,6}\.?$')

async def check_investegate_company(ticker: str) -> tuple[Optional[str], Optional[str]]:
    """(error, warning) for a proposed watchlist ticker.

    An error blocks the addition: Investegate has no page for it, so it would be fetched
    every two minutes forever and show a permanent scrape error. A warning allows it but
    flags that the company's announcements appear to be filed under a different code,
    the I-RES / 0QT8 situation, which needs an entry in TICKER_ALIASES.
    If Investegate itself is unreachable, the addition is allowed with a warning rather
    than blocked by an outage."""
    url = f"https://www.investegate.co.uk/company/{ticker}"
    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url)
    except httpx.HTTPError as e:
        return None, f"Could not reach Investegate to check {ticker} ({type(e).__name__}). Added anyway."
    if resp.status_code == 404:
        return (f"Investegate has no company page for {ticker}. Check the ticker: it should be "
                f"the code shown in brackets after the company name on Investegate."), None
    if resp.status_code != 200:
        return None, f"Investegate returned HTTP {resp.status_code} for {ticker}. Added anyway."
    soup = BeautifulSoup(resp.text, "html.parser")
    codes = set()
    for a in soup.find_all("a", href=True):
        m = re.search(r'/announcement/[^/]+/[^/]*--([a-z0-9.]+)/', a["href"].lower())
        if m:
            codes.add(m.group(1).upper())
    if codes and ticker not in codes:
        others = ", ".join(sorted(codes)[:3])
        return None, (f"{ticker}'s announcements on Investegate appear under {others}. "
                      f"Announcements may be missed until {others} is added to TICKER_ALIASES in app.py.")
    return None, None

@app.post("/api/watchlist/add")
async def add_to_watchlist(ticker: str, name: str, sector: str = "", tier: str = "core"):
    ticker = (ticker or "").strip().upper()
    name = (name or "").strip()
    if not _TICKER_RE.match(ticker):
        return JSONResponse(status_code=400, content={
            "status": "error", "error": f"'{ticker}' is not a valid ticker. Use 1 to 6 letters or digits, e.g. GTLY or TW."})
    if not name:
        return JSONResponse(status_code=400, content={"status": "error", "error": "Enter the company name."})
    if tier not in ("core", "read_across"):
        tier = "core"
    error, warning = await check_investegate_company(ticker)
    if error:
        return JSONResponse(status_code=400, content={"status": "error", "error": error})
    info = {"name": name, "sector": (sector or "").strip(), "tier": tier}
    WATCHLIST[ticker] = info
    notify_clients("watchlist")
    save_error = await asyncio.to_thread(watchlist_store.upsert, ticker, info)
    status = watchlist_store.status()
    if save_error:
        warning = (warning + " " if warning else "") + "The change could not be saved and will be lost on restart."
    elif not status["durable"]:
        warning = (warning + " " if warning else "") + "Saved for now, but it will be lost when the server restarts."
    return {"status": "added", "ticker": ticker, "warning": warning, "storage": status, "watchlist": WATCHLIST}

@app.delete("/api/watchlist/{ticker}")
async def remove_from_watchlist(ticker: str):
    ticker = ticker.upper()
    removed = WATCHLIST.pop(ticker, None)
    if not removed:
        return {"status": "not_found", "ticker": ticker}
    notify_clients("watchlist")
    save_error = await asyncio.to_thread(watchlist_store.remove, ticker)
    return {"status": "removed", "ticker": ticker, "warning": save_error, "storage": watchlist_store.status()}

@app.post("/api/watchlist/reset")
async def reset_watchlist():
    """Reset watchlist back to defaults."""
    WATCHLIST.clear()
    WATCHLIST.update({t: dict(i) for t, i in DEFAULT_WATCHLIST.items()})
    notify_clients("watchlist")
    save_error = await asyncio.to_thread(watchlist_store.reset)
    return {"status": "reset", "warning": save_error, "watchlist": WATCHLIST}

@app.get("/api/debug/raw-html")
async def debug_raw_html():
    today_url = today_london().strftime("https://www.investegate.co.uk/today-announcements/%Y-%m-%d")
    async with httpx.AsyncClient(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
        try:
            resp = await client.get(today_url)
            soup = BeautifulSoup(resp.text, "html.parser")
            tables = soup.find_all("table")
            all_rows = soup.find_all("tr")
            rows_with_4_cells = [r for r in all_rows if len(r.find_all("td")) >= 4]
            return {
                "url_fetched": today_url,
                "tables_found": len(tables),
                "total_tr_elements": len(all_rows),
                "rows_with_4_plus_cells": len(rows_with_4_cells),
                "sample_rows": [[c.get_text(strip=True)[:100] for c in r.find_all("td")] for r in rows_with_4_cells[:5]],
            }
        except Exception as e: return {"error": str(e)}

if __name__ == "__main__":
    import uvicorn
    print()
    print("  h2Radnor RNS Monitor v2.0")
    print(f"  Running on http://{HOST}:{PORT}")
    if APP_PASSWORD:
        print("  Password protection: ON")
    else:
        print("  Password protection: OFF (set APP_PASSWORD env var to enable)")
    print()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
