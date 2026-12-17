"""Market data fetching via Yahoo Finance (free, no API key).

Transport order flipped 2026-12-17: the crumbless chart API with
Chrome impersonation now runs FIRST and plain yfinance is the
fallback. Plain-first meant ~29 parallel yf.download calls each
fetching its own Yahoo cookie+crumb; that burst keeps Streamlit
Cloud's shared IP crumb-rate-limited (429 on getcrumb), which then
also killed the GEX tab's impersonated chain fetch. The chart API
needs no crumb at all. Renamed data_v2 -> data_v3 (commentary_v3 /
sentiment_v3 import it); old paths deleted in this push.

Bounded two-transport fetch (2026-12-12): this was the last unbounded
Yahoo path — a bare yf.download() per ticker, ~38 sequential calls in
load_data(), so a tarpitted Yahoo response could hang the whole page
the way it once hung the GEX and Fed Watch tabs. Now: yfinance through
a 15s-timeout session first, Yahoo's chart API with Chrome
impersonation (curl_cffi) as second transport when the first fails or
returns empty, an overall deadline threaded through fetch_all(), and
the per-ticker fetches run in parallel. Same pattern as
src/gex_v2.py / src/fedwatch_v3.py.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import pandas as pd
import requests
import yfinance as yf

INDICES = {
    "S&P 500": "^GSPC",
    "Nasdaq 100": "^NDX",
    "Nasdaq Composite": "^IXIC",
    "Russell 2000": "^RUT",
}
VOL_MACRO = {
    "VIX": "^VIX",
    "DXY (USD Index)": "DX-Y.NYB",
    "US 10Y Yield": "^TNX",
    "US 5Y Yield": "^FVX",  # 5-year Treasury yield (^FVX); no free Yahoo 2Y series
}
SECTORS = {
    "Technology": "XLK",
    "Health Care": "XLV",
    "Financials": "XLF",
    "Energy": "XLE",
    "Industrials": "XLI",
    "Cons. Staples": "XLP",
    "Cons. Disc.": "XLY",
    "Utilities": "XLU",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Communication": "XLC",
}
OFFENSIVE_SECTORS = {"Technology", "Cons. Disc.", "Communication", "Industrials", "Financials",
                     # Cyclical leaners, classified explicitly (never silently defaulted):
                     "Energy", "Materials"}
DEFENSIVE_SECTORS = {"Cons. Staples", "Utilities", "Health Care", "Real Estate"}

# Cross-asset context (free Yahoo futures/ETF series)
CROSS_ASSETS = {
    "WTI Crude Oil": "CL=F",
    "Gold": "GC=F",
    "20Y+ Treasury (TLT)": "TLT",
    "High-Yield (HYG)": "HYG",
    "Inv-Grade (LQD)": "LQD",
}

# Extra volatility gauges for the Volatility tab (free Yahoo CBOE indices)
VOL_EXTRA = {
    "VVIX": "^VVIX",      # vol-of-vol: expected volatility of VIX itself
    "SKEW": "^SKEW",      # tail-risk pricing (100 = normal)
    "VIX 9D": "^VIX9D",   # 9-day VIX for the short end of the term structure
    "VIX 3M": "^VIX3M",   # 3-month VIX for the long end of the term structure
    "MOVE": "^MOVE",      # bond-market volatility (Merrill Lynch Option Volatility Estimate)
}
# Risk-off rotation baskets — TastyDayTraders market-intel formula (v0.5.6),
# adopted 2026-10-01. The score uses each name's DAY % change only:
#   score = 50 + 20 * (safe_avg - growth_avg), rounded, clamped 0-100.
# (XLE/DIA counted as "safe" is their call, replicated faithfully.)
ROTATION_GROWTH = {"Nasdaq 100": "QQQ", "Technology": "XLK",
                   "Semis": "SMH", "Small caps": "IWM"}
ROTATION_SAFE = {"Dow": "DIA", "Health Care": "XLV", "Cons. Staples": "XLP",
                 "Utilities": "XLU", "Energy": "XLE", "Gold": "GLD",
                 "10Y Treasury": "IEF", "2Y Treasury": "SHY",
                 "US Dollar": "UUP"}


class _TimeoutSession(requests.Session):
    """requests session with a per-request timeout. yfinance passes no
    timeout of its own on some paths, so a tarpitted Yahoo request can
    hang a tab indefinitely; every Yahoo call through this session is
    capped. Same pattern as src/gex_v4.py."""

    def __init__(self, timeout: float = 15):
        super().__init__()
        self._timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise a Yahoo OHLCV frame: flat naive DatetimeIndex, lowercase
    columns, only open/high/low/close/volume, no NaN price rows."""
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.columns = [str(c).lower() for c in df.columns]
    if not {"open", "high", "low", "close"}.issubset(df.columns):
        return pd.DataFrame()
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df.index = idx.normalize()
    if "volume" not in df.columns:
        df["volume"] = 0.0
    out = df[["open", "high", "low", "close", "volume"]].copy()
    out["volume"] = out["volume"].fillna(0.0)
    return out.dropna(subset=["open", "high", "low", "close"])


