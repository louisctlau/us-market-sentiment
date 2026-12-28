"""US Market Sentiment Dashboard — SPX / Nasdaq / Russell breadth, VIX, USD,
yields, technicals, sector rotation, headline risk, economic calendar."""
from __future__ import annotations

import pandas as pd
import numpy as np
import plotly.graph_objects as go
import streamlit as st
import hashlib
import os
import time
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
from plotly.subplots import make_subplots

from src import commentary_v4 as C
from src import events_v4 as EV
from src import fedwatch_v5 as F
from src import fred as FR
from src import gex_v8 as G
from src import glossary_v2 as GL
from src import sahm as SH
from src import sentiment_v4 as S
from src import sentiment_attrib as SA
from src import earnings_iv_v6 as EIV
from src import history_v2 as H
from src.econ_calendar_v5 import CalendarPartialError, fetch_calendar
from src.data_v4 import (
    CROSS_ASSETS,
    DEFENSIVE_SECTORS,
    INDICES,
    OFFENSIVE_SECTORS,
    ROTATION_GROWTH,
    ROTATION_SAFE,
    SECTORS,
    VOL_EXTRA,
    VOL_MACRO,
    fetch_all,
    pct_change,
)
from src.earnings_v3 import EarningsPartialError, fetch_earnings
from src.news import fetch_headlines, risk_meter
from src.technicals import ordinal, rsi, sma, technical_snapshot
from src.vix_futures import fetch_vix_futures_curve

# NYSE full-day closures (weekends are handled separately). Extend yearly.
_NYSE_HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-04-02", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}
# 1:00 PM ET closes (day after Thanksgiving, Christmas Eve).
_NYSE_EARLY_CLOSE = {"2026-11-27", "2026-12-24", "2027-11-26"}
# Fail-closed coverage end (2026-12-28, audit item 15): past this
# date a 2028 holiday would read as a session day, so market
# status and the snapshot alarm say "unknown" instead of guessing.
_NYSE_CALENDAR_COVERAGE_END = date(2027, 12, 31)


def market_status(now=None):
    """NYSE session status for the dashboard caption."""
    et = ZoneInfo("America/Toronto")
    now = now or datetime.now(et)
    d = now.strftime("%Y-%m-%d")
    if now.date() > _NYSE_CALENDAR_COVERAGE_END:
        return ("🔴 Market status unknown — NYSE holiday calendar "
                "coverage ended Dec 31, 2027; extend _NYSE_HOLIDAYS "
                "in app.py")
    t = now.hour + now.minute / 60 + now.second / 3600
    if now.weekday() >= 5 or d in _NYSE_HOLIDAYS:
        return "🔴 Market closed"
    if d in _NYSE_EARLY_CLOSE:
        return ("🟢 Market open · early close 1:00 PM ET" if t < 13.0
                else "🔴 Market closed · early close 1:00 PM ET")
    if t < 4.0:
        return "🔴 Market closed"
    if t < 9.5:
        return "🟡 Pre-market · opens 9:30 AM ET"
    if t < 16.0:
        return "🟢 Market open · closes 4:00 PM ET"
    if t < 20.0:
        return "🟡 After-hours"
    return "🔴 Market closed"


st.set_page_config(page_title="US Market Sentiment", layout="wide")
# Sidebar nav is hidden: the app is tab-based, and the changelog page is
# reached via the link under the title.
st.markdown(
    "<style>"
    "[data-testid='stSidebarNav']{display:none;}"  # tab-based app; sidebar is the catalysts panel
    "[data-testid='stSidebarUserContent']{display:flex;flex-direction:column;}"
    ".sidebar-spacer{flex:1 1 auto;min-height:2rem;}"
    # Mobile pass: on phone-width screens every column row stacks full
    # width so the gauge and key metrics read top-to-bottom.
    "@media (max-width:768px){"
    "[data-testid='stHorizontalBlock']{flex-wrap:wrap;}"
    "[data-testid='column']{min-width:100%!important;flex:1 1 100%!important;}"
    "h1{font-size:1.55rem!important;}"
    "}"
    "</style>",
    unsafe_allow_html=True)
st.title("US Market Sentiment Dashboard")
st.markdown("<span style='color:#ff4b4b;font-size:0.85rem;'>"
           "Disclaimer: For educational and experimental purposes only. Not investment advice."
           "</span>", unsafe_allow_html=True)
st.caption(market_status())
st.page_link("pages/changelog.py", label="Changelog")

# ---- Sidebar: upcoming catalysts countdown ----
# CPI/payrolls verified Dec 12, 2026 at bls.gov/schedule/news_release/
# cpi.htm and empsit.htm; PCE (Personal Income and Outlays) at
# bea.gov/news/schedule/next-year; FOMC mirrors F.MEETINGS. Cross-checked
# against the OMB Principal Federal Economic Indicators schedule for 2027.
# Release times: BLS and BEA reports hit at 8:30 AM ET; the FOMC statement
# at 2:00 PM ET (press conference 2:30 PM). Lists run through Dec 2027;
# _catalyst_schedule_warnings() below makes expiry loud ~60 days ahead
# instead of the sidebar silently dropping to FOMC-only.
_CPI_DATES = [date(2026, 10, 14), date(2026, 11, 10), date(2026, 12, 10),
              date(2027, 1, 13), date(2027, 2, 11), date(2027, 3, 10),
              date(2027, 4, 13), date(2027, 5, 12), date(2027, 6, 10),
              date(2027, 7, 14), date(2027, 8, 11), date(2027, 9, 14),
              date(2027, 10, 14), date(2027, 11, 10), date(2027, 12, 10)]
_PAYROLLS_DATES = [date(2026, 10, 2), date(2026, 11, 6), date(2026, 12, 4),
                   date(2027, 1, 8), date(2027, 2, 5), date(2027, 3, 5),
                   date(2027, 4, 2), date(2027, 5, 7), date(2027, 6, 4),
                   date(2027, 7, 2), date(2027, 8, 6), date(2027, 9, 3),
                   date(2027, 10, 8), date(2027, 11, 5), date(2027, 12, 3)]
_PCE_DATES = [date(2026, 9, 30), date(2026, 10, 29), date(2026, 11, 25),
              date(2026, 12, 23),
              date(2027, 1, 28), date(2027, 2, 25), date(2027, 3, 31),
              date(2027, 4, 29), date(2027, 5, 27), date(2027, 6, 25),
              date(2027, 7, 29), date(2027, 8, 25), date(2027, 9, 30),
              date(2027, 10, 28), date(2027, 11, 24), date(2027, 12, 22)]


_TORONTO = ZoneInfo("America/Toronto")


def _toronto_today(now=None):
    """Calendar date in America/Toronto — the one date basis for every
    user-facing 'today' (sidebar, briefing, earnings split). Never use
    date.today() here: Streamlit Cloud runs on UTC, so after 7/8 PM ET
    the server date is already tomorrow and countdowns disagree."""
    if now is None:
        return datetime.now(_TORONTO).date()
    if now.tzinfo is None:
        now = now.replace(tzinfo=_TORONTO)
    return now.astimezone(_TORONTO).date()


def _countdown_label(event_date, today):
    n = (event_date - today).days
    return "today" if n == 0 else "tomorrow" if n == 1 else f"in {n}d"


def _ref_month(d):
    # Release's reference month: CPI/payrolls/PCE always report the
    # previous month (e.g. the Oct 14 CPI covers September).
    return (d.replace(day=1) - timedelta(days=1)).strftime("%b")


def _next_catalysts(today):
    out = []
    fomc = [d for d, _ in F.MEETINGS if d >= today]
    if fomc:
        out.append(("FOMC decision", fomc[0], "2:00 PM ET", ""))
    cpi = [d for d in _CPI_DATES if d >= today]
    if cpi:
        out.append(("CPI", cpi[0], "8:30 AM ET", _ref_month(cpi[0])))
    pce = [d for d in _PCE_DATES if d >= today]
    if pce:
        out.append(("PCE", pce[0], "8:30 AM ET", _ref_month(pce[0])))
    nfp = [d for d in _PAYROLLS_DATES if d >= today]
    if nfp:
        out.append(("Non-farm payrolls", nfp[0], "8:30 AM ET", _ref_month(nfp[0])))
    out.sort(key=lambda x: x[1])
    return out


def _catalyst_schedule_warnings(today, horizon_days=60):
    """Expiry guard: one warning per catalyst list that has no dates left
    or runs out within horizon_days, so a stale schedule is loud in the
    sidebar/Overview instead of silently dropping catalysts."""
    schedules = [("CPI", _CPI_DATES), ("Non-farm payrolls", _PAYROLLS_DATES),
                 ("PCE", _PCE_DATES),
                 ("FOMC decision", [d for d, _ in F.MEETINGS])]
    warnings = []
    for name, dates in schedules:
        if not dates or max(dates) < today + timedelta(days=horizon_days):
            end = max(dates).strftime("%b %d, %Y") if dates else "unknown"
            warnings.append(
                f"{name} schedule ends {end} — extend the catalyst lists "
                f"in app.py from the BLS/BEA/Fed release schedules.")
    return warnings


st.sidebar.subheader("Upcoming catalysts")
_today = _toronto_today()
for _name, _d, _t, _p in _next_catalysts(_today):
    _when = _countdown_label(_d, _today)
    _label = f"{_name} ({_p})" if _p else _name
    st.sidebar.markdown(f"**{_label}**<br>{_d.strftime('%a %b %d')} · {_t} · {_when}",
                        unsafe_allow_html=True)
for _warn in _catalyst_schedule_warnings(_today):
    st.sidebar.caption(f"⚠️ {_warn}")
st.sidebar.markdown('<div class="sidebar-spacer"></div>', unsafe_allow_html=True)
st.sidebar.divider()
st.sidebar.page_link("pages/changelog.py", label="Changelog")


class _PartialLoadError(Exception):
    """A loader got usable-but-incomplete data. Raised instead of
    returned so st.cache_data never caches the partial result (it never
    caches exceptions — the raise-don't-cache pattern load_gex uses);
    the caller renders `partial` now (warning banner, neutral sleeves)
    and a later retry can succeed instead of the gap being pinned for
    the whole TTL."""

    def __init__(self, partial, message="partial load"):
        super().__init__(message)
        self.partial = partial


# Short negative cache for failed/partial shared-state loads. The loaders
# below raise on failure so failures are never cached for their TTL —
# but load_dashboard_state() runs at the top of all 10 tab fragments, so
# without this a dead feed would refetch ~10x per 5-min tick. A failure
# is remembered for _FAIL_RETRY_S, then retried; ↻ Refresh clears it.
_FAIL_RETRY_S = 120
_fail_cache: dict = {}


def _shared_load(key, loader, make_fallback, retry_s=_FAIL_RETRY_S):
    """Run a raise-on-failure cached loader for shared state.

    Returns (value, error_str_or_None). On _PartialLoadError the partial
    payload is the value; on any other exception make_fallback(exc) is.
    Failures are negative-cached for retry_s (see above)."""
    ent = _fail_cache.get(key)
    if ent is not None and time.monotonic() - ent[0] < retry_s:
        return ent[1], ent[2]
    try:
        value = loader()
    except _PartialLoadError as e:
        _fail_cache[key] = (time.monotonic(), e.partial, str(e))
        return e.partial, str(e)
    except Exception as e:  # noqa: BLE001 - degraded value + banner
        value = make_fallback(e)
        _fail_cache[key] = (time.monotonic(), value, str(e))
        return value, str(e)
    _fail_cache.pop(key, None)
    return value, None


def _secondary_load(key, loader, make_fallback, retry_s=900):
    """_shared_load for secondary tab loaders (2026-12-28, audit
    Tier 2 item 9): a partial/None/fallback result is rendered now
    but never cached by st.cache_data as a success — the loader
    raises _PartialLoadError carrying it, and this wrapper
    negative-caches that outcome for retry_s (~15 min, one
    fragment-tick cadence longer than the shared-state 120s so a
    dead FRED/Nasdaq/Yahoo path is not re-burst every 5-min tick;
    Yahoo paths additionally respect the crumb negative-cache in
    gex_v8). ↻ Refresh clears _fail_cache, forcing one retry."""
    return _shared_load(key, loader, make_fallback, retry_s=retry_s)


def _empty_price_bundle():
    """All-empty price bundle, same shape as load_data()'s return, for
    the unexpected-exception path (partial bundles ride the exception)."""
    empty = lambda names: {k: pd.DataFrame() for k in names}  # noqa: E731
    rot_syms = {**ROTATION_GROWTH, **ROTATION_SAFE}
    return (empty(INDICES), empty(VOL_MACRO), empty(VOL_EXTRA),
            empty(SECTORS), empty(CROSS_ASSETS),
            empty({"RSP (Equal-Weight S&P)": "RSP"}), empty(rot_syms),
            datetime.now(timezone.utc))


@st.cache_data(ttl=900)
def load_data():
    # One overall deadline across all groups: the bounded parallel fetch
    # in src/data_v4.py means a tarpitted Yahoo day costs ~75s once, not
    # a hung page. Any empty frame raises _PartialLoadError carrying the
    # partial bundle, so a bad Yahoo minute is rendered (banner +
    # neutral sleeves) but never cached for the 900s TTL.
    deadline = time.monotonic() + 75
    idx = fetch_all(INDICES, period="1y", deadline=deadline)
    vm = fetch_all(VOL_MACRO, period="1y", deadline=deadline)
    vx = fetch_all(VOL_EXTRA, period="1y", deadline=deadline)
    sec = fetch_all(SECTORS, period="6mo", deadline=deadline)
    xa = fetch_all(CROSS_ASSETS, period="1y", deadline=deadline)
    br = fetch_all({"RSP (Equal-Weight S&P)": "RSP"}, period="1y",
                   deadline=deadline)
    # Risk-off rotation baskets (Tasty formula): day-% change only. Reuse the
    # sector frames already fetched; pull just the 8 non-sector tickers.
    rot_syms = {**ROTATION_GROWTH, **ROTATION_SAFE}
    rot_new = fetch_all({k: t for k, t in rot_syms.items() if k not in sec},
                        period="5d", deadline=deadline)
    rot_data = {k: sec[k] if k in sec else rot_new[k] for k in rot_syms}
    bundle = (idx, vm, vx, sec, xa, br, rot_data,
              datetime.now(timezone.utc))
    empty = sorted({name for group in (idx, vm, vx, sec, xa, br, rot_new)
                    for name, df in group.items() if df.empty})
    if empty:
        raise _PartialLoadError(
            bundle, f"price feed incomplete: {', '.join(empty)}")
    return bundle


@st.cache_data(ttl=6 * 3600)
def load_credit_5y():
    out = fetch_all({k: CROSS_ASSETS[k] for k in ("High-Yield (HYG)", "Inv-Grade (LQD)")},
                    period="5y", deadline=time.monotonic() + 45)
    if any(df.empty for df in out.values()):
        raise _PartialLoadError(out, "credit history incomplete")
    return out


@st.cache_data(ttl=6 * 3600)
def load_score_fred():
    """FRED series the sentiment score needs. Independent of the Macro tab's
    strict loader: consumers degrade to neutral 50 for a missing series.
    A partial result raises _PartialLoadError carrying what did load, so
    a transient FRED failure is retried in minutes instead of neutralling
    Macro/Credit inputs for the whole 6h TTL."""
    out = {}
    for sid in ("DGS2", "UNRATE", "BAMLH0A0HYM2"):
        try:
            out[sid] = FR.get_series(sid, observation_start="2020-01-01")
        except Exception:
            continue
    if len(out) < 3:
        missing = ", ".join(s for s in ("DGS2", "UNRATE", "BAMLH0A0HYM2")
                            if s not in out)
        raise _PartialLoadError(out, f"FRED score series missing: {missing}")
    return out


