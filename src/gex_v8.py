"""Gamma exposure (GEX) for index-proxy ETFs.

Primary source: Yahoo Finance option chains, with per-contract
Black-Scholes gamma estimated from each contract's implied vol.
Fallback: the CBOE delayed-quotes API (public, no key), which publishes
per-contract gamma and open interest.

2026-11-20: the order flipped — CBOE moved its delayed-quotes API to
cdn-api.cboe.com behind Cloudflare bot protection, and every
server-side fetch (urllib, curl, even a real browser) now gets a 403
"Attention Required" page, so CBOE is fallback-only until it unblocks.

2026-12-10: renamed from src/gex.py (same stale-module pattern as
fedwatch and iv_history) so Streamlit Cloud picks up the fresh module
after the γflip fix; old path deleted from the repo tree in this push.

2026-12-17 (15-min trimmed feed, Louis approved): Yahoo getcrumb
429s Streamlit Cloud's shared IP even impersonated (confirmed live
both hosts; Portfolio Lab archive-bound the same hour), so live
chains from cloud are not reliable. A VM job now fetches
SPY/QQQ/IWM nearest-3 chains every 15 min in market hours and
pushes a trimmed CSV (~200 KB) to the options-gex-feed repo (wired
to no Streamlit app, so pushes redeploy nothing). gex_from_feed
reads it primary (one shared download, 300s module cache, 15s
timeout); the hourly full archive is second fallback; live Yahoo
is attempted only when the feed is stale (>60 min) or on Refresh,
under the existing crumb discipline. Captions carry the snapshot
time ET and name the source. Renamed gex_v6 -> gex_v7
(earnings_iv_v4 -> earnings_iv_v5 imports it); old paths deleted
in this push.

2026-12-17 (crumb discipline): while the direct crumb is
negative-cached, the yfinance fallback is skipped entirely — each
yf attempt is another getcrumb against an already-limited IP
(~36/hr across tickers/fragments) and cannot succeed while the
crumb window is closed; the archive serves until it clears.
gex_from_archive now parses the archive's fetched_at_utc and
returns as_of_label with the snapshot time in ET (date-only
fallback for older CSVs), so captions stop implying a same-day
snapshot is the close. Renamed gex_v5 -> gex_v6 (earnings_iv_v3
-> earnings_iv_v4 imports it); old paths deleted in this push.

2026-12-17 (even later): cloud still served the archive snapshot
after the shared-crumb push (061f4fcd). The live caption's error
string named only the yfinance and CBOE paths — the direct v7
path's error was being overwritten by the yfinance fallback loop
(`last = e` each attempt), so the actual cloud failure was
invisible. Fixes: every attempted path now contributes its own
labelled error to the raised message (direct-v7 / yf-impersonated
/ yf-plain / CBOE, including curl_cffi import failure if that is
what is happening in cloud); getcrumb rotates query2 -> query1
(the 429 may be per-host) with one attempt per host instead of a
0/5/15s burst, and a crumb failure is negative-cached process-wide
for 5 min so retries stop sustaining the rate limit — archive
serves meanwhile, and the first success caches the crumb for 60
min; the v7 options call retries once on query1 if query2 429s;
the proven-dead plain yfinance transport is skipped when the
impersonated session exists (it only added another getcrumb
burst). Crumbless v7 verified 401 on both hosts locally — a crumb
is mandatory, there is no crumbless variant. Renamed gex_v4 ->
gex_v5 (earnings_iv_v2 -> earnings_iv_v3 imports it); old paths
deleted from the repo tree in this push.

2026-12-17 (later): impersonated-first via yfinance still served the
archive snapshot in Streamlit Cloud. Root cause is crumb pressure,
not the transport: every yfinance Ticker object fetches its own
cookie+crumb, and this app was generating them in bursts — ~29
parallel plain-session price downloads (src/data_v2, plain-first),
3 concurrent GEX loads, and uncached GEX retries from all 10 tab
fragments — keeping the shared cloud IP crumb-rate-limited (429 on
getcrumb) so even the impersonated GEX fetch failed. Portfolio Lab
works in cloud because it makes one impersonated call at a time.
Fix: the chain fetch now hits Yahoo's v7 options endpoint directly
through ONE process-wide Chrome-impersonating session with a cached
crumb (30-min TTL, refreshed on 401, backoff on 429), spot read from
the same payload (no history call), expiries sequential. yfinance
impersonated/plain remains as fallback. Companion changes: price
feed flipped to crumbless chart-API-first (src/data_v3.py), GEX tab
loads sequential, live-GEX failures negative-cached 120s in app.py.
Renamed gex_v3 -> gex_v4 (earnings_iv -> earnings_iv_v2 imports it);
old paths deleted from the repo tree in this push.

2026-12-17: Yahoo chain fetch now runs impersonated-first
(Chrome-impersonating curl_cffi session, plain bounded session as
fallback), mirroring Portfolio Lab's Dec 14 fix — the plain session
429s ("Crumb fetch rate-limited") while the impersonated session
works from the same machine in the same minute, so GEX had been
silently serving the archive snapshot. Renamed gex_v2 -> gex_v3 so
Streamlit Cloud picks up the fresh module; old path deleted from
the repo tree in this push. The γflip line is also drawn as an
explicit legend trace (not just a vline annotation) so it is
unmissable on the chart whenever a flip exists inside the ±8%
window; when the total is one-signed there is still no flip.

Dealer positioning assumption (standard): dealers are long calls / short
puts, so

    GEX(strike) = (call_OI * call_gamma - put_OI * put_gamma) * 100 * spot

in dollars of delta-hedge flow per 1-point move (displayed in $M).
Positive GEX = dealers long gamma (dampens moves, pinning);
negative GEX = dealers short gamma (amplifies moves). [gex-v5]

Yahoo approximations (documented, not hidden): risk-free rate fixed at
4%, no dividend yield, time to expiry clamped at >= 6 hours. Open
interest is prior-day on both sources.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timezone
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests

CBOE_URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/{}.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# --- yfinance fallback: Black-Scholes gamma ---
RISK_FREE = 0.04
MIN_T_YEARS = 0.25 / 365


def _bs_gamma(S: float, K: np.ndarray, T: float, r: float,
              sigma: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
        n_prime = np.exp(-0.5 * d1 ** 2) / np.sqrt(2 * np.pi)
        gamma = n_prime / (S * sigma * np.sqrt(T))
    return np.where(np.isfinite(gamma), gamma, 0.0)


def _parse_cboe_symbol(sym: str) -> tuple[str, str, float]:
    """'SPY260924C00550000' -> (expiry 'YYYY-MM-DD', side, strike).

    Anchored on the TAIL of the symbol, not fixed positions: CBOE
    returns alternate-root listings alongside the standard chain
    ('B1SPY...' next to 'SPY...', same expiry/strike/type) and a
    fixed-position parse dies on the prefix (2026-11-19: B1 rows
    broke the whole GEX tab with int('0P00720000')). The tail
    (YYMMDD + C/P + 8-digit strike) is identical in both forms.
    """
    core = sym.strip()
    expiry = f"20{core[-15:-13]}-{core[-13:-11]}-{core[-11:-9]}"
    side = "calls" if core[-9] == "C" else "puts"
    strike = int(core[-8:]) / 1000.0
    return expiry, side, strike


def _from_cboe(etf: str, n_expiries: int) -> dict:
    import json
    req = Request(CBOE_URL.format(etf), headers=UA)
    try:
        with urlopen(req, timeout=25) as resp:
            raw = resp.read().decode()
    except Exception as e:
        raise RuntimeError(f"CBOE request failed for {etf}: {e}")
    try:
        payload = json.loads(raw)
    except Exception:
        raise RuntimeError(f"CBOE returned non-JSON for {etf} "
                           f"(likely bot-blocked, {len(raw)} bytes)")
    data = payload["data"]
    spot = float(data["current_price"])
    opts = data.get("options") or []
    if not opts:
        raise RuntimeError(f"CBOE returned no contracts for {etf}")

    rows = []
    for o in opts:
        oi = float(o.get("open_interest") or 0)
        gamma = float(o.get("gamma") or 0)
        if oi <= 0 or gamma <= 0:
            continue
        try:
            expiry, side, strike = _parse_cboe_symbol(o["option"])
        except Exception:
            continue  # skip malformed symbols, don't kill the tab
        sign = 1.0 if side == "calls" else -1.0
        rows.append({"strike": strike, "expiry": expiry, "side": side,
                     "gex_m": sign * gamma * oi * 100.0 * spot / 1e6,
                     "oi": oi,
                     "volume": float(o.get("volume") or 0)})
    if not rows:
        raise RuntimeError(f"CBOE returned no usable OI/gamma for {etf}")
    df = pd.DataFrame(rows)
    # Alternate-root rows (B1SPY...) parse to the same
    # (expiry, strike, side) as the standard rows but carry ~zero OI
    # and stale-looking quotes — keep the most liquid per key.
    df = (df.sort_values(["volume", "oi"], ascending=False)
            .drop_duplicates(subset=["expiry", "strike", "side"])
            .drop(columns=["volume", "oi"]))
    expiries = sorted(df["expiry"].unique())[:n_expiries]
    df = df[df["expiry"].isin(expiries)]
    return {"spot": spot, "expiries": expiries, "contracts": df}


def _occ_symbol(root: str, expiry: str, side: str, strike: float) -> str:
    """Synthesize an OCC symbol ('SPY261120C00715000') for a Yahoo row so
    the CBOE parsers (tail-anchored) work unchanged."""
    yymmdd = expiry[2:4] + expiry[5:7] + expiry[8:10]
    return (f"{root}{yymmdd}{'C' if side == 'calls' else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def _num(v) -> float | None:
    """A Yahoo quote field as a float, or None when missing/NaN."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN -> None


