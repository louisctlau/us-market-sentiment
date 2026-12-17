"""Fed Watch — market-implied probabilities of Fed rate moves.

Method (CME FedWatch-style, futures-implied):
- 30-day Fed Funds futures (CME ZQ) price the average effective fed funds
  rate over the contract month: implied_rate = 100 - futures_price.
- For each FOMC meeting, the expected post-meeting rate is stripped from
  the meeting-month contract, weighting days before/after the decision day.
  Meetings chain: each meeting's pre-rate is the prior meeting's post-rate.
- The expected move (in 25bp units) is split across the two adjacent
  25bp buckets by linear interpolation, e.g. an expected +17bp move ->
  68% hike 25bp / 32% hold.

Data: Yahoo Finance (ZQ futures), FRED DFF (effective fed funds rate).
Educational — not investment advice.

2026-12-17 (crumb discipline): ZQ fetches run chart-API-first
(crumbless, Chrome impersonation — same order as src/data_v4.py),
plain yfinance only as fallback, because every plain yf.Ticker
call fetches its own Yahoo crumb and this tab's 6 plain-first
calls per load added to the crumb pressure rate-limiting the
cloud IP (which also killed the GEX tab). Both-transport failures
are negative-cached process-wide for 15 min so fragment ticks
stop re-bursting a dead feed; the last-good snapshot serves
meanwhile and ↻ Refresh clears the negative cache for one retry.
Renamed fedwatch_v4 -> fedwatch_v5 (events_v4 imports it).
"""
from __future__ import annotations

import calendar as _calendar
import io
import json
import math
import os
import time
import urllib.request
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
import yfinance as yf

# (decision date, ZQ contract Yahoo ticker). Verified vs federalreserve.gov
# 2026 FOMC calendar: Oct 27-28, Dec 8-9; 2027: Jan 26-27.
# Decision days (second day of each two-day meeting). 2027 dates per the
# Fed's revised tentative schedule, Nov 12, 2026 — note the Oct 26-27
# meeting is a monetary-policy strategy session with NO rate decision,
# so it is deliberately absent here, and there is no December 2027
# meeting. ZQ tickers use CME month codes (F Jan, H Mar, J Apr, M Jun,
# N Jul, U Sep, X Nov).
MEETINGS = [
    (date(2026, 10, 28), "ZQV26.CBT"),
    (date(2026, 12, 9), "ZQZ26.CBT"),
    (date(2027, 1, 27), "ZQF27.CBT"),
    (date(2027, 3, 17), "ZQH27.CBT"),
    (date(2027, 4, 28), "ZQJ27.CBT"),
    (date(2027, 6, 9), "ZQM27.CBT"),
    (date(2027, 7, 28), "ZQN27.CBT"),
    (date(2027, 9, 15), "ZQU27.CBT"),
    (date(2027, 11, 17), "ZQX27.CBT"),
]

# How many upcoming decisions the tab shows. The original design (Sep 2026)
# showed the next three; the list above carries the full schedule so the
# window rolls forward on its own instead of going stale after Jan 27.
N_UPCOMING = 3

DFF_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFF"
DGS10_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"

# Target range set 2026-12-09 (25bp hike to 4.00-4.25%). Shown for context;
# probabilities are derived from futures, not this constant.
TARGET_RANGE = (4.00, 4.25)

# Last FOMC decision, shown as a context line on the tab.
# Update after each meeting alongside TARGET_RANGE and MEETINGS.
LAST_DECISION = {
    "date": date(2026, 12, 9),
    "move": "+25bp",
    "vote": "unanimous",
    "note": "second hike of 2026",
    "sep_median_dot": 4.6,  # December SEP median year-end fed funds rate
}


class _TimeoutSession(requests.Session):
    """requests session with a per-request timeout. yfinance passes no
    timeout of its own, so a tarpitted Yahoo request can hang a tab
    indefinitely; every Yahoo call through this session is capped.
    Same pattern as src/gex_v6.py."""

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", 15)
        return super().request(*args, **kwargs)


def manual_constants_warning(today: date) -> str | None:
    """Loud tripwire for the hand-maintained TARGET_RANGE / LAST_DECISION
    constants (and the glossary's copy of the range): once a scheduled
    meeting day has fully passed (decision lands 14:00 ET, so the meeting
    day itself doesn't count) without LAST_DECISION catching up, the tab
    would silently show the pre-meeting range as current. Returns the
    warning text, or None while the constants are current."""
    passed = [d for d, _ in MEETINGS if d < today]
    if not passed or LAST_DECISION["date"] >= max(passed):
        return None
    return (f"⚠️ Fed Watch manual constants may be stale: the "
            f"{max(passed):%b %d, %Y} FOMC meeting has passed, but "
            f"LAST_DECISION still records {LAST_DECISION['date']:%b %d, %Y} "
            f"— TARGET_RANGE, LAST_DECISION (src/fedwatch_v5.py) and the "
            f"glossary target-range line need updating before the range "
            f"shown here can be trusted.")