@st.cache_data(ttl=900)
def load_news():
    # Failures raise instead of being returned (see load_gex note below):
    # a cached error tuple pinned "News feed unavailable" for 15 min.
    return fetch_headlines(30), datetime.now(timezone.utc)


@st.cache_data(ttl=3600)
def load_calendar():
    # Failures raise (see load_news); the fetch stamp rides the cached
    # tuple so the caption shows when the data was actually fetched.
    # A partial week (some days failed) raises _PartialLoadError
    # carrying what loaded, so it renders with a warning but is
    # never cached for the hour as complete (2026-12-28, item 9).
    try:
        return fetch_calendar(), datetime.now(timezone.utc)
    except CalendarPartialError as e:
        # e.fetched_at is set on the last-good fallback: the caption
        # must show when that calendar was actually fetched, not now.
        raise _PartialLoadError(
            (e.partial, e.fetched_at or datetime.now(timezone.utc)),
            str(e)) from e


_gex_fail_cache: dict = {}
# Failure backoff (2026-12-17, crumb discipline): first failure
# retries after one fragment tick (300s), then 600/1200, capped
# 1800s. The old flat 120s window expired before every 300s tick,
# so a dead live chain was retried (a getcrumb burst) on every
# tick indefinitely. Entry: (fail_time, message, count, retry_s).
_GEX_FAIL_BASE_S = 300
_GEX_FAIL_CAP_S = 1800


def _gex_retry_s(count: int) -> int:
    return min(_GEX_FAIL_BASE_S * 2 ** (count - 1), _GEX_FAIL_CAP_S)


@st.cache_data(ttl=900)
def _load_gex_cached(etf: str):
    return G.gex_by_strike(etf)


def load_gex(etf: str):
    # Failures raise instead of being returned: cache_data never caches
    # exceptions, so a stale error string can't persist across deploys.
    # But uncached failures were retried by all 10 tab fragments every
    # tick, and each retry is a burst of Yahoo crumb fetches — part of
    # what kept the cloud IP crumb-rate-limited (2026-12-17). Failures
    # are negative-cached with exponential backoff (300s -> 30min cap;
    # see _gex_retry_s). ↻ Refresh forces one attempt (backdating the
    # entry, count preserved so backoff keeps escalating) but does
    # NOT bypass the module-level crumb negative-cache — while that
    # window is closed the attempt fails fast and the archive serves.
    ent = _gex_fail_cache.get(etf)
    if ent is not None and time.monotonic() - ent[0] < ent[3]:
        raise RuntimeError(ent[1])
    try:
        out = _load_gex_cached(etf)
    except Exception as e:
        count = (ent[2] + 1) if ent is not None else 1
        _gex_fail_cache[etf] = (time.monotonic(), str(e), count,
                                _gex_retry_s(count))
        raise
    _gex_fail_cache.pop(etf, None)
    return out


@st.cache_data(ttl=900)
def load_gex_archive(etf: str):
    # Hourly-archive fallback behind the 15-min trimmed feed: the
    # archive's latest chain snapshot, same shape as gex_by_strike
    # plus "as_of". Failures raise, never cached.
    return G.gex_from_archive(etf)


@st.cache_data(ttl=300)
def load_gex_feed(etf: str):
    # 15-min trimmed feed (options-gex-feed repo, VM-fetched) —
    # primary GEX source since 2026-12-17: Yahoo getcrumb 429s
    # Streamlit Cloud's shared IP, so cloud live chains are
    # unreliable. Module-level shared download in gex_v8 (300s);
    # this cache matches the fragment tick. Failures raise.
    return G.gex_from_feed(etf)


# Live Yahoo is attempted rarely now (feed stale or Refresh) — the
# cloud IP is crumb-limited and every attempt spends getcrumb.
# ↻ Refresh arms a ONE-SHOT force-live per ETF in the clicking
# session only (st.session_state, never a process-wide flag): the
# GEX tab's resolve consumes it, so the next load — this session's
# next fragment tick and every other session — is back to
# trimmed-feed-primary. (The old process-wide flag was set on
# Refresh and never reset, so one click bypassed the fresh feed
# for all sessions until container restart, hammering getcrumb —
# the exact pressure the Dec 17 feed was built to avoid.)
_GEX_FORCE_LIVE_KEY = "gex_force_live_pending"
_GEX_ETFS = ("SPY", "QQQ", "IWM")
_FEED_FRESH_S = 3600


def _gex_force_live_pending(etf: str, *, consume: bool) -> bool:
    """True if this session's ↻ Refresh armed a one-shot live
    attempt for `etf`. With consume=True the arm is spent by this
    call whether the live attempt then succeeds, fails, or turns
    out unnecessary (stale feed) — it can never linger into a
    later load. Reassigned, not mutated in place, so Streamlit
    persists it. No session context (bare-mode import) reads as
    not armed: feed-primary, never a crash."""
    try:
        pending = tuple(st.session_state.get(_GEX_FORCE_LIVE_KEY, ()))
    except Exception:  # noqa: BLE001 - no session: not armed
        return False
    if etf not in pending:
        return False
    if consume:
        st.session_state[_GEX_FORCE_LIVE_KEY] = tuple(
            e for e in pending if e != etf)
    return True


def _feed_age_s(g) -> float | None:
    fetched = g.get("fetched_at") if g else None
    if fetched is None:
        return None
    return (datetime.now(timezone.utc) - fetched.to_pydatetime()
            ).total_seconds()


def resolve_gex(etf: str, *, consume_force_live: bool = True):
    """GEX source order (2026-12-17): 15-min trimmed feed primary
    while fresh (<=60 min old); live Yahoo only when the feed is
    stale/missing or this session's Refresh armed its one-shot
    (existing crumb backoff applies); hourly archive second
    fallback; a stale feed still beats nothing. Returns
    (dict_or_None, error_or_None).

    consume_force_live=False peeks at the arm without spending
    it — the Positioning sleeve's SPY resolve in
    load_dashboard_state() runs before the GEX tab in the same
    Refresh rerun and must read the same source the tab will
    show; the tab's own resolve (the default) spends the arm,
    so subsequent loads return to feed-primary. The live result
    itself is shared via load_gex's cache, so the peek costs no
    extra Yahoo fetch (a failure is negative-cached likewise)."""
    force_live = _gex_force_live_pending(
        etf, consume=consume_force_live)
    feed, feed_err = None, None
    try:
        feed = load_gex_feed(etf)
    except Exception as e:  # noqa: BLE001 - fall through
        feed_err = str(e)
    age = _feed_age_s(feed)
    if feed is not None and not force_live and (
            age is None or age <= _FEED_FRESH_S):
        return feed, None
    live_err = None
    try:
        return load_gex(etf), None
    except Exception as e:  # noqa: BLE001 - fallbacks below
        live_err = str(e)
    try:
        arch = load_gex_archive(etf)
        # Serve whichever snapshot is actually newer.
        arch_age = _feed_age_s(arch)
        if feed is not None and (arch_age is None or (
                age is not None and age <= arch_age)):
            return feed, live_err
        return arch, live_err
    except Exception as e:  # noqa: BLE001 - stale feed last resort
        if feed is not None:
            return feed, live_err
        return None, (f"{live_err} (feed: {feed_err}; "
                      f"archive: {e})")


@st.cache_data(ttl=3600)
def load_gex_history():
    """Trailing GEX snapshots. The daily options-chain archive job rebuilds
    data/options_history.csv in the asset-mix-dashboard repo and pushes it;
    this reads the fresh copy from the raw GitHub URL, falling back to the
    bundled local copy. Returns (df, source_label), or (None, None) when
    unavailable or with no SPY rows — the tab shows a friendly
    'collecting' note instead of an error. The label names which copy
    served and its latest snapshot date, so the stale bundled fallback
    (Oct 2026) can never pass as the current archive."""
    need = {"date", "ticker", "net_gex_m", "gamma_flip", "spot"}
    df = None
    source = None
    for src in ("https://raw.githubusercontent.com/louisctlau/"
                "asset-mix-dashboard/main/data/options_history.csv",
                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "data", "options_history.csv")):
        try:
            if src.startswith("http"):
                # Bounded (2026-12-04): pd.read_csv on a URL has no
                # timeout, so a stalled GitHub raw fetch could hang this
                # tab the way an unbounded Yahoo fetch once hung Fed Watch.
                import urllib.request
                req = urllib.request.Request(
                    src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    import io
                    df = pd.read_csv(io.BytesIO(resp.read()),
                                     parse_dates=["date"])
            else:
                df = pd.read_csv(src, parse_dates=["date"])
            if df is not None and not df.empty and need.issubset(set(df.columns)):
                source = ("GitHub archive" if src.startswith("http")
                          else "bundled local fallback — GitHub archive "
                               "unavailable")
                break
            df = None
        except Exception:
            df = None
    if df is None or df.empty:
        # Raise, never cache (None, None) for the hour as success.
        raise _PartialLoadError(
            (None, None),
            "GEX history unavailable (GitHub archive and bundled "
            "copy both unreadable)")
    df = df[df["ticker"] == "SPY"].sort_values("date")
    if df.empty:
        raise _PartialLoadError(
            (None, None),
            "GEX history unavailable (no SPY rows in the archive)")
    df = df.copy()
    df["flip_dist"] = df["spot"] - df["gamma_flip"]
    label = (f"data/options_history.csv ({source}; latest snapshot "
             f"{df['date'].max():%b %d, %Y})")
    if "bundled" in source:
        # The stale bundled copy renders, labelled, but must not be
        # cached for the hour as if it were the current archive —
        # a transient GitHub failure retries in ~15 min instead
        # (2026-12-28, item 9).
        raise _PartialLoadError(
            (df, label),
            "GitHub GEX-history archive unavailable — showing the "
            "bundled local fallback")
    return df, label


@st.cache_data(ttl=900)
def load_fedwatch_with_fallback():
    """The ONE Fed Watch resolver for both the Macro score sleeve
    and the Fed Watch tab (2026-12-28, audit item 17: the sleeve
    used a live-only loader while the tab fell back to the
    snapshot, so they could disagree). Live ZQ first, last-good
    snapshot (written by the daily snapshot cron) when Yahoo
    fails — the tab must never sit blank the way it did on
    2026-12-04. Returns (fw_dict, snapshot_as_of_or_None,
    fetched_at_utc_or_None): the fetch stamp rides the cached
    tuple so the caption states when the odds were actually
    stripped, not "on page load". The snapshot fallback raises
    _PartialLoadError carrying the same triple, so it renders
    labelled but is never cached for 15 min as a live success;
    retry is ~15 min via _secondary_load (ZQ failures are also
    negative-cached in fedwatch_v5), ↻ Refresh forces one."""
    try:
        return F.fedwatch(), None, datetime.now(timezone.utc)
    except Exception as live_e:
        last = F.read_fedwatch_last_good()
        if last is None:
            raise RuntimeError(
                f"live ZQ fetch failed ({live_e}) and no snapshot "
                "on file") from live_e
        raise _PartialLoadError(
            (last, last.get("as_of"), None),
            f"live ZQ fetch failed ({live_e}); showing the "
            "last-good snapshot") from live_e


@st.cache_data(ttl=3600)
def load_fedwatch_history():
    # Failures raise instead of being returned (see load_gex note above).
    return F.fedwatch_history(90)


@st.cache_data(ttl=900)
def load_ten_year():
    # Raises on failure (2026-12-28, item 9): returning None here
    # cached "n/a" for 15 min as a success. Callers go through
    # ten_year_or_none(), which renders n/a now and retries ~15 min.
    out = F.fetch_ten_year()
    if out is None:
        raise RuntimeError("FRED DGS10 unavailable")
    return out


def ten_year_or_none():
    """Shared 10Y accessor (Overview / Fed Watch / Macro agree):
    the value, or None while DGS10 is down (negative-cached)."""
    val, _err = _secondary_load("ten_year", load_ten_year,
                                lambda e: None)
    return val


@st.cache_data(ttl=3600)
def load_fed_rates_5y():
    # Raises on failure (2026-12-28, item 9): returning None here
    # cached "no chart" for an hour as a success. The caller
    # renders without the chart and retries in ~15 min. Daily
    # target band (DFEDTARU/DFEDTARL) + effective (DFF).
    start = (_toronto_today() - timedelta(days=5 * 366)).isoformat()
    up = FR.get_series("DFEDTARU", observation_start=start)
    lo = FR.get_series("DFEDTARL", observation_start=start)
    eff = FR.get_series("DFF", observation_start=start)
    df = (pd.DataFrame({"upper": up["value"], "lower": lo["value"]})
            .join(eff["value"].rename("effective"), how="outer")
            .sort_index().ffill())
    if df.empty:
        raise RuntimeError("FRED fed-funds series returned no data")
    return df


def fed_rates_5y_chart(df: pd.DataFrame) -> go.Figure:
    """Trailing 5y: FOMC target range as a shaded band + effective rate line."""
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df.index, y=df["upper"], mode="lines",
                             line=dict(width=0), showlegend=False,
                             hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=df.index, y=df["lower"], mode="lines",
                             line=dict(width=0), fill="tonexty",
                             fillcolor="rgba(99,110,250,0.25)",
                             name="Target range", hoverinfo="skip"))
    for col, nm in (("upper", "Target upper"), ("lower", "Target lower")):
        fig.add_trace(go.Scatter(x=df.index, y=df[col], mode="lines",
                                 line=dict(width=1.5, color="#636EFA"),
                                 name=nm))
    fig.add_trace(go.Scatter(x=df.index, y=df["effective"], mode="lines",
                             line=dict(width=1.5, color="#FFFFFF"),
                             name="Effective (DFF)"))
    EV.add_event_vlines(fig, df.index.min(), df.index.max())
    fig.update_layout(title="Federal funds rate — trailing 5 years",
                      yaxis_title="%", height=320,
                      margin=dict(t=40, b=10, l=10, r=10),
                      legend=dict(orientation="h", y=1.02))
    return fig


@st.cache_data(ttl=3600)
def load_earnings():
    # Failures raise (see load_news); fetch stamp rides the cached
    # tuple. A partial window (some days failed) raises
    # _PartialLoadError carrying what loaded — rendered with a
    # warning, never cached for the hour as complete (item 9).
    try:
        return fetch_earnings(), datetime.now(timezone.utc)
    except EarningsPartialError as e:
        raise _PartialLoadError(
            (e.partial, e.fetched_at or datetime.now(timezone.utc)),
            str(e)) from e


@st.cache_data(ttl=3600)
def load_history(mtime=None):
    """Daily history store (data/history.json).

    `mtime` is the file's modification time, passed by callers: the daily
    snapshot cron rewrites the file after the close, and the mtime in the
    cache key makes a fragment re-run pick the new records up immediately
    instead of serving the pre-change read until the TTL expires. (The name
    has no leading underscore on purpose: Streamlit excludes
    underscore-prefixed args from the cache key, which would silently
    defeat this.)"""
    return H.load_history()


@st.cache_data(ttl=3600)
def load_implied(ticker: str, edate: str, time_hint: str):
    # Options-implied earnings move from the live Yahoo chain
    # (CBOE fallback). Raises on failure (2026-12-28, item 9):
    # returning None cached "n/a" for an hour as a success, so a
    # transient chain failure pinned the scorecard row. Callers
    # use implied_or_none() (renders n/a, retries ~15 min; the
    # Yahoo path respects the crumb negative-cache in gex_v8, so
    # a retry inside a closed crumb window spends no getcrumb).
    out = EIV.implied_move(ticker, edate, time_hint)
    if out is None:
        raise RuntimeError(
            f"implied move unavailable for {ticker}")
    return out