class _TimeoutSession(requests.Session):
    """requests session with a per-request timeout. yfinance passes no
    timeout of its own, so a tarpitted Yahoo request can hang a tab
    indefinitely; every Yahoo call through this session is capped."""

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", 15)
        return super().request(*args, **kwargs)


def _curl_session(timeout: float = 15):
    """Chrome-impersonating session with a per-request timeout.

    Returns None when curl_cffi is unavailable — callers then run
    the plain-session path only. Mirrors Portfolio Lab's
    yahoo_session_v2.curl_session (2026-12-14).
    """
    try:
        from curl_cffi.requests import Session as _CurlSession

        class _CurlTimeoutSession(_CurlSession):
            def request(self, *args, **kwargs):
                kwargs.setdefault("timeout", timeout)
                return super().request(*args, **kwargs)

        return _CurlTimeoutSession(impersonate="chrome")
    except Exception:  # noqa: BLE001 - curl_cffi missing; degrade gracefully
        return None


def _yahoo_sessions(timeout: float = 15) -> list:
    """Yahoo transports to try, in order: impersonated, then plain.

    Both are timeout-bounded. Fresh sessions per call so a poisoned
    crumb/cookie state never carries across fetches. Impersonated
    first (2026-12-17): Yahoo 429s the plain session's crumb flow
    ("Crumb fetch rate-limited") while the Chrome-impersonating
    curl_cffi session works — trying the proven-dead transport
    first just burns a failed crumb fetch on every call.
    """
    sessions = []
    curl = _curl_session(timeout)
    if curl is not None:
        sessions.append(curl)
    sessions.append(_TimeoutSession())
    return sessions