def last_decision_text() -> str:
    """One-line summary of the last FOMC decision for the tab header."""
    lo, hi = TARGET_RANGE
    d = LAST_DECISION
    return (f"{d['date'].strftime('%b %d, %Y')}: {d['move']} to "
            f"{lo:.2f}\u2013{hi:.2f}% ({d['vote']} \u2014 {d['note']}). "
            f"December SEP median year-end dot: {d['sep_median_dot']:.1f}%.")


def _fetch_fred_series_once(url: str) -> pd.DataFrame:
    try:
        from curl_cffi import requests as _rq
        r = _rq.get(url, headers={"User-Agent": "Mozilla/5.0"},
                    timeout=20, impersonate="chrome")
        r.raise_for_status()
        df = pd.read_csv(io.BytesIO(r.content))
    except Exception:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            df = pd.read_csv(io.BytesIO(resp.read()))
    date_col = df.columns[0]
    df[date_col] = pd.to_datetime(df[date_col])
    return df.set_index(date_col).sort_index()


def _fetch_fred_series(url: str) -> pd.DataFrame:
    """Full FRED series history as DataFrame with a date index (forward-fillable).

    The FRED download endpoint flakes intermittently, so retry up to 3 times
    with exponential backoff before giving up.
    """
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return _fetch_fred_series_once(url)
        except Exception as e:  # noqa: BLE001 — retry, then re-raise below
            last_exc = e
            time.sleep(1.5 ** attempt)
    assert last_exc is not None
    raise last_exc


def _fetch_dff_df() -> pd.DataFrame:
    """Full DFF history as DataFrame with a date index (forward-fillable)."""
    return _fetch_fred_series(DFF_URL)


def fetch_ten_year() -> tuple[float, date] | None:
    """10-year Treasury yield from FRED DGS10 (public CSV, no API key).

    Returns None on any failure so the tab degrades gracefully instead of
    going down when DGS10 is unavailable.
    """
    try:
        df = _fetch_fred_series(DGS10_URL)[["DGS10"]].dropna()
        last = df.iloc[-1]
        return float(last["DGS10"]), last.name.date()
    except Exception:
        return None

BUCKET_LABELS = {  # 25bp-unit -> label
    -2: "Cut 50bp", -1: "Cut 25bp", 0: "Hold",
    1: "Hike 25bp", 2: "Hike 50bp",
}
BUCKET_COLORS = {
    -2: "#1f77b4", -1: "#6baed6", 0: "#9e9e9e",
    1: "#fb8c00", 2: "#d62728",
}


def _fetch_dff() -> tuple[float, date]:
    """Effective fed funds rate from FRED (no API key needed)."""
    df = _fetch_dff_df().dropna()
    last = df.iloc[-1]
    return float(last["DFF"]), last.name.date()


# --- ZQ fetch: chart-API-first, plain fallback, negative cache ---
# (2026-12-17, crumb discipline.) Plain yfinance fetches a fresh
# Yahoo crumb per Ticker object; chart-API-first (crumbless) means
# a normal Fed Watch load generates zero getcrumb fetches. A
# both-transport failure is negative-cached for 15 min so the
# 5-min fragment ticks don't each re-burst a dead/rate-limited
# feed; ↻ Refresh clears it (clear_failure_cache).
_ZQ_FAIL_TTL_S = 900
_zq_fail_cache: dict = {}


def clear_failure_cache() -> None:
    """Drop ZQ failure negative-cache entries (↻ Refresh)."""
    _zq_fail_cache.clear()


def _zq_cached_failure(key) -> str | None:
    ent = _zq_fail_cache.get(key)
    if ent is not None and time.monotonic() - ent[0] < _ZQ_FAIL_TTL_S:
        return ent[1]
    return None


