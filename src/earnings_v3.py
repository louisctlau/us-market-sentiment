"""Earnings calendar — yesterday's reported actuals + next N days, via Nasdaq's
public calendar API (no key).

Renamed earnings -> earnings_v2 (2026-12-28, audit Tier 2 item 9):
a day that fails all retries now raises EarningsPartialError
carrying the rows that did load, instead of silently returning a
partial list the app then cached for an hour as if complete.

Renamed earnings_v2 -> earnings_v3 (2026-12-28 evening, Tier 2
live-verification hang): same Nasdaq tarpit that hung the Economic
Calendar tab — this fetch was 8 days x 3 retries x 15s sequential
(360s worst case) in the NEXT tab. Days now fetch in parallel
under one overall deadline (default 25s; a retry only after a fast
failure, never after a timeout), and a total failure serves the
process's last complete list, labelled with its actual fetch time
via EarningsPartialError — never cached as a fresh success."""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

_ET = ZoneInfo("America/Toronto")


class EarningsPartialError(Exception):
    """Some requested days failed; `partial` holds the rows that
    did load and `failed_dates` the ISO dates that did not.
    Raised instead of returned so callers never cache the partial
    list as a complete success (2026-12-28)."""

    def __init__(self, partial, failed_dates, fetched_at=None,
                 stale=False, message=None):
        super().__init__(message or (
            "earnings calendar incomplete: no data for "
            + ", ".join(failed_dates)))
        self.partial = partial
        self.failed_dates = list(failed_dates)
        # When `partial` was actually fetched (last-good fallback);
        # None means just now. `stale` marks the fallback.
        self.fetched_at = fetched_at
        self.stale = stale


# Last COMPLETE earnings list fetched by this process:
# (rows, fetched_at). Served labelled stale on a total failure.
_last_good: tuple | None = None
_last_good_lock = threading.Lock()

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "application/json",
}


def _parse_mcap(s: str) -> float | None:
    """'$3.12T' / '$812.4B' / '$1,246,465,280' -> billions USD. None if missing."""
    if not s or s.strip() in {"--", "N/A"}:
        return None
    s = s.strip()
    m = re.match(r"\$([\d,.]+)\s*([TBMK])$", s)
    if m:
        val = float(m.group(1).replace(",", ""))
        mult = {"T": 1000.0, "B": 1.0, "M": 0.001, "K": 0.000001}[m.group(2)]
        return val * mult
    m = re.match(r"\$([\d,]+)$", s)  # raw dollars, e.g. $1,246,465,280
    if m:
        return float(m.group(1).replace(",", "")) / 1e9
    return None


def _clean_time(s: str) -> str:
    s = (s or "").strip()
    return (s.replace("time-", "").replace("-", " ")
            .replace("pre market", "Pre-market")
            .replace("after hours", "After-hours")
            .replace("not supplied", "—") or "—")


def _parse_surprise(s: str) -> float | None:
    """'11.63' / '-4.2' -> float percent. None if missing."""
    s = (s or "").strip()
    if s in {"", "--", "N/A"}:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _clean_actual(s: str) -> str:
    s = (s or "").strip()
    return "" if s in {"--", "N/A"} else s


def _fetch_day_earnings(ds: str, timeout: float = 10):
    """One date's payload dict, or None if no 200. The Nasdaq API
    intermittently blanks a date, so one retry — but only after a
    FAST failure; retrying a timeout is how a tarpit triples the
    wait (2026-12-28). A 200 with an empty/null data block is a
    legitimately empty day (weekend/holiday) — success."""
    for attempt in range(2):
        t0 = time.monotonic()
        try:
            r = requests.get(
                "https://api.nasdaq.com/api/calendar/earnings",
                params={"date": ds}, headers=_HEADERS,
                timeout=(3, timeout))
            if r.status_code == 200:
                return r.json().get("data") or {}
        except Exception:
            pass
        if time.monotonic() - t0 > 3:
            break  # slow failure = tarpit; do not retry into it
    return None


def fetch_earnings(days: int = 7, past_days: int = 1,
                   min_mcap_b: float = 5.0,
                   deadline_s: float = 25) -> list[dict]:
    """Earnings from `past_days` days ago through the next `days` days,
    filtered to companies >= min_mcap_b $B.

    Returns rows: date, time, symbol, name, mcap_b, eps_forecast,
    eps_actual ("" if not yet reported), surprise (float %, None if n/a).
    Sorted by date, then market cap desc.

    Bounded: dates fetch in parallel and the call returns/raises
    within ~deadline_s even if Nasdaq tarpits. Partial results raise
    EarningsPartialError; a total failure raises it carrying the
    last complete list (stale=True) when this process has one."""
    global _last_good
    dates = [(datetime.now(_ET).date() + timedelta(days=i)).strftime("%Y-%m-%d")
             for i in range(-past_days, days)]
    payloads: dict = {}
    failed_dates: list[str] = []
    pool = ThreadPoolExecutor(max_workers=len(dates),
                              thread_name_prefix="earnings-cal")
    try:
        futures = {pool.submit(_fetch_day_earnings, ds,
                               min(10.0, deadline_s)): ds
                   for ds in dates}
        done, pending = wait(futures, timeout=deadline_s)
        for fut in pending:
            fut.cancel()
            failed_dates.append(futures[fut])
        for fut in done:
            ds = futures[fut]
            try:
                payload = fut.result()
            except Exception:
                payload = None
            if payload is None:
                failed_dates.append(ds)
            else:
                payloads[ds] = payload
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    failed_dates.sort()

    if not payloads:
        with _last_good_lock:
            last = _last_good
        if last is not None:
            rows, fetched_at = last
            raise EarningsPartialError(
                rows, failed_dates, fetched_at=fetched_at, stale=True,
                message="Nasdaq earnings calendar unreachable — showing "
                        f"the last complete list fetched "
                        f"{fetched_at:%Y-%m-%d %H:%M} UTC")
        raise EarningsPartialError([], failed_dates)

    rows: list[dict] = []
    for ds in dates:
        payload = payloads.get(ds)
        if payload is None:
            continue
        for row in payload.get("rows") or []:
            mcap_b = _parse_mcap(row.get("marketCap", ""))
            if mcap_b is None or mcap_b < min_mcap_b:
                continue
            rows.append({
                "date": ds,
                "time": _clean_time(row.get("time")),
                "symbol": row.get("symbol", ""),
                "name": row.get("name", ""),
                "mcap_b": round(mcap_b, 1),
                "eps_forecast": (row.get("epsForecast") or "").strip(),
                "eps_actual": _clean_actual(row.get("eps")),
                "surprise": _parse_surprise(row.get("surprise")),
            })
    rows.sort(key=lambda r: (r["date"], -r["mcap_b"]))
    if failed_dates:
        raise EarningsPartialError(rows, failed_dates)
    with _last_good_lock:
        _last_good = (rows, datetime.now(timezone.utc))
    return rows