# --- Direct Yahoo options endpoint, one shared impersonated crumb ---
# yfinance fetches a fresh cookie+crumb per Ticker object; in
# Streamlit Cloud this app's own burst of crumb fetches (price feed,
# concurrent GEX loads, fragment retries) keeps the shared IP
# rate-limited on getcrumb, so per-ticker crumb fetches 429 even
# impersonated (2026-12-17). One process-wide session + cached crumb
# means a single getcrumb serves every ticker/expiry for 30 min.
import threading as _threading

_crumb_lock = _threading.Lock()
_crumb_state: dict = {"session": None, "crumb": None, "fetched": 0.0,
                      "fail_at": 0.0, "fail_msg": ""}
_CRUMB_TTL_S = 60 * 60
_CRUMB_FAIL_TTL_S = 5 * 60


def crumb_negative_cached() -> int:
    """Seconds left on the crumb negative-cache, 0 when not active.

    While this is > 0 every Yahoo crumb fetch is known-doomed, so
    callers must not start another one (yfinance fallback included)
    — each attempt only sustains the rate limit. (2026-12-17)"""
    st = _crumb_state
    if not st["fail_msg"]:
        return 0
    left = _CRUMB_FAIL_TTL_S - (time.monotonic() - st["fail_at"])
    return int(left) if left > 0 else 0


def _shared_crumb(force: bool = False):
    """(session, crumb) for the direct options endpoint.

    Cached process-wide (60-min TTL); refreshed when stale, forced
    (401), or missing. One getcrumb attempt per host, query2 then
    query1 — the 429 may be per-host, and the old 0/5/15s burst
    against one host only deepened it. A failure is negative-cached
    for 5 min process-wide: while the cloud IP is crumb-limited,
    every retry is another getcrumb hit sustaining the limit, so
    the archive fallback serves until the window clears and one
    success then covers an hour of fetches. (2026-12-17: cloud
    still archive-only after 061f4fcd, and the direct path's error
    was invisible — see _yahoo_chain.)
    """
    with _crumb_lock:
        st = _crumb_state
        if (not force and st["crumb"]
                and time.monotonic() - st["fetched"] < _CRUMB_TTL_S):
            return st["session"], st["crumb"]
        retry_in = crumb_negative_cached()
        if not force and retry_in > 0:
            raise RuntimeError(
                f"Yahoo crumb fetch failed (negative-cached, "
                f"retry in {retry_in}s): {st['fail_msg']}")
        try:
            from curl_cffi.requests import Session as _CurlSession
        except Exception as e:  # noqa: BLE001 - name it in the error
            raise RuntimeError(
                f"curl_cffi unavailable in this environment: "
                f"{type(e).__name__}: {e}")
        sess = _CurlSession(impersonate="chrome")
        errors = []
        try:
            sess.get("https://fc.yahoo.com", timeout=10)
        except Exception as e:  # noqa: BLE001 - cookie prime is best-effort
            errors.append(f"fc.yahoo.com prime {type(e).__name__}: {e}")
        for host in ("query2", "query1"):
            try:
                r = sess.get(
                    f"https://{host}.finance.yahoo.com/v1/test/getcrumb",
                    timeout=10)
                if r.status_code == 200 and r.text.strip():
                    st.update(session=sess, crumb=r.text.strip(),
                              fetched=time.monotonic(), fail_msg="")
                    return sess, st["crumb"]
                errors.append(f"getcrumb {host} HTTP {r.status_code}")
            except Exception as e:  # noqa: BLE001 - try next host
                errors.append(
                    f"getcrumb {host} {type(e).__name__}: {e}")
        st.update(fail_at=time.monotonic(), fail_msg="; ".join(errors))
        raise RuntimeError(f"Yahoo crumb fetch failed: {st['fail_msg']}")