def _fetch_yfinance(ticker: str, period: str, timeout: float) -> pd.DataFrame:
    df = yf.download(ticker, period=period, progress=False,
                     auto_adjust=True, threads=False,
                     session=_TimeoutSession(timeout), timeout=timeout)
    return _clean(df)


def _fetch_chart_api(ticker: str, period: str, timeout: float) -> pd.DataFrame:
    """Second transport: Yahoo chart API with Chrome impersonation — the
    path that still answers when yfinance's session is rate-limited
    (HTTP 429), same as fedwatch_v3._fetch_zq. OHLC is adjusted by the
    adjclose/close ratio to match yfinance auto_adjust=True."""
    from curl_cffi import requests as _rq
    r = _rq.get(
        f"https://query2.finance.yahoo.com/v8/finance/chart/"
        f"{quote(ticker, safe='')}?range={period}&interval=1d",
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=timeout, impersonate="chrome")
    r.raise_for_status()
    result = r.json()["chart"]["result"][0]
    quote_ = result["indicators"]["quote"][0]
    df = pd.DataFrame({
        "open": quote_.get("open"), "high": quote_.get("high"),
        "low": quote_.get("low"), "close": quote_.get("close"),
        "volume": quote_.get("volume"),
    })
    adj = (result["indicators"].get("adjclose") or [{}])[0].get("adjclose")
    if adj:
        ratio = pd.Series(adj, dtype=float) / df["close"].astype(float)
        for col in ("open", "high", "low", "close"):
            df[col] = df[col].astype(float) * ratio
    tz = result.get("meta", {}).get("exchangeTimezoneName") or "America/New_York"
    df.index = (pd.to_datetime(result["timestamp"], unit="s", utc=True)
                .tz_convert(tz).normalize().tz_localize(None))
    return _clean(df)


def fetch_history(ticker: str, period: str = "1y",
                  deadline: float | None = None) -> pd.DataFrame:
    """Daily OHLCV with a flat DatetimeIndex and lowercase columns.

    Never raises: on any failure (network, parse, unexpected schema,
    deadline exceeded) returns an empty DataFrame. Callers must tolerate
    empties — see load_data() in app.py and the guards in sentiment.py.
    `deadline` is a time.monotonic() timestamp bounding both transports.
    """
    def remaining() -> float:
        return 15.0 if deadline is None else deadline - time.monotonic()

    if remaining() <= 0:
        return pd.DataFrame()
    # Chart API first (2026-12-17): crumbless + impersonated, so a
    # 29-ticker parallel load generates zero getcrumb fetches.
    # Plain yfinance (fresh crumb per call, 429-prone in cloud) is
    # only the fallback.
    try:
        df = _fetch_chart_api(ticker, period,
                              max(1.0, min(20.0, remaining())))
        if not df.empty:
            return df
    except Exception:
        pass
    if remaining() <= 3:
        return pd.DataFrame()
    try:
        return _fetch_yfinance(ticker, period,
                               max(1.0, min(15.0, remaining())))
    except Exception:
        return pd.DataFrame()


def fetch_all(tickers: dict[str, str], period: str = "1y",
              deadline: float | None = None,
              max_workers: int = 10) -> dict[str, pd.DataFrame]:
    """Per-ticker fault isolation: one bad ticker can't kill the dashboard.

    Fetches run in parallel under one overall deadline (default 90s);
    tickers unfinished at the deadline come back empty. Their threads
    are bounded by the per-request timeouts and are not joined, so a
    tarpitted Yahoo day costs the deadline, not a hang.
    """
    if deadline is None:
        deadline = time.monotonic() + 90
    out: dict[str, pd.DataFrame] = {name: pd.DataFrame() for name in tickers}
    if not tickers:
        return out
    pool = ThreadPoolExecutor(max_workers=min(max_workers, len(tickers)))
    try:
        futs = {pool.submit(fetch_history, t, period, deadline): name
                for name, t in tickers.items()}
        try:
            for fut in as_completed(futs, timeout=max(0.0, deadline - time.monotonic())):
                try:
                    out[futs[fut]] = fut.result()
                except Exception:  # belt-and-braces; fetch_history swallows
                    out[futs[fut]] = pd.DataFrame()
        except TimeoutError:
            pass  # unfinished tickers stay empty; caller sees the gaps
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return out


def pct_change(df: pd.DataFrame, days: int) -> float | None:
    if len(df) <= days:
        return None
    return float(df["close"].iloc[-1] / df["close"].iloc[-1 - days] - 1) * 100
