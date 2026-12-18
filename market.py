"""Independent public news feeds. A failed source retains its last successful snapshot."""
import asyncio
import hashlib
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree

# Source label, subject, official feed and minimum polling interval in seconds.
SOURCES = {
    "boe": ("Bank of England", "Monetary policy", "https://www.bankofengland.co.uk/rss/news", 3600),
    "stats": ("BoE statistics", "Economic data", "https://www.bankofengland.co.uk/rss/statistics", 3600),
    "ons": ("ONS", "Economic data", "https://www.ons.gov.uk/releasecalendar?highlight=true&limit=10&page=1&release-type=type-published&rss=&sort=date-newest", 900),
    "cma": ("CMA", "Mergers", "https://www.gov.uk/cma-cases.atom?case_type%5B%5D=mergers", 900),
    "fca": ("FCA", "Regulation", "https://www.fca.org.uk/news/rss.xml", 900),
}


def stamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def item(source, topic, title, link, published):
    return dict(source=source, topic=topic, headline=" ".join(title.split())[:500],
                url=link, published=published, id=hashlib.sha256(link.encode()).hexdigest()[:24])


def parse_feed(content, spec):
    source, topic, base, _ = spec
    root = etree.fromstring(content, etree.XMLParser(resolve_entities=False, no_network=True))
    if etree.QName(root).localname.lower() not in ("rss", "feed", "rdf"):
        raise ValueError("Expected RSS or Atom")
    articles = []
    entries = root.xpath("//*[local-name()='entry' or local-name()='item']")
    for entry in entries[:100]:
        def field(name):
            return (entry.findtext("{*}" + name) or "").strip()

        title = field("title")
        href = next((a.get("href") or a.text for a in entry.findall("{*}link")
                     if a.get("rel", "alternate") == "alternate"), None) or field("guid")
        if not title or not href:
            continue
        link = urljoin(base, href.strip())
        parsed = urlsplit(link)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        if parsed.hostname.removeprefix("www.") != urlsplit(base).hostname.removeprefix("www."):
            continue
        date = next((field(k) for k in ("updated", "pubDate", "published", "date") if field(k)), "")
        articles.append(item(source, topic, title, link, stamp(date)))
    if entries and not articles:
        raise ValueError("No usable links")
    return articles


def filing_items(data, ticker, number):
    href = f"https://find-and-update.company-information.service.gov.uk/company/{number}/filing-history"
    return [item("Companies House", "Filings",
                 f"{ticker} · {f['type']} · {f['description'].replace('-', ' ')}",
                 href + "#" + f["transaction_id"], f["date"])
            for f in data["items"] if f.get("transaction_id")]


class Market:
    def __init__(self):
        self.sources = dict(SOURCES)
        self.key = os.getenv("COMPANIES_HOUSE_KEY", "").strip()
        if self.key:
            for pair in os.getenv("COMPANIES_HOUSE_NUMBERS", "").upper().split(",")[:50]:
                ticker, _, number = pair.strip().partition("=")
                if re.fullmatch(r"[A-Z0-9.]{1,10}", ticker) and re.fullmatch(r"[A-Z0-9]{8}", number):
                    self.sources["ch:" + ticker] = (ticker + " filings", "Filings", number, 3600)
        self.state = {k: {"name": v[0], "last_success": None, "error": None, "interval": v[3]}
                      for k, v in self.sources.items()}
        self.items = {}
        self.validators = {}
        self.due = {}

    def snapshot(self):
        unique = {a["url"]: a for rows in self.items.values() for a in rows}
        articles = sorted(unique.values(), key=lambda a: a["published"] or "", reverse=True)
        return {"stories": articles, "sources": self.state}

    async def refresh(self, client, key):
        spec = self.sources[key]
        status = self.state[key]
        try:
            async with asyncio.timeout(25):
                if key.startswith("ch:"):
                    number = spec[2]
                    url = f"https://api.company-information.service.gov.uk/company/{number}/filing-history"
                    result = await client.get(url, params={"items_per_page": 5},
                                              auth=(self.key, ""), follow_redirects=False)
                    result.raise_for_status()
                    rows = filing_items(result.json(), key[3:], number)
                else:
                    result = await client.get(spec[2], headers=self.validators.get(key, {}))
                    if result.status_code == 304 and key in self.items:
                        rows = self.items[key]
                    else:
                        result.raise_for_status()
                        rows = parse_feed(result.content, spec)
                        self.validators[key] = {k: result.headers[h] for k, h in
                                                (("If-None-Match", "etag"), ("If-Modified-Since", "last-modified"))
                                                if h in result.headers}
                self.items[key] = rows
                status.update(last_success=datetime.now(timezone.utc).isoformat(), error=None)
        except httpx.HTTPStatusError as exc:
            status["error"] = f"HTTP {exc.response.status_code}"
        except Exception as exc:
            status["error"] = type(exc).__name__
        self.due[key] = time.monotonic() + spec[3]

    async def run(self, notify):
        async with httpx.AsyncClient(timeout=12, follow_redirects=True,
                                     limits=httpx.Limits(max_connections=4),
                                     headers={"User-Agent": "h2Radnor-MarketMonitor/1.0"}) as client:
            while True:
                pending = [self.refresh(client, k) for k in self.sources if self.due.get(k, 0) <= time.monotonic()]
                if pending:
                    await asyncio.gather(*pending)
                    notify()
                await asyncio.sleep(30)