def _yahoo_chain_direct(ticker: str, max_expiries: int) -> dict:
    """Option chain via Yahoo's v7 options endpoint directly.

    Same return shape as _yahoo_chain_once. One shared crumb for
    all tickers; spot from the payload's quote (no history call);
    expiries fetched sequentially. Raises on any failure so the
    caller falls through to the yfinance transports.
    """
    sess, crumb = _shared_crumb()
    today = datetime.now(ZoneInfo("America/Toronto")).date()

    def _get(params):
        nonlocal sess, crumb
        # query2 first; on 429/5xx retry once on query1 with the
        # same crumb (the limit may be per-host). 401 = stale
        # crumb: force-refresh once and retry on query2.
        attempts = []
        for host in ("query2", "query1"):
            url = (f"https://{host}.finance.yahoo.com"
                   f"/v7/finance/options/{ticker}")
            r = sess.get(url, params={**params, "crumb": crumb},
                         timeout=10)
            if r.status_code == 401 and host == "query2":
                sess, crumb = _shared_crumb(force=True)
                r = sess.get(url, params={**params, "crumb": crumb},
                             timeout=10)
            if r.status_code == 200:
                break
            attempts.append(f"{host} HTTP {r.status_code}")
            if r.status_code not in (429, 500, 502, 503):
                break
        else:
            r = None
        if r is None or r.status_code != 200:
            raise RuntimeError(
                f"Yahoo options failed for {ticker}: "
                + "; ".join(attempts))
        result = (r.json().get("optionChain") or {}).get("result") or []
        if not result:
            raise RuntimeError(f"Yahoo options empty for {ticker}")
        return result[0]

    first = _get({})
    spot = float((first.get("quote") or {}).get("regularMarketPrice") or 0)
    if not spot:
        raise RuntimeError(f"Yahoo options no spot for {ticker}")
    exp_ts = list(first.get("expirationDates") or [])[:max_expiries]
    if not exp_ts:
        raise RuntimeError(f"Yahoo options no expiries for {ticker}")
    options = []
    for i, ts in enumerate(exp_ts):
        payload = first if i == 0 else _get({"date": ts})
        chains = payload.get("options") or []
        if not chains:
            continue
        # Yahoo expiry timestamps are UTC-midnight of the expiry
        # date; converting in Toronto time shifts them a day early.
        exp = datetime.fromtimestamp(
            ts, timezone.utc).strftime("%Y-%m-%d")
        T = max((date.fromisoformat(exp) - today).days / 365.0,
                MIN_T_YEARS)
        for side in ("calls", "puts"):
            rows = [c for c in (chains[0].get(side) or [])
                    if c.get("impliedVolatility")
                    and 0 < float(c["impliedVolatility"]) < 5]
            if not rows:
                continue
            K = np.array([float(c["strike"]) for c in rows])
            iv = np.array([float(c["impliedVolatility"]) for c in rows])
            gamma = _bs_gamma(spot, K, T, RISK_FREE, iv)
            for j, c in enumerate(rows):
                options.append({
                    "option": _occ_symbol(ticker, exp, side,
                                          float(c["strike"])),
                    "bid": _num(c.get("bid")),
                    "ask": _num(c.get("ask")),
                    "volume": _num(c.get("volume")),
                    "open_interest": _num(c.get("openInterest")),
                    "iv": float(iv[j]),
                    "gamma": float(gamma[j]),
                    "last_trade_price": _num(c.get("lastPrice")),
                })
    if not options:
        raise RuntimeError(
            f"Yahoo options no usable contracts for {ticker}")
    return {"spot": spot, "options": options}


def _yahoo_chain(ticker: str, max_expiries: int) -> dict:
    """Option chain from Yahoo Finance, shaped like the CBOE payload.

    Returns {"spot": float, "options": [ {option, bid, ask, volume,
    open_interest, iv, gamma, last_trade_price}, ... ]} with model
    Black-Scholes gamma per contract (r = 4%, q = 0). Shared by the GEX
    path below and the earnings-IV straddle (src/earnings_iv_v4.py), so
    there is exactly one Yahoo code path.

    Bounded (2026-11-20, midday): Yahoo intermittently rate-limits
    Streamlit Cloud's shared IPs and, worse, sometimes tarpits instead
    of failing fast — the first retry design (3 attempts, 5s/10s sleeps,
    no timeout) hung the whole GEX tab for 6+ minutes. Each attempt now
    has a 45s deadline and every request a 15s timeout, and the second
    attempt runs only when the first failed fast (a rate-limit returns
    empty expiries immediately). A slow failure is never retried, so a
    bad Yahoo day costs at most ~1 min per ticker, then the tab shows a
    warning / archive fallback instead of hanging.

    Two transports (2026-12-17, mirroring Portfolio Lab 2026-12-14):
    the first attempt runs yfinance through a Chrome-impersonating
    curl_cffi session, which gets past Yahoo's rate-limit when the
    plain session 429s ("Crumb fetch rate-limited" — confirmed live
    Dec 17 while GEX served the archive snapshot); the plain bounded
    session is the fallback.
    """
    # Direct endpoint first (2026-12-17): one shared impersonated
    # crumb for every ticker, instead of a fresh getcrumb per
    # yfinance Ticker object — the burst of crumb fetches is what
    # kept the cloud IP rate-limited. yfinance transports remain
    # as fallback below. EVERY attempted path contributes its own
    # labelled error: the previous version overwrote `last` on
    # each fallback attempt, so the live caption never showed why
    # the direct path failed in cloud (2026-12-17, 061f4fcd).
    errors = []
    try:
        return _yahoo_chain_direct(ticker, max_expiries)
    except Exception as e:  # noqa: BLE001 - fall through to yfinance
        errors.append(f"direct-v7: {e}")
    retry_in = crumb_negative_cached()
    if retry_in > 0:
        # Crumb window closed: a yfinance attempt is just another
        # getcrumb against the limited IP (~36/hr across tickers
        # and fragment ticks) and cannot succeed. Skip it entirely;
        # the archive fallback serves until the window clears.
        # (2026-12-17 crumb discipline.)
        errors.append(
            f"yf: skipped (crumb negative-cached, retry in {retry_in}s)")
        raise RuntimeError(
            f"Yahoo failed for {ticker} [" + "; ".join(errors) + "]")
    curl = _curl_session()
    if curl is not None:
        # Impersonated yfinance only. The plain transport is
        # proven-dead (429s since Dec 12) and each attempt is
        # another getcrumb burst against a limited IP.
        transports = [("yf-impersonated", curl)]
    else:
        errors.append("yf-impersonated: curl_cffi unavailable")
        transports = [("yf-plain", _TimeoutSession())]
    for label, sess in transports:
        try:
            return _yahoo_chain_once(ticker, max_expiries,
                                     time.monotonic() + 45, session=sess)
        except Exception as e:  # noqa: BLE001 - collect, then report all
            errors.append(f"{label}: {type(e).__name__}: {e}")
    raise RuntimeError(
        f"Yahoo failed for {ticker} [" + "; ".join(errors) + "]")