def implied_or_none(ticker: str, edate: str, time_hint: str):
    val, _err = _secondary_load(
        f"implied:{ticker}:{edate}:{time_hint}",
        lambda: load_implied(ticker, edate, time_hint),
        lambda e: None)
    return val


@st.cache_data(ttl=21600)
def load_nfci():
    # Chicago Fed NFCI (weekly) for the Macro tab. Raises on
    # failure/no key (2026-12-28, item 9): returning None cached
    # "NFCI unavailable" for 6h as a success. The caller renders
    # unavailable now and retries in ~15 min.
    out = FR.get_series("NFCI", observation_start="2020-01-01")
    if out is None or out.empty:
        raise RuntimeError("FRED NFCI returned no data")
    return out


@st.cache_data(ttl=21600)
def load_economy():
    # Failures raise instead of being returned (see load_gex note above).
    return {sid: FR.get_series(sid, observation_start="2020-01-01")
            for sid in FR.ECON_SERIES}


@st.cache_data(ttl=3600)
def load_yield_curve():
    # One dead series shouldn't kill the curve — it renders
    # partial, labelled, via _PartialLoadError, and is never
    # cached for the hour as a complete curve (2026-12-28,
    # item 9; previously the partial dict was cached as success).
    out, missing = {}, []
    for label, (sid, _yrs) in FR.YIELD_CURVE_SERIES.items():
        try:
            df = FR.get_series(sid, observation_start="2024-01-01")
            if df is None or df.empty:
                raise RuntimeError("empty series")
            out[label] = df
        except Exception:
            missing.append(label)
    if missing:
        raise _PartialLoadError(
            out, f"yield curve incomplete: missing "
                 f"{', '.join(missing)}")
    return out


@st.cache_data(ttl=3600)
def load_vix_futures():
    # Latest VX futures curve from CBOE's free settlement CSVs;
    # (curve, asof). Failures raise (see load_news) so a CBOE hiccup
    # isn't cached as "unavailable" for the hour.
    return fetch_vix_futures_curve()


def gauge(value: float, title: str, color_ranges=True, invert=False,
          steps: list | None = None) -> go.Figure:
    default_steps = [{"range": [0, 30], "color": "#e74c3c"},
                     {"range": [30, 45], "color": "#f39c12"},
                     {"range": [45, 70], "color": "#f1c40f"},
                     {"range": [70, 100], "color": "#2ecc71"}]
    if invert:  # high = bad (fear, risk-off)
        default_steps = [{"range": [0, 30], "color": "#2ecc71"},
                         {"range": [30, 45], "color": "#f1c40f"},
                         {"range": [45, 70], "color": "#f39c12"},
                         {"range": [70, 100], "color": "#d62728"}]
    steps = default_steps if steps is None else steps
    fig = go.Figure(go.Indicator(
        mode="gauge+number", value=value, title={"text": title},
        number={"suffix": ""},
        gauge={"axis": {"range": [0, 100]},
               "bar": {"color": "#1f77b4"},
               "steps": steps if color_ranges else []},
    ))
    fig.update_layout(height=280, margin=dict(t=40, b=10))
    return fig


def line_chart(df: pd.DataFrame, title: str, extra: dict | None = None) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df.index, y=df["close"], name="Close",
                            line=dict(color="#1f77b4", width=2)))
    if extra:
        for label, series in extra.items():
            fig.add_trace(go.Scatter(x=df.index, y=series, name=label,
                                     line=dict(dash="dash", width=1.2)))
    fig.update_layout(title=title, height=320, margin=dict(t=40, b=10),
                      xaxis_title="", yaxis_title="")
    return fig


# All data loading lives in load_dashboard_state() below (after
# build_components / composite_history, which it needs), so the tab
# fragments can reload fresh state on their timer without re-running the
# whole page. The header (as-of stamp + manual refresh button) is rendered
# from the bundle right after the call.
def _cut(df, n):
    """Truncate a frame by n trailing rows (lagged score recomputation).
    Returns the full frame when there isn't enough history to lag.
    Price frames only — FRED series go through _cut_fred(), because
    row-lagging a monthly series (UNRATE) by n rows lags it n MONTHS."""
    if n and df is not None and not df.empty and len(df) > n + 20:
        return df.iloc[:-n]
    return df


def _cut_fred(df, cutoff):
    """Truncate a FRED frame to observations dated on/before `cutoff`
    (the trading date n sessions ago), so past-day composites lag FRED
    inputs by the same date as prices whatever their frequency — daily
    DGS2/OAS and monthly UNRATE alike. Returns the frame unchanged when
    there is no cutoff (n=0: today scores the latest print)."""
    if cutoff is None or df is None or df.empty:
        return df
    idx = df.index
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    return df[idx <= cutoff]


def build_components(n=0, gex=None, fed=None, news_meter=None):
    """Full component set as of n trading days ago (n=0 → today).

    gex / fed / news_meter are today-only inputs (no history exists);
    past days score those sleeves neutral. Set gex=None etc. to degrade
    gracefully when a feed fails."""
    idx_n = {k: _cut(v, n) for k, v in idx.items()}
    vm_n = {k: _cut(v, n) for k, v in vm.items()}
    vx_n = {k: _cut(v, n) for k, v in vx.items()}
    sec_n = {k: _cut(v, n) for k, v in sec.items()}
    snaps = {k: technical_snapshot(v) for k, v in idx_n.items() if not v.empty}
    rsp = _cut(br["RSP (Equal-Weight S&P)"], n)
    spx = idx_n["S&P 500"]
    breadth = ((rsp["close"] / spx["close"]).dropna()
               if not rsp.empty and not spx.empty else None)
    hyg_n = _cut(cr5y["High-Yield (HYG)"], n)
    lqd_n = _cut(cr5y["Inv-Grade (LQD)"], n)
    # FRED inputs lag by DATE, anchored on the S&P 500 trading calendar:
    # n sessions ago is spx.index[-1-n], and every FRED series keeps only
    # observations dated on/before that day. (Row-lagging UNRATE by 21
    # rows put the 22-day trail's oldest Macro read ~21 months stale.)
    _spx_full = idx["S&P 500"]
    _fred_cutoff = None
    if n and not _spx_full.empty and len(_spx_full) > n:
        _anchor = _spx_full.index[-1 - n]
        _fred_cutoff = (pd.Timestamp(_anchor).tz_localize(None)
                        if getattr(_anchor, "tzinfo", None) is not None
                        else pd.Timestamp(_anchor))
    oas = (_cut_fred(sfred["BAMLH0A0HYM2"], _fred_cutoff)["value"]
           if "BAMLH0A0HYM2" in sfred else None)
    dgs2 = (_cut_fred(sfred["DGS2"], _fred_cutoff)["value"]
            if "DGS2" in sfred else None)
    unrate = (_cut_fred(sfred["UNRATE"], _fred_cutoff)["value"]
              if "UNRATE" in sfred else None)
    return {
        "Trend": S.trend_score(snaps, breadth),
        "Momentum": S.momentum_score(snaps),
        "Volatility": S.volatility_score(vm_n["VIX"], vx_n.get("VVIX"),
                                         vx_n.get("SKEW"), vx_n.get("MOVE"),
                                         vx_fut if n == 0 else None),
        "Credit": S.credit_score(hyg_n, lqd_n, oas),
        "Macro": S.macro_score(vm_n["DXY (USD Index)"], vm_n["US 10Y Yield"],
                               dgs2, unrate, fed if n == 0 else None),
        "Sectors": S.sector_score(sec_n),
        "Positioning": S.positioning_score(gex if n == 0 else None),
        "News": S.news_score(news_meter if n == 0 else None),
    }


def _history_mtime():
    """mtime of data/history.json (None when the file is absent). Passed as
    the `mtime` arg of load_history() so a new snapshot busts its cache."""
    try:
        return os.path.getmtime(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "data", "history.json"))
    except OSError:
        return None


def _frame_fingerprint(df) -> str:
    """Cheap content fingerprint of a frame build_components() reads:
    length, date span, and a hash of its values. Two loads of the same
    bars fingerprint identically, so caches keyed on it survive a refetch
    that changed nothing; any revised bar busts the key."""
    if df is None or df.empty:
        return "empty"
    try:
        h = int(pd.util.hash_pandas_object(df, index=True).sum())
    except Exception:
        h = 0
    return f"{len(df)}|{df.index[0]}|{df.index[-1]}|{h}"


def _data_key(groups) -> str:
    """Fingerprint of every trailing input build_components() reads
    (price groups + FRED score series + 5y credit frames). Keyed on
    content, not the load timestamp: the old timestamp key busted
    composite_history()'s cache on every 15-min price reload even when
    the bars were identical, recomputing 22 build_components() calls
    per fragment tick. Passed as composite_history()'s `data_key` and
    as the base of the score-bundle key below."""
    parts = []
    for group in groups:
        for name in sorted(group):
            parts.append(f"{name}={_frame_fingerprint(group[name])}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def _score_key(data_key, failed, vx_fut, vx_fut_asof, headline_meter,
               has_headlines, spy_gex, fed) -> str:
    """data_key plus the today-only score inputs (VX futures curve,
    headline meter, SPY GEX, Fed stance), which refresh on their own
    TTLs — the cached score bundle must bust when any of them moves,
    not just when prices do."""
    gex_txt = ""
    if spy_gex:
        gex_txt = (f"{spy_gex.get('zero_gamma')}|{spy_gex.get('spot')}|"
                   f"{spy_gex.get('total_net')}|"
                   f"{spy_gex.get('as_of_label') or spy_gex.get('as_of')}")
    fed_txt = ""
    if fed:
        fed_txt = (f"{fed.get('p_cut')}|{fed.get('p_hold')}|"
                   f"{fed.get('p_hike')}|{fed.get('date')}|"
                   f"{fed.get('source')}")
    raw = "|".join([
        data_key, ",".join(failed), _frame_fingerprint(vx_fut),
        str(vx_fut_asof), f"{headline_meter:.4f}", str(has_headlines),
        gex_txt, fed_txt,
    ])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


@st.cache_data(ttl=3600, show_spinner=False)
def _computed_score_bundle(score_key: str) -> dict:
    """The pure score math, cached on the input fingerprint.

    load_dashboard_state() runs at the top of every tab fragment on a
    300s timer; without this, each tick recomputed build_components()
    three times (today + 2 past days) plus fear/rotation/snapshots in
    every fragment, even for tabs nobody is viewing. Keyed on
    _score_key(), one data vintage costs one computation however many
    fragments re-run; ↻ Refresh clears cache_data, so manual refresh
    semantics are unchanged. Reads the module-level data globals
    load_dashboard_state() just refreshed (the existing pattern — the
    cross-session globals race is a known, separate item)."""
    components = build_components(
        0, gex=spy_gex, fed=fed,
        news_meter=headline_meter if headlines else None)
    score_today, breakdown = S.composite(components)
    # Headline is the 3-day average — one volatile session can't swing it
    # 10+ points. Keep the full past-day component sets: the briefing card
    # needs the sleeve deltas, not just the headline scores.
    past_comps = [build_components(n) for n in (1, 2)]
    past = [S.composite(c)[0] for c in past_comps]
    score = float(np.mean([score_today, *past]))
    fear, fear_detail = S.fear_context(vm["VIX"], idx["S&P 500"])
    rot, rot_detail = S.risk_off_rotation(rot_data)
    snaps = {n: technical_snapshot(df) for n, df in idx.items()
             if not df.empty}
    return {
        "components": components, "score_today": score_today,
        "breakdown": breakdown, "past_comps": past_comps, "score": score,
        "fear": fear, "fear_detail": fear_detail,
        "rot": rot, "rot_detail": rot_detail, "snaps": snaps,
    }


def load_dashboard_state():
    """Load every shared input once and return it as a bundle.

    Called once at module level for the full page load, and again at the top
    of every fragment that reads shared state — a fragment re-run only
    re-executes the fragment, so without this the tabs would re-render the
    first run's numbers forever. The individual loaders are @st.cache_data,
    so a re-run is cheap (cache hits) until a TTL expires or a cache key
    (history mtime, price fingerprint) changes; the pure score math is
    cached on the input fingerprint (_computed_score_bundle), so a tick
    costs one computation per data vintage across all fragments.

    Also refreshes the module-level data globals build_components() reads,
    so composite_history() recomputes from fresh prices when its data_key
    busts the cache."""
    global idx, vm, vx, sec, xa, br, rot_data, data_ts
    global vx_fut, vx_fut_asof, vx_fut_err, sfred, cr5y
    global headlines, news_err, news_ts, headline_meter, headline_detail
    global spy_gex, fed
    (idx, vm, vx, sec, xa, br, rot_data, data_ts), _data_err = _shared_load(
        "data", load_data, lambda e: _empty_price_bundle())
    (vx_fut, vx_fut_asof), vx_fut_err = _shared_load(
        "vix_futures", load_vix_futures, lambda e: (None, None))
    sfred, _sfred_err = _shared_load(
        "score_fred", load_score_fred, lambda e: {})
    cr5y, _cr_err = _shared_load(
        "credit_5y", load_credit_5y,
        lambda e: {k: pd.DataFrame()
                   for k in ("High-Yield (HYG)", "Inv-Grade (LQD)")})
    (headlines, news_ts), news_err = _shared_load(
        "news", load_news, lambda e: ([], None))
    headline_meter, headline_detail = (risk_meter(headlines) if headlines
                                       else (0.0, "no headlines"))
    # Today-only composite inputs: SPY dealer positioning + Fed stance.
    # Failures degrade to neutral sleeves, never crash the score.
    # 15-min trimmed feed primary (live Yahoo rarely, hourly
    # archive fallback) — same resolver as the GEX tab, so
    # Positioning scores real dealer gamma instead of neutral 50.
    # Peek, don't consume, a Refresh-armed one-shot: this runs
    # before the GEX tab in the Refresh rerun (and at the top of
    # every fragment), and the tab's resolve spends the arm —
    # so Positioning and the tab agree on the source that render,
    # and the next tick is feed-primary again.
    spy_gex, _spy_gex_err = resolve_gex(
        "SPY", consume_force_live=False)
    # Same resolver as the Fed Watch tab (live, else labelled
    # last-good snapshot), so the Macro sleeve and the tab can
    # never disagree (2026-12-28, item 17). Methodology is
    # unchanged — fed_stance on the nearest meeting — but on a
    # live-ZQ failure the sleeve now scores the snapshot stance
    # the tab shows instead of silently dropping the Fed input.
    (_fw, _fw_as_of, _fw_fetched), _fw_err = _secondary_load(
        "fedwatch", load_fedwatch_with_fallback,
        lambda e: (None, None, None))
    fed = S.fed_stance(_fw["meetings"]) if _fw else None
    if fed is not None:
        fed = {**fed, "source": _fw_as_of or "live"}
    failed = sorted({name for group in (idx, vm, vx, sec, xa, br, cr5y)
                     for name, df in group.items() if df.empty})
    data_key = _data_key((idx, vm, vx, sec, br, cr5y, sfred))
    _computed = _computed_score_bundle(_score_key(
        data_key, failed, vx_fut, vx_fut_asof, headline_meter,
        bool(headlines), spy_gex, fed))
    components = _computed["components"]
    score_today = _computed["score_today"]
    breakdown = _computed["breakdown"]
    past_comps = _computed["past_comps"]
    score = _computed["score"]
    fear, fear_detail = _computed["fear"], _computed["fear_detail"]
    rot, rot_detail = _computed["rot"], _computed["rot_detail"]
    snaps = _computed["snaps"]
    # Honest dating: the stamp names the latest bar actually in the
    # bundle plus when it was fetched — daily bars on a weekend (or
    # after a partial fetch) no longer wear today's date as "as of".
    _bar_dates = [df.index[-1] for group in (idx, vm, vx, sec, xa, br)
                  for df in group.values() if not df.empty]
    bars_through = max(_bar_dates) if _bar_dates else None
    _fetched = data_ts.astimezone(ZoneInfo("America/Toronto"))
    asof = (f"Daily bars through {bars_through:%b %d, %Y} · fetched "
            f"{_fetched:%b %d, %Y · %I:%M %p ET}"
            if bars_through is not None else
            f"Daily bars unavailable · fetched "
            f"{_fetched:%b %d, %Y · %I:%M %p ET}")
    return {
        "idx": idx, "vm": vm, "vx": vx, "sec": sec, "xa": xa, "br": br,
        "rot_data": rot_data, "data_ts": data_ts,
        "vx_fut": vx_fut, "vx_fut_asof": vx_fut_asof, "vx_fut_err": vx_fut_err,
        "sfred": sfred, "cr5y": cr5y, "failed": failed,
        "headlines": headlines, "news_err": news_err, "news_ts": news_ts,
        "headline_meter": headline_meter, "headline_detail": headline_detail,
        "spy_gex": spy_gex, "fed": fed,
        "components": components, "score_today": score_today,
        "breakdown": breakdown, "past_comps": past_comps, "score": score,
        "fear": fear, "fear_detail": fear_detail,
        "rot": rot, "rot_detail": rot_detail, "snaps": snaps,
        "today": _toronto_today(),
        "history_mtime": _history_mtime(),
        "data_key": data_key,
        "bars_through": bars_through,
        "asof": asof,
    }