def _fetch_zq_chart(ticker: str, params: str) -> pd.Series:
    """ZQ closes via Yahoo's chart API with Chrome impersonation
    (crumbless). Series indexed by naive normalized dates."""
    from curl_cffi import requests as _rq
    r = _rq.get(
        f"https://query2.finance.yahoo.com/v8/finance/chart/{ticker}"
        f"?{params}",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=20, impersonate="chrome")
    r.raise_for_status()
    result = r.json()["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    idx = pd.to_datetime(result["timestamp"], unit="s").normalize()
    s = pd.Series(closes, index=idx).dropna()
    if s.empty:
        raise RuntimeError(f"no ZQ data for {ticker}")
    return s


def _fetch_zq_plain(ticker: str, period: str) -> pd.Series:
    """ZQ closes via plain yfinance (bounded session). Fallback
    only — each call fetches its own Yahoo crumb."""
    h = yf.Ticker(ticker, session=_TimeoutSession()).history(
        period=period, auto_adjust=False)
    if h.empty:
        raise RuntimeError(f"no ZQ data for {ticker}")
    h.index = h.index.tz_localize(None).normalize()
    return h["Close"]


def _fetch_zq_series(ticker: str, chart_params: str, plain_period: str,
                     key) -> pd.Series:
    cached = _zq_cached_failure(key)
    if cached is not None:
        raise RuntimeError(
            f"no ZQ data for {ticker} (negative-cached): {cached}")
    errors = []
    try:
        out = _fetch_zq_chart(ticker, chart_params)
        _zq_fail_cache.pop(key, None)
        return out
    except Exception as e:  # noqa: BLE001 - fall through to plain
        errors.append(f"chart: {type(e).__name__}: {e}")
    try:
        out = _fetch_zq_plain(ticker, plain_period)
        _zq_fail_cache.pop(key, None)
        return out
    except Exception as e:  # noqa: BLE001 - both transports failed
        errors.append(f"plain: {type(e).__name__}: {e}")
    msg = "; ".join(errors)
    _zq_fail_cache[key] = (time.monotonic(), msg)
    raise RuntimeError(f"no ZQ data for {ticker}: {msg}")


def _fetch_zq(ticker: str) -> float:
    # Bounded (2026-12-04): a bare yf.Ticker(...).history() passes no
    # timeout of its own, so a tarpitted Yahoo request hung the whole
    # Fed Watch tab (and the main script's fed sleeve) for minutes with
    # no charts and no warning. Chart-API-first since 2026-12-17
    # (crumb discipline — see block comment above).
    s = _fetch_zq_series(ticker, "range=5d&interval=1d", "5d",
                         ("live", ticker))
    return float(s.iloc[-1])


def _fetch_zq_history(ticker: str, days: int) -> pd.Series:
    """Daily ZQ closes for the lookback window, chart API first with
    plain yfinance as fallback (2026-12-17; history had yfinance
    first, so a Yahoo 429 silently dropped every 90-day history
    chart from the tab — Dec 9, 2026 — and each call burned a
    crumb). Returns a Series indexed by naive normalized dates."""
    import datetime as _dt
    end = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=1)
    start = end - _dt.timedelta(days=days + 30)
    return _fetch_zq_series(
        ticker,
        f"period1={int(start.timestamp())}"
        f"&period2={int(end.timestamp())}&interval=1d",
        f"{days + 15}d", ("history", ticker, days))


def _split_buckets(move_bp: float) -> dict[int, float]:
    """Split an expected move (bp) across adjacent 25bp buckets."""
    x = move_bp / 25.0
    lo = math.floor(x + 1e-9)
    frac = x - lo
    out: dict[int, float] = {}
    if frac > 1e-9:
        out[lo] = 1.0 - frac
        out[lo + 1] = frac
    else:
        out[lo] = 1.0
    return out


