## 2026-12-28 (evening) — Nasdaq calendar hang fixed: bounded parallel fetch + last-good fallback

- Live verification of the Tier 2 push (1b5c4349) found the script hung on "Running load_calendar()" for 9+ minutes across reload + fresh session: Overview rendered, Economic Calendar never finished, Earnings/GEX/Fed Watch never rendered, no traceback. Root cause: Nasdaq's calendar API tarpitting (0 bytes; reproduced locally — curl timed out with nothing received) against a SEQUENTIAL fetch of 8 days x 20s socket-inactivity timeout, unbounded on a slow drip. That blocked the whole Streamlit script run (later tabs are later in the same run) and queued other sessions on the cache_data lock; the Tier 2 negative cache only populates after the loader returns, so it could not help during the first computation. Pre-existing fetch shape, exposed by the upstream tarpit — not caused by the Tier 2 raise-on-failure change, which is preserved.
- Fix (`src/econ_calendar_v5.py`, renamed from v4): days fetch in parallel under ONE overall deadline (25s; per-day total budget 10s with chunked reads checked against a monotonic deadline, 5 MB cap), so the call returns/raises in ~11s worst case against a full tarpit (verified live locally). A total failure serves the process's last COMPLETE calendar via CalendarPartialError(stale=True) carrying its real fetch stamp — the caption shows that stamp, the warning names it as last-complete, and it is never cached as a fresh success (15-min negative cache + retry unchanged). Partial weeks behave as Tier 2 shipped.
- Sibling sweep: Earnings (`src/earnings_v3.py`, renamed from v2) had the same bug worse — 8 days x 3 retries x 15s sequential (360s worst) in the next tab. Same treatment: parallel days, 25s overall deadline, retry only after a fast failure (never into a timeout), last-complete fallback labelled stale. Imports updated in app.py + scripts/daily_snapshot.py; old module paths deleted in this push.
- Tests: 22/22 pytest pass (4 new: tarpit-bounded calendar/earnings, last-good labelled fallback for both). Live local tarpit check: calendar raised unreachable in 11.2s, earnings partial-empty in 11.1s (Nasdaq still tarpitting this IP; no last-good in a fresh process, so tabs render the warning instead of hanging). Live cloud verification pending after push.

## 2026-12-28 — Tier 2: failure caching, freshness labels, tests/pinning (audit items 9, 17, 14; calendar fail-closed from 15)