_STATE = load_dashboard_state()
idx = _STATE["idx"]
vm = _STATE["vm"]
vx = _STATE["vx"]
sec = _STATE["sec"]
xa = _STATE["xa"]
br = _STATE["br"]
rot_data = _STATE["rot_data"]
data_ts = _STATE["data_ts"]
vx_fut = _STATE["vx_fut"]
vx_fut_asof = _STATE["vx_fut_asof"]
vx_fut_err = _STATE["vx_fut_err"]
sfred = _STATE["sfred"]
cr5y = _STATE["cr5y"]
failed = _STATE["failed"]
headlines = _STATE["headlines"]
news_err = _STATE["news_err"]
news_ts = _STATE["news_ts"]
headline_meter = _STATE["headline_meter"]
headline_detail = _STATE["headline_detail"]
spy_gex = _STATE["spy_gex"]
fed = _STATE["fed"]
components = _STATE["components"]
score_today = _STATE["score_today"]
breakdown = _STATE["breakdown"]
past_comps = _STATE["past_comps"]
score = _STATE["score"]
fear = _STATE["fear"]
fear_detail = _STATE["fear_detail"]
rot = _STATE["rot"]
rot_detail = _STATE["rot_detail"]
snaps = _STATE["snaps"]
asof = _STATE["asof"]
if failed:
    st.warning(f"Data unavailable for: {', '.join(failed)} — "
               "affected widgets show neutral values.")
col_ts, col_btn = st.columns([5, 1])
with col_ts:
    st.caption(f"{asof} · panels auto-refresh every 5 min · ↻ Refresh reloads now")
with col_btn:
    if st.button("↻ Refresh", width="stretch"):
        st.cache_data.clear()
        # Force one live-GEX attempt: backdate failure entries so
        # the backoff window reads expired, count preserved (a
        # repeat failure keeps escalating). The crumb negative-
        # cache in gex_v8 is deliberately NOT cleared — Refresh
        # must not re-burst getcrumb inside a closed window.
        for _etf, (_t, _msg, _n, _r) in list(_gex_fail_cache.items()):
            _gex_fail_cache[_etf] = (_t - _r - 1, _msg, _n, _r)
        # Refresh is one of the two live-Yahoo triggers (the other
        # is a stale feed): arm a one-shot live attempt per ETF in
        # THIS session only — the GEX tab's resolve in the rerun
        # below consumes each arm, so later loads (and every other
        # session) return to trimmed-feed-primary instead of
        # bypassing the fresh feed until container restart. Also
        # drop the module feed cache so the newest 15-min snapshot
        # is re-downloaded.
        st.session_state[_GEX_FORCE_LIVE_KEY] = _GEX_ETFS
        G.clear_feed_cache()
        F.clear_failure_cache()
        _fail_cache.clear()
        st.rerun()


@st.cache_data(ttl=3600)
def composite_history(days: int = 22, data_key=None):
    """Trailing composite, oldest → newest. Past days use price-based
    sleeves only (GEX/Fed/news are today-only inputs, neutral before).

    `data_key` is the fingerprint load_dashboard_state() computes from the
    price inputs build_components() reads. A fragment re-run passes the
    fresh key, so the cached trail recomputes when the underlying prices
    change instead of serving the trail computed from the first run's data
    until the TTL expires. (No leading underscore: Streamlit excludes
    underscore-prefixed args from the cache key.)"""
    return [S.composite(build_components(n))[0] for n in range(days - 1, -1, -1)]

# (fear / rotation / technical snapshots are computed inside
# load_dashboard_state() above and unpacked into _STATE.)


# Timed auto-refresh: every data tab is an st.fragment that re-runs on this
# interval without a full page reload or a manual ↻ Refresh.
#   300 s (5 min) — deliberately shorter than the shortest live-feed TTL
#   (load_data, 15 min) so fresh data shows within ~5 min of a cache
#   expiring, but far slower than the 15-min Yahoo cadence: a fragment
#   re-run is a cheap cache-hit re-render, not a new fetch. The daily
#   snapshot file is not TTL-bound at all — load_history() is keyed on the
#   file's mtime, so a new snapshot shows on the very next tick. The
#   interval is one constant (not market-hours-aware): off-hours ticks are
#   the same cheap re-render, and Streamlit Cloud bills nothing per tick.
# Fragments cover all 10 tabs: every tab is data-driven (live prices,
# FRED, headlines, calendar, earnings, GEX, Fed Watch). The sidebar,
# header and manual ↻ Refresh button stay outside the fragments — the
# button still clears every cache and does a full rerun, exactly as before.
FRAGMENT_RUN_EVERY_S = 300

# One shared Plotly config for every chart: the modebar toolbar overlapped
# long chart titles (known cosmetic nit), and no chart here needs it —
# hover/zoom still work without the toolbar buttons.
PLOTLY_CONFIG = {"displayModeBar": False}

tabs = st.tabs(["Overview", "Indices", "Volatility", "Macro",
                "Sector Rotation", "News Risk", "Economic Calendar", "Earnings",
                "GEX", "Fed Watch"])
_DATA_ASOF = asof

# ---------------- OVERVIEW ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_overview")
def _tab_overview():
    _s = load_dashboard_state()
    idx = _s["idx"]
    vm = _s["vm"]
    xa = _s["xa"]
    snaps = _s["snaps"]
    score = _s["score"]
    score_today = _s["score_today"]
    components = _s["components"]
    past_comps = _s["past_comps"]
    breakdown = _s["breakdown"]
    fear = _s["fear"]
    fear_detail = _s["fear_detail"]
    rot = _s["rot"]
    rot_detail = _s["rot_detail"]
    headline_meter = _s["headline_meter"]
    _today = _s["today"]
    _DATA_ASOF = _s["asof"]
    history_mtime = _s["history_mtime"]
    data_key = _s["data_key"]
    st.caption(f"{_DATA_ASOF} · composite & sleeves from Yahoo Finance "
               "daily bars; history panels read data/history.json.")
    # --- Prior-day sleeves: prefer the frozen daily snapshot so the
    # briefing (and the day-over-day caption below) agree with
    # "What changed" — all three then read the same yesterday. Falls back
    # to the recomputed prior when no snapshot exists yet (first days).
    _hist = load_history(history_mtime)
    _prev = H.latest_record(_hist, before=_today.isoformat())
    # Stale-snapshot alarm (2026-12-28, item 17): the latest record
    # on file (today's included — _prev excludes it) vs the latest
    # session whose weekday 5:30 PM ET snapshot should have landed
    # (6:30 PM ET grace). Green = current, red = stale/unknown,
    # with honest ET session dates either way.
    _latest_rec = H.latest_record(_hist)
    _now_et = datetime.now(_TORONTO)
    _stale = H.snapshot_staleness(
        _latest_rec["date"] if _latest_rec else None, _today,
        _now_et.hour + _now_et.minute / 60, _NYSE_HOLIDAYS,
        _NYSE_CALENDAR_COVERAGE_END)
    if _stale["state"] == "current":
        st.caption(f"🟢 :green[{_stale['message']}]")
    else:
        st.markdown(f"🔴 :red[**{_stale['message']}**]")
    if _prev and _prev.get("sleeves"):
        _prior_comps = {k: (float(v),) for k, v in _prev["sleeves"].items()}
    else:
        _prior_comps = past_comps[0]
    # --- Today's briefing: 3-bullet synthesis ---
    _reg = S.regime(score)
    _deltas = SA.sleeve_deltas(components, _prior_comps)
    _mover = max(_deltas.items(), key=lambda kv: abs(kv[1])) if _deltas else None
    _nc = _next_catalysts(_today)
    if _nc:
        _n0, _d0, _t0, _p0 = _nc[0]
        _nwhen = _countdown_label(_d0, _today)
        _nc_txt = (f"{_n0}{f' ({_p0})' if _p0 else ''} — {_d0:%a %b %d}, "
                   f"{_t0} ({_nwhen})")
    else:
        _nc_txt = "none scheduled"
    st.subheader("Today's briefing")
    st.markdown(f"- **Regime: {_reg}** — composite {score:.1f}/100 "
                f"(today's read {score_today:.1f}, 3-day average {score:.1f}).")
    if _mover is not None and abs(_mover[1]) >= 0.5:
        st.markdown(f"- **Biggest sleeve mover:** {_mover[0]} {_mover[1]:+.1f} "
                    "pts since yesterday.")
    else:
        st.markdown("- **Biggest sleeve mover:** no sleeve moved more than "
                    "0.5 pts since yesterday — a steady tape.")
    st.markdown(f"- **Next catalyst:** {_nc_txt}.")
    for _warn in _catalyst_schedule_warnings(_today):
        st.caption(f"⚠️ {_warn}")
    GL.show("Overview")

    c1, c2 = st.columns([1, 2])
    with c1:
        st.plotly_chart(gauge(score, "Composite Sentiment"), width="stretch", config=PLOTLY_CONFIG)
        reg = S.regime(score)
        color = {"Risk-On": "green", "Neutral": "gray", "Risk-Off": "orange",
                 "Extreme Fear": "red"}[reg]
        st.markdown(f"### :{color}[{reg}]")
        hist = composite_history(data_key=data_key)
        hdates = idx["S&P 500"].index[-len(hist):]
        sfig = go.Figure(go.Scatter(x=hdates, y=hist, mode="lines",
                                    line=dict(color="#1f77b4", width=2),
                                    name="Composite"))
        sfig.add_hline(y=50, line_dash="dot", line_color="#888")
        EV.add_event_vlines(sfig, hdates.min(), hdates.max())
        sfig.update_layout(title="Past month", height=200,
                           margin=dict(t=30, b=10, l=10, r=10),
                           yaxis=dict(range=[0, 100]), xaxis_title="",
                           yaxis_title="")
        st.plotly_chart(sfig, width="stretch", config=PLOTLY_CONFIG)
        st.caption("Verticals: FOMC decisions (gray dash) · CPI releases "
                   "(light dot).")
        _hist_df = pd.DataFrame({"date": hdates, "composite": hist})
        st.download_button("⬇ Composite history (CSV)",
                           _hist_df.to_csv(index=False),
                           "composite_history.csv", "text/csv",
                           key="dl_composite_hist")
        st.plotly_chart(SA.attribution_figure(breakdown, S.WEIGHTS),
                        width="stretch", config=PLOTLY_CONFIG)
        _yd = SA.sleeve_deltas(components, _prior_comps)
        if _yd:
            _rows = sorted(_yd.items(), key=lambda kv: kv[1])
            st.caption("Day-over-day sleeve change, in points (price-based "
                       "sleeves only — Positioning, News and Macro use "
                       "today-only inputs): " +
                       "; ".join(f"{k} {v:+.1f}" for k, v in _rows) + ".")
    with c2:
        st.subheader("What drives the score")
        rows = [{"Component": k, "Score": round(v["score"], 1),
                 "Weight": f"{int(S.WEIGHTS[k]*100)}%", "Detail": v["detail"]}
                for k, v in breakdown.items()]
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        st.caption("100 = most bullish. Headline is the 3-day average "
                   f"(today {score_today:.1f}). Weights: " +
                   ", ".join(f"{k} {int(w * 100)}%"
                             for k, w in S.WEIGHTS.items()) + ".")

    # --- What changed vs the latest daily history record ---
    # (_hist / _prev resolved above, shared with the briefing deltas.)
    st.subheader("What changed")
    if not _prev or not _prev.get("sleeves"):
        st.info("Daily history is still accumulating — the first snapshot "
                "lands after today's close.")
    else:
        _psleeves = _prev.get("sleeves") or {}
        _seeded = _prev.get("src") == "backtest_v2"
        _wrows, _drivers = [], []
        for _nm in H.SLEEVES:
            _cur = float(components[_nm][0])
            _pv = _psleeves.get(_nm)
            if _pv is None or (_seeded and _nm in ("Positioning", "News")):
                _wrows.append({"Sleeve": _nm, "Today": round(_cur, 1),
                               "Prior": "—", "Δ pts": "—"})
                continue
            _d = _cur - float(_pv)
            _wrows.append({"Sleeve": _nm, "Today": round(_cur, 1),
                           "Prior": round(float(_pv), 1),
                           "Δ pts": f"{_d:+.1f}"})
            _drivers.append((_nm, _d * S.WEIGHTS[_nm], _d))
        _pc = _prev.get("composite")
        if _pc is not None:
            _dc = score_today - float(_pc)
            _dc_txt = (f":green[▲ {_dc:+.1f} pts]" if _dc >= 0
                       else f":red[▼ {_dc:+.1f} pts]")
            st.markdown(f"**Composite (today's read):** {score_today:.1f} vs "
                        f"{float(_pc):.1f} on {_prev['date']} — {_dc_txt}")
        if _drivers:
            _top = sorted(_drivers, key=lambda x: abs(x[1]), reverse=True)[:3]
            _bits = [f"{_nm} {'▲' if _d >= 0 else '▼'} {_d:+.1f} pts"
                     for _nm, _contrib, _d in _top]
            st.markdown("**Top drivers of the move:** " + " · ".join(_bits) + ".")
        st.dataframe(pd.DataFrame(_wrows), width="stretch", hide_index=True)
        if _seeded:
            st.caption("Prior record is the v2 backtest seed (through Sep 29, 2026) — "
                       "Positioning and News had no live history then, and the deltas "
                       "span the gap until live snapshots accumulate. Live daily "
                       "snapshots accrue from Oct 22, 2026.")
        else:
            st.caption(f"Prior record: daily snapshot for {_prev['date']} "
                       "(recorded weekdays after the close).")

    # --- Regime history: percentiles + extremes log ---
    with st.expander("Regime history & extremes log"):
        _recs = H.records(_hist)
        _p1, _n1 = H.percentile_of(score_today, _recs, 365, today=_today)
        _p5, _n5 = H.percentile_of(score_today, _recs, 1825, today=_today)
        if _p1 is not None and _p5 is not None:
            st.markdown(f"Today's composite ({score_today:.1f}) sits at the "
                        f"**{ordinal(round(_p1))} percentile** of the past year "
                        f"({_n1} trading days) and the "
                        f"**{ordinal(round(_p5))} percentile** "
                        f"of the past five years ({_n5} trading days).")
        _recent = [r for r in _recs
                   if r["date"] >= (_today - timedelta(days=1825)).isoformat()]
        if _recent:
            _hfig = go.Figure(go.Scatter(
                x=[r["date"] for r in _recent],
                y=[r["composite"] for r in _recent],
                mode="lines", line=dict(color="#1f77b4", width=1.5),
                name="Composite"))
            _hfig.add_hline(y=70, line_dash="dash", line_color="#2ecc71")
            _hfig.add_hline(y=30, line_dash="dash", line_color="#e74c3c")
            _hfig.update_layout(title="Composite — past 5 years (daily)",
                                height=260, margin=dict(t=40, b=10, l=10, r=10),
                                yaxis=dict(range=[0, 100]),
                                xaxis_title="", yaxis_title="")
            st.plotly_chart(_hfig, width="stretch", config=PLOTLY_CONFIG)
        _ext = H.extremes(_recs)
        if _ext:
            _erows = [{"Date": e["date"],
                       "Composite": f"{e['composite']:.1f}",
                       "Regime": ("Risk-On" if e["composite"] >= 70
                                  else "Extreme Fear"),
                       "SPY close": (f"{e['spy_close']:,.2f}"
                                     if e.get("spy_close") else "—"),
                       "SPY +20d": (f"{e['fwd20_pct']:+.1f}%"
                                    if e.get("fwd20_pct") is not None
                                    else "pending")}
                      for e in _ext]
            st.dataframe(pd.DataFrame(_erows), width="stretch",
                         hide_index=True)
            st.caption(f"{len(_ext)} extreme days shown (composite ≥ 70 or ≤ 30), "
                       "newest first. History 2015 – Sep 2026 is the v2 backtest "
                       "seed — Positioning and News score neutral 50 there (no live "
                       "history), so seeded extremes read slightly milder than live "
                       "ones would. Live snapshots accrue from Oct 22, 2026.")
        else:
            st.caption("No extreme days in the recorded history yet.")

    st.subheader("Market snapshot")
    cols = st.columns(4)
    for (name, s), col in zip(snaps.items(), cols):
        # Day-change is rendered as a custom pill, not st.metric's delta:
        # Streamlit adds its own arrow to string deltas (always up/green),
        # which produced the doubled "↑ ▼" and wrong color.
        col.metric(name, f"{s['last']:,.1f}")
        ret = s["ret_1d"]
        if ret is not None:
            up = ret >= 0
            arrow = "▲" if up else "▼"
            color = "#3ddc84" if up else "#ff6b6b"
            bg = "rgba(61,220,132,0.15)" if up else "rgba(255,107,107,0.15)"
            col.markdown(
                f"<span style='display:inline-block;padding:0.15rem 0.7rem;"
                f"border-radius:999px;background:{bg};color:{color};"
                f"font-weight:600;font-size:0.85rem;'>"
                f"{arrow} {ret:+.2f}% today</span>",
                unsafe_allow_html=True)
    st.subheader("Market commentary")
    ctx = {
        "score": score, "regime": S.regime(score), "breakdown": breakdown,
        "fear": fear, "rot": rot, "rot_detail": rot_detail,
        "headline_meter": headline_meter,
        "vix": vm["VIX"], "y10": vm["US 10Y Yield"], "dxy": vm["DXY (USD Index)"],
        "snaps": snaps,
    }
    st.info(C.market_commentary(ctx))
    st.markdown("**Macro in context — where each stands vs the past year:**")
    st.markdown("- " + C.vix_commentary(vm["VIX"]))
    st.markdown("- " + C.dxy_commentary(vm["DXY (USD Index)"]))
    st.markdown("- " + C.yield_commentary(vm["US 10Y Yield"], vm["US 5Y Yield"]))

    st.subheader("Key levels — past year")
    mcols = st.columns(3)
    for col, (label, df, fmt) in zip(
            mcols[:2],
            [("VIX", vm["VIX"], "{:.1f}"),
             ("DXY", vm["DXY (USD Index)"], "{:.1f}")]):
        with col:
            if df.empty:
                st.metric(label, "n/a")
                continue
            last = float(df["close"].iloc[-1])
            st.metric(label, fmt.format(last))
            ma50 = df["close"].rolling(50).mean()
            fig = line_chart(df, f"{label} — past year",
                             extra={"50-day avg": ma50})
            fig.update_layout(height=240, margin=dict(t=35, b=10))
            st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
    with mcols[2]:
        # Displayed 10Y = FRED DGS10 official close via the shared accessor
        # (load_ten_year) — the same value Fed Watch and Macro show. The
        # chart is Yahoo ^TNX (intraday) and is labelled as such.
        _s10 = ten_year_or_none()
        if _s10:
            st.metric("US 10Y", f"{_s10[0]:.2f}%",
                      help=f"FRED DGS10 close as of {_s10[1]} — same series "
                           "as Fed Watch & Macro")
        else:
            st.metric("US 10Y", "n/a")
        _y10 = vm["US 10Y Yield"]
        if not _y10.empty:
            _fig = line_chart(_y10, "US 10Y — past year (Yahoo ^TNX, intraday)",
                              extra={"50-day avg":
                                     _y10["close"].rolling(50).mean()})
            _fig.update_layout(height=240, margin=dict(t=35, b=10))
            st.plotly_chart(_fig, width="stretch", config=PLOTLY_CONFIG)

    st.subheader("Fear context & rotation")
    f1, f2 = st.columns(2)
    with f1:
        st.plotly_chart(gauge(fear, "Fear Context (VIX/SPX)", invert=True),
                        width="stretch", config=PLOTLY_CONFIG)
        st.caption(f"{fear_detail} — market volatility, not news.")
    with f2:
        st.plotly_chart(gauge(rot, "Risk-Off Rotation", invert=True),
                        width="stretch", config=PLOTLY_CONFIG)
        st.caption(f"{rot_detail} — growth vs safe-haven day move.")

    st.subheader("Cross-asset context")
    xa_cols = st.columns(5)
    xa_defs = [("VIX", vm["VIX"], "{:.1f}"),
               ("DXY", vm["DXY (USD Index)"], "{:.1f}"),
               ("WTI Crude", xa["WTI Crude Oil"], "${:.1f}"),
               ("Gold", xa["Gold"], "${:.0f}"),
               ("US 10Y", vm["US 10Y Yield"], "{:.2f}%")]
    _s10x = ten_year_or_none()
    for col, (label, df, fmt) in zip(xa_cols, xa_defs):
        if label == "US 10Y":
            # Same shared FRED DGS10 close as everywhere else (see above).
            if _s10x:
                col.metric("US 10Y", f"{_s10x[0]:.2f}%",
                           help=f"FRED DGS10 close as of {_s10x[1]}")
            else:
                col.metric("US 10Y", "n/a")
            continue
        if df.empty:
            col.metric(label, "n/a")
            continue
        last = float(df["close"].iloc[-1])
        r1m = pct_change(df, 21)
        col.metric(label, fmt.format(last),
                   f"{r1m:+.1f}% 1M" if r1m is not None else "")

