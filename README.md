# h2Radnor RNS Monitor

FastAPI serves the compiled React dashboard and runs both collectors in one process.
The Render build, start command and hosting plan are unchanged.

## Dashboard

- **Cards** is the default layout. **List** aligns times, issuers and headlines. Switching layouts keeps open rows in place. The browser remembers your layout. Options still offers inline reading and detached panels.
- **Compare** lets you pin up to three releases across Feed and History. Pins survive searches and tab changes until you clear them or reload the page. Collapse the strip to see more of the feed. On narrow screens swipe across the comparison. Pinning leaves read markers alone. The comparison shows available source summaries and figures with links to the originals.
- **History** also filters by the primary category, including Fundraise, M&A, Director Dealing, Shareholding and Contract. **Markets** groups relevant peer announcements by linked client using the existing read-across map. Counts are distinct reporting peers in the collected feed, not a measure of sector sentiment.

- **Feed** shows the current London session. A source check and a browser poll have separate timestamps. Partial coverage means that at least one source failed or the archive hit its page limit. A forced refresh retries the collection without clearing earlier items.
- **Markets** combines a rules-based session briefing with linked headlines from [Bank of England news and statistics](https://www.bankofengland.co.uk/rss), [ONS published releases](https://www.ons.gov.uk/releasecalendar?release-type=type-published), [CMA mergers](https://www.gov.uk/cma-cases?case_type%5B%5D=mergers) and [FCA news](https://www.fca.org.uk/news/rss.xml). No keys are required for those feeds. Search and filter by topic or publisher. Expand the source status for the most recent successful check. Failed sources keep their previous snapshot in memory.
- **History** searches the RNS headlines collected since installation by ticker, name, headline and date. It keeps up to 365 days of metadata and links. There is no historical backfill. Market snapshots are separate from this archive.
- **Read-across** shows recent peer announcements. Routine buybacks, dealing disclosures and admin items no longer trigger a relationship on their own.

The public sources supplement Investegate. They cannot guarantee complete or real-time RNS coverage. Confirm that your permissions cover automated collection, internal use and retention before using the service commercially. See [Investegate's terms](https://www.investegate.co.uk/terms-of-use).

## Local setup

Use Python 3.12. Run these commands from the project root.

```sh
python -m pip install -r requirements.txt
python app.py
```

Open http://localhost:8000. The prebuilt page is included. For frontend work use Node 24 and npm, edit `index.src.html`, then run `npm install` and `npm test`. The test command builds `static/index.html` and runs browser and Python checks. Commit the generated file with the source.

## Render and settings

Keep a single Uvicorn worker and one web service. Each process starts its own timers. The free service may sleep, during which no collector runs. No additional service is required. Only deploy after reviewing branch changes.

| Variable | Behaviour |
| --- | --- |
| APP_PASSWORD | Enables the password gate. Set this for a shared deployment. |
| SECRET_KEY | Stable private signing key for login cookies. |
| PORT | Provided by Render. |
| DATABASE_URL | Uses the existing PostgreSQL connection for watchlists and a new rns_history table. The database role needs table creation and read/write privileges. |
| CACHE_FILE | Local JSON snapshot path. Without DATABASE_URL, the SQLite headline archive is created beside this file. Render's ephemeral filesystem can lose both on restart or deployment. Use existing PostgreSQL or persistent storage for durable history. |
| WATCHLIST_FILE | Local JSON watchlist when PostgreSQL is absent. |
| SCRAPE_INTERVAL_SECONDS | Default 120 during weekday sessions. The service slows to at least 15 minutes outside 06:00 to 19:00 London time and on non-trading days. |
| MAX_LISTING_PAGES | Default 20 per archive. A failed walk cannot enable the cached-page shortcut. A full walk is repeated at least hourly while running. |
| COMPANIES_HOUSE_KEY | Optional [Companies House REST API key](https://developer.company-information.service.gov.uk/get-started). Keep it in Render environment settings. |
| COMPANIES_HOUSE_NUMBERS | Optional comma-separated ticker and eight-character company number pairs, for example `ABC=01234567,XYZ=SC123456`. Both settings are required. Use verified company numbers, up to 50. |

The Bank feeds are checked hourly, Companies House hourly and ONS, FCA and CMA every 15 minutes. An ordinary refresh reads saved snapshots. Force refresh targets the RNS sources only. Auto mode uses server-sent events plus the existing polling fallback. Secondary company checks run on every busy cycle (06:00 to 09:00 and 16:00 to 18:00 London time), on a force refresh or watchlist change, and otherwise at ten-minute intervals or the next collection. Check `/api/health` for archive, scrape and storage diagnostics.

## Verification

```sh
python tests/test_backend.py
python test_categorise.py
npm run build
npm run test:frontend
```

The Python network checks use mock responses. Optional PostgreSQL tests require a **disposable** TEST_DATABASE_URL because the existing test suite drops its own watchlist tables. Never set this to the deployment database.