- Item 9 (failure caching): secondary loaders no longer cache partial/None/fallback results as successes for 15 min–6h. Earnings and economic calendar now report failed days explicitly (`EarningsPartialError` / `CalendarPartialError` carrying what loaded; a 200 with an empty data block is a legitimately empty day, not a failure); NFCI (was None cached 6h), yield curve (partial dict cached 1h), 10Y (None cached 15 min), Fed-funds 5y (None cached 1h), implied move (None cached 1h), GEX history ((None, None) and the stale bundled fallback cached 1h), and the Fed Watch last-good snapshot (cached 15 min as if live) all raise instead — `_PartialLoadError` carrying the renderable partial/fallback where one exists. Callers render it labelled with a warning and retry in ~15 min via a short negative cache (`_secondary_load`, so 5-min fragment ticks don't re-burst a dead feed; Yahoo paths still respect the gex_v8 crumb negative-cache, and ↻ Refresh clears the negative cache for one immediate retry). Success TTLs and all displayed numbers/methodology are unchanged when feeds are healthy.
- Item 17 (freshness): Overview gains a stale-snapshot alarm — latest daily-history record vs the latest NYSE session whose weekday 5:30 PM ET snapshot should have landed (6:30 PM ET grace, holidays/weekends honoured), green 🟢 current / red 🔴 stale with honest ET session dates and sessions-behind count. Fed Watch caption no longer claims odds were "stripped on page load" (false under the 15-min cache): it now states the actual fetch time ET carried in the cached payload, or the snapshot as-of on fallback. Sleeve/tab consistency: the Macro score sleeve and the Fed Watch tab now share ONE resolver (live, else labelled last-good snapshot) instead of the sleeve silently dropping the Fed input on a live failure while the tab showed the snapshot — methodology unchanged (fed_stance on the nearest meeting), but on a live-ZQ failure the sleeve now scores the snapshot stance the tab displays, and the score-cache key carries the source.
- Item 15 (minimal, USMS only): NYSE holiday calendar coverage ends Dec 31, 2027 and now fails closed past it — market status and the snapshot alarm read 🔴 "unknown … extend _NYSE_HOLIDAYS" instead of treating Jan 2028 holidays as session days. (Catalyst/FOMC lists already warn ~60 days ahead; bot/archive calendars are a separate item.)
- Item 14 (tests/pinning): `tests/test_pure_math.py` — 18 pytest cases, no network: GEX flip/materiality (epsilon tail, in/below/above ±8% band, one-signed short, max($1M, 1% gross) threshold incl. strict-inequality edge, first-3-expiries, walls), score math (weights/composite, blend renormalization, percentile rank, fed stance, positioning, news, regime boundaries, Fed bucket split), stale-snapshot alarm + calendar fail-closed. Run locally pre-push (`python -m pytest tests/ -q`); pytest is not in requirements (deployed app doesn't need it). `requirements.txt` pinned to the known-good versions verified locally (streamlit 1.64.0, plotly 7.1.0, yfinance 1.7.0, pandas 3.0.6, numpy 2.5.3, requests 2.34.2, curl-cffi 0.16.3, vaderSentiment 3.3.2) — no upgrades, a Cloud rebuild can no longer jump minors silently.
- Modules renamed for cloud freshness: earnings→earnings_v2, econ_calendar_v3→econ_calendar_v4, history→history_v2 (relative imports grepped — none pointed at the renamed modules; app.py and scripts/daily_snapshot.py imports updated, old paths deleted in this push). Tier 1 one-shot session Refresh / trimmed-feed-primary (d2cf52c1) preserved exactly.
- Verified locally: compile clean; 18/18 pytest pass; partial-loader simulations (earnings one failed date raises carrying rows, all-empty-200 succeeds; calendar one failed day raises carrying events, all-down still raises unreachable); secondary-load negative-cache simulation (partial served without refetch, Refresh-clear retries, healed success passes through). AppTest did not complete within 280s locally (full network loader fan-out; no exception surfaced before the timeout) — not claimed clean. Live cloud verification pending after push.

## 2026-12-28 — ↻ Refresh force-live is one-shot and session-scoped (audit Tier 1, item 2)

- Bug (Dec 28 all-apps audit): `_gex_force_live` was a process-wide flag set True on ↻ Refresh and never reset, so one click by any visitor bypassed the fresh 15-min trimmed feed for every session until container restart — resolve_gex went live-Yahoo-first on every load after the 15-min live cache expired, hammering getcrumb from the cloud IP, the exact pressure the Dec 17 feed was built to avoid. Captions did not disclose the mode.
- Fix (app.py only, no module rename needed — app.py is served fresh): Refresh now arms a one-shot live attempt per ETF (SPY/QQQ/IWM) in the clicking session's `st.session_state` only. The GEX tab's resolve consumes each arm whether the live attempt succeeds, fails, or the feed was stale anyway, so subsequent loads — this session's next fragment tick and every other session — return to trimmed-feed-primary (feed ≤60 min primary, live Yahoo on Refresh/stale feed under the existing crumb backoff, then hourly archive/stale feed whichever is newer). The Positioning sleeve's SPY resolve peeks at the arm without consuming it, so Positioning and the GEX tab read the same source in the Refresh rerun (the live result is shared via load_gex's cache / failure negative-cache, so the peek costs no extra Yahoo fetch); the tab's resolve spends it.
- Unchanged: source order and captions (source + snapshot time ET), GEX convention and γflip materiality epsilon [gex-v5], crumb negative-cache not cleared by Refresh, failure backoff escalation.
- Verified locally: compile clean; extracted-resolver simulation (stub loaders/session) — fresh feed with no arm serves feed with zero live attempts; Refresh rerun serves live for SPY (peek + consume), QQQ, IWM exactly once each; next loads serve feed again; a second session is unaffected while the first is armed; armed-but-failed live falls back and spends the arm; stale feed still goes live unarmed, stale+failed serves the newer of archive/feed, all-fail aggregates errors; re-Refresh re-arms once. Local tree matched remote head 400f56e6 on all 33 push files before the edit, so the push changes only app.py + this changelog. Live cloud verification pending after push.

## 2026-12-17 (γflip materiality) — epsilon tail no longer prints as a flip level

- Live-verified trimmed feed showed SPY γflip 325 / QQQ 320 against spot ~715/663, no line drawn (outside ±8%, correct) but the metric read as nonsense. Diagnosis on the 12:25 ET feed snapshot: cumulative GEX at deep strikes was -$0.0001M (SPY) / -$0.00002M (QQQ) — an epsilon from far-OTM puts — before turning positive, so "last negative strike" landed in the far tail. Not 0DTE gamma params (feed r=5% vs live 4%, 0DTE T floor 0.5d vs 0.25d are second-order; nets matched live) and not strike truncation: dealers were long gamma at every strike that matters (cumulative +$1.7M already at 0.92×spot SPY). Excluding 0DTE, QQQ flip would be 662 and SPY none — but [gex-v5] includes nearest-3, so that stays.
- Fix (`src/gex_v8.py`, method change stated plainly): a flip now requires the negative cumulative excursion to exceed max($1M, 1% of gross |GEX|); below that there is no flip and the chart/metric say so ("γflip: none (long gamma throughout)" vs "(one-signed)" for short). A material flip outside the ±8% band shows metric "— (outside ±8%)" with the value kept in the chart annotation and read line. Convention otherwise unchanged [gex-v5].
- Modules renamed gex_v7→gex_v8, earnings_iv_v5→earnings_iv_v6 (relative imports grepped; old paths deleted in this push).
- Verified locally on the current feed file: SPY spot 715.20 net +$311M flip none (long throughout), QQQ 662.80 +$395M none, IWM 263.94 -$855M none (one-signed); synthetic below-band/in-band flips label correctly; compile clean. Live cloud verification pending after push.

## 2026-12-17 (15-min trimmed GEX feed) — feed primary, live Yahoo rarely

- Louis approved the trimmed-feed option after live verification showed Yahoo getcrumb 429 on both hosts from Streamlit Cloud's shared IP (Portfolio Lab archive-bound the same hour): cloud live chains are not reliable, the VM's IP works.
- New VM job (weekdays 10:00-17:00 ET, every 15 min) fetches SPY/QQQ/IWM nearest-3-expiries chains, writes a trimmed CSV (~200 KB, OI>0 rows, only the columns the GEX reader uses + fetched_at_utc; gamma model BS from IV, r=5%, same as the hourly archive), and pushes ONLY that file to the new `louisctlau/options-gex-feed` repo — wired to no Streamlit app, so pushes redeploy nothing (vs ~18 MB and a Portfolio Lab redeploy per hourly-archive push). Partial feeds are never pushed. Holiday behaviour matches the hourly archive: last close's chain, labelled with its actual snapshot time.
- `src/gex_v7.py`: `gex_from_feed` primary (one shared download for all three ETFs, 300s module cache, 15s timeout, failures uncached); hourly archive second fallback via the same `_gex_from_frame` math; live Yahoo attempted only when the feed is stale (>60 min) or on ↻ Refresh, under the existing crumb discipline/backoff. Captions name the source and snapshot time ET ("15-min trimmed feed snapshot (as of Dec 17, 2026 12:18 PM ET)"); per-ETF banner likewise. Dashboard Positioning uses the same resolver. GEX convention/flip line unchanged [gex-v5].
- Modules renamed gex_v6→gex_v7, earnings_iv_v4→earnings_iv_v5 (relative imports grepped; old paths deleted in this push).
- Verified locally Dec 17 ~12:18 ET: manual feed run 12s, 2,296 rows, 199 KB, pushed; USMS feed read SPY spot 715.39 net +$274M/pt flip 688, QQQ 663.11 +$397M flip 641, IWM 263.91 −$858M no flip — nets match the local live fetch minutes earlier (SPY +$269M, QQQ +$373M, IWM −$860M); flip is 0DTE-IV-sensitive intraday (one QQQ snapshot printed 295, next 641 vs live 646). Expected displayed age: ≤15 min feed cadence + ≤5 min app cache + raw-GitHub CDN lag ≈ 20-25 min worst case, labelled with snapshot time. Live cloud verification pending after push.

## 2026-12-17 (crumb discipline) — cheap audit fixes: stop feeding the Yahoo rate limit

- Audit follow-up to today's GEX outage: the app was still generating getcrumb fetches on paths that cannot succeed while Yahoo limits the cloud IP, sustaining the limit. Five fixes, no behaviour change when Yahoo is healthy:
- (1) `src/gex_v6.py`: while the direct crumb is negative-cached, the yfinance GEX fallback is skipped entirely (each attempt was another getcrumb, ~36/hr across tickers/fragment ticks); the error string now reads `yf: skipped (crumb negative-cached, retry in Ns)` and the archive serves until the window clears.
- (2) app.py: live-GEX failure cache 120s flat → exponential backoff 300s (one fragment tick) → 600 → 1200 → 1800s cap. The 120s window expired before every 300s tick, so a dead chain retried forever. ↻ Refresh forces one attempt (entry backdated, failure count preserved so backoff keeps escalating) but does not bypass the crumb negative-cache.
- (3) `src/fedwatch_v5.py`: ZQ fetches chart-API-first (crumbless) like the price feed, plain yfinance fallback only; both-transport failures negative-cached 15 min process-wide (Refresh clears it). Was 6 plain-first crumb fetches per load.
- (4) `src/data_v4.py`: plain price-feed fallback gated — chart API verified locally to cover all 38 symbols, so plain (fresh crumb per call) now runs only for chart-empty tickers, max 3 attempts per load, and never in a Yahoo-hostile window (chart 429, or >3 empties in one load = outage, marks 10 min). A price load now generates at most 3 getcrumb fetches, normally zero.
- (5) Archive caption honesty: `build_latest_gex_chains.py` (asset-mix repo) now carries `fetched_at_utc` through to latest_gex_chains.csv; `gex_from_archive` parses it and captions show the snapshot time in ET (e.g. "as of Dec 17, 2026 10:59 AM ET") instead of a date that implied the close. Date-only fallback for older CSVs.
- Modules renamed for cloud freshness: gex_v5→gex_v6, fedwatch_v4→fedwatch_v5, data_v3→data_v4, and their importers commentary_v3→v4, sentiment_v3→v4, events_v3→v4, earnings_iv_v3→v4; old paths deleted from the repo tree in this push.
- Verified locally Dec 17 ~12:00 ET: live GEX SPY 714.91 net +$128M/pt flip 714, QQQ 662.49 +$346M flip 659, IWM 264.23 −$850M no flip (expiries Dec 17/18/21); price load 38/38 nonempty in 12.9s, zero plain attempts; Fed Watch Jan 27 +18.6bp, Mar 17 +23.6bp, Apr 28 −26.6bp, histories 84 rows each; simulations: yf attempts 0 while crumb negative-cached, backoff 300/600/1200/1800, 10 chart empties → 0 plain + hostile window, 2 empties → 2 plain, Fed Watch repeat failures served from negative cache with zero network calls. Live cloud verification pending after push.

## 2026-12-17 (even later) — GEX cloud failure made visible: every path's error surfaced, gentler crumb handling

- Still archive-only in cloud after 061f4fcd, and the live caption ("_from_yfinance: Yahoo failed for SPY: Too Many Requests. Rate limited.; _from_cboe: CBOE 403") could not say why: the direct v7 path's error was overwritten by each yfinance fallback attempt (`last = e`), so only the last transport's error ever surfaced. GitHub main verified correct (gex_v4 present, old modules deleted, app.py importing it) — the new code was running; its failure was invisible.
- `src/gex_v5.py`: every attempted path now contributes a labelled error — `direct-v7: …; yf-impersonated: …; _from_cboe: …` — including a curl_cffi import failure if that is the cloud story. getcrumb rotates query2 → query1 with one attempt per host (was a 0/5/15s burst on query2 only); a crumb failure is negative-cached process-wide for 5 min so retries stop sustaining the rate limit while the archive serves, and a success now caches the crumb for 60 min. The v7 options call retries once on query1 if query2 429s/5xxs. The proven-dead plain yfinance transport is skipped when the impersonated session exists (it only added another getcrumb burst); plain remains if curl_cffi is unavailable. Crumbless v7 verified 401 "Invalid Crumb" on both hosts locally — no crumbless variant exists. Portfolio Lab comparison: it runs yfinance Ticker + fresh impersonated session per call (its own getcrumb each time) and works in cloud at low call volume; USMS's far higher Yahoo volume is the difference, hence the negative-cache + single-crumb discipline here.
- Modules renamed gex_v4→gex_v5, earnings_iv_v2→earnings_iv_v3 (imports in app.py, scripts/daily_snapshot.py updated; old paths deleted from the repo tree in this push).
- Verified locally Dec 17 ~11:20 ET: SPY spot 712.76 net +$159M/pt γflip 710, QQQ 659.79 +$291M flip 658, IWM 263.33 −$972M no flip; expiries Dec 17/18/21; error-aggregation and negative-cache simulations produce the full labelled string. Live cloud verification pending after push — if it still falls back, the caption now names the exact failing path.

## 2026-12-17 (later) — GEX still archive-only in cloud: crumb-pressure root cause, shared-crumb direct endpoint

- The impersonated-first push (ec375518) deployed — γflip legend visible live — but the GEX tab still served the archive snapshot after refresh. Transport code was identical to Portfolio Lab's working cloud path; the difference is crumb pressure. Every yfinance Ticker object fetches its own Yahoo cookie+crumb, and this app generated them in bursts: ~29 parallel plain-session price downloads (plain-first), 3 concurrent GEX loads, and uncached live-GEX retries from all 10 tab fragments every tick. That keeps Streamlit Cloud's shared IP rate-limited on getcrumb (429), so even the impersonated GEX fetch failed — and the retry logic never retried the impersonated transport (fast fail fell to the dead plain session, slow fail wasn't retried). Portfolio Lab works in cloud because it makes one impersonated call at a time.
- `src/gex_v4.py`: chain fetch now hits Yahoo's v7 options endpoint directly through ONE process-wide Chrome-impersonating session with a cached crumb (30-min TTL, refreshed on 401, 5s/15s backoff on 429), spot from the payload quote (no history call), expiries sequential. yfinance impersonated/plain and CBOE remain fallbacks; archive fallback and labels unchanged. Expiry timestamps are UTC-midnight — converted in UTC (Toronto conversion shifted them a day early, caught in local test).
- `src/data_v3.py`: price feed flipped to the crumbless impersonated chart API first, plain yfinance as fallback — a 29-ticker load now generates zero getcrumb fetches (and ran 4.5s vs 16.4s locally, 29/29 nonempty).
- app.py: GEX tab loads sequential instead of 3-way concurrent; live-GEX failures negative-cached 120s so fragments stop re-bursting (↻ Refresh clears it); the archive caption now names the actual live error. Modules renamed for cloud freshness: gex_v3→gex_v4, data_v2→data_v3, commentary_v2→commentary_v3, sentiment_v2→sentiment_v3, earnings_iv→earnings_iv_v2; old paths deleted from the repo tree in this push.
- Verified locally Dec 17 ~11:00 ET, cold sequential: SPY spot 712.61 net +$65M/pt γflip 712, QQQ 659.62 +$285M flip 659, IWM 263.32 −$968M no flip (one-signed); expiries Dec 17/18/21; ~0.5–1.5s/ticker after the first shared crumb. Live cloud verification pending after push.

## 2026-12-17 — GEX back on live Yahoo chains (impersonated-first); γflip line back on the charts

- Louis reported GEX not working: the Yahoo chain fetch in `src/gex_v2.py` was plain-session only and Yahoo 429s it ("Crumb fetch rate-limited", confirmed Dec 17) while CBOE stays Cloudflare-403, so the tab silently served the archive snapshot. The fetch now runs impersonated-first — yfinance through a Chrome-impersonating curl_cffi session, plain bounded session as fallback — mirroring Portfolio Lab's Dec 14 fix (`yahoo_session_v2.py` / `option_chains_v4.py`). Same bounds as before (45s attempt deadline, 15s/request, second transport only on a fast failure). `curl-cffi` was already in requirements.txt. Module renamed `src/gex_v2.py` → `src/gex_v3.py` (imports in app.py, `src/earnings_iv.py`, `scripts/daily_snapshot.py` updated; old path deleted from the repo tree in this push) so Streamlit Cloud picks up the fresh module. GEX convention unchanged [gex-v5]: nearest 3 expiries, OI>0, gamma>0, calls + / puts −, flip = last strike where cumulative GEX is still negative, no flip when the total is one-signed, chart lines only within ±8% of spot; archive fallback and its date labels unchanged.
- γflip back on the charts (Louis, same report): the flip now draws as an explicit full-height line with a legend entry carrying its value, on top of the existing vline annotation, whenever a flip exists inside the ±8% window. When there is no flip (one-signed total) the chart says "γflip: none (one-signed)" instead of the line silently disappearing.
- Verified locally Dec 17 ~10:20 ET on the live impersonated fetch (plain session 429'd in the same minute): SPY spot 712.25, net GEX +$36M/pt, γflip 712 (put wall 710, call wall 715); QQQ spot 659.47, net +$291M/pt, γflip 659; IWM spot 263.15, net −$978M/pt, no flip (one-signed, labelled on chart). Expiries Dec 17/18/21 on all three. Chart traces/shapes/annotations checked programmatically: flip trace + yellow vline + "γflip 712"/"γflip 659" annotations present.

## 2026-12-12 — Hygiene: honest source captions, Fed Watch tripwire, FRED lagged by date, dead code deleted, pins, toolbar, score caching

- Source captions now match reality: the GEX method caption and both Earnings implied-move captions credited CBOE as the primary chain source, the reverse of the Yahoo-first order since Nov 20. They now read Yahoo Finance option chains (~15 min delayed; Black-Scholes gamma modelled in-house from implied vol) with CBOE delayed quotes as fallback. README data-sources line and the daily snapshot's `implied_source` label corrected to match. (VIX futures captions still credit CBOE — that feed genuinely is CBOE settlement CSVs.)
- Fed Watch manual constants get a loud tripwire: `TARGET_RANGE` / `LAST_DECISION` (and the glossary's copy of the range) go silently wrong after a meeting if not hand-updated. `manual_constants_warning()` now shows a ⚠️ warning on the tab once a scheduled meeting day has fully passed without `LAST_DECISION` catching up (simulated: quiet Dec 12, 2026 and on Jan 27, 2027 itself; warns from Jan 28). Constants' values unchanged. Module renamed `src/fedwatch_v3.py` → `src/fedwatch_v4.py` (and `src/events_v2.py` → `src/events_v3.py`, which imports it) so Streamlit Cloud picks up the fresh modules; old paths deleted from the repo tree in this push.
- Past-day composites now lag FRED inputs by DATE, anchored on the S&P 500 trading calendar (`_cut_fred()`), instead of by rows. Row-lagging monthly UNRATE by n rows lagged it n months: the 22-day trail's oldest Macro read was scoring Sahm off Jan 2025 unemployment (0.30pp) instead of Nov 2026 (0.00pp), understating that day's composite by ~2.3 pts. Daily DGS2/OAS also lagged one observation too far (FRED prints a day behind prices). Measured on Dec 11 data: headline 3-day average moves +0.01 (negligible — Sahm reads 0.00 either way at n=1,2); the trail's older points correct upward.
- Dead weight deleted: `src/commentary.py` (byte-identical duplicate of `commentary_v2.py`, imported nowhere; local-only file), and the hidden revenue-columns feature — `SHOW_REVENUE_COLUMNS` flag, `load_revenues` loader, and `src/fmp.py` with its API-key path (FMP free tier verified unviable Oct 2) — removed from app, repo tree, and push list. The bundled `data/options_history.csv` fallback (Oct 2026 copy) is kept but now labelled when served: the GEX history/put-call captions name which copy served (GitHub archive vs bundled local fallback) and its latest snapshot date, so the stale copy can never pass as current.
- `requirements.txt` gains upper bounds on every dependency (streamlit<2, plotly<8, yfinance<2, pandas<4, numpy<3, requests<3, curl-cffi<1, vaderSentiment<4) so a major release can't break the live app on a routine redeploy.
- Plotly modebar disabled via one shared `PLOTLY_CONFIG` on all 34 charts — the toolbar overlapped long chart titles; hover/zoom still work.
- Fragment fan-out caching: the pure score math (3× `build_components` + fear/rotation/snapshots) is cached on a content fingerprint of its inputs (`_computed_score_bundle` keyed by `_score_key`), so one data vintage costs one computation across all fragment ticks instead of one per fragment per tick. `composite_history`'s `data_key` is now the same content fingerprint instead of the load timestamp, so a refetch of identical bars no longer recomputes the 22-day trail. ↻ Refresh still clears every cache. Same numbers, same refresh semantics.

## 2026-12-12 — Price feed bounded; failures no longer cached; honest bar dating

- The main price feed was the last unbounded Yahoo path: a bare `yf.download()` per ticker, ~38 sequential calls in `load_data()`, so a tarpitted Yahoo response could hang the whole page the way it once hung the GEX and Fed Watch tabs. `src/data.py` is now `src/data_v2.py` (rename forces a fresh import on Streamlit Cloud; old path deleted from the repo tree in this push): yfinance through a 15s-timeout session first, Yahoo's chart API with Chrome impersonation as second transport when the first fails or returns empty (verified Dec 12 while yfinance was 429ing this VM — chart API answered in ~0.5s/ticker), per-ticker fetches in parallel under one 75s overall deadline in `load_data()`.
- Failures are no longer cached. A price bundle with any empty frame raises `_PartialLoadError` carrying the partial bundle — rendered with the warning banner and neutral sleeves, but `st.cache_data` never caches exceptions, so the next retry can succeed instead of the gap being pinned for the 900s TTL. Same raise-don't-cache conversion for `load_news`, `load_calendar`, `load_earnings`, `load_vix_futures`, `load_credit_5y`, and `load_score_fred` (a transient FRED failure previously neutralled Macro/Credit inputs for the whole 6h TTL; the partial series now ride the exception and retry in minutes). Shared-state failures are negative-cached for 120s so the 10 fragment ticks don't each refetch a dead feed; ↻ Refresh clears that too.
- GEX cache TTL 1h → 15 min, matching the ≤15-min freshness rule; captions updated ("cached up to 15 min"). The archive fallback already covers Yahoo 429s.
- Honest dating: the header/Overview/Indices/Volatility/Sector stamps now read "Daily bars through <latest bar date> · fetched <time> ET" instead of stamping fetch time as "Data as of … live feeds" — weekend bars no longer wear today's date. Economic Calendar and Earnings captions show the actual fetch time carried in the cached payload instead of the render time.
- Verified: failure-cache simulation against the real loader code (partial raises and refetches, healed success caches, negative-cache window honoured, FRED partial carries successes), `fetch_all` deadline simulation (20 slow tickers, 2s deadline, returned in 2.0s), live chart-API fallback while yfinance 429'd, AppTest clean.

## 2026-12-12 — Catalyst countdowns agree after 7 PM ET (Toronto date everywhere)

- Live verification caught the sidebar and Overview briefing disagreeing on the same event: sidebar "PCE (Nov) Wed Dec 23 · in 11d" vs briefing "Next catalyst: PCE (Nov) — Wed Dec 23 (in 10d)" on Sat Dec 12 evening. Root cause: the sidebar computed from the America/Toronto date, while `load_dashboard_state()` stamped `"today": date.today()` — the Streamlit Cloud server's UTC date, already Dec 13 after 7 PM EST.
- One shared basis now: `_toronto_today()` feeds the sidebar, the dashboard state's `today` (briefing countdown, schedule-expiry warnings, prior-record lookup, Earnings today split), the regime-history percentile windows, and the Fed-rates lookback start; `_countdown_label()` renders both catalyst surfaces. No `date.today()` remains in app.py.
- Verified by simulation: Dec 12 19:46 ET and Dec 13 00:01 UTC both read PCE "in 11d" on sidebar and briefing; the count drops to 10d only after Toronto midnight. AppTest clean.

## 2026-12-12 — Catalyst schedules extended through 2027, with a loud expiry guard

- The sidebar catalyst lists were about to expire: CPI ended Dec 10, 2026 and payrolls Dec 4 (both past), PCE Dec 23 — after Dec 23 the sidebar and Overview "Next catalyst" would have silently shown FOMC only. CPI, payrolls (Employment Situation) and PCE (Personal Income and Outlays) lists now run through Dec 2027, verified Dec 12, 2026 against the official BLS schedules (bls.gov/schedule/news_release/cpi.htm and empsit.htm) and BEA schedule (bea.gov/news/schedule/next-year), cross-checked against the OMB Principal Federal Economic Indicators schedule for 2027. December 2026 CPI lands Jan 13, 2027; December payrolls Jan 8; December PCE Jan 28.
- Expiry is now loud instead of silent: `_catalyst_schedule_warnings()` checks every list (CPI, payrolls, PCE, FOMC) and, once a schedule has no dates left or runs out within 60 days, shows a ⚠️ caption in the sidebar and under the Overview briefing naming the schedule end date. First trigger on current lists: FOMC (ends Nov 17, 2027) warns from mid-Sep 2027.
- Chart event markers had the same expiry: `src/events.py` FOMC/CPI verticals stopped after Dec 2026. CPI markers now run through Dec 10, 2027, and 2027+ FOMC decisions are derived from `fedwatch_v3.MEETINGS` (one maintained list instead of two; historical 2022-2026 starts kept for chart history, deduplicated). Module renamed to `src/events_v2.py` so Streamlit Cloud picks up the fresh module; old path deleted from the repo tree in this push.
- Verified: simulated Dec 24, 2026 shows January 2027 payrolls/CPI/FOMC/PCE (not FOMC-only); a simulated Jan 2028 date triggers all four guard captions; AppTest clean. Sidebar today: PCE (Nov) Wed Dec 23, payrolls (Dec) Fri Jan 8, CPI (Dec) Wed Jan 13, FOMC Wed Jan 27.

## 2026-12-10 — γflip is the level the regime actually turns positive (and the chart stops stretching)

- The γflip was the first negative-to-positive crossing of the running total from the bottom of the whole chain, which picked up tail noise: NVDA read a flip at $80 (37% below spot, a ~$7k wobble against a -$52M total) and the Portfolio Lab chart drew that line at 80, stretching its axis down to 80 and leaving the bottom half empty. The flip is now the level above which the running total stays positive — the last strike where it is still negative; a crossing that flips straight back is tail noise, not a regime change, and when the total is negative there is no flip at all (dealers short gamma at every strike). Same rule now in the Portfolio Lab tab and the history builder, so the live γflip metric and the history series agree.
- Chart lines (flip, walls) are only drawn inside the ±8% window the chart shows, so a marker outside it can't stretch the axis and shrink the bars. The γflip metric reads "—" when there is no flip, and the Positioning sleeve drops the flip-distance component then (net-GEX sign alone), which is the honest read when dealers are short gamma everywhere.
- `src/gex.py` renamed to `src/gex_v2.py` (same stale-module pattern as fedwatch and iv_history) so Streamlit Cloud picks up the fresh module; imports in app.py and scripts/daily_snapshot.py updated, old path deleted from the repo tree in this push.
- Verified locally on the Dec 10 archive snapshot: SPY total -$822M, QQQ -$441M, IWM -$376M — all one-signed negative, so no flip on any of the three; the charts draw no flip line and the bars fill the window. Note for the evening snapshot: the Positioning sleeve will read lower than it did on the old noise flips (flip distance no longer flatters it), because there is genuinely no level above which dealers turn long gamma today.
- The Fed raised the target range 25bp to 4.00-4.25% on a unanimous 12-0 vote (federalreserve.gov statement, 14:00 ET). December SEP published: median year-end dot 4.6% (exact 4.625%), up from 4.1% in September. `TARGET_RANGE` now (4.00, 4.25); `LAST_DECISION` Dec 9, 2026, +25bp, unanimous, "second hike of 2026", December SEP dot 4.6%. Glossary target-range line updated to match.
- Post-decision futures (15:01 ET): Jan 27 91% for another +25bp hike, Mar 17 87% hold.
- 15:19 ET: the first push (commit d1d6c6c6) was verified on GitHub main but the live app still served the old decision line 16 minutes later, with fresh data flowing — the known Streamlit Cloud stale-`src/*` gotcha, same as 03:03 ET today. Fix applied as before: renamed `src/fedwatch_v2.py` to `src/fedwatch_v3.py` and `src/glossary.py` to `src/glossary_v2.py` (imports in app.py and scripts/daily_snapshot.py updated, old paths deleted from the repo tree in this push) to force a fresh import.

## 2026-12-09 — Fed Watch now shows the next 3 decisions, with the full 2027 schedule
- Louis asked for the upcoming 3 decision charts (the tab originally showed the next three, but the schedule list stopped at Jan 27, 2027). `MEETINGS` now carries the full 2027 schedule and both `fedwatch()` and `fedwatch_history()` take the next 3 decisions (`N_UPCOMING = 3`), so the window rolls forward on its own — today: Dec 9, Jan 27, Mar 17; after today: Jan 27, Mar 17, Apr 28.
- 2027 dates per the Fed's revised tentative schedule (Nov 12, 2026): Jan 27, Mar 17, Apr 28, Jun 9, Jul 28, Sep 15, Nov 17. The Oct 26-27 meeting is a monetary-policy strategy session with no rate decision, so it is deliberately absent; there is no December 2027 meeting. Verified locally: Dec 9 +24bp (97% +25bp), Jan 27 +20bp (80%), Mar 17 +14bp (55%), histories for all three, 84 rows each.

## 2026-12-09 — Fed Watch charts back on decision day (Dec 9 meeting was dropping out at midnight)
- On the morning of a decision day the Fed Watch tab lost the meeting entirely: `fedwatch()` skipped any meeting with `decision <= today`, so on Dec 9 the Dec 9 meeting vanished, the "Next FOMC decision" tile jumped to Jan 27, and Jan 27 stripped against the pre-decision rate and read as a 94% chance of a 175bp hike. The live tab confirmed at 02:50 ET: one meeting section only, Jan 27 at +175bp 94% / +150bp 6%, no history chart, no fallback banner (the live fetch "succeeded" with the broken result, so the good Dec 8 snapshot was never used).
- Meetings now stay listed on their decision day (`decision < today` drops them only once the day has passed — the decision lands at 14:00 ET). Verified locally: Dec 9 back at +24bp, 97% for +25bp; Jan 27 back to +23bp, 93% for +25bp.
- Same-day fix for the history charts: `fedwatch_history()` had yfinance only, no second transport, so a Yahoo 429 silently dropped every 90-day history chart (live tab showed none). It now uses a shared `_fetch_zq_history()` helper with the chart API (chrome impersonation) as fallback, and keeps the decision-day meeting in its list too. Verified locally via the fallback path: both meetings, 84 rows each.
- 03:03 ET: the first push (commit 00cc2bab) was verified on GitHub main but the live app still served the old code 11 minutes later, with fresh data flowing through it (Jan 27 moved 94% to 82%) — the known Streamlit Cloud stale-`src/*` gotcha. Fix applied as before: renamed `src/fedwatch.py` to `src/fedwatch_v2.py` (imports in app.py and scripts/daily_snapshot.py updated, old path deleted from the repo tree in this push) to force a fresh import.
- Note: TARGET_RANGE / LAST_DECISION still show the pre-Dec-9 values (Sep 16 +25bp, 3.75-4.00%) — they need updating after the 14:00 ET decision today if the Fed moves.

## 2026-12-04 — Fed Watch charts no longer hang blank on a bad Yahoo day (mobile)
- On a phone the Fed Watch tab showed its header and then nothing — no metrics, no charts, no warning — for minutes: `_fetch_zq` called bare `yf.Ticker(...).history()` with no timeout, so a tarpitted Yahoo request hung the tab (and the main script's fed sleeve) indefinitely. Reproduced locally in a phone-sized viewport: no Fed Watch chart after 3+ minutes. The GEX tab had the same failure mode fixed Nov 20 (bounded Yahoo session + deadline); Fed Watch never got it.
- `src/fedwatch.py` now uses the same bounded pattern: a 15s-per-request timeout session for the ZQ fetches (live and history) and a 60s deadline on `fedwatch()` itself, so a bad Yahoo day fails fast instead of hanging. It also tries Yahoo's chart API with chrome impersonation as a second transport when yfinance's session is the one being rate-limited (429) — verified live Dec 4 while yfinance was 429ing: Dec 9 meeting +24.3bp (97% hike 25bp), Jan 27 +20.1bp (80% hike).
- Durable fallback, mirroring the GEX archive: the tab now loads through `load_fedwatch_with_fallback()` — live ZQ first, else the last good snapshot in `data/fedwatch_last.json`, labelled with its time. `scripts/daily_snapshot.py` writes that file every evening the snapshot runs, and the file is now in the push list. Verified locally (AppTest, live fetch forced to fail): both probability charts render from the snapshot with the notice shown.
- Same hardening for the GEX history chart: `load_gex_history()` read the GitHub raw CSV via `pd.read_csv` on a URL, which has no timeout — it now fetches with a 15s timeout first.

## 2026-12-03 — GEX by-strike bars grouped into strike buckets (readability)
- SPY showed ~118 hairline bars ($1 strikes across ±8% of spot), each a few pixels wide and hard to read. `gex_chart()` in `src/gex.py` now groups strikes into buckets for display only — $5 for SPY/QQQ, $2 for IWM — giving ~22–24 wide bars per chart, with hover showing the strike range and value and the x-axis labelled with the bucket width.
- Walls, γflip and totals are untouched: they are still computed on the $1 strikes in `_aggregate`; only the display is binned. Verified on the Dec 2 archive snapshot: SPY 118 → 24 bars, QQQ 107 → 22, IWM 53 → 23, binned sums exactly equal the window sums, spot/wall/flip lines intact. The CSV download still carries the $1 strikes.
- Follow-up the same day: the spot / put-wall / call-wall labels printed on top of each other (SPY Dec 2: spot 739, put wall 738, call wall 739). The four line labels are now staggered down from the top in 20px steps (Spot, Put wall, Call wall, γflip) with a light backing so they read over the bars. Verified locally on all three tickers: four distinct label positions, bars unchanged. Live-verified Dec 3 11:45 ET: all four labels separated and legible.
- Second follow-up the same day: the white backing was still hard to see, so each label now carries its own line's colour as a solid background, with the text in whichever of black/white contrasts best against it (spot blue -> white 4.8:1, put green -> black 10.0:1, call red -> black 5.5:1, flip yellow -> black 12.6:1). Verified locally on SPY: four coloured backings, max-contrast text, bars unchanged. Live-verified Dec 3 11:52 ET: all four labels readable, no overlap.
- Third follow-up the same day (fresher archive): the GEX tab's archive fallback was cached for 1h (`load_gex_archive` ttl=3600), so the app kept showing the Dec 2 snapshot after the archive refreshed hourly — the TTL is now 900s, matching Portfolio Lab. Archive labels also dropped "close": intraday snapshots are not closes, so the banner now reads "archive snapshot (as of <date>)". The options-history fallback caption keeps "close" — those rows are recorded after the close.

## 2026-12-01 — Briefing deltas now read the frozen daily snapshot (Sectors +18.9 vs +19.1)
- The Overview briefing's "Biggest sleeve mover" and the day-over-day caption recomputed yesterday from live price frames, while "What changed" read the frozen 17:30 snapshot in `data/history.json` — so Sectors read +18.9 in one place and +19.1 in the other (Nov 30: frozen 28.27 vs 9.14 = +19.13).
- `_tab_overview` now resolves the prior-day sleeves from the latest history record when one exists (the same record "What changed" uses), falling back to the recomputed prior only when no snapshot exists yet. Verified on the Nov 30 data: briefing and "What changed" agree on all five price sleeves (Sectors +19.1). The headline 3-day average is unchanged (still recomputed past components, by design).

## 2026-11-27 — `use_container_width` migrated to `width="stretch"` (deprecated in Streamlit 1.64)
- All 45 `use_container_width=True` call sites in `app.py` (Plotly charts, dataframes, the Refresh button) now use `width="stretch"` — the documented replacement. Behaviour is unchanged: charts and tables were already full-width, and the button keeps stretching (buttons default to `width="content"`, so the explicit value matters there).
- `requirements.txt` floor raised to `streamlit>=1.47`, the version that introduced the `width` parameter. Verified locally with AppTest: no exceptions, app renders.

## 2026-11-25 — Positioning sleeve now uses the archive GEX fallback
- The "What drives the score" table's Positioning row always read "GEX unavailable" and scored a neutral 50: the composite loaded SPY GEX from the live chain only (`load_gex`), and Yahoo 429s Streamlit Cloud's shared IPs most days while CBOE is Cloudflare-blocked, so the loader raised and the sleeve degraded. The GEX tab already had the archive fallback; the composite didn't.
- `load_dashboard_state()` now falls back to `load_gex_archive("SPY")` when the live chain fails, and `positioning_score()` labels archive data in the detail (e.g. "+24.2% vs γflip; net GEX $-186M/pt (archive 2026-11-24)"). `scripts/daily_snapshot.py` got the same fallback, so the 17:30 snapshot's GEX fields and Positioning sleeve carry real dealer gamma instead of nulls/50. Verified locally: live fails (Yahoo 429 + CBOE 403), archive loads (as of Nov 24), Positioning scores 74.0.

## 2026-11-23 — GEX charts render from the daily archive when live chains fail
- Yahoo rate-limits Streamlit Cloud's shared IPs (HTTP 429) and CBOE is Cloudflare-blocked, so the live SPY/QQQ/IWM profiles stopped loading: SPY fell back to archive metrics only (no chart) and QQQ/IWM showed "GEX unavailable".
- `src/gex.py` gained `gex_from_archive()` — per-strike GEX from the asset-mix repo's `data/latest_gex_chains.csv` (same [gex-v5] aggregation, verified bit-identical against the Nov 20 history row: net −$3,461M/pt, γflip 480) — and the GEX tab now renders the full bar chart + metrics from the latest snapshot when the live chain fails, labelled with its snapshot date. The archive now covers QQQ and IWM too, so all three profiles have fallback coverage. Verified locally (AppTest, live fetch forced to fail): SPY +$201M/pt, QQQ +$102M/pt, IWM −$61M/pt, all as of Nov 23.

## 2026-11-20 — GEX profiles switched to Yahoo Finance (CBOE blocked)
- CBOE moved its delayed-quotes API to cdn-api.cboe.com behind Cloudflare bot protection: every server-side fetch now gets a 403, so the SPY/QQQ/IWM GEX profiles (and the Earnings tab's implied-move straddle, which shared the feed) stopped loading.
- `src/gex.py` now tries Yahoo Finance option chains first (model Black-Scholes gamma from each contract's IV, r = 4%, q = 0) with CBOE as fallback; `src/earnings_iv.py` shares the same Yahoo chain fetcher. GEX values, walls and γflip are computed exactly as before ([gex-v5]).
- The daily archive fetcher switched to the same Yahoo-first order, so the GEX history and put/call panels keep accruing.
- The Yahoo chain fetcher is now bounded instead of retrying blindly: each attempt has a 45s deadline and every request a 15s timeout, with one retry only when the first attempt failed fast. The first retry design (3 attempts, 5s/10s sleeps, no timeout) hung the whole GEX tab for 6+ minutes at midday when Yahoo tarpitted instead of failing fast. The three live profiles now load concurrently, and when the live SPY chain is down the tab shows the latest daily archive snapshot (net GEX, walls, γflip, as-of date) instead of a blank warning.

## 2026-11-19 — GEX tab fix: CBOE alternate-root symbols (B1SPY)
- The SPY GEX panel broke when CBOE started returning alternate-root
  listings (`B1SPY...` next to `SPY...`, same expiry/strike/type) in the
  delayed-quotes feed: the symbol parser read fields at fixed positions
  and died with `int('0P00720000')`, taking down the live SPY/QQQ/IWM
  panels (and the 17:30 snapshot's GEX read, which shares the code).
- `src/gex.py` now parses symbols anchored on the tail (YYMMDD + C/P +
  8-digit strike), skips malformed symbols instead of raising, and
  dedupes alternate-root rows by keeping the most liquid contract per
  (expiry, strike, side) — the same handling Portfolio Lab's
  `option_chains.py` already uses. The B1 rows carry ~zero OI and
  stale-looking quotes; excluding them moves net GEX by ~$0.00M.
- Verified locally: SPY net −$1,189M/pt (spot 729.99, expiries
  2026-11-19/20/23), QQQ −$85M, IWM −$1,487M.

## 2026-11-11 — Timed auto-refresh: data panels re-run every 5 minutes
- All 10 tabs are now `st.fragment(run_every=300)` panels: they re-render
  on a 5-minute timer with no full page reload and no manual ↻ Refresh.
  The interval is deliberately shorter than the shortest live-feed TTL
  (15 min for Yahoo prices) so fresh data shows within ~5 min of a cache
  expiring; a fragment tick is a cheap cache-hit re-render, not a new
  fetch. The sidebar, header and manual ↻ Refresh button are unchanged —
  the button still clears every cache and does a full rerun.
- Cache correctness (the point of the change — a timer that re-renders
  stale numbers would be worse than none): every fragment that reads
  shared state re-loads it via a new `load_dashboard_state()` helper
  (the individual loaders are still `@st.cache_data`, so a tick is
  cheap), and the two caches that used to serve pre-change reads now
  bust on content change: `load_history()` is keyed on the
  `data/history.json` mtime, so a snapshot written by the 17:30 cron
  shows on the very next tick instead of waiting out its 1-hour TTL,
  and `composite_history()` is keyed on a fingerprint of the price
  inputs (load time + latest S&P 500 / VIX closes). Verified by test:
  with the latest record's composite changed 35.33 → 42.4 in
  `data/history.json`, a fragment-only rerun showed "vs 42.4" and the
  old "vs 35.3" was gone; manual refresh kept the new value.
- Tabs that call only their own cached loaders (Economic Calendar, GEX,
  Fed Watch) reload through those loaders and skip the shared-state
  helper. No new files; no Streamlit version change (`requirements.txt`
  already pins `streamlit>=1.38`, installed 1.64.0 — fragments need
  >= 1.37).

## 2026-10-30 — Put/call panel (SPY open interest)
- New "Put/call — SPY open interest" section on the GEX tab: total put OI
  ÷ total call OI across the full SPY chain, from the daily options
  archive, with the trailing median as the reference line. Latest 2.14
  against a 2.18 median — put hedging lighter than usual. Read against
  its own range, not a 1.0 line: SPY puts run structurally heavy for
  hedging (series range 2.11–2.32 since Oct 10).
- The ratio is computed by the archive builder
  (`scripts/build_options_history.py` in the asset-mix repo) as new
  `put_oi` / `call_oi` / `pc_oi` columns, so it refreshes with the daily
  archive run; the local `data/options_history.csv` fallback copy is
  synced to the same build (it was stale at Oct 9, with no SPY rows).

## 2026-10-22 — History store, What-changed panel, regime history, earnings scorecard, NFCI, one 10Y everywhere, alerts, mobile pass
- New daily history store (`data/history.json`, logic in `src/history.py`): one record per trading day — composite, all 8 sleeves, News Risk gauge, SPY close and SPY γflip/net GEX. Seeded with the v2 backtest (daily 2015 – Sep 29, 2026; Positioning/News neutral 50 in the seed — no live history exists for those days). A VM job (`scripts/daily_snapshot.py`, weekdays after the close) appends live snapshots and pushes the file; the app only reads it.
- Overview — new "What changed" panel: today's sleeve scores vs the latest history record for all 8 sleeves, the composite delta, and the top 3 drivers of the move.
- Overview — new "Regime history & extremes log" (expander): today's composite percentile vs the trailing 1Y and 5Y, a 5-year composite chart with the 70/30 bands, and a table of extreme days (≥70 / ≤30) with the S&P's subsequent 20-trading-day return (pending where 20 sessions haven't elapsed).
- Overview layout: the Market snapshot metric row now sits directly under the gauge panels (mobile-first order), and a narrow-screen CSS block stacks all columns full-width on phones.
- Earnings — new implied-move scorecard for the chain names (NVDA, AMD, MU, AAPL, META, GOOG): upcoming prints show the options-implied move (ATM straddle ÷ spot, first expiry bracketing the print, live CBOE delayed chain; `src/earnings_iv.py`); past prints show implied vs the actual close-to-close reaction move. Implied moves are captured before the print by the daily snapshot — never backfilled; META's Oct 21, 2026 implied (±7.2%) was reconstructed from the Oct 20 chain archive.
- News Risk — new daily-trend section (30-day chart of the gauge from the history store; accrues from Oct 22, 2026 — a live headline gauge has no backfill) plus recurring-theme counts across today's headlines (tariffs, Fed/rates, inflation, yields, oil, AI/chips, earnings, geopolitics).
- Macro — new Chicago Fed NFCI section: latest weekly value with as-of date and a 5-year chart (above 0 = tighter-than-average financial conditions).
- Consistency: the displayed 10Y is now FRED DGS10 (official close) everywhere — Overview tiles, Fed Watch and Macro read the same shared value; the Overview chart and commentary that use Yahoo ^TNX are labelled "intraday". (The composite's Macro sleeve still pairs ^TNX with FRED DGS2 internally — methodology unchanged.) Every tab now carries a small "as of" stamp for its data.
- Alerts (evaluated by the daily snapshot job, messaged only when one fires): composite ≥ 70 or ≤ 30; News Risk ≥ 80; SPY crossing its γflip vs the prior record.

## 2026-10-15 — News Risk: analyst price-target headlines now scored by verb
- Price-target headlines are now verb-aware: raises/lifts/hikes/boosts → relief (−0.4), cuts/slashes/lowers/trims/downgrades → risk (+0.6), bare mentions stay neutral (0.0). Previously these headlines scored neutral regardless of direction.

## 2026-10-14 — CPI verdicts: hotter = red, cooler = green
- Economic calendar: inflation releases (CPI, Core CPI, PPI, PCE) now show red when the actual beats forecast and green when it comes in below. Previously the feed's currency framing ("higher = positive for the USD") overrode the app's own lower-is-better rule, so this morning's hot core CPI (0.3% vs 0.2%) wrongly showed green. Module renamed `src/econ_calendar_v2.py` → `src/econ_calendar_v3.py` to force a fresh import on Cloud.

## 2026-10-10 — Briefing card, sleeve attribution, Sahm module, GEX history, event markers, glossaries, CSV exports
- New "Today's briefing" card at the top of Overview: regime + gauge reading,
  biggest single-sleeve day-over-day mover, and the next catalyst with countdown.
- New sleeve-attribution chart under the composite gauge: per-sleeve point
  contribution vs the neutral-50 baseline (green adds, red drags), plus a
  day-over-day sleeve-change line for price-based sleeves (Positioning, News
  and Macro use today-only inputs and are excluded). Logic in new
  `src/sentiment_attrib.py`.
- Sahm rule moved into a new `src/sahm.py` module (same math; the Macro tab's
  metric card and labor read are unchanged).
- New GEX history section: trailing SPY net GEX and γflip distance read from
  `data/options_history.csv`; shows a friendly "collecting" note until the
  daily archive has data.
- Event markers on the 5-year Fed funds chart and the composite sparkline:
  gray dashed = FOMC decisions, light dotted = CPI releases (`src/events.py`).
- "What am I looking at?" glossary expanders on all 10 tabs (`src/glossary.py`).
- CSV downloads: composite history (Overview), 5-year Fed funds series
  (Fed Watch), GEX-by-strike per ETF (GEX tab).

## 2026-10-08 — Fed Watch: trailing 5-year rate chart
- New chart at the bottom of the Fed Watch tab: trailing 5 years of the
  federal funds rate — FOMC target range as a shaded band with the daily
  effective rate overlaid. Data from FRED (DFEDTARU, DFEDTARL, DFF).

## 2026-10-05 — GEX: zero-gamma renamed to γflip
- The zero-gamma line (chart annotation, metric, read line, positioning
  note) is now labeled "γflip", matching Portfolio Lab's Options Analytics.

## 2026-10-02 — Earnings: revenue columns hidden
- The revenue columns are hidden, and will be displayed once a viable free
  source is available.
## 2026-10-02 — Earnings: revenue data via FMP
- Both earnings tables now carry revenue: reported shows "Rev actual" vs
  "Rev est." with the actual highlighted 🟢 green / 🔴 red on beats/misses
  (same convention as EPS); upcoming shows "Rev est.". Data comes from
  Financial Modeling Prep's free tier (one call per refresh covers the whole
  date range; 250 calls/day). Needs an `FMP_API_KEY` Streamlit secret —
  until it's set the tables render exactly as before.
## 2026-10-02 — Earnings: reported actuals + yesterday
- The Earnings tab now covers yesterday through the next 7 days. A new
  "Reported yesterday" section shows EPS actual vs estimate with the
  surprise %, highlighted 🟢 green when the actual beats and 🔴 red on
  misses (same convention as the economic calendar's actuals). The dead "Revenue est."
  column is gone — a 13-day scan of the Nasdaq feed found zero rows
  carrying a revenue forecast.

## 2026-10-01 — Risk-Off Rotation switched to Tasty formula
- Replaced the in-house 1-month rotation gauge with the TastyDayTraders
  market-intel formula (v0.5.6), reverse-engineered from their published
  in-page source and independently verified (recomputed their live 38
  exactly). Score = 50 + 20 × (safe-basket avg − growth-basket avg) on
  today's day-% change only: growth = QQQ/XLK/SMH/IWM, safe =
  DIA/XLV/XLP/XLU/XLE/GLD/IEF/SHY/UUP. Label bands: ≥65 RISK-OFF, ≥55
  leaning risk-off, 45–55 neutral, ≤45 leaning risk-on, ≤35 RISK-ON.
  The old gauge (21-day XLK+XLY vs XLU+XLP+TLT, ±6pp band) pinned at 0
  for weeks; the new one is a daily pulse. Caption now reads the day move.

## 2026-10-01 — Reporting periods on calendar + catalysts
- Economic calendar events now show the reference period in brackets —
  e.g. "CPI (Sep)", "GDP (Q3)" — derived from each indicator's standard
  reporting lag (the Nasdaq feed doesn't carry it). Monthly releases report
  the prior month, several Census reports (construction spending, factory
  orders, full trade balance, business inventories, wholesale trade) two
  months back, quarterly releases the prior quarter, current-month surveys
  the release month, and weekly labour data the reference week. Verified
  against this week's actual releases (e.g. the Oct 1 construction spending
  and Oct 2 factory orders both cover August). Events with no numeric
  figure (speeches, auctions, weekly energy stats) get no label.
- Sidebar "Upcoming catalysts" now shows the reference month too:
  CPI (Sep), PCE (Sep), Non-farm payrolls (Sep).

## 2026-10-01 — News Risk: revert to top-10 gauge
- Reverted the Tasty-style weighted top-3 gauge after Louis found the
  100/Severe reading didn't reflect reality: three high-risk headlines
  pinned the gauge at maximum under the 0.55/0.30/0.15 weighting, while the
  broader top-10 average read the same news flow at a saner level. The
  top-10 average is back as the gauge aggregation; the v3 verb-aware yield
  classifier is unchanged.

## 2026-10-01 — News Risk: top-3 weighted gauge (Tasty-style)
- The Headline Risk gauge now concentrates on the 3 riskiest headlines with
  TastyDayTraders' weighting — 0.55 × riskiest + 0.30 × 2nd + 0.15 × 3rd,
  rounded and capped at 100 — replacing the top-10 average. Only their
  aggregation was adopted: their per-event scoring is built for an
  official-posts-only feed (White House/Fed/SEC, manually curated, no time
  decay) and doesn't map onto 30 automated general headlines.
- The 20-point severity bands are unchanged (their bands are calibrated to
  official-post event scores, not headline scores). With fewer than 3
  headlines the weights renormalize so a single headline reads at face value.
- Expect a jumpier gauge than before — top-3 of 30 daily headlines is
  noisier than Tasty's top-3 of a few official posts. That concentration is
  the point: the market-moving stories drive the number.

## 2026-10-01 — News Risk: yield-aware + top-10 gauge
- "Yield" is now verb-aware like "deal"/"tariff": "yields surge/climb" scores
  as risk (+0.8), "yields ease/fall" as relief (-0.4). Previously the engine
  only knew the rigid phrase "yields surge", so "surging Treasury yields" and
  "yields climb to a 24-year high" scored low even as the 10Y hit 5.33%.
- The Headline Risk gauge now averages the 10 riskiest headlines instead of
  all 30: most feed items are filler, and the all-headline average
  structurally capped the gauge on news-sensitive days.
- Drive-by fix: a verb consumed by the verb-aware branch (e.g. "ease") is no
  longer re-counted as a negator, so "yields ease" stays bullish instead of
  flipping back to mild risk. Same latent issue fixed for "tariffs eased".

## 2026-09-30 — Catalyst sidebar: release times
- Each upcoming catalyst now shows its release time: 8:30 AM ET for PCE,
  payrolls, and CPI (BLS/BEA release convention); 2:00 PM ET for the FOMC
  decision (statement; Chair press conference 2:30 PM).

## 2026-09-29 — PCE joins the catalyst sidebar
- The "Upcoming catalysts" panel now tracks PCE (Personal Income and Outlays)
  alongside payrolls, CPI, and the FOMC decision — the Fed's 2% target is
  defined in PCE terms, so it has the better claim than a single inflation
  gauge.

## 2026-09-29 — Composite sentiment: backtested, restructured
- Backtested the composite daily over 2015–2026 (2,952 trading days): median
  58.7, std 13.1. The score printed below 30 at the Mar 2020, Dec 2018, and
  Aug 2024 panics, so Extreme Fear is now <30 (was <25). Honest finding: no
  component predicts forward returns — the composite describes the current
  regime, and is contrarian at extremes (sub-25 readings averaged +2.2% over
  the next 20 sessions).
- Positioning is now genuine dealer positioning from the GEX tab (SPY
  zero-gamma distance + net GEX sign). The old version was a VIX/rotation
  remix that correlated 0.79 with Momentum and double-counted Volatility
  and Sectors.
- News Risk is now an 8th composite sleeve (5%, taken from Momentum's old
  15% — Momentum correlated 0.77 with Trend). Macro adds a Fed stance sleeve
  (nearest-FOMC cut vs hike odds).
- Volatility spike penalty is now continuous (+10%/5d → 0, +50%/5d → −20)
  instead of a −15 cliff at +20%. Credit percentiles use a matched 3y window
  (OAS history is truncated). Sector z-score has a 1pp vol floor so calm
  markets can't pin it at 0/100 on noise.
- Overview adds a past-month composite sparkline under the gauge.

## 2026-09-29 — Economic calendar: actuals with green/red highlights
- The calendar now runs on Nasdaq's economic calendar feed (no key), showing an
  Actual column next to Forecast and Previous for every event.
- Released events stay on the calendar for the whole week instead of
  disappearing once transpired (window is now Monday → today+7 days).
- Actuals are highlighted green when better than forecast (or previous, when no
  forecast is published) and red when worse. The favourable direction is parsed
  from Nasdaq's own "higher/lower than expected" read, with a keyword fallback
  (e.g. lower unemployment / lower inflation = favourable).
- Impact is now tiered by keyword (High/Medium/Low) since Nasdaq doesn't
  publish impact ratings.

## 2026-09-28 — Sidebar catalyst countdown
- The sidebar now shows an "Upcoming catalysts" panel: countdowns to the next
  FOMC decision, CPI, and non-farm payrolls (BLS dates verified; FOMC mirrors
  the Fed Watch schedule), with the Changelog link pinned at the bottom.

## 2026-09-28 — Market status caption
- The subtitle under the dashboard title now shows live NYSE session status
  (🟢 Market open · 🟡 Pre-market / After-hours · 🔴 Market closed), with
  regular, early-close, weekend, and holiday hours handled.

## 2026-09-28 — Navigation reverted to tabs
- Rolled back the sidebar-menu experiment (and the synced top tab bar): the app
  is tab-based again, exactly as before, with the Changelog link under the title.

## 2026-09-28 — Streamlined calendar filters
- The six per-column filter widgets are now one search box (matches date, time,
  event, forecast, previous) plus an Impact selector, in a single row.

## 2026-09-28 — Keep-alive ping
- `.github/workflows/keep_alive.yml`: pings the app every 2 days at 5am ET so Streamlit Community Cloud never sleeps it (7-day inactivity threshold).

## 2026-09-28 — Economic calendar filters
- Every column now has a filter: Date / Time / Impact multiselects plus Event / Forecast / Previous text search, with a "Showing X of N events" count.

## 2026-09-28 — View counter removed
- The footer view counter is gone (per Louis's call): fixed footer bar, `src/views.py`, and `data/view_count.txt` all removed. The Upstash setup is no longer needed.
- Changelog moved to a native `st.page_link` under the dashboard title (visible on every tab) — this also fixes the old raw `/changelog` href, which never routed on Streamlit Cloud. The changelog page got a matching native "← Back to dashboard" link.

## 2026-09-28 — Cumulative view counter (Upstash Redis)
- The footer view counter no longer resets on redeploy: it now increments an atomic counter in Upstash Redis (free tier), falling back to the file counter only when Redis isn't configured.
- Setup needed: add `[upstash_redis]` rest_url + rest_token to Streamlit secrets (or env vars locally). Until then the footer keeps the previous ephemeral behavior.
- Note: counts from before this change are unrecoverable — the old file counter reset with every deploy, so the durable total starts fresh when Redis is connected.
- Seeded at 80 (Louis's best guess of total views to date) via `seed_views`: applied once with SETNX, never overwrites the live count.

## 2026-09-28 — News Risk engine v2 (negation/verb-aware + VADER)
- Headline classifier rebuilt: negation handling ("recession fears ease", "avoids default" no longer flag as risk), verb-aware nouns ("deal signed" bullish vs "deal collapses" high risk; bare "deal" neutral), net scoring across all keyword hits instead of first-match-wins, and Fed/CPI/payrolls treated as neutral context.
- VADER sentiment blended in (negative sentiment adds to risk) to catch what keywords miss. Tested 24 tricky headlines: 22/24 correct vs 12/24 for the old engine.

## 2026-09-27 — Sentiment score rebuilt (7 components)
- Score now blends seven components: Trend 20%, Momentum 15%, Volatility 15%, Credit 10% (new), Macro 15%, Sectors 15%, Positioning 10% (new).
- Headline is a 3-day moving average; the daily value shows in the detail table.
- New inputs: MOVE index (^MOVE, bond-market volatility), RSP equal-weight breadth, ICE BofA High-Yield OAS (FRED: BAMLH0A0HYM2).
- Volatility is percentile-based (VIX, VVIX, SKEW, MOVE, futures curve) with a 5-day spike penalty; macro uses continuous DXY distance-from-average and 10Y–2Y spread; sectors normalized by trailing volatility; positioning folds in the Fear Context and Risk-Off Rotation gauges.
- Any missing input falls back to neutral-50 instead of silently skewing the score.

## 2026-09-27 — Volatility tab rework
- Tab renamed from "Volatility & Macro" to "Volatility"; added VVIX, SKEW, VIX 9D and VIX 3M series with regime reads.
- New charts: VIX/VVIX/SKEW 1-year, VIX 9D/30D/3M term structure, CBOE VX futures curve (daily settlements), 30-day realized vs implied vol, HYG/LQD credit fear gauge.
- DXY chart moved to the Economy tab; Yahoo 10Y/5Y yield charts removed (yields live on Economy via FRED).

## 2026-09-26 — Reliability diagnostics
- One failed Yahoo ticker no longer kills the whole dashboard — failed tickers return empty and score neutral-50 with an "unavailable" label.
- FRED fetches retry 3× with backoff; `curl-cffi` added to requirements; dead code removed.

## 2026-09-25 — FRED integration + Economy tab
- New Economy tab: Fed funds, unemployment, CPI, PCE, jobless claims, payrolls, GDP, 2Y/10Y yields — metric cards, labor-market read, 5-year charts. Requires a free FRED API key.
- Yield curve chart (now vs 1-month-ago vs 1-year-ago) plus 10Y–2Y spread.

## 2026-09-25 — News Risk upgrades
- Headlines now merge Google News RSS with two CNBC feeds, deduped and sorted by recency; per-headline publish timestamps and a "fetched {time} ({age})" caption.
- Severity legend in 5 bands (0–20 Calm … 80–100 Severe); gauge colors fixed to match (green→red).

## 2026-09-25 — Economic calendar: rolling 7 days
- Calendar now shows the next 7 days (was: rest of the week); event times properly converted to ET.

## 2026-09-25 — GEX convention finalized
- Net GEX uses the standard convention (calls +, puts −; dealers long calls / short puts): (call OI × call γ − put OI × put γ) × 100 × spot.

## 2026-09-24 — App launch
- US market sentiment dashboard published: composite gauge with sleeve
  scores, Overview trend charts (VIX, DXY, US 10Y with 50-day averages),
  market snapshot, data-driven commentary with a major-risk callout, GEX
  tab (dealer gamma exposure by strike for SPY/QQQ/IWM with put/call walls
  and zero-gamma, from live CBOE delayed quotes), Fed Watch tab
  (futures-implied hike/cut probabilities with 90-day history per meeting),
  fear-context and risk-off-rotation gauges, cross-asset strip, earnings
  calendar, and a data refresh timestamp under the header.