with tabs[0]:
    _tab_overview()

# ---------------- INDICES ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_indices")
def _tab_indices():
    _s = load_dashboard_state()
    idx = _s["idx"]
    snaps = _s["snaps"]
    _DATA_ASOF = _s["asof"]
    st.caption(f"{_DATA_ASOF} · Yahoo Finance.")
    GL.show("Indices")
    for name, df in idx.items():
        if df.empty:
            continue
        s = snaps[name]
        st.subheader(name)
        c1, c2 = st.columns([3, 2])
        with c1:
            st.plotly_chart(line_chart(
                df.tail(252), f"{name} — 1 year",
                {"SMA 50": sma(df["close"], 50).tail(252),
                 "SMA 200": sma(df["close"], 200).tail(252)}),
                width="stretch", config=PLOTLY_CONFIG)
        with c2:
            def fmt(x, suffix=""):
                return "—" if x is None else f"{x:,.2f}{suffix}"
            st.dataframe(pd.DataFrame([
                {"Metric": "RSI (14)", "Value": f"{s['rsi']:.1f} ({s['rsi_state']})"},
                {"Metric": "Above SMA 50", "Value": str(s["above_sma50"])},
                {"Metric": "Above SMA 200", "Value": str(s["above_sma200"])},
                {"Metric": "Golden cross (50>200)", "Value": str(s["golden_cross"])},
                {"Metric": "MACD histogram",
                 "Value": f"{s['macd_hist']:.2f} ({'bullish' if s['macd_bullish'] else 'bearish'})"},
                {"Metric": "Off 52-week high", "Value": f"{s['off_52w_high_pct']:+.1f}%"},
                {"Metric": "1-day return", "Value": fmt(s["ret_1d"], "%")},
                {"Metric": "1-week return", "Value": fmt(s["ret_1w"], "%")},
                {"Metric": "1-month return", "Value": fmt(s["ret_1m"], "%")},
            ]), width="stretch", hide_index=True)

with tabs[1]:
    _tab_indices()

# ---------------- VOLATILITY ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_volatility")
def _tab_volatility():
    _s = load_dashboard_state()
    idx = _s["idx"]
    vm = _s["vm"]
    vx = _s["vx"]
    xa = _s["xa"]
    cr5y = _s["cr5y"]
    vx_fut = _s["vx_fut"]
    vx_fut_asof = _s["vx_fut_asof"]
    vx_fut_err = _s["vx_fut_err"]
    _DATA_ASOF = _s["asof"]
    st.subheader("Volatility overview")
    st.caption(f"{_DATA_ASOF}"
               + (f" · VX futures curve as of {vx_fut_asof:%b %d, %Y} (CBOE)"
                  if vx_fut_asof else ""))
    GL.show("Volatility")
    st.info(C.volatility_overview(vm["VIX"], vx["VVIX"], vx["SKEW"],
                                  vx["VIX 9D"], vx["VIX 3M"],
                                  spx_df=idx["S&P 500"],
                                  hyg_df=xa["High-Yield (HYG)"],
                                  lqd_df=xa["Inv-Grade (LQD)"]))

    mcols = st.columns(4)
    for col, (label, df, fmt) in zip(
            mcols,
            [("VIX", vm["VIX"], "{:.1f}"),
             ("VVIX", vx["VVIX"], "{:.0f}"),
             ("SKEW", vx["SKEW"], "{:.0f}"),
             ("MOVE", vx["MOVE"], "{:.0f}")]):
        with col:
            if df.empty:
                st.metric(label, "n/a")
                continue
            st.metric(label, fmt.format(float(df["close"].iloc[-1])))

    if not vm["VIX"].empty:
        st.plotly_chart(line_chart(vm["VIX"].tail(252), "VIX — 1 year",
                                   {"SMA 50": sma(vm["VIX"]["close"], 50).tail(252)}),
                        width="stretch", config=PLOTLY_CONFIG)
        vix = float(vm["VIX"]["close"].iloc[-1])
        st.write(f"**VIX {vix:.1f}** — " +
                 ("complacent (<15)" if vix < 15 else
                  "normal (15–20)" if vix < 20 else
                  "elevated (20–30)" if vix < 30 else "panic (>30)"))

    if not vx["VVIX"].empty:
        st.plotly_chart(line_chart(vx["VVIX"].tail(252), "VVIX — volatility of VIX, 1 year",
                                   {"SMA 50": sma(vx["VVIX"]["close"], 50).tail(252)}),
                        width="stretch", config=PLOTLY_CONFIG)
        vv = float(vx["VVIX"]["close"].iloc[-1])
        st.write(f"**VVIX {vv:.0f}** — " +
                 ("elevated (>120): heavy demand for volatility protection" if vv > 120 else
                  "subdued (<80): little demand for crash protection" if vv < 80 else
                  "in its normal range (80–120)"))

    if not vx["SKEW"].empty:
        st.plotly_chart(line_chart(vx["SKEW"].tail(252), "SKEW — tail-risk pricing, 1 year",
                                   {"SMA 50": sma(vx["SKEW"]["close"], 50).tail(252)}),
                        width="stretch", config=PLOTLY_CONFIG)
        sk = float(vx["SKEW"]["close"].iloc[-1])
        st.write(f"**SKEW {sk:.0f}** — " +
                 ("elevated (≥135): downside protection is expensive" if sk >= 135 else
                  "calm (≤115): downside protection is cheap" if sk <= 115 else
                  "middling: tail fear neither stretched nor complacent"))

    if not vx["MOVE"].empty:
        st.plotly_chart(line_chart(vx["MOVE"].tail(252), "MOVE — bond-market volatility, 1 year",
                                   {"SMA 50": sma(vx["MOVE"]["close"], 50).tail(252)}),
                        width="stretch", config=PLOTLY_CONFIG)
        mv = float(vx["MOVE"]["close"].iloc[-1])
        st.write(f"**MOVE {mv:.0f}** — " +
                 ("stressed (≥140): bond volatility pricing real rates risk" if mv >= 140 else
                  "calm (≤80): rates volatility subdued" if mv <= 80 else
                  "normal: no acute stress in rates markets"))

    v9d, v3m = vx["VIX 9D"], vx["VIX 3M"]
    if not v9d.empty and not v3m.empty and not vm["VIX"].empty:
        fig = go.Figure()
        for s, name in [(v9d.tail(252)["close"], "VIX 9D"),
                        (vm["VIX"].tail(252)["close"], "VIX 30D"),
                        (v3m.tail(252)["close"], "VIX 3M")]:
            fig.add_trace(go.Scatter(x=s.index, y=s, name=name))
        fig.update_layout(title="VIX term structure — 1 year", height=320,
                          margin=dict(t=40, b=10))
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
        l9, l30, l3 = (float(v9d["close"].iloc[-1]),
                       float(vm["VIX"]["close"].iloc[-1]),
                       float(v3m["close"].iloc[-1]))
        shape = ("backwardation ⚠️ — near-term fear exceeds longer-term expectations"
                 if l9 > l30 else
                 "flat — no strong near-vs-far fear signal"
                 if abs(l3 - l9) < 1.0 else
                 "contango — the normal upward-sloping vol curve")
        st.write(f"**{l9:.1f} / {l30:.1f} / {l3:.1f}** (9D / 30D / 3M) — {shape}")

    st.subheader("VIX futures term structure (CBOE)")
    if vx_fut_err:
        st.warning(f"VIX futures unavailable: {vx_fut_err}")
    elif vx_fut is not None and not vx_fut.empty:
        fig = go.Figure(go.Scatter(x=vx_fut["expiration"], y=vx_fut["price"],
                                   mode="lines+markers", name="VX"))
        fig.update_layout(title=f"VX futures curve — as of {vx_fut_asof:%b %d, %Y}",
                          height=320, margin=dict(t=40, b=10),
                          xaxis_title="Expiration", yaxis_title="Price")
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
        front = float(vx_fut["price"].iloc[0])
        back = float(vx_fut["price"].iloc[-1])
        st.write(f"**Front {front:.2f} → back {back:.2f}** — " +
                 ("backwardation ⚠️ — futures traders expect near-term stress"
                  if front > back else
                  "contango — futures curve upward-sloping as usual"))
        st.caption("Source: CBOE daily settlement CSVs (free, no key).")

    st.subheader("Realized vs implied volatility")
    spx = idx["S&P 500"]
    if spx.empty or vm["VIX"].empty:
        st.warning("Realized-vol data unavailable.")
    else:
        realized = spx["close"].pct_change().rolling(30).std() * (252 ** 0.5) * 100
        both = pd.DataFrame({"Realized 30D": realized,
                             "VIX (implied)": vm["VIX"]["close"]}).dropna().tail(252)
        fig = go.Figure()
        for col in both.columns:
            fig.add_trace(go.Scatter(x=both.index, y=both[col], name=col))
        fig.update_layout(title="30-day realized vol vs VIX — 1 year", height=320,
                          margin=dict(t=40, b=10), yaxis_title="Vol (ann. %)")
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
        lv, lr = float(both["VIX (implied)"].iloc[-1]), float(both["Realized 30D"].iloc[-1])
        st.write(f"**VIX {lv:.1f} vs realized {lr:.1f}** — " +
                 ("options pricing fear the tape hasn't shown yet" if lv - lr > 2 else
                  "realized vol running hotter than options imply" if lr - lv > 2 else
                  "implied and realized roughly in line"))

    st.subheader("Credit fear gauge — HYG/LQD")
    cr5y, _cr_err = _shared_load(
        "credit_5y", load_credit_5y,
        lambda e: {k: pd.DataFrame()
                   for k in ("High-Yield (HYG)", "Inv-Grade (LQD)")})
    hyg, lqd = cr5y["High-Yield (HYG)"], cr5y["Inv-Grade (LQD)"]
    if hyg.empty or lqd.empty:
        st.warning("Credit data unavailable.")
    else:
        ratio = (hyg["close"] / lqd["close"]).dropna()  # 5y: band calibration
        disp = ratio.tail(504)  # 2y chart window
        fig = line_chart(pd.DataFrame({"close": disp}), "HYG / LQD — 2 years",
                         {"SMA 50": sma(ratio, 50).tail(504)})
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
        rl = float(ratio.iloc[-1])
        m50 = float(sma(ratio, 50).iloc[-1])
        st.write(f"**HYG/LQD {rl:.3f}** — " +
                 (f"below 50-day avg ({m50:.3f}): credit stress the VIX may be missing"
                  if rl < m50 else
                  f"above 50-day avg ({m50:.3f}): credit markets calm"))
        pctl = float((ratio <= rl).mean()) * 100
        band = ("near 2-year highs — strong credit risk appetite" if pctl >= 80 else
                "in the upper part of its 2-year range" if pctl >= 60 else
                "mid-range vs the last 2 years" if pctl >= 40 else
                "in the lower part of its 2-year range — fading risk appetite" if pctl >= 20 else
                "near 2-year lows — credit stress")
        q20 = float(ratio.quantile(0.2)); q80 = float(ratio.quantile(0.8))
        with st.expander("How to read this gauge"):
            st.markdown(
                "- **What it is:** HYG (high-yield “junk” bonds) ÷ LQD "
                "(investment-grade bonds). Both are bond funds, so the ratio "
                "isolates appetite for *credit* risk.\n"
                "- **How to read it:** a *rising* ratio means investors are "
                "comfortable reaching for yield (risk-on); a *falling* ratio "
                "means flight from junk into quality (risk-off) — it often "
                "leads or confirms equity stress.\n"
                f"- **Right now:** {rl:.3f} sits in the {pctl:.0f}th percentile "
                f"of its 5-year range — {band}."
            )
            st.markdown("**Regime bands** — percentiles of the trailing 5-year "
                        "range (they move as the window rolls):")
            st.markdown(
                "| Regime | HYG/LQD range |\n"
                "|---|---|\n"
                f"| 🟢 Complacent (low fear) | ≥ {q80:.3f} |\n"
                f"| 🟡 Normal | {q20:.3f} – {q80:.3f} |\n"
                f"| 🔴 High fear | < {q20:.3f} |"
            )