def fedwatch() -> dict:
    """Compute futures-implied rate probabilities for upcoming FOMC meetings.

    Bounded (2026-12-04): the whole call has a 60s deadline so a slow
    Yahoo day fails fast instead of hanging the tab (and the main script's
    fed sleeve) with no charts and no warning."""
    deadline = time.monotonic() + 60
    eff_rate, eff_date = _fetch_dff()
    today = datetime.now(timezone.utc).date()

    meetings = []
    r_prev = eff_rate
    # Next N_UPCOMING decisions, including one on its decision day itself:
    # the decision lands at 14:00 ET, and dropping it at midnight UTC
    # breaks the chain — the next meeting then strips against the
    # pre-decision rate and reads a wild move (Dec 9, 2026: Jan 27 read
    # +174bp instead of +20bp). Drop a meeting only once its day has
    # passed; the window then rolls forward on its own.
    upcoming = [(d, t) for d, t in MEETINGS if d >= today][:N_UPCOMING]
    for decision, ticker in upcoming:
        if time.monotonic() > deadline:
            raise RuntimeError("fedwatch timed out (60s deadline)")
        price = _fetch_zq(ticker)
        implied = 100.0 - price  # avg effective rate over contract month
        n_days = _calendar.monthrange(decision.year, decision.month)[1]
        d = decision.day
        # days 1..d-1 at r_prev, days d..N at r_post
        r_post = (implied * n_days - r_prev * (d - 1)) / (n_days - d + 1)
        move_bp = (r_post - r_prev) * 100.0
        buckets = _split_buckets(move_bp)
        meetings.append({
            "date": decision,
            "days_away": (decision - today).days,
            "ticker": ticker,
            "futures_price": price,
            "implied_month_rate": implied,
            "prev_rate": r_prev,
            "post_rate": r_post,
            "move_bp": move_bp,
            "buckets": buckets,  # 25bp-unit -> probability
        })
        r_prev = r_post

    if not meetings:
        raise RuntimeError("no upcoming FOMC meetings in schedule")
    return {
        "effective_rate": eff_rate,
        "effective_date": eff_date,
        "target_range": TARGET_RANGE,
        "meetings": meetings,
    }


# --- last-good snapshot -------------------------------------------------
# The daily snapshot cron writes data/fedwatch_last.json; the tab falls back
# to it when the live ZQ fetch fails, so the charts are never blank on a bad
# Yahoo day (same pattern as the GEX archive fallback).

FEDWATCH_LAST_RAW_URL = (
    "https://raw.githubusercontent.com/louisctlau/us-market-sentiment/"
    "main/data/fedwatch_last.json"
)


def fedwatch_to_json(m: dict, as_of: str) -> dict:
    """Serialize a fedwatch() result for data/fedwatch_last.json."""
    return {
        "as_of": as_of,
        "effective_rate": m["effective_rate"],
        "effective_date": m["effective_date"].isoformat(),
        "target_range": list(m["target_range"]),
        "meetings": [
            {**mtg, "date": mtg["date"].isoformat(),
             "buckets": {str(k): v for k, v in mtg["buckets"].items()}}
            for mtg in m["meetings"]
        ],
    }


def fedwatch_from_json(d: dict) -> dict:
    """Restore a fedwatch() result from fedwatch_to_json output. days_away
    is recomputed against today so a stale snapshot still counts down."""
    today = datetime.now(timezone.utc).date()
    meetings = []
    for mtg in d["meetings"]:
        m = dict(mtg)
        m["date"] = date.fromisoformat(mtg["date"])
        m["days_away"] = (m["date"] - today).days
        m["buckets"] = {int(k): v for k, v in mtg["buckets"].items()}
        meetings.append(m)
    return {
        "as_of": d.get("as_of"),
        "effective_rate": d["effective_rate"],
        "effective_date": date.fromisoformat(d["effective_date"]),
        "target_range": tuple(d["target_range"]),
        "meetings": meetings,
    }