def _yahoo_chain_once(ticker: str, max_expiries: int, deadline: float,
                      session=None) -> dict:
    import yfinance as yf
    t = yf.Ticker(ticker, session=session or _TimeoutSession())
    expiries = list(t.options or [])[:max_expiries]
    if not expiries:
        raise RuntimeError(f"Yahoo returned no expiries for {ticker}")
    if time.monotonic() > deadline:
        raise RuntimeError(f"Yahoo timed out for {ticker}")
    hist = t.history(period="5d")
    if hist.empty:
        raise RuntimeError(f"Yahoo returned no price history for {ticker}")
    spot = float(hist["Close"].iloc[-1])
    today = datetime.now(ZoneInfo("America/Toronto")).date()  # ET, not server-local
    options = []
    fails = 0
    for exp in expiries:
        if time.monotonic() > deadline:
            break
        T = max((date.fromisoformat(exp) - today).days / 365.0, MIN_T_YEARS)
        try:
            chain = t.option_chain(exp)
        except Exception:
            fails += 1
            if fails >= 3:
                break
            continue
        fails = 0
        for side, frame in (("calls", chain.calls), ("puts", chain.puts)):
            if frame.empty:
                continue
            df = frame[(frame["impliedVolatility"].fillna(0) > 0) &
                       (frame["impliedVolatility"] < 5)].copy()
            if df.empty:
                continue
            K = df["strike"].to_numpy(float)
            iv = df["impliedVolatility"].to_numpy(float)
            gamma = _bs_gamma(spot, K, T, RISK_FREE, iv)
            for i, (_, row) in enumerate(df.iterrows()):
                options.append({
                    "option": _occ_symbol(ticker, exp, side,
                                          float(row["strike"])),
                    "bid": _num(row.get("bid")),
                    "ask": _num(row.get("ask")),
                    "volume": _num(row.get("volume")),
                    "open_interest": _num(row.get("openInterest")),
                    "iv": float(iv[i]),
                    "gamma": float(gamma[i]),
                    "last_trade_price": _num(row.get("lastPrice")),
                })
    if not options:
        raise RuntimeError(f"Yahoo returned no usable contracts for {ticker}")
    return {"spot": spot, "options": options}


def _from_yfinance(etf: str, n_expiries: int) -> dict:
    data = _yahoo_chain(etf, n_expiries)
    spot = data["spot"]
    rows = []
    for o in data["options"]:
        oi = float(o.get("open_interest") or 0)
        gamma = float(o.get("gamma") or 0)
        if oi <= 0 or gamma <= 0:
            continue
        try:
            expiry, side, strike = _parse_cboe_symbol(o["option"])
        except Exception:
            continue  # skip malformed symbols, don't kill the tab
        sign = 1.0 if side == "calls" else -1.0
        rows.append({"strike": strike, "expiry": expiry, "side": side,
                     "gex_m": sign * gamma * oi * 100.0 * spot / 1e6,
                     "oi": oi,
                     "volume": float(o.get("volume") or 0)})
    if not rows:
        raise RuntimeError(f"Yahoo returned no usable OI/gamma for {etf}")
    df = pd.DataFrame(rows)
    # Alternate-root rows (B1SPY...) parse to the same
    # (expiry, strike, side) as the standard rows but carry ~zero OI
    # and stale-looking quotes — keep the most liquid per key.
    df = (df.sort_values(["volume", "oi"], ascending=False)
            .drop_duplicates(subset=["expiry", "strike", "side"])
            .drop(columns=["volume", "oi"]))
    expiries = sorted(df["expiry"].unique())[:n_expiries]
    df = df[df["expiry"].isin(expiries)]
    return {"spot": spot, "expiries": expiries, "contracts": df}