with tabs[2]:
    _tab_volatility()

# ---------------- MACRO (FRED API) ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_macro")
def _tab_macro():
    _s = load_dashboard_state()
    vm = _s["vm"]
    st.subheader("US Macro — FRED")
    st.caption("Official macro series via the FRED API "
               "(Federal Reserve Bank of St. Louis).")
    GL.show("Macro")
    try:
        econ = load_economy()
        econ_err = None
    except FR.FredNoKey:
        econ, econ_err = None, "nokey"
    except Exception as e:
        econ, econ_err = None, str(e)
    if econ_err == "nokey":
        st.info("The Macro tab needs a free FRED API key — get one at "
                "https://fred.stlouisfed.org/docs/api/api_key.html and add it as "
                "the `FRED_API_KEY` secret (Streamlit Cloud: app Settings → Secrets; "
                "local runs: `.streamlit/secrets.toml`). Then press ↻ Refresh.")
    elif econ_err:
        st.warning(f"FRED data unavailable: {econ_err}")
    else:
        st.info(C.macro_overview(econ, vm["DXY (USD Index)"]))

        def econ_display(sid: str, df: pd.DataFrame) -> pd.Series:
            v = df["value"]
            if sid in ("CPIAUCSL", "PCEPI", "PCEPILFE"):
                return v.pct_change(12) * 100
            if sid == "ICSA":
                return v.rolling(4).mean()
            if sid == "PAYEMS":
                return v.diff()
            if sid == "GDP":
                return (v / v.shift(1)) ** 4 * 100 - 100
            return v

        fmts = {"FEDFUNDS": "{:.2f}%", "UNRATE": "{:.1f}%",
                "CPIAUCSL": "{:+.1f}%", "PCEPI": "{:+.1f}%",
                "PCEPILFE": "{:+.1f}%", "T5YIE": "{:.2f}%",
                "ICSA": "{:,.0f}", "PAYEMS": "{:+,.0f}k",
                "GDP": "{:+.1f}%", "DGS2": "{:.2f}%", "DGS10": "{:.2f}%"}
        heads, asofs = {}, {}
        for sid in FR.ECON_SERIES:
            heads[sid], asofs[sid] = FR.headline_value(sid, econ[sid])
        _econ_asof = max(df.index[-1] for df in econ.values())
        st.caption(f"FRED data as of {_econ_asof:%b %d, %Y} (latest series date) · "
                   "each card's tooltip shows its own as-of date.")

        def econ_cards(sids, cols=None):
            cols = cols or st.columns(len(sids))
            for col, sid in zip(cols, sids):
                val = heads[sid]
                col.metric(FR.ECON_SERIES[sid],
                           fmts[sid].format(val) if val is not None else "n/a",
                           help=f"As of {asofs[sid]}")

        def econ_chart(sid, col=None):
            s = econ_display(sid, econ[sid]).dropna().tail(260)
            fig = go.Figure(go.Scatter(x=s.index, y=s, line=dict(width=2)))
            fig.update_layout(title=f"{FR.ECON_SERIES[sid]} — 5 years",
                              height=300, margin=dict(t=40, b=10))
            (col or st).plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)

        st.subheader("Inflation")
        econ_cards(["CPIAUCSL", "PCEPI", "PCEPILFE", "T5YIE"])
        cols = st.columns(2)
        econ_chart("CPIAUCSL", cols[0])
        econ_chart("PCEPI", cols[1])
        cols = st.columns(2)
        econ_chart("PCEPILFE", cols[0])
        econ_chart("T5YIE", cols[1])

        st.subheader("Fed Funds Rate")
        econ_cards(["FEDFUNDS", "DGS2", "DGS10"])
        econ_chart("FEDFUNDS")
        y2 = econ_display("DGS2", econ["DGS2"]).dropna().tail(260)
        y10 = econ_display("DGS10", econ["DGS10"]).dropna().tail(260)
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=y2.index, y=y2, name="2Y"))
        fig.add_trace(go.Scatter(x=y10.index, y=y10, name="10Y"))
        fig.update_layout(title="Treasury yields (FRED) — 5 years",
                          height=300, margin=dict(t=40, b=10))
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
        spr_hist = (y10 - y2).dropna().tail(260)
        fig = go.Figure(go.Scatter(x=spr_hist.index, y=spr_hist,
                                   line=dict(width=2),
                                   fill="tozeroy"))
        fig.add_hline(y=0, line_dash="dash", line_color="gray")
        fig.update_layout(title="10Y–2Y spread — 5 years",
                          height=300, margin=dict(t=40, b=10),
                          yaxis_ticksuffix="pp")
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)

        st.subheader("US Treasury yield curve")
        yc, yc_err = _secondary_load("yield_curve", load_yield_curve,
                                     lambda e: {})
        if yc_err:
            st.caption(f"⚠️ {yc_err} — partial curve shown; retrying "
                       "in ~15 min (not cached as complete).")
        if yc:
            def curve_on(target):
                pts = []
                for label, (_sid, yrs) in FR.YIELD_CURVE_SERIES.items():
                    if label not in yc:
                        continue
                    s = yc[label]["value"]
                    s = s[s.index <= target]
                    if not s.empty:
                        pts.append((yrs, label, float(s.iloc[-1])))
                return pts

            latest = max(df.index[-1] for df in yc.values())
            curves = [
                (curve_on(latest), f"Now ({latest:%b %d, %Y})", None),
                (curve_on(latest - pd.Timedelta(days=30)), "1 month ago", "dash"),
                (curve_on(latest - pd.Timedelta(days=365)), "1 year ago", "dot"),
            ]
            fig = go.Figure()
            for pts, name, dash in curves:
                if not pts:
                    continue
                fig.add_trace(go.Scatter(
                    x=[p[0] for p in pts], y=[p[2] for p in pts],
                    mode="lines+markers", name=name,
                    line=dict(dash=dash) if dash else {},
                    text=[p[1] for p in pts],
                    hovertemplate="%{text}: %{y:.2f}%<extra></extra>"))
            if curves[0][0]:
                fig.update_xaxes(
                    tickvals=[p[0] for p in curves[0][0]],
                    ticktext=[p[1] for p in curves[0][0]])
            fig.update_layout(height=380, margin=dict(t=40, b=10),
                              xaxis_title="Maturity", yaxis_title="Yield (%)",
                              yaxis_ticksuffix="%")
            st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
            d = {p[1]: p[2] for p in curves[0][0]}
            if "10Y" in d and "2Y" in d:
                spr = d["10Y"] - d["2Y"]
                st.caption(f"10Y–2Y spread {spr:+.2f}pp — " +
                           ("inverted ⚠️" if spr < 0 else "normal"))

        st.subheader("Labour Market")
        unrate = econ["UNRATE"]["value"]
        sahm, _sahm_trig = SH.sahm_rule(unrate)
        lm_cols = st.columns(4)
        econ_cards(["UNRATE", "ICSA", "PAYEMS"], lm_cols[:3])
        with lm_cols[3]:
            trig = _sahm_trig
            st.metric("Sahm rule",
                      f"{sahm:.2f}pp" if sahm is not None and not pd.isna(sahm) else "n/a",
                      "⚠️ above 0.50 trigger" if trig else "below 0.50 trigger",
                      help=f"As of {asofs['UNRATE']}; 3-mo avg unemployment "
                           "vs its 12-mo low — a recession has started when it hits 0.50")
        unrate_yoy = unrate.iloc[-1] - unrate.iloc[-13] if len(unrate) > 13 else None
        pay3m = econ["PAYEMS"]["value"].diff().tail(3).mean()
        labor_bits = []
        if unrate_yoy is not None:
            labor_bits.append(
                f"unemployment {unrate.iloc[-1]:.1f}% "
                f"({'up' if unrate_yoy > 0 else 'down'} {abs(unrate_yoy):.1f}pp "
                "vs a year ago)")
        if not pd.isna(pay3m):
            labor_bits.append(f"payrolls averaging {pay3m:+,.0f}k/month over 3 months")
        if sahm is not None:
            labor_bits.append(
                f"Sahm rule {sahm:.2f}pp "
                f"({'⚠️ recession trigger (≥0.50)' if sahm >= 0.50 else 'below 0.50 trigger'}")
        if labor_bits:
            st.info("**Labor read:** " + "; ".join(labor_bits) + ".")
        cols = st.columns(2)
        econ_chart("UNRATE", cols[0])
        econ_chart("ICSA", cols[1])
        econ_chart("PAYEMS")

        st.subheader("GDP")
        econ_cards(["GDP"])
        econ_chart("GDP")

        st.subheader("Financial Conditions — Chicago Fed NFCI")
        nfci, nfci_err = _secondary_load("nfci", load_nfci,
                                         lambda e: None)
        if nfci is None or nfci.empty:
            st.caption("NFCI unavailable right now"
                       + (f" ({nfci_err}); retrying in ~15 min."
                          if nfci_err else "."))
        else:
            nv = nfci["value"].dropna()
            nlast = float(nv.iloc[-1])
            nasof = nv.index[-1]
            st.metric("NFCI (weekly)", f"{nlast:+.2f}",
                      help=f"As of {nasof:%b %d, %Y}")
            nfig = go.Figure(go.Scatter(x=nv.index[-260:], y=nv.iloc[-260:],
                                        line=dict(width=2)))
            nfig.add_hline(y=0, line_dash="dash", line_color="gray")
            nfig.update_layout(title="NFCI — 5 years (above 0 = tighter than average)",
                               height=300, margin=dict(t=40, b=10))
            st.plotly_chart(nfig, width="stretch", config=PLOTLY_CONFIG)
            st.caption("Chicago Fed National Financial Conditions Index: 105 weekly "
                       "financial indicators standardized — positive values mean "
                       "conditions are tighter than their historical (1971–) average, "
                       "negative looser. Source: FRED (NFCI).")

        st.caption("Series IDs: " + ", ".join(
            dict.fromkeys(list(FR.ECON_SERIES) + ["NFCI"] +
                          [sid for sid, _yrs in FR.YIELD_CURVE_SERIES.values()])) +
            ". Source: FRED API, Federal Reserve Bank of St. Louis.")

    st.subheader("Dollar Strength")
    st.caption("Yahoo Finance (DX-Y.NYB) — 1 year.")
    if vm["DXY (USD Index)"].empty:
        st.warning("DXY data unavailable.")
    else:
        st.plotly_chart(line_chart(vm["DXY (USD Index)"].tail(252), "DXY — 1 year",
                                   {"SMA 50": sma(vm["DXY (USD Index)"]["close"], 50).tail(252)}),
                        width="stretch", config=PLOTLY_CONFIG)
        st.markdown("- " + C.dxy_commentary(vm["DXY (USD Index)"]))

with tabs[3]:
    _tab_macro()

# ---------------- SECTOR ROTATION ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_sector_rotation")
def _tab_sector_rotation():
    _s = load_dashboard_state()
    sec = _s["sec"]
    _DATA_ASOF = _s["asof"]
    st.caption(f"{_DATA_ASOF} · Yahoo Finance sector ETFs.")
    GL.show("Sector Rotation")
    perf = []
    for name, df in sec.items():
        if df.empty:
            continue
        perf.append({"Sector": name, "Ticker": SECTORS[name],
                     "1M %": pct_change(df, 21), "3M %": pct_change(df, 63)})
    pdf = pd.DataFrame(perf).dropna().sort_values("1M %", ascending=False)
    c1, c2 = st.columns(2)
    with c1:
        colors = ["#2ecc71" if x >= 0 else "#e74c3c" for x in pdf["1M %"]]
        fig = go.Figure(go.Bar(x=pdf["Sector"], y=pdf["1M %"],
                               marker_color=colors, name="1M %"))
        fig.update_layout(title="S&P sector rotation — 1-month returns",
                          height=380, margin=dict(t=40, b=100))
        fig.update_xaxes(tickangle=45)
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
    with c2:
        colors = ["#2ecc71" if x >= 0 else "#e74c3c" for x in pdf["3M %"]]
        fig = go.Figure(go.Bar(x=pdf["Sector"], y=pdf["3M %"],
                               marker_color=colors, name="3M %"))
        fig.update_layout(title="S&P sector rotation — 3-month returns",
                          height=380, margin=dict(t=40, b=100))
        fig.update_xaxes(tickangle=45)
        st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
    off = pdf[pdf["Sector"].isin(OFFENSIVE_SECTORS)]["1M %"].mean()
    dfn = pdf[pdf["Sector"].isin(DEFENSIVE_SECTORS)]["1M %"].mean()
    st.info(f"**Rotation read:** offensive sectors avg {off:+.1f}% vs defensive "
            f"{dfn:+.1f}% over 1M — "
            f"{'risk-on tilt' if off > dfn else 'defensive tilt'}.")
    st.dataframe(pdf.style.format({"1M %": "{:+.2f}%", "3M %": "{:+.2f}%"}),
                 width="stretch", hide_index=True)