def read_fedwatch_last_good() -> dict | None:
    """Last good fedwatch snapshot (GitHub raw first, local copy second).
    Returns None when neither is readable."""
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "data", "fedwatch_last.json")
    for src in (FEDWATCH_LAST_RAW_URL, local):
        try:
            if src.startswith("http"):
                req = urllib.request.Request(
                    src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read()
            else:
                with open(src, "rb") as f:
                    raw = f.read()
            return fedwatch_from_json(json.loads(raw))
        except Exception:
            continue
    return None


def _bucket_line(buckets: dict[int, float]) -> str:
    parts = []
    for k in sorted(buckets):
        label = BUCKET_LABELS.get(k, f"{k * 25:+d}bp")
        parts.append(f"{label} {buckets[k] * 100:.0f}%")
    return " · ".join(parts)


def fedwatch_read(m: dict) -> str:
    """One-line plain-English read of a meeting's probabilities."""
    best = max(m["buckets"], key=m["buckets"].__getitem__)
    p = m["buckets"][best] * 100
    dstr = m["date"].strftime("%b %d")
    if best == 0:
        return (f"For {dstr}, futures price a {p:.0f}% chance the Fed holds "
                f"(expected move {m['move_bp']:+.0f}bp).")
    direction = "hike" if best > 0 else "cut"
    size = abs(best * 25)
    return (f"For {dstr}, futures imply a {p:.0f}% chance of a {size}bp {direction} "
            f"(expected move {m['move_bp']:+.0f}bp, post-meeting rate ~{m['post_rate']:.2f}%).")


def fedwatch_chart(m: dict, title: str) -> go.Figure:
    keys = sorted(m["buckets"])
    fig = go.Figure(go.Bar(
        y=[BUCKET_LABELS.get(k, f"{k * 25:+d}bp") for k in keys],
        x=[m["buckets"][k] * 100 for k in keys],
        orientation="h",
        marker_color=[BUCKET_COLORS.get(k, "#9e9e9e") for k in keys],
        text=[f"{m['buckets'][k] * 100:.0f}%" for k in keys],
        textposition="outside",
    ))
    fig.update_layout(
        title=title, xaxis_title="Probability (%)",
        xaxis=dict(range=[0, max(100, max(m["buckets"].values()) * 100 + 15)]),
        height=280, margin=dict(l=90, r=40, t=40, b=40),
        showlegend=False,
    )
    return fig


def fedwatch_history(days: int = 90) -> dict[date, pd.DataFrame]:
    """Daily history of aggregated hike/hold/cut probabilities per meeting.

    Recomputes the futures-implied distribution for each trading day in the
    lookback window, chaining meetings the same way as fedwatch().
    Returns {decision_date: DataFrame(date, p_hike, p_hold, p_cut)}.
    """
    dff = _fetch_dff_df()[["DFF"]].dropna()
    today = datetime.now(timezone.utc).date()
    # Keep a meeting listed on its decision day itself (same reason as
    # fedwatch(): dropping it at midnight UTC breaks the chain and drops
    # its history chart on the day it matters most). Show the same
    # next-N_UPCOMING window as fedwatch() so every charted meeting has
    # a history chart.
    upcoming = [(d, t) for d, t in MEETINGS if d >= today][:N_UPCOMING]
    if not upcoming:
        raise RuntimeError("no upcoming FOMC meetings in schedule")

    # Align all contract histories on a common trading-day index.
    prices = {}
    for _, ticker in upcoming:
        prices[ticker] = _fetch_zq_history(ticker, days)
    idx = sorted(set().union(*[set(s.index) for s in prices.values()]))
    idx = [d for d in idx if d.date() <= today][-days:]
    if not idx:
        raise RuntimeError("no overlapping ZQ history")
    frame = pd.DataFrame({"date": idx})
    for ticker, s in prices.items():
        frame[ticker] = frame["date"].map(s).ffill()

    dff_daily = dff["DFF"]
    frame["r_prev"] = frame["date"].map(
        lambda d: dff_daily.loc[:d].iloc[-1] if d >= dff_daily.index[0] else np.nan
    ).ffill()

    out: dict[date, pd.DataFrame] = {}
    r_prev_col = "r_prev"
    for decision, ticker in upcoming:
        n_days = _calendar.monthrange(decision.year, decision.month)[1]
        d = decision.day
        implied = 100.0 - frame[ticker]
        r_post = (implied * n_days - frame[r_prev_col] * (d - 1)) / (n_days - d + 1)
        move_bp = (r_post - frame[r_prev_col]) * 100.0
        x = move_bp / 25.0
        lo = np.floor(x + 1e-9)
        frac = x - lo
        # aggregate bucket weights into hike / hold / cut
        p_hold = np.where(lo == 0, 1 - frac, np.where(lo == -1, frac, 0.0))
        p_hike = np.where(lo >= 1, 1 - frac, 0.0) + np.where(lo >= 0, frac, 0.0)
        p_cut = 1.0 - p_hold - p_hike
        out[decision] = pd.DataFrame({
            "date": frame["date"],
            "p_hike": np.clip(p_hike, 0, 1),
            "p_hold": np.clip(p_hold, 0, 1),
            "p_cut": np.clip(p_cut, 0, 1),
        })
        frame[r_prev_col] = r_post  # chain: next meeting starts from here
    return out


def fedwatch_history_chart(df: pd.DataFrame, title: str) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df["date"], y=df["p_hike"] * 100, mode="lines",
                             name="Hike", line=dict(color="#d62728", width=2)))
    fig.add_trace(go.Scatter(x=df["date"], y=df["p_hold"] * 100, mode="lines",
                             name="Hold", line=dict(color="#9e9e9e", width=2)))
    fig.add_trace(go.Scatter(x=df["date"], y=df["p_cut"] * 100, mode="lines",
                             name="Cut", line=dict(color="#1f77b4", width=2)))
    fig.update_layout(
        title=title, yaxis_title="Probability (%)",
        yaxis=dict(range=[0, 100]), height=300,
        margin=dict(l=50, r=20, t=40, b=40),
        hovermode="x unified", legend=dict(orientation="h", y=1.08),
    )
    return fig