def _aggregate(contracts: pd.DataFrame, spot: float,
               n_expiries: int = 3) -> dict:
    """Aggregate a contracts frame (strike/expiry/side/gex_m) into the
    gex_by_strike result shape. Shared by the live fetchers and the
    archive fallback, so the numbers are computed identically."""
    expiries = sorted(contracts["expiry"].unique())[:n_expiries]
    contracts = contracts[contracts["expiry"].isin(expiries)]
    piv = contracts.pivot_table(index="strike", columns="side", values="gex_m",
                                aggfunc="sum").fillna(0.0)
    for c in ("calls", "puts"):
        if c not in piv.columns:
            piv[c] = 0.0
    piv["net_gex"] = piv["calls"] + piv["puts"]  # puts already negative
    piv = piv.sort_index()

    total_net = float(piv["net_gex"].sum())
    above = piv[piv.index >= spot]
    below = piv[piv.index <= spot]
    call_wall = (float(above["calls"].idxmax())
                 if not above.empty and (above["calls"] > 0).any() else None)
    put_wall = (float(below["puts"].idxmin())
                if not below.empty and (below["puts"] < 0).any() else None)
    cumsum = piv["net_gex"].cumsum()
    # Zero gamma = the level above which cumulative GEX stays positive:
    # the last strike where the running total is still negative. A
    # negative→positive crossing that flips straight back is tail noise,
    # not a regime change — and when the total is negative there is no
    # flip at all (dealers short gamma at every strike). (Dec 10, 2026:
    # the old first-crossing rule put NVDA's flip at $80, 37% below
    # spot, on a $0.007M wobble against a -$52M total.)
    # Materiality (Dec 17, 2026): the same tail noise in the other
    # direction — cumulative GEX at deep strikes was -$0.0001M (an
    # epsilon from far-OTM puts) before turning positive, so the
    # "last negative strike" printed as flip 325 on SPY spot 715.
    # Dealers were long gamma at every strike that matters; there is
    # no meaningful flip. Require the negative excursion to exceed
    # max($1M, 1% of gross |GEX|) before a flip exists. Convention
    # otherwise unchanged [gex-v5]: first 3 expiries, OI>0, gamma>0,
    # calls + / puts -, flip = last materially-negative strike.
    gross = float(piv["net_gex"].abs().sum())
    neg = cumsum < -max(1.0, 0.01 * gross)
    if bool(neg.iloc[-1]) or not bool(neg.any()):
        zero_gamma = None
        flip_state = "none_short" if total_net < 0 else "none_long"
    else:
        zero_gamma = float(neg[neg].index.max())
        if zero_gamma < spot * 0.92:
            flip_state = "below_band"
        elif zero_gamma > spot * 1.08:
            flip_state = "above_band"
        else:
            flip_state = "in_band"

    return {"spot": spot, "expiries": expiries,
            "strikes": piv.reset_index(), "total_net": total_net,
            "call_wall": call_wall, "put_wall": put_wall,
            "zero_gamma": zero_gamma, "flip_state": flip_state}


def flip_label(g: dict) -> str:
    """γflip metric text. A material flip outside the ±8% chart band
    is not shown as a plain level (it reads as nonsense next to
    spot); the value stays in the chart annotation / read line."""
    zg = g.get("zero_gamma")
    if not zg:
        return "—"
    if g.get("flip_state") in ("below_band", "above_band"):
        return "— (outside ±8%)"
    return f"{zg:.0f}"


ARCHIVED_CHAIN_URL = ("https://raw.githubusercontent.com/louisctlau/"
                      "asset-mix-dashboard/main/data/latest_gex_chains.csv")
FEED_CHAIN_URL = ("https://raw.githubusercontent.com/louisctlau/"
                  "options-gex-feed/main/data/gex_trimmed.csv")

# One shared trimmed-feed download for all three ETFs (the hourly
# archive path re-downloaded 13.4 MB per ETF). 300s TTL matches the
# fragment tick; failures are NOT cached, so a transient raw-GitHub
# error retries next tick instead of pinning the fallback.
_feed_cache: dict = {"at": 0.0, "df": None}
_FEED_TTL_S = 300


def clear_feed_cache() -> None:
    """Drop the shared feed download (↻ Refresh) so the newest
    15-min snapshot is re-fetched on next read."""
    _feed_cache.update(at=0.0, df=None)


