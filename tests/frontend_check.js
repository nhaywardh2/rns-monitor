/*
 * Frontend checks for the RNS Monitor.
 *
 * Run from the repo root:
 *     npm install        (once)
 *     npm run build      (compile index.src.html into static/index.html)
 *     npm run test:frontend
 *
 * Tests the compiled file that is actually deployed (static/index.html), in a simulated
 * browser with a mock backend, so no server is needed. Each check is named after the
 * behaviour it protects; several exist because the behaviour once broke in use.
 */
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const ROOT = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(ROOT, "static", "index.html"), "utf8");
const m = html.match(/<script>\n\/\* Precompiled[\s\S]*?\*\/([\s\S]*?)<\/script>/);
if (!m) { console.error("Could not find the compiled script in static/index.html. Run npm run build."); process.exit(1); }
const APP = m[1];
// React's package "exports" hide the UMD files from require.resolve, so locate the package
// folder and read them directly. These are the same builds the page loads from its CDN.
const pkgDir = (name) => path.dirname(require.resolve(`${name}/package.json`));
const REACT = fs.readFileSync(path.join(pkgDir("react"), "umd", "react.production.min.js"), "utf8");
const REACT_DOM = fs.readFileSync(path.join(pkgDir("react-dom"), "umd", "react-dom.production.min.js"), "utf8");

const results = [];
const check = (name, ok) => results.push([name, !!ok]);
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const londonToday = () => new Date().toLocaleDateString("en-GB", { timeZone: "Europe/London" });

function ann(over) {
  return Object.assign({
    time: "07:00", company: "Example plc", ticker: "EX", headline: "Trading Update",
    category: "Trading Update", is_watchlist: false, source_feed: "RNS",
    url: "https://www.investegate.co.uk/a/ex--ex/x/1", date_str: londonToday(),
    sector_relevant: false, excluded_sector: false,
  }, over);
}

const WATCHLIST = {
  PSN: { name: "Persimmon", sector: "Housebuilding", tier: "core" },
  FTC: { name: "Filtronic", sector: "RF", tier: "read_across" },
};
const BASE_FEED = [
  ann({ ticker: "PSN", company: "Persimmon", headline: "Full Year Results", category: "Results", is_watchlist: true, url: "https://x/psn" }),
  ann({ ticker: "FTC", company: "Filtronic", headline: "Trading Update", is_watchlist: true, url: "https://x/ftc" }),
  ann({ ticker: "TRB", company: "Tribal Group", headline: "Increase in Price for the Recommended Acquisition", category: "M&A", url: "https://x/trb", date_str: "27/09/2026", time: "18:00" }),
];

function res(status, body, headers = {}) {
  const h = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  return Promise.resolve({
    ok: status >= 200 && status < 300, status,
    headers: { get: (k) => h[k.toLowerCase()] ?? null },
    json: () => Promise.resolve(body),
  });
}

function defaultServer({ feed = BASE_FEED, etag = '"v1"' } = {}) {
  return (url, opts) => {
    if (url.includes("/api/rns/detail")) return res(200, { ai_summary: "A summary.", key_figures: [], body_text: "Body.", fetched_at: new Date().toISOString() });
    if (url.includes("/api/rns?")) return res(200, { date: "d", announcements: feed, errors: [], default_hidden_categories: ["Admin"] }, { ETag: etag });
    if (url.includes("/api/watchlist")) return res(200, { watchlist: WATCHLIST });
    if (url.includes("/api/readacross")) return res(200, { matrix: { FTC: { CML: {} } }, rel_types: {}, core: [], read_across: [], triggered: {}, affected_core: {} });
    if (url.includes("/api/health")) return res(200, {
      watchlist_storage: { durable: true, note: "Watchlist changes are saved to Postgres and survive restarts." },
      last_scrape_stats: { finished_at: new Date().toISOString(), duration_seconds: 4.2, sources: {
        "https://www.investegate.co.uk/today-announcements/2026-09-28": { pages: 3, rows_in_session: 140, ok: true },
        "https://www.investegate.co.uk/aim": { pages: 1, rows_in_session: 0, ok: false, error: "HTTP 500" },
        company_pages: { requested: 46, failed: [], rows_in_session: 12 },
      } },
    });
    return res(200, {});
  };
}