with tabs[4]:
    _tab_sector_rotation()

# ---------------- NEWS RISK ----------------
# Severity bands in 20-point increments; single source for gauge + legend.
HEADLINE_RISK_BANDS = [
    ("0–20 · Calm", 0, 20, "#2ecc71"),
    ("20–40 · Low", 20, 40, "#f1c40f"),
    ("40–60 · Elevated", 40, 60, "#f39c12"),
    ("60–80 · High", 60, 80, "#e67e22"),
    ("80–100 · Severe", 80, 100, "#e74c3c"),
]

@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_news_risk")
def _tab_news_risk():
    _s = load_dashboard_state()
    headlines = _s["headlines"]
    headline_meter = _s["headline_meter"]
    headline_detail = _s["headline_detail"]
    news_err = _s["news_err"]
    news_ts = _s["news_ts"]
    history_mtime = _s["history_mtime"]
    GL.show("News Risk")
    if news_err:
        st.warning(f"News feed unavailable: {news_err}")
    elif headlines:
        if news_ts is not None:
            age_min = int((datetime.now(timezone.utc) - news_ts).total_seconds() // 60)
            age_str = "just now" if age_min < 1 else f"{age_min} min ago"
            st.caption(f"Headlines fetched "
                       f"{news_ts.astimezone(ZoneInfo('America/Toronto')):%b %d, %Y · %I:%M %p ET}"
                       f" ({age_str}) · Sources: Google News, CNBC")
        meter, detail = headline_meter, headline_detail
        c1, c2 = st.columns([1, 2])
        with c1:
            st.plotly_chart(gauge(
                meter, "Headline Risk",
                steps=[{"range": [lo, hi], "color": c}
                       for _lbl, lo, hi, c in HEADLINE_RISK_BANDS]),
                width="stretch", config=PLOTLY_CONFIG)
            segs = "".join(
                f"<div style='flex:1;background:{c};"
                f"color:{'#fff' if i >= 2 else '#333'};text-align:center;"
                f"font-size:10px;padding:3px 1px;line-height:1.25;'>{lbl}</div>"
                for i, (lbl, _lo, _hi, c) in enumerate(HEADLINE_RISK_BANDS))
            st.markdown(
                "<div style='display:flex;border-radius:4px;overflow:hidden;'>"
                f"{segs}</div>", unsafe_allow_html=True)
            st.caption("Severity scale: 0 = calm, 100 = maximum headline risk.")
            st.caption(detail)
            st.caption("Negation- and verb-aware keywords + VADER sentiment, "
                       "net-scored per headline. 'Deal'/'tariff'/'yield' "
                       "scored by context ('deal signed' vs 'deal collapses', "
                       "'yields ease' vs 'yields surge'); gauge averages the "
                       "10 riskiest headlines. Fed/CPI are neutral context.")
        with c2:
            for h in headlines:
                badge = {"high": "🔴", "medium": "🟡", "low": "⚪",
                         "bullish": "🟢"}[h["risk"]]
                st.markdown(f"`{h['published']}` {badge} **[{h['source']}]** "
                            f"{h['title']} — {h['risk_reason']}")
        st.subheader("Headline risk — daily trend")
        _ns = H.news_series(H.records(load_history(history_mtime)), 30)
        if len(_ns) >= 2:
            _nfig = go.Figure(go.Scatter(
                x=[r["date"] for r in _ns], y=[r["news_risk"] for r in _ns],
                mode="lines+markers", line=dict(color="#e67e22", width=2),
                name="Headline Risk"))
            _nfig.add_hline(y=80, line_dash="dash", line_color="#e74c3c")
            _nfig.update_layout(title="Headline Risk gauge — daily snapshots (last 30)",
                                height=240, margin=dict(t=40, b=10, l=10, r=10),
                                yaxis=dict(range=[0, 100]),
                                xaxis_title="", yaxis_title="")
            st.plotly_chart(_nfig, width="stretch", config=PLOTLY_CONFIG)
            st.caption("One point per weekday snapshot (recorded after the close). "
                       "History accrues from Oct 22, 2026 — no backfill exists for "
                       "a live headline gauge.")
        elif _ns:
            st.caption(f"Daily gauge history accrues from Oct 22, 2026 — "
                       f"{len(_ns)} snapshot so far (latest {_ns[-1]['news_risk']:.0f}). "
                       "The trend chart appears once a few days land.")
        else:
            st.caption("Daily gauge history accrues from Oct 22, 2026 — "
                       "one point per weekday snapshot.")

        st.subheader("Recurring themes in today's headlines")
        _THEMES = {
            "Tariffs & trade": ("tariff", "trade war", "trade deal"),
            "Fed & rates": ("fed", "fomc", "rate cut", "rate hike",
                            "powell", "warsh"),
            "Inflation": ("inflation", "cpi", "prices"),
            "Yields & bonds": ("yield", "treasury", "bond"),
            "Oil & energy": ("oil", "opec", "crude", "gasoline"),
            "AI & chips": (" ai ", "artificial intelligence", "nvidia",
                           "chip", "semiconductor"),
            "Earnings & guidance": ("earnings", "guidance", "revenue", "profit"),
            "Geopolitics": ("war", "missile", "sanction", "attack", "ceasefire"),
        }
        _counts: dict[str, int] = {}
        for _lbl, _kws in _THEMES.items():
            _n = sum(1 for h in headlines
                     if any(k in f" {h['title'].lower()} " for k in _kws))
            if _n:
                _counts[_lbl] = _n
        if _counts:
            _tfig = go.Figure(go.Bar(
                x=list(_counts.values()), y=list(_counts.keys()),
                orientation="h", marker_color="#1f77b4"))
            _tfig.update_layout(
                title=f"Headlines mentioning each theme (of {len(headlines)} fetched)",
                height=280, margin=dict(t=40, b=10, l=10, r=10),
                xaxis_title="Headlines")
            st.plotly_chart(_tfig, width="stretch", config=PLOTLY_CONFIG)
        else:
            st.caption("No tracked themes in today's headlines.")
    else:
        st.info("No headlines right now.")

with tabs[5]:
    _tab_news_risk()

# ---------------- ECONOMIC CALENDAR ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_econ_calendar")
def _tab_econ_calendar():
    # No shared state: this tab re-calls its own cached loader(s)
    # below, so there is nothing to reload here.
    (events, cal_ts), err = _secondary_load(
        "calendar", load_calendar, lambda e: ([], None))
    st.caption(f"Fetched {cal_ts.astimezone(ZoneInfo('America/Toronto')):%b %d, %Y · %I:%M %p ET} "
               "(cached up to 1h) · Source: Nasdaq." if cal_ts else
               "Source: Nasdaq.")
    GL.show("Economic Calendar")
    if err:
        st.warning(f"Calendar feed {'partial' if events else 'unavailable'}: "
                   f"{err} — retrying in ~15 min (not cached as complete).")
    if events:
        st.subheader(f"US economic calendar — this week + next 7 days ({len(events)})")
        # Streamlined filters: one search box (matches date, time, event,
        # forecast, previous, actual) + impact selector.
        fs, fi = st.columns([3, 1])
        q = fs.text_input("Search events", placeholder="e.g. FOMC, CPI, payrolls…",
                          key="cal_q", label_visibility="collapsed")
        impacts = sorted({e["impact"] for e in events})
        sel_impacts = fi.multiselect("Impact", impacts, default=impacts,
                                     key="cal_f_impact",
                                     label_visibility="collapsed",
                                     placeholder="Impact")
        ql = q.lower()
        # .get() with defaults: never crash if a cached older event payload
        # (e.g. from a previous deploy) lacks the newer keys.
        filtered = [
            e for e in events
            if e.get("impact") in sel_impacts
            and (not ql or ql in f"{e.get('date', '')} {e.get('time_et', '')} "
                                f"{e.get('event', '')} {e.get('period', '') or ''} "
                                f"{e.get('forecast', '—')} "
                                f"{e.get('previous', '—')} {e.get('actual', '—')}".lower())
        ]
        st.caption(f"Showing {len(filtered)} of {len(events)} events.")
        verdicts = [e.get("verdict") for e in filtered]
        rows = [{"Date": e.get("date", ""), "Time": e.get("time_et", ""),
                 "Event": e.get("event", "") +
                          (f" ({e['period']})" if e.get("period") else ""),
                 "Impact": e.get("impact", ""),
                 "Forecast": e.get("forecast", "—"),
                 "Previous": e.get("previous", "—"),
                 "Actual": e.get("actual", "—")}
                for e in filtered]
        cdf = pd.DataFrame(rows)
        def highlight(row):
            v = verdicts[row.name]
            icolor = {"High": "#e74c3c", "Medium": "#f39c12"}.get(row["Impact"], "")
            itint = f"background-color: {icolor}33" if icolor else ""
            out = []
            for col in row.index:
                if col == "Actual" and v == "good":
                    out.append("background-color: #27ae6055; font-weight: 600")
                elif col == "Actual" and v == "bad":
                    out.append("background-color: #e74c3c55; font-weight: 600")
                else:
                    out.append(itint)
            return out
        st.dataframe(cdf.style.apply(highlight, axis=1),
                     width="stretch", hide_index=True)
        st.caption("Source: Nasdaq economic calendar (times ET). Released events "
                   "stay on the calendar all week — actuals are highlighted "
                   "🟢 green when better than forecast/previous, 🔴 red when worse. "
                   "The period in brackets is the reference period each release "
                   "reports (e.g. CPI (Sep), GDP (Q3)), derived from each "
                   "indicator's standard reporting lag.")
    elif not err:
        st.info("No events found.")

with tabs[6]:
    _tab_econ_calendar()

# ---------------- EARNINGS ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_earnings")
def _tab_earnings():
    _s = load_dashboard_state()
    _today = _s["today"]
    history_mtime = _s["history_mtime"]
    (earnings, earn_ts), err = _secondary_load(
        "earnings", load_earnings, lambda e: ([], None))
    st.caption(f"Fetched {earn_ts.astimezone(ZoneInfo('America/Toronto')):%b %d, %Y · %I:%M %p ET} "
               "(cached up to 1h) · Source: Nasdaq; implied moves: Yahoo Finance "
               "option chains (CBOE fallback)."
               if earn_ts else
               "Source: Nasdaq; implied moves: Yahoo Finance option chains "
               "(CBOE fallback).")
    GL.show("Earnings")
    if err:
        st.warning(f"Earnings feed {'partial' if earnings else 'unavailable'}: "
                   f"{err} — retrying in ~15 min (not cached as complete).")
    if earnings:
        today_str = _today.isoformat()
        # .get() with defaults: never crash if a cached older payload
        # (e.g. from a previous deploy) lacks the newer keys.
        # Table 1 = everything already reported (yesterday + today so far);
        # Table 2 = still to report (later today + next 7 days).
        reported = [e for e in earnings
                    if e.get("date", "") < today_str
                    or (e.get("date", "") == today_str and e.get("eps_actual"))]
        upcoming = [e for e in earnings
                    if e.get("date", "") > today_str
                    or (e.get("date", "") == today_str and not e.get("eps_actual"))]
        if reported:
            st.subheader(f"Reported — yesterday & today ({len(reported)} notable)")
            rrows = []
            verdicts = []
            for e in reported:
                row = {"Date": e.get("date", ""), "Symbol": e.get("symbol", ""),
                       "Company": e.get("name", ""),
                       "Mkt Cap ($B)": e.get("mcap_b", ""),
                       "EPS actual": e.get("eps_actual") or "—",
                       "EPS est.": e.get("eps_forecast") or "—",
                       "Surprise": (f"{e['surprise']:+.1f}%"
                                    if e.get("surprise") is not None else "—")}
                s = e.get("surprise")
                verdicts.append("beat" if (s or 0) > 0 else "miss" if (s or 0) < 0 else "")
                rrows.append(row)
            def earn_highlight(row):
                v = verdicts[row.name]
                rv = rverdicts[row.name] if rverdicts else ""
                out = []
                for col in row.index:
                    cell_v = rv if col == "Rev actual" else v if col == "EPS actual" else ""
                    if cell_v == "beat":
                        out.append("background-color: #27ae6055; font-weight: 600")
                    elif cell_v == "miss":
                        out.append("background-color: #e74c3c55; font-weight: 600")
                    else:
                        out.append("")
                return out
            st.dataframe(pd.DataFrame(rrows).style.apply(earn_highlight, axis=1),
                         width="stretch", hide_index=True)
            st.caption("Surprise 🟢 green = beat, 🔴 red = miss vs consensus.")
        else:
            st.caption("Nothing reported yet.")
        if upcoming:
            st.subheader(f"Upcoming — today & next 7 days ({len(upcoming)} notable)")
            rows = []
            for e in upcoming:
                row = {"Date": e.get("date", ""), "Time": e.get("time") or "—",
                       "Symbol": e.get("symbol", ""), "Company": e.get("name", ""),
                       "Mkt Cap ($B)": e.get("mcap_b", ""),
                       "EPS est.": e.get("eps_forecast") or "—"}
                rows.append(row)
            st.dataframe(pd.DataFrame(rows),
                         width="stretch", hide_index=True)
        st.caption("Source: Nasdaq earnings calendar. Filtered to companies ≥ $5B market cap.")

        st.subheader("Implied-move scorecard — chain names")
        _CHAIN = {"NVDA", "AMD", "MU", "AAPL", "META", "GOOG", "GOOGL"}
        _up = [e for e in upcoming if (e.get("symbol") or "").upper() in _CHAIN]
        if _up:
            _urows = []
            for e in _up:
                _sym = (e.get("symbol") or "").upper()
                _iv = implied_or_none(_sym, e.get("date", ""),
                                      e.get("time") or "")
                _urows.append({
                    "Date": e.get("date", ""), "Symbol": _sym,
                    "Time": e.get("time") or "—",
                    "Implied move": (f"±{_iv['implied_pct']:.1f}%"
                                     if _iv else "n/a"),
                    "Straddle expiry": (_iv["expiry"] if _iv else "—")})
            st.dataframe(pd.DataFrame(_urows), width="stretch",
                         hide_index=True)
        else:
            st.caption("No chain-name prints (NVDA, AMD, MU, AAPL, META, GOOG) "
                       "in the next 7 days.")
        _ents = [e for e in H.earnings_entries(load_history(history_mtime))
                 if e.get("date", "") <= today_str]
        if _ents:
            _srows = []
            for e in reversed(_ents):
                _imp, _real = e.get("implied_pct"), e.get("realized_pct")
                _srows.append({
                    "Date": e.get("date", ""), "Symbol": e.get("ticker", ""),
                    "Implied": (f"±{_imp:.1f}%" if _imp is not None else "—"),
                    "Actual move": (f"{_real:.1f}%" if _real is not None
                                    else "pending"),
                    "Result": ("—" if _real is None or _imp is None else
                               "within implied" if _real <= _imp
                               else "beyond implied")})
            st.dataframe(pd.DataFrame(_srows), width="stretch",
                         hide_index=True)
        st.caption("Implied = ATM straddle ÷ spot from the Yahoo Finance "
                   "option chain (CBOE fallback), "
                   "captured before the print — never backfilled. Actual = "
                   "close-to-close move across the reaction session. Scorecard "
                   "accrues via the daily snapshot; META's Oct 21, 2026 implied "
                   "was reconstructed from the Oct 20 chain archive.")
    elif not err:
        st.info("No notable earnings in the last day / next 7 days.")

with tabs[7]:
    _tab_earnings()

# ---------------- GEX ----------------
@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_gex")
def _tab_gex():
    # No shared state: this tab re-calls its own cached loader(s)
    # below, so there is nothing to reload here.
    st.subheader("Gamma exposure (GEX)")
    GL.show("GEX")
    st.caption("Dealer gamma positioning from listed option chains — SPY/QQQ/IWM "
               "as S&P 500 / Nasdaq 100 / Russell 2000 proxies. Positive GEX = "
               "dealers long gamma (dampens moves); negative = short gamma "
               "(amplifies moves). Nearest 3 expiries, prior-day open interest. [gex-v5]")

    st.subheader("GEX history — SPY")
    (_gh, _gh_source), _gh_err = _secondary_load(
        "gex_history", load_gex_history, lambda e: (None, None))
    if _gh_err:
        st.caption(f"⚠️ {_gh_err} — retrying in ~15 min "
                   "(not cached as current).")
    if _gh is None:
        st.info("\U0001F4CA GEX history is being collected — check back once "
                "a few daily snapshots land.")
    else:
        _gfig = make_subplots(specs=[[{"secondary_y": True}]])
        _gfig.add_trace(go.Scatter(x=_gh["date"], y=_gh["net_gex_m"],
                                   name="Net GEX ($M/pt)",
                                   line=dict(color="#1f77b4", width=2)),
                        secondary_y=False)
        _gfig.add_trace(go.Scatter(x=_gh["date"], y=_gh["flip_dist"],
                                   name="\u03b3flip distance (pts)",
                                   line=dict(color="#f1c40f", width=1.5,
                                             dash="dot")),
                        secondary_y=True)
        _gfig.update_layout(title="SPY — net GEX and \u03b3flip distance over time",
                            height=320, margin=dict(t=40, b=10),
                            legend=dict(orientation="h", y=1.02))
        _gfig.update_yaxes(title_text="Net GEX ($M/pt)", secondary_y=False)
        _gfig.update_yaxes(title_text="Spot \u2212 \u03b3flip (pts)",
                           secondary_y=True)
        st.plotly_chart(_gfig, width="stretch", config=PLOTLY_CONFIG)
        st.caption(f"Source: {_gh_source}.")

    st.subheader("Put/call — SPY open interest")
    if _gh is not None and "pc_oi" in _gh.columns \
            and _gh["pc_oi"].notna().any():
        _pc = _gh.dropna(subset=["pc_oi"]).sort_values("date")
        _latest_pc = float(_pc["pc_oi"].iloc[-1])
        _med_pc = float(_pc["pc_oi"].median())
        _pfig = go.Figure()
        _pfig.add_trace(go.Scatter(x=_pc["date"], y=_pc["pc_oi"],
                                   name="Put/call OI ratio",
                                   line=dict(color="#8e44ad", width=2)))
        _pfig.add_hline(y=_med_pc, line_dash="dot",
                        annotation_text=f"Trailing median {_med_pc:.2f}")
        _pfig.update_layout(title="SPY — put/call open-interest ratio",
                            height=280, margin=dict(t=40, b=10))
        st.plotly_chart(_pfig, width="stretch", config=PLOTLY_CONFIG)
        _vs = "heavier" if _latest_pc > _med_pc else "lighter"
        st.write(f"Latest **{_latest_pc:.2f}** (trailing median "
                 f"{_med_pc:.2f}) — put hedging {_vs} than usual. SPY puts "
                 f"run structurally heavy for hedging, so read this against "
                 f"its own range, not a 1.0 line.")
        st.caption(f"Source: {_gh_source}; total put OI ÷ total call OI "
                   "across the full SPY chain.")
    else:
        st.info("Put/call history is being collected — it appears once the "
                "daily archive rebuild carries the ratio.")
    # Load the three live profiles concurrently: one slow Yahoo fetch must
    # not hold the other two hostage (load_gex is cached, so this is
    # thread-safe). Each load is bounded to ~1 min in src/gex.py, so the
    # tab can never hang the way it did on 2026-11-20 midday. When the
    # live chain fails (Yahoo 429 / CBOE 403), fall back to the latest
    # archive snapshot so the chart still renders, labelled with
    # its snapshot date — only a missing archive leaves "unavailable".
    def _try_gex(etf):
        g, err = resolve_gex(etf)
        return etf, g, err

    # Sequential, not concurrent (2026-12-17): three simultaneous
    # chain fetches are three simultaneous Yahoo crumb fetches,
    # which is exactly the burst that rate-limits the cloud IP.
    # With the shared cached crumb in gex_v8 each load is ~1-3s.
    _gex = {}
    for _etf in ("SPY", "QQQ", "IWM"):
        _e, _g, _err = _try_gex(_etf)
        _gex[_e] = (_g, _err)
    # Chain-data stamp: the caption states the ACTUAL source
    # serving these panels, with snapshot time ET for feed/archive.
    _src = {e: (_gex[e][0].get("source") if _gex[e][0] else None)
            for e in ("SPY", "QQQ", "IWM")}
    _live = [e for e in ("SPY", "QQQ", "IWM")
             if _gex[e][0] is not None and not _gex[e][0].get("as_of")]
    _feed = {e: (_gex[e][0].get("as_of_label") or _gex[e][0]["as_of"])
             for e in ("SPY", "QQQ", "IWM") if _src[e] == "feed"}
    _arch = {e: (_gex[e][0].get("as_of_label") or _gex[e][0]["as_of"])
             for e in ("SPY", "QQQ", "IWM") if _src[e] == "archive"}
    _feed_date = ", ".join(sorted({str(d) for d in _feed.values()}))
    _arch_date = ", ".join(sorted({str(d) for d in _arch.values()}))
    _live_err = next((err for _g, err in _gex.values() if err), "")
    if _feed and not _live and not _arch:
        st.caption(f"Chain data: 15-min trimmed feed snapshot "
                   f"(as of {_feed_date}) — VM-fetched Yahoo chains, "
                   f"refreshed every 15 min in market hours; "
                   f"↻ Refresh reloads and tries live Yahoo once.")
    elif _live and not _feed and not _arch:
        st.caption("Chain data: live Yahoo Finance option chains "
                   "(~15 min delayed), cached up to 15 min — "
                   "↻ Refresh reloads.")
    elif _arch and not _live and not _feed:
        st.caption(f"Chain data: hourly archive snapshot "
                   f"(as of {_arch_date}) — 15-min feed and live "
                   f"chain unavailable; live retry backs off "
                   f"(5→30 min), ↻ Refresh forces one attempt."
                   + (f" Live error: {_live_err[:220]}" if _live_err
                      else ""))
    elif _live or _feed or _arch:
        _parts = []
        if _live:
            _parts.append(f"live Yahoo for {', '.join(_live)}")
        if _feed:
            _parts.append(f"15-min feed snapshot (as of {_feed_date}) "
                          f"for {', '.join(_feed)}")
        if _arch:
            _parts.append(f"hourly archive snapshot "
                          f"(as of {_arch_date}) for {', '.join(_arch)}")
        st.caption("Chain data: " + "; ".join(_parts)
                   + " — ↻ Refresh reloads.")
    else:
        st.caption("Chain data unavailable — feed, live chain and "
                   "archive all failed. ↻ Refresh reloads.")
    for name, etf in [("S&P 500", "SPY"), ("Nasdaq 100", "QQQ"),
                      ("Russell 2000", "IWM")]:
        g, err = _gex[etf]
        if g is None:
            st.markdown(f"#### {name} ({etf})")
            if etf == "SPY" and _gh is not None and not _gh.empty:
                # The daily archive carries SPY's headline numbers, so a
                # dead live chain still leaves something true on screen.
                _last = _gh.iloc[-1]
                st.info(f"Live chain unavailable ({err}) — showing the "
                        f"latest archive snapshot instead.")
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Net GEX",
                          f"${float(_last['net_gex_m']):+.0f}M/pt")
                m2.metric("Put wall (support)",
                          f"{float(_last['put_wall']):.0f}"
                          if pd.notna(_last["put_wall"]) else "—")
                m3.metric("Call wall (resistance)",
                          f"{float(_last['call_wall']):.0f}"
                          if pd.notna(_last["call_wall"]) else "—")
                m4.metric("γflip",
                          f"{float(_last['gamma_flip']):.0f}"
                          if pd.notna(_last["gamma_flip"]) else "—")
                st.caption(f"As of {_last['date'].date()} close (daily "
                           f"archive) — live retry backs off 5→30 min, ↻ Refresh forces one attempt.")
            else:
                st.warning(f"GEX unavailable for {etf}: {err}")
            continue
        st.markdown(f"#### {name} ({etf})")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Net GEX", f"${g['total_net']:+.0f}M/pt")
        m2.metric("Put wall (support)",
                  f"{g['put_wall']:.0f}" if g["put_wall"] else "—")
        m3.metric("Call wall (resistance)",
                  f"{g['call_wall']:.0f}" if g["call_wall"] else "—")
        m4.metric("γflip", G.flip_label(g))
        if g.get("as_of"):
            _kind = ("15-min trimmed feed snapshot"
                     if g.get("source") == "feed"
                     else "hourly archive snapshot")
            st.info(f"Showing the {_kind} (as of "
                    f"{g.get('as_of_label') or g['as_of']}).")
        st.plotly_chart(G.gex_chart(g, f"{name} — net GEX by strike "
                                      f"({', '.join(g['expiries'])})"),
                        width="stretch", config=PLOTLY_CONFIG)
        st.info(f"**Read:** {G.gex_read(g)}")
        _strikes = g.get("strikes")
        if _strikes is not None:
            st.download_button("\u2B07 GEX by strike (CSV)",
                               _strikes.to_csv(index=False),
                               f"gex_by_strike_{etf.lower()}.csv", "text/csv",
                               key=f"dl_gex_{etf}")
    st.caption("Method: per-contract gamma × open interest from Yahoo Finance "
               "option chains (~15 min delayed; Black-Scholes gamma modelled "
               "in-house from implied vol; CBOE delayed quotes as fallback). "
               "GEX = (call OI × call γ − put OI × put γ) × 100 × spot. "
               "Assumes dealers long calls / short puts: positive = long gamma "
               "(dampens), negative = short gamma (amplifies). [gex-v5]")