def _load_feed_frame():
    import io
    import time as _time
    import urllib.request
    now = _time.monotonic()
    if (_feed_cache["df"] is not None
            and now - _feed_cache["at"] < _FEED_TTL_S):
        return _feed_cache["df"]
    req = urllib.request.Request(
        FEED_CHAIN_URL, headers={"User-Agent": "usms-gex-feed"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
    df = pd.read_csv(io.BytesIO(raw),
                     parse_dates=["snapshot_date", "expiry"])
    if df.empty:
        raise RuntimeError("trimmed GEX feed file is empty")
    _feed_cache.update(at=now, df=df)
    return df


def _gex_from_frame(df: pd.DataFrame, etf: str, n_expiries: int,
                    source: str) -> dict:
    """Per-strike GEX from a chain-snapshot frame (trimmed feed or
    hourly archive — same columns, same math). Returns the
    gex_by_strike shape plus as_of / as_of_label / source /
    fetched_at (tz-aware UTC Timestamp or None)."""
    sub = df[df["ticker"].astype(str).str.upper() == etf.upper()].copy()
    if sub.empty:
        raise RuntimeError(f"{etf} is not in the {source} chain file")
    as_of = pd.to_datetime(sub["snapshot_date"].iloc[0]).date()
    # Snapshot time honesty (2026-12-17): "as of <date>" implied a
    # close snapshot that may be minutes old. fetched_at_utc gives
    # the actual snapshot time in ET; older CSVs without the column
    # fall back to date-only.
    as_of_label = str(as_of)
    fetched = None
    if "fetched_at_utc" in sub.columns:
        fetched = pd.to_datetime(sub["fetched_at_utc"], utc=True,
                                 errors="coerce").max()
        if pd.notna(fetched):
            et = fetched.tz_convert("America/Toronto")
            as_of_label = (f"{et:%b} {et.day}, {et.year} "
                           f"{et.hour % 12 or 12}:{et:%M %p} ET")
        else:
            fetched = None
    spot = float(sub["underlying_price"].median())
    rows = []
    for _, row in sub.iterrows():
        oi = float(row.get("open_interest") or 0)
        gamma = float(row.get("gamma") or 0)
        if oi <= 0 or gamma <= 0:
            continue
        side = "calls" if row["option_type"] == "call" else "puts"
        sign = 1.0 if side == "calls" else -1.0
        rows.append({"strike": float(row["strike"]),
                     "expiry": pd.to_datetime(row["expiry"])
                     .strftime("%Y-%m-%d"),
                     "side": side,
                     "gex_m": sign * gamma * oi * 100.0 * spot / 1e6,
                     "oi": oi,
                     "volume": float(row.get("volume") or 0)})
    if not rows:
        raise RuntimeError(f"{source} chain has no usable OI/gamma "
                           f"for {etf}")
    contracts = pd.DataFrame(rows)
    # Alternate-root rows parse to the same (expiry, strike, side) —
    # keep the most liquid per key, same as the live path.
    contracts = (contracts.sort_values(["volume", "oi"], ascending=False)
                 .drop_duplicates(subset=["expiry", "strike", "side"])
                 .drop(columns=["volume", "oi"]))
    out = _aggregate(contracts, spot, n_expiries)
    out["etf"] = etf
    out["as_of"] = as_of
    out["as_of_label"] = as_of_label
    out["source"] = source
    out["fetched_at"] = fetched
    return out


def gex_from_feed(etf: str, n_expiries: int = 3) -> dict:
    """GEX from the 15-minute trimmed feed (options-gex-feed repo).
    Primary source since 2026-12-17: Yahoo getcrumb 429s Streamlit
    Cloud's shared IP, so a VM job fetches the chains and this reads
    its snapshot, labelled with the snapshot time ET."""
    return _gex_from_frame(_load_feed_frame(), etf, n_expiries, "feed")


def gex_from_archive(etf: str, n_expiries: int = 3) -> dict:
    """Per-strike GEX from the hourly archive snapshot (the
    asset-mix repo's data/latest_gex_chains.csv). Second fallback
    behind the 15-min trimmed feed. The archive's gamma is model
    Black-Scholes (r = 5%); the live path uses r = 4% — negligible.
    """
    import os
    df = None
    for src in (ARCHIVED_CHAIN_URL,
                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..", "data", "latest_gex_chains.csv")):
        try:
            df = pd.read_csv(src, parse_dates=["snapshot_date", "expiry"])
            break
        except Exception:
            df = None
    if df is None or df.empty:
        raise RuntimeError(f"archived chain file unavailable for {etf}")
    return _gex_from_frame(df, etf, n_expiries, "archive")


def gex_by_strike(etf: str, n_expiries: int = 3) -> dict:
    """Aggregate GEX by strike. Tries Yahoo first, then CBOE."""
    errors = []
    for fn in (_from_yfinance, _from_cboe):
        try:
            src = fn(etf, n_expiries)
            break
        except Exception as e:
            errors.append(f"{fn.__name__}: {e}")
    else:
        raise RuntimeError("[gex-v5] " + "; ".join(errors))

    contracts = src["contracts"]
    out = _aggregate(contracts, src["spot"], n_expiries)
    out["etf"] = etf
    return out


def gex_chart(g: dict, title: str) -> go.Figure:
    """Net GEX by strike ($M per 1-pt move): call gamma up, put gamma down.
    Spot, walls, zero-gamma overlaid. Bars are grouped into strike
    buckets for readability — $1 strikes across ±8% make ~120 hairline
    bars on SPY; bucketing (~24 bars) keeps the shape while each bar
    stays wide enough to read. Walls, flip and totals are still
    computed on the $1 strikes in _aggregate, so only the display
    is binned."""
    df = g["strikes"]
    spot = g["spot"]
    df = df[(df["strike"] >= spot * 0.92) & (df["strike"] <= spot * 1.08)]
    width = 5 if spot >= 400 else (2 if spot >= 150 else 1)
    binned = df.assign(
        bucket=(df["strike"] // width * width).astype(int)).groupby(
        "bucket", as_index=False)["net_gex"].sum()
    binned["centre"] = binned["bucket"] + width / 2
    binned["label"] = (binned["bucket"].astype(str) + "–"
                       + (binned["bucket"] + width).astype(str))
    y = binned["net_gex"]
    colors = ["#2ecc71" if v >= 0 else "#e74c3c" for v in y]
    fig = go.Figure(go.Bar(x=binned["centre"], y=y, marker_color=colors,
                           name="GEX by strike ($M/pt)",
                           customdata=binned["label"],
                           hovertemplate="Strikes %{customdata}<br>"
                                         "Net GEX $%{y:+.0f}M/pt"
                                         "<extra></extra>"))
    # The four vertical lines often sit within a strike or two of each
    # other (e.g. SPY Dec 2: spot 739, put wall 738, call wall 739),
    # so their top-of-chart labels used to print on top of each other.
    # Stagger them down from the top in fixed 20px steps so each label
    # stays legible, and give each label its own line's colour as the
    # background, with the text in whichever of black/white contrasts
    # best against it (WCAG: spot blue -> white 4.8:1, put green ->
    # black 10.0:1, call red -> black 5.5:1, flip yellow -> black 12.6:1).
    # Lines are only drawn inside the ±8% window the chart shows — a
    # marker outside it would stretch the axis and shrink the bars
    # (Dec 10, 2026: a flip at $80 stretched NVDA's axis in the
    # Portfolio Lab chart and left the bottom half empty).
    lo, hi = spot * 0.92, spot * 1.08
    fig.add_vline(x=spot, line_color="#1f77b4", line_width=2,
                  annotation_text=f"Spot {spot:.0f}",
                  annotation_position="top", annotation_yshift=0,
                  annotation_bgcolor="#1f77b4", annotation_font_color="white")
    if g["put_wall"] and lo <= g["put_wall"] <= hi:
        fig.add_vline(x=g["put_wall"], line_color="#2ecc71", line_dash="dash",
                      annotation_text=f"Put wall {g['put_wall']:.0f}",
                      annotation_position="top", annotation_yshift=-20,
                      annotation_bgcolor="#2ecc71", annotation_font_color="black")
    if g["call_wall"] and lo <= g["call_wall"] <= hi:
        fig.add_vline(x=g["call_wall"], line_color="#e74c3c", line_dash="dash",
                      annotation_text=f"Call wall {g['call_wall']:.0f}",
                      annotation_position="top", annotation_yshift=-40,
                      annotation_bgcolor="#e74c3c", annotation_font_color="black")
    if g["zero_gamma"] and lo <= g["zero_gamma"] <= hi:
        # Explicit trace as well as the vline annotation (2026-12-17,
        # Louis: "add back the gamma flip onto the charts"): the flip
        # gets a legend entry with its value and a full-height line,
        # so it cannot be missed or mistaken for a bar edge. Same
        # convention as before — drawn only when a flip exists and
        # sits inside the ±8% window.
        _ymin = min(float(y.min()), 0.0) if len(y) else 0.0
        _ymax = max(float(y.max()), 0.0) if len(y) else 0.0
        fig.add_trace(go.Scatter(
            x=[g["zero_gamma"], g["zero_gamma"]], y=[_ymin, _ymax],
            mode="lines", name=f"γflip {g['zero_gamma']:.0f}",
            line=dict(color="#f1c40f", width=2.5, dash="dot"),
            hovertemplate=f"γflip {g['zero_gamma']:.0f}<extra></extra>"))
        fig.add_vline(x=g["zero_gamma"], line_color="#f1c40f", line_dash="dot",
                      line_width=2.5,
                      annotation_text=f"γflip {g['zero_gamma']:.0f}",
                      annotation_position="top", annotation_yshift=-60,
                      annotation_bgcolor="#f1c40f", annotation_font_color="black")
    else:
        # No in-band line: say why on the chart instead of the line
        # silently disappearing (2026-12-17). A material flip outside
        # the ±8% band keeps its value here; no material flip means
        # dealers are one-signed across strikes that matter.
        _state = g.get("flip_state")
        if g["zero_gamma"] and _state in ("below_band", "above_band"):
            _txt = f"γflip {g['zero_gamma']:.0f} (outside ±8%)"
        elif _state == "none_long":
            _txt = "γflip: none (long gamma throughout)"
        else:
            _txt = "γflip: none (one-signed)"
        fig.add_annotation(
            xref="paper", yref="paper", x=0.99, y=0.97,
            xanchor="right", yanchor="top", showarrow=False,
            text=_txt,
            bgcolor="#f1c40f", font=dict(color="black", size=11))
    fig.update_layout(title=title, height=420, margin=dict(t=40, b=10),
                      legend=dict(orientation="h", y=1.08, x=0),
                      xaxis_title=f"Strike (${width} buckets)",
                      yaxis_title="Net GEX ($M per 1-pt move)",
                      bargap=0.15)
    return fig


def gex_read(g: dict) -> str:
    """One-line interpretation of the positioning."""
    t = g["total_net"]
    tone = ("dealers long gamma — moves tend to be dampened/pinned"
            if t > 0 else
            "dealers short gamma — moves tend to be amplified")
    if g["zero_gamma"] and g.get("flip_state") == "in_band":
        zg = (f" γflip at {g['zero_gamma']:.0f}: below it, dealers are "
              f"short gamma and moves can accelerate.")
    elif g["zero_gamma"]:
        zg = (f" γflip at {g['zero_gamma']:.0f} sits outside the ±8% "
              f"chart band.")
    elif g.get("flip_state") == "none_long":
        zg = " No γflip: dealers are long gamma across strikes."
    else:
        zg = ""
    return f"Net GEX ${t:+.0f}M/pt — {tone}.{zg}"