function boot({ width = 1400, prefs = null, server = defaultServer() } = {}) {
  const dom = new JSDOM('<!DOCTYPE html><html><body><div id="root"></div></body></html>',
    { url: "https://localhost/", runScripts: "outside-only", pretendToBeVisual: true });
  const { window } = dom;
  window.self = window;
  Object.defineProperty(window, "innerWidth", { value: width, writable: true, configurable: true });
  window.matchMedia = window.matchMedia || (() => ({ matches: false, addListener() {}, removeListener() {} }));
  if (prefs) window.localStorage.setItem("rns_prefs_v1", JSON.stringify(prefs));
  const calls = [];
  window.fetch = (url, opts = {}) => { calls.push({ url: String(url), opts }); return server(String(url), opts); };
  window.eval(REACT); window.eval(REACT_DOM); window.eval(APP);
  return { window, doc: window.document, calls };
}

const text = (doc) => doc.body.textContent || "";
const btn = (doc, label) => [...doc.querySelectorAll("button")].find((b) => b.textContent.trim().startsWith(label));
const key = (w, k) => w.dispatchEvent(new w.KeyboardEvent("keydown", { key: k, bubbles: true }));

async function main() {
  // ── Core rendering ────────────────────────────────────────────────────────
  {
    const { window, doc, calls } = boot();
    await wait(400);
    check("renders the feed", doc.querySelectorAll(".row").length === 3);
    check("core and read-across tags shown", doc.querySelector(".row-tag.tier-core") && doc.querySelector(".row-tag.tier-ra"));
    check("read-across row shows its core target", (doc.querySelector(".row-ra-map") || {}).textContent?.includes("CML"));
    check("auto-refresh is on by default", /Auto ON/.test(text(doc)));
    check("row meta splits tags from controls (no clipping on mobile)",
      doc.querySelector(".row-meta-tags") && doc.querySelector(".row-meta-ctrl .row-read-btn"));
    const trb = [...doc.querySelectorAll(".row")].find((r) => r.textContent.includes("Tribal"));
    check("earlier-session release carries a day tag", trb && /SUN 27/.test(trb.textContent));

    const icons = [...doc.querySelectorAll(".toolbar-btn.icon")];
    const shape = (b) => [...b.querySelector("svg").children].map((c) => c.tagName).join(",");
    check("theme and options icons are distinct SVGs", icons.length === 2 && shape(icons[0]) !== shape(icons[1]));

    check("button reads Force refresh", !!btn(doc, "Force refresh"));
    btn(doc, "Force refresh").click(); await wait(200);
    key(window, "R"); await wait(200);
    check("no request ever sends hard=true", !calls.some((c) => c.url.includes("hard=true")));
    check("force refresh sends force=true", calls.some((c) => c.url.includes("force=true")));

    check("sends the ETag back on the next poll",
      calls.filter((c) => c.url.includes("/api/rns?")).slice(1).some((c) => (c.opts.headers || {})["If-None-Match"] === '"v1"'));

    key(window, "j"); await wait(120);
    check("j focuses a row", !!doc.querySelector(".row.focused"));
    key(window, "Enter"); await wait(300);
    const exp = doc.querySelector(".expand");
    check("Enter opens the focused announcement", !!exp);
    check("RNS actions keep only the original release link",
      exp?.querySelectorAll(".detail-actions a").length === 1 &&
      exp.querySelector(".detail-actions a").textContent.includes("View on Investegate") &&
      !/price chart/i.test(exp.textContent));
    check("Investegate link sits above the summary",
      exp && exp.querySelector(".detail-actions") && exp.firstElementChild.classList.contains("detail-actions"));
  }

  // ── 304 keeps the feed ─────────────────────────────────────────────────────
  {
    let n = 0;
    const base = defaultServer();
    const server = (url, opts) => {
      if (url.includes("/api/rns?")) { n += 1; if (n > 1) return res(304, null, { ETag: '"v1"' }); }
      return base(url, opts);
    };
    const { doc } = boot({ server });
    await wait(400);
    btn(doc, "Force refresh").click(); await wait(300);
    check("304 response keeps the existing feed", doc.querySelectorAll(".row").length === 3);
    check("304 response is not treated as an error", !/Cannot reach the backend/.test(text(doc)));
  }

  // ── Expired sign-in ───────────────────────────────────────────────────────
  {
    let n = 0;
    const base = defaultServer();
    const server = (url, opts) => {
      if (url.includes("/api/rns?")) { n += 1; if (n > 1) return res(401, { detail: "Not authenticated" }); }
      return base(url, opts);
    };
    const prefs = { filter: "all", categoryFilter: "all", sortMode: "relevance", sourceFilter: "all", excludedCats: [], autoRefresh: true, options: { refreshSecs: 1 } };
    const { doc, calls } = boot({ server, prefs });
    await wait(400);
    btn(doc, "Force refresh").click(); await wait(300);
    check("expired sign-in shows a sign-in prompt", /Your sign-in has expired/.test(text(doc)) && !!btn(doc, "Sign in again"));
    check("expired sign-in is not reported as the backend being unreachable", !/Cannot reach the backend/.test(text(doc)));
    const before = calls.filter((c) => c.url.includes("/api/rns?")).length;
    await wait(2500);
    check("polling stops while signed out", calls.filter((c) => c.url.includes("/api/rns?")).length === before);
  }

  // ── Batched rendering ─────────────────────────────────────────────────────
  {
    const feed = Array.from({ length: 400 }, (_, i) => ann({ ticker: `T${i}`, company: `Co ${i}`, headline: `Trading Update ${i}`, url: `https://x/${i}` }));
    const { doc } = boot({ server: defaultServer({ feed }) });
    await wait(600);
    check("renders the first 150 of 400", doc.querySelectorAll(".row").length === 150);
    check("says how many are not yet shown", /250 not yet shown/.test(text(doc)));
    btn(doc, "Show 150 more").click(); await wait(300);
    check("Show more renders the next batch", doc.querySelectorAll(".row").length === 300);
  }

  // ── Mining and metals switch ──────────────────────────────────────────────
  {
    const feed = [
      ann({ ticker: "FRES", company: "Fresnillo", headline: "Production Report", url: "https://x/fres", excluded_sector: true }),
      ann({ ticker: "PAF", company: "Pan African Resources", headline: "Recommended Cash Offer", category: "M&A", url: "https://x/paf", excluded_sector: false }),
      ann({ ticker: "HBR", company: "Harbour Energy", headline: "Trading Update", url: "https://x/hbr" }),
    ];
    const { doc } = boot({ server: defaultServer({ feed }) });
    await wait(400);
    const names = () => [...doc.querySelectorAll(".row")].map((r) => r.textContent);
    check("mining company hidden by default", !names().some((t) => t.includes("Fresnillo")));
    check("M&A involving a mining company still shown", names().some((t) => t.includes("Pan African")));
    check("energy company shown", names().some((t) => t.includes("Harbour Energy")));
    check("a chip says mining is hidden", /1 mining and metals hidden/.test(text(doc)));
    [...doc.querySelectorAll(".filter-row")].find((r) => r.textContent.includes("Mining and metals")).click();
    await wait(200);
    check("switch reveals mining companies", names().some((t) => t.includes("Fresnillo")));
  }

  // ── Watchlist feedback ────────────────────────────────────────────────────
  {
    const base = defaultServer();
    const server = (url, opts) => {
      if (url.includes("/api/watchlist/add")) {
        if (url.includes("ticker=ZZZZ")) return res(400, { status: "error", error: "Investegate has no company page for ZZZZ." });
        return res(200, { status: "added", warning: "Saved for now, but it will be lost when the server restarts." });
      }
      return base(url, opts);
    };
    const { doc } = boot({ server });
    await wait(400);
    btn(doc, "WL").click(); await wait(200);
    const inputs = [...doc.querySelectorAll(".sheet input")];
    const setVal = (el, v) => { const d = Object.getOwnPropertyDescriptor(el.constructor.prototype, "value"); d.set.call(el, v); el.dispatchEvent(new doc.defaultView.Event("input", { bubbles: true })); };
    const tickerIn = inputs.find((i) => i.placeholder === "Ticker");
    const nameIn = inputs.find((i) => i.placeholder === "Company name");
    setVal(tickerIn, "ZZZZ"); setVal(nameIn, "Nobody plc"); await wait(100);
    btn(doc, "Add company").click(); await wait(300);
    check("rejected ticker shows the server's reason", /no company page for ZZZZ/.test(text(doc)));
    setVal(tickerIn, "KGH"); setVal(nameIn, "Knights Group"); await wait(100);
    btn(doc, "Add company").click(); await wait(300);
    check("accepted ticker shows the storage warning", /Added KGH\. Saved for now/.test(text(doc)));
  }

  // ── Diagnostics ───────────────────────────────────────────────────────────
  {
    const { doc } = boot();
    await wait(400);
    doc.querySelectorAll(".toolbar-btn.icon")[1].click(); await wait(200);
    btn(doc, "Show what the last scrape collected").click(); await wait(300);
    const d = (doc.querySelector(".diag") || {}).textContent || "";
    check("diagnostics show watchlist storage", /saved to Postgres/.test(d));
    check("diagnostics list each source with rows", /today-announcements\/2026-09-28/.test(d) && /140 rows/.test(d));
    check("diagnostics flag a failed source", !!doc.querySelector(".diag-row.bad"));
  }

  // ── Read state uses the London day ────────────────────────────────────────
  {
    const { window, doc } = boot();
    await wait(400);
    doc.querySelector(".row-read-btn").click(); await wait(150);
    const stored = JSON.parse(window.localStorage.getItem("rns_read_v1") || "{}");
    const [d, mth, y] = londonToday().split("/");
    check("read state is keyed on the London date", stored.date === `${y}-${mth}-${d}`);
  }

  // ── Detached panels ───────────────────────────────────────────────────────
  {
    const prefs = { filter: "all", categoryFilter: "all", sortMode: "relevance", sourceFilter: "all", excludedCats: [], options: { expandStyle: "panel" } };
    const { doc } = boot({ prefs });
    await wait(400);
    const bodies = doc.querySelectorAll(".row-body");
    bodies[0].click(); await wait(250); bodies[1].click(); await wait(250);
    check("two detached panels open at once", doc.querySelectorAll(".panel").length === 2);
    check("panels do not block the feed", !doc.querySelector(".sheet-wrap") && doc.querySelectorAll(".row").length === 3);
  }

  // ── Mobile ────────────────────────────────────────────────────────────────
  {
    const { doc } = boot({ width: 390 });
    await wait(400);
    check("mobile layout shows the tab bar", !!doc.querySelector(".mobile-tabbar"));
    [...doc.querySelectorAll(".toolbar-icon-btn")].pop().click(); await wait(150);
    const menu = (doc.querySelector(".overflow-menu") || {}).textContent || "";
    check("mobile menu offers Force refresh, theme and options",
      /Force refresh/.test(menu) && /Switch to (light|dark) mode/.test(menu) && /Options/.test(menu));
  }

  {
    const original = defaultServer();
    const server = (url, opts) => {
      if (url.includes("/api/market")) return res(200, {
        sources: { boe: {name:"Bank of England",error:"HTTP 503"} },
        stories: [{id:"test", source:"Bank of England", headline:"Bank Rate decision", topic:"Policy",
          url:"https://www.bankofengland.co.uk/news", published:"2026-09-28T11:00:00+00:00"}]
      });
      if (url.includes("/api/history")) return res(200, {rows:[
        {day:"2026-09-27", time:"16:00", company:"Example Ltd", headline:"Previous results"}
      ], more:false, storage:"sqlite"});
      return original(url, opts);
    };
    const {doc} = boot({server});
    await wait(400);
    btn(doc,"Markets").click(); await wait(250);
    check("market link and stale-source warning", doc.querySelector(".int-view > a.int-story")?.href.includes("bankofengland")
          && /Bank Rate decision/.test(text(doc)) && /out of date/.test(text(doc)));
    btn(doc,"History").click(); await wait(550);
    check("archive displays matches and local storage notice", /Previous results/.test(text(doc)) && /Local archive/.test(text(doc)));
    btn(doc,"Feed").click(); await wait(200);
    check("returning to the live feed retains the rows", doc.querySelectorAll(".row").length === 3);
  }

  {
    const original = defaultServer({feed:[...BASE_FEED, ann({url:"https://x/extra",ticker:"FTC",
      company:"Filtronic",is_watchlist:true,category:"Contract",headline:"Further order"})]});
    const server = (url, opts) => {
      if (url.includes("/api/readacross")) return res(200,{matrix:{FTC:{PSN:{}}}});
      if (url.includes("/api/market")) return res(200,{sources:{},stories:[]});
      if (url.includes("/api/history")) return res(200,{rows:[{day:"2026-01-02",time:"07:00",
        company:"Persimmon",ticker:"PSN",headline:"Older release",url:"https://x/older",category:"Results"}]});
      return original(url,opts);
    };
    const {doc,window,calls}=boot({server});
    await wait(350);
    const click=async el=>{el.click();await wait(100);};
    check("cards remain the default without a wordmark", !!doc.querySelector(".grid:not(.feed-list)") && !doc.querySelector(".brand"));
    const rows=doc.querySelectorAll(".row-body");
    await click(rows[0]); await click(rows[1]); await click(btn(doc,"List"));
    check("list keeps both open releases", doc.querySelectorAll(".feed-list .row.expanded").length===2);
    await click(btn(doc,"Compare"));
    const pinButtons=doc.querySelectorAll(".row .pin-toggle");
    await click(pinButtons[0]); await click(pinButtons[1]); await click(pinButtons[2]);
    check("comparison stops at three and does not mark a release read",
      doc.querySelectorAll(".compare-card").length===3 && pinButtons[3].disabled &&
      !pinButtons[2].closest(".row").matches(".read,.expanded"));
    await click(btn(doc,"Collapse"));
    check("collapse retains comparison", doc.querySelector(".compare-grid").style.display==="none");
    await click(btn(doc,"Expand")); await click(pinButtons[2]); await click(btn(doc,"Cards"));
    check("pins survive layout changes", doc.querySelectorAll(".compare-card").length===2);
    await click(btn(doc,"Markets")); await wait(200);
    check("two announcements count as one linked peer", /Persimmon . 1 peer . Latest five/.test(text(doc)) && /Further order/.test(text(doc)));
    await click(btn(doc,"History")); await wait(400);
    const types=doc.querySelector('[aria-label="Announcement category"]');
    types.value="Results"; types.dispatchEvent(new window.Event("change",{bubbles:true})); await wait(500);
    check("archive sends category to server", calls.some(c=>c.url.includes("/api/history?") && c.url.includes("category=Results")));
    await click(doc.querySelector(".history-story .pin-toggle"));
    await click(btn(doc,"Feed"));
    check("older release is pinned beside current ones",doc.querySelectorAll(".compare-card").length===3 && /02\/01\/2026/.test(text(doc)));
    await click(doc.querySelector(".compare-actions button:last-child"));
    check("clear releases all comparison slots",!doc.querySelector(".compare-card"));
  }

  {
    const feed = [
      ann({company:"BlackRock Latin American Inv Trust (BRLA)",ticker:"BRLA",headline:"Directorate change",category:"Board Change",source_feed:"PRN",url:"https://x/brla"}),
      ann({company:"Thorpe (F.W.)",ticker:"TFW",headline:"Change of Auditor",url:"https://x/tfw"})
    ];
    const {doc}=boot({server:defaultServer({feed})});
    await wait(400);
    const row=doc.getElementById("row-https://x/brla");
    check("cards show the ticker once alongside the issuer", row.querySelector(".row-name").textContent==="BlackRock Latin American Inv Trust"
      && row.querySelector(".row-company .row-ticker").textContent==="BRLA" && row.textContent.split("BRLA").length===2);
    check("issuer names retain non-ticker parentheses",doc.getElementById("row-https://x/tfw").querySelector(".row-name").textContent==="Thorpe (F.W.)");
    const hasBoardBadge = container => {
      const badge = row.querySelector(container + " .row-category.primary");
      return !!badge && badge.textContent==="Board Change" && badge.style.background.includes("rgba")
        && row.querySelectorAll(".row-category.primary").length===1;
    };
    check("closed cards show one coloured category beside the headline",hasBoardBadge(".row-summary"));
    check("closed card keeps secondary information in its time tooltip",
      !row.classList.contains("with-tags") && row.querySelector(".row-stamp").title.includes("Board Change · PRN"));
    row.querySelector(".row-body").click(); await wait(150);
    check("open announcement shows category and source",row.classList.contains("with-tags") && row.querySelector(".row-source").textContent==="PRN");
    btn(doc,"List").click(); await wait(150);
    check("list moves the ticker to the time column without duplication", row.querySelector(".row-stamp .row-ticker") && row.querySelectorAll(".row-ticker").length===1);
    check("expanded list keeps a single primary category",hasBoardBadge(".row-meta-tags"));
    row.querySelector(".row-body").click(); await wait(150);
    check("closed list shows the coloured category without extra tags",
      !row.classList.contains("with-tags") && hasBoardBadge(".row-meta-tags"));
  }
  {
    const {doc}=boot({prefs:{options:{showFeedTags:true}}});
    await wait(400);
    check("saved full label preference applies to closed cards", doc.querySelectorAll(".row.with-tags:not(.expanded)").length===3);
  }

  {
    const feed=[ann({company:"Coral Products",ticker:"CRU",category:"Results",
      headline:"Final Results, AGM, CAW & Proposed Board Changes",tags:["Board Change","Results","Board Change"]})];
    const {doc}=boot({server:defaultServer({feed}),prefs:{options:{showFeedTags:true}}});
    await wait(400);
    const grouped = () => {
      const tags=doc.querySelector(".row.with-tags .row-summary .row-meta-tags");
      return tags && tags.querySelector(".primary + .extra")?.textContent==="Board Change"
        && tags.firstElementChild.textContent==="Results" && doc.querySelectorAll(".row-category").length===2;
    };
    check("card categories share one group and skip duplicates",grouped());
    btn(doc,"List").click(); await wait(150);
    check("list categories stay adjacent",grouped());
  }
  {
    const {window,doc}=boot();
    await wait(400);
    const size=()=>doc.documentElement.style.fontSize;
    check("default text size preserves the existing scale",size()==="100%");
    doc.querySelector('button[aria-label="Options"]').click(); await wait(150);
    for (const value of [90,110,120]) {
      const button=btn(doc,value+"%");
      button.click(); await wait(150);
      check("text size changes to "+value+"%",size()===value+"%" && button.getAttribute("aria-pressed")==="true");
    }
    const saved=JSON.parse(window.localStorage.getItem("rns_prefs_v1"));
    const reopened=boot({prefs:saved});
    await wait(400);
    check("saved size applies on reopening",reopened.doc.documentElement.style.fontSize==="120%");
    btn(doc,"Reset all options").click(); await wait(150);
    check("reset restores default text size",size()==="100%");
  }

  let failed = 0;
  for (const [name, ok] of results) { if (!ok) failed++; console.log((ok ? "  ok   " : "  FAIL ") + name); }
  console.log(`\n${results.length - failed}/${results.length} frontend checks passed`);
  process.exit(failed ? 1 : 0);
}

setTimeout(() => { console.error("Timed out"); process.exit(2); }, 60000);
main().catch((e) => { console.error(e); process.exit(1); });