with tabs[8]:
    _tab_gex()

@st.fragment(run_every=FRAGMENT_RUN_EVERY_S, key="tab_fed_watch")
def _tab_fed_watch():
    # No shared state: this tab re-calls its own cached loader(s)
    # below, so there is nothing to reload here.
    st.subheader("Fed Watch — rate probabilities")
    GL.show("Fed Watch")
    st.caption("Market-implied odds of Fed moves at upcoming FOMC meetings, "
               "stripped from 30-day Fed Funds futures (CME ZQ).")
    st.markdown(f"**Last FOMC decision:** {F.last_decision_text()}")
    _fw_warn = F.manual_constants_warning(_toronto_today())
    if _fw_warn:
        st.warning(_fw_warn)
    (fw, fw_as_of, fw_fetched), fw_err = _secondary_load(
        "fedwatch", load_fedwatch_with_fallback,
        lambda e: (None, None, None))
    if fw_err and not fw:
        st.warning(f"Fed Watch unavailable: {fw_err}")
    if fw:
        if fw_as_of:
            st.info(f"Live ZQ futures unavailable — showing the last good "
                    f"snapshot (as of {fw_as_of}); retrying in ~15 min, "
                    "↻ Refresh forces one attempt. The Macro score "
                    "sleeve reads this same snapshot.")
        lo, hi = fw["target_range"]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Effective fed funds rate",
                  f"{fw['effective_rate']:.2f}%",
                  help=f"FRED DFF as of {fw['effective_date']}")
        c2.metric("Target range", f"{lo:.2f}–{hi:.2f}%")
        nxt = fw["meetings"][0]
        c3.metric("Next FOMC decision",
                  nxt["date"].strftime("%b %d"),
                  f"in {nxt['days_away']} days")
        ten = ten_year_or_none()
        c4.metric("10-year Treasury",
                  f"{ten[0]:.2f}%" if ten else "n/a",
                  help=(f"FRED DGS10 as of {ten[1]}" if ten
                        else "FRED DGS10 unavailable"))
        if fw_fetched is not None:
            _fw_stamp = (f"Odds stripped from ZQ futures fetched "
                         f"{fw_fetched.astimezone(ZoneInfo('America/Toronto')):%b %d, %Y · %I:%M %p ET} "
                         "(cached up to 15 min; ↻ Refresh reloads)")
        else:
            _fw_stamp = (f"Odds from the last-good snapshot as of "
                         f"{fw_as_of} (live fetch failed; see above)")
        st.caption(f"{_fw_stamp} · effective rate "
                   f"as of {fw['effective_date']} · 10Y is FRED DGS10 — the same "
                   "series Overview and Macro display.")
        # Negative-cached ~15 min on failure (item 9) instead of
        # retrying every 5-min tick; ZQ failures are also
        # negative-cached inside fedwatch_v5.
        fwh, _fwh_err = _secondary_load(
            "fedwatch_history", load_fedwatch_history, lambda e: None)
        for m in fw["meetings"]:
            st.markdown(f"#### {m['date'].strftime('%B %d, %Y')} "
                        f"— decision day ({m['days_away']} days away)")
            st.plotly_chart(F.fedwatch_chart(m, "Implied probabilities"),
                            width="stretch", config=PLOTLY_CONFIG)
            st.info(f"**Read:** {F.fedwatch_read(m)}")
            if fwh and m["date"] in fwh:
                st.plotly_chart(
                    F.fedwatch_history_chart(
                        fwh[m["date"]],
                        f"{m['date'].strftime('%b %d')} meeting — "
                        "probability history (90 days)"),
                    width="stretch", config=PLOTLY_CONFIG)
        rates5y, _r5_err = _secondary_load(
            "fed_rates_5y", load_fed_rates_5y, lambda e: None)
        if rates5y is None and _r5_err:
            st.caption(f"Fed-funds 5y chart unavailable ({_r5_err}); "
                       "retrying in ~15 min.")
        if rates5y is not None:
            st.plotly_chart(fed_rates_5y_chart(rates5y),
                            width="stretch", config=PLOTLY_CONFIG)
            st.caption("Daily; shaded band = FOMC target range. Source: FRED "
                       "(DFEDTARU, DFEDTARL, DFF). "
                       "Verticals: FOMC decisions (gray dash) \u00b7 CPI releases "
                       "(light dot).")
            st.download_button("\u2B07 Fed funds 5y (CSV)", rates5y.to_csv(),
                               "fed_funds_5y.csv", "text/csv",
                               key="dl_rates5y")
        st.caption("Method: implied avg rate = 100 − ZQ futures price; expected "
                   "post-meeting rate strips out pre-decision days (chained across "
                   "meetings); expected move split across adjacent 25bp buckets. "
                   "Data: Yahoo Finance (ZQ), FRED (DFF). Educational — not "
                   "investment advice.")

with tabs[9]:
    _tab_fed_watch()

st.divider()
st.caption("Data: Yahoo Finance (prices), FRED API (economy), Google News + CNBC RSS (headlines), ForexFactory "
           "(calendar), Nasdaq (earnings), CME ZQ futures + FRED (Fed Watch). "
           "Educational — not investment advice. "
           "Data caches refresh on ↻ Refresh; data panels also auto-refresh every 5 min.")
