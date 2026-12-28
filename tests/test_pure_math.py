"""Pure-math tests (audit Tier 2 item 14, 2026-12-28).

GEX flip/materiality, score math, Fed bucket split, and the
stale-snapshot alarm — no network, no Streamlit. Run locally
pre-push from the repo root:

    python -m pytest tests/ -q

pytest is a local test tool only; it is deliberately NOT in
requirements.txt (the deployed app does not need it).
"""
import os
import sys
from datetime import date

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import fedwatch_v5 as F
from src import gex_v8 as G
from src import history_v2 as H
from src import sentiment_v4 as S


def contracts(rows, expiry="2027-01-15"):
    """rows: (strike, side, gex_m) — puts already negative."""
    return pd.DataFrame(
        [{"strike": k, "expiry": expiry, "side": side, "gex_m": v}
         for k, side, v in rows])


# --- GEX flip / materiality [gex-v5 convention] ---

def test_epsilon_tail_is_not_a_flip():
    # The Dec 17, 2026 failure: -$0.0001M cumulative at deep
    # strikes printed flip 325 on SPY spot 715.
    g = G._aggregate(contracts([(300, "puts", -0.0001),
                                (700, "calls", 100.0),
                                (710, "calls", 50.0)]), spot=715.0)
    assert g["zero_gamma"] is None
    assert g["flip_state"] == "none_long"
    assert G.flip_label(g) == "—"


def test_material_flip_in_band():
    g = G._aggregate(contracts([(680, "puts", -50.0),
                                (700, "calls", 80.0),
                                (720, "calls", 20.0)]), spot=715.0)
    assert g["zero_gamma"] == 680.0
    assert g["flip_state"] == "in_band"
    assert G.flip_label(g) == "680"
    assert g["total_net"] == pytest.approx(50.0)


def test_material_flip_below_and_above_band():
    below = G._aggregate(contracts([(600, "puts", -50.0),
                                    (700, "calls", 100.0)]), spot=715.0)
    assert below["zero_gamma"] == 600.0
    assert below["flip_state"] == "below_band"
    assert G.flip_label(below) == "— (outside ±8%)"
    above = G._aggregate(contracts([(480, "calls", 10.0),
                                    (560, "puts", -80.0),
                                    (580, "calls", 100.0)]), spot=500.0)
    assert above["zero_gamma"] == 560.0
    assert above["flip_state"] == "above_band"
    assert G.flip_label(above) == "— (outside ±8%)"


def test_one_signed_short_has_no_flip():
    g = G._aggregate(contracts([(680, "puts", -50.0),
                                (700, "puts", -10.0)]), spot=715.0)
    assert g["zero_gamma"] is None
    assert g["flip_state"] == "none_short"
    assert g["total_net"] == pytest.approx(-60.0)


def test_materiality_threshold_is_max_1m_or_1pct_gross():
    # $5M negative excursion against $1005M gross: 1% of gross
    # ($10.05M) governs, so no flip.
    small = G._aggregate(contracts([(680, "puts", -5.0),
                                    (700, "calls", 1000.0)]), spot=715.0)
    assert small["zero_gamma"] is None
    assert small["flip_state"] == "none_long"
    # $15M clears the same threshold: flip exists.
    big = G._aggregate(contracts([(680, "puts", -15.0),
                                  (700, "calls", 1000.0)]), spot=715.0)
    assert big["zero_gamma"] == 680.0
    # $1M floor, strict inequality: exactly -$1.0M cumulative is
    # not material; -$1.01M is.
    at = G._aggregate(contracts([(680, "puts", -1.0),
                                 (700, "calls", 10.0)]), spot=715.0)
    assert at["zero_gamma"] is None
    past = G._aggregate(contracts([(680, "puts", -1.01),
                                   (700, "calls", 10.0)]), spot=715.0)
    assert past["zero_gamma"] == 680.0


def test_only_first_three_expiries_count():
    rows = [(700, "calls", 100.0)]
    df = pd.concat([contracts(rows, expiry=e) for e in
                    ("2027-01-15", "2027-01-22", "2027-01-29")])
    df = pd.concat([df, contracts([(600, "puts", -999.0)],
                                  expiry="2027-02-05")])
    g = G._aggregate(df, spot=715.0)
    assert g["expiries"] == ["2027-01-15", "2027-01-22", "2027-01-29"]
    assert g["total_net"] == pytest.approx(300.0)
    assert g["zero_gamma"] is None


def test_walls():
    g = G._aggregate(contracts([(680, "puts", -50.0),
                                (690, "puts", -20.0),
                                (720, "calls", 30.0),
                                (730, "calls", 90.0)]), spot=715.0)
    assert g["put_wall"] == 680.0
    assert g["call_wall"] == 730.0


# --- score math ---

def test_weights_sum_to_one_and_composite():
    assert sum(S.WEIGHTS.values()) == pytest.approx(1.0)
    all50 = {k: (50.0, "") for k in S.WEIGHTS}
    assert S.composite(all50)[0] == pytest.approx(50.0)
    trend_only = {k: (100.0 if k == "Trend" else 0.0, "")
                  for k in S.WEIGHTS}
    assert S.composite(trend_only)[0] == pytest.approx(20.0)


def test_blend_renormalizes_over_available():
    assert S._blend([(100.0, 1.0), (None, 3.0)]) == pytest.approx(100.0)
    assert S._blend([(None, 1.0)]) == pytest.approx(50.0)
    assert S._blend([(200.0, 1.0)]) == pytest.approx(100.0)  # clipped
    assert S._clip(-5.0) == 0.0 and S._clip(105.0) == 100.0


def test_pct_rank():
    assert S._pct_rank(pd.Series([1.0, 2.0, 3.0, 4.0])) == pytest.approx(100.0)
    assert S._pct_rank(pd.Series([4.0, 3.0, 2.0, 1.0])) == pytest.approx(25.0)
    assert S._pct_rank(pd.Series([1.0])) == pytest.approx(50.0)


def test_fed_stance_buckets():
    fed = S.fed_stance([{"date": date(2027, 1, 27),
                         "buckets": {-1: 0.25, 0: 0.5, 1: 0.2, 2: 0.05}}])
    assert fed["p_cut"] == pytest.approx(0.25)
    assert fed["p_hold"] == pytest.approx(0.5)
    assert fed["p_hike"] == pytest.approx(0.25)
    assert S.fed_stance(None) is None
    assert S.fed_stance([]) is None


def test_positioning_score():
    # +2.5% above flip (100) blended 60/40 with net-positive (65).
    score, _ = S.positioning_score(
        {"zero_gamma": 975.0, "spot": 1000.0, "total_net": 10.0})
    assert score == pytest.approx(0.6 * 100.0 + 0.4 * 65.0)
    # -2.5% below flip (0) with net-negative (35).
    score, _ = S.positioning_score(
        {"zero_gamma": 1025.0, "spot": 1000.0, "total_net": -10.0})
    assert score == pytest.approx(0.4 * 35.0)
    assert S.positioning_score(None)[0] == pytest.approx(50.0)
    assert S.positioning_score({"total_net": 5.0})[0] == pytest.approx(65.0)


def test_news_score_and_regime_boundaries():
    assert S.news_score(0.0)[0] == pytest.approx(100.0)
    assert S.news_score(100.0)[0] == pytest.approx(0.0)
    assert S.news_score(None)[0] == pytest.approx(50.0)
    assert S.regime(70.0) == "Risk-On"
    assert S.regime(45.0) == "Neutral"
    assert S.regime(30.0) == "Risk-Off"
    assert S.regime(29.9) == "Extreme Fear"


def test_fed_bucket_split():
    assert F._split_buckets(0.0) == {0: 1.0}
    assert F._split_buckets(-25.0) == {-1: 1.0}
    split = F._split_buckets(17.0)
    assert split[0] == pytest.approx(0.32)
    assert split[1] == pytest.approx(0.68)
    assert sum(F._split_buckets(12.5).values()) == pytest.approx(1.0)


# --- stale-snapshot alarm / calendar fail-closed ---

HOLIDAYS = {"2026-12-25", "2027-01-01"}
COVERAGE_END = date(2027, 12, 31)


def staleness(latest, today, hour):
    return H.snapshot_staleness(latest, today, hour, HOLIDAYS,
                                COVERAGE_END)


def test_snapshot_current_over_holiday_weekend():
    # Mon Dec 28, 2026 5 PM ET: Dec 25 holiday + weekend, today's
    # snapshot not due yet (6:30 PM grace) — Dec 24 is current.
    out = staleness("2026-12-24", date(2026, 12, 28), 17.0)
    assert out["state"] == "current"
    assert out["expected"] == "2026-12-24"
    # Saturday likewise.
    out = staleness("2026-12-24", date(2026, 12, 26), 12.0)
    assert out["state"] == "current"


def test_snapshot_stale_after_grace():
    out = staleness("2026-12-24", date(2026, 12, 28), 19.0)
    assert out["state"] == "stale"
    assert out["expected"] == "2026-12-28"
    assert out["sessions_behind"] == 1
    out = staleness("2026-12-23", date(2026, 12, 29), 10.0)
    assert out["state"] == "stale"
    assert out["sessions_behind"] == 2  # Dec 24 + Dec 28


def test_snapshot_missing_or_garbage_is_stale():
    assert staleness(None, date(2026, 12, 28), 17.0)["state"] == "stale"
    assert staleness("junk", date(2026, 12, 28), 17.0)["state"] == "stale"


def test_snapshot_alarm_fails_closed_past_coverage():
    out = staleness("2027-12-31", date(2028, 1, 3), 12.0)
    assert out["state"] == "unknown"
    assert out["expected"] is None


# --- Nasdaq calendar bounded fetch (2026-12-28 evening hang) ---
# Nasdaq tarpitted and the sequential day fetches blocked the whole
# app 9+ min. These pin the overall deadline + last-good fallback.

import time as _time
from datetime import datetime as _dt, timezone as _tz

from src import earnings_v3 as EARN
from src import econ_calendar_v5 as CAL


def test_calendar_fetch_bounded_when_nasdaq_tarpits(monkeypatch):
    def tarpitted(day, timeout=10):
        _time.sleep(30)  # far past the deadline; must not be awaited
        return []
    monkeypatch.setattr(CAL, "_fetch_day", tarpitted)
    monkeypatch.setattr(CAL, "_last_good", None)
    t0 = _time.monotonic()
    with pytest.raises(RuntimeError):
        CAL.fetch_calendar(deadline_s=1)
    assert _time.monotonic() - t0 < 5


def test_calendar_total_failure_serves_last_good_labelled(monkeypatch):
    stamp = _dt(2026, 12, 28, 15, 0, tzinfo=_tz.utc)
    monkeypatch.setattr(CAL, "_last_good", ([{"event": "CPI"}], stamp))
    monkeypatch.setattr(
        CAL, "_fetch_day",
        lambda day, timeout=10: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(CAL.CalendarPartialError) as ei:
        CAL.fetch_calendar(deadline_s=5)
    assert ei.value.partial == [{"event": "CPI"}]
    assert ei.value.stale is True
    assert ei.value.fetched_at == stamp


def test_earnings_fetch_bounded_when_nasdaq_tarpits(monkeypatch):
    def tarpitted(ds, timeout=10):
        _time.sleep(30)
        return {}
    monkeypatch.setattr(EARN, "_fetch_day_earnings", tarpitted)
    monkeypatch.setattr(EARN, "_last_good", None)
    t0 = _time.monotonic()
    with pytest.raises(EARN.EarningsPartialError) as ei:
        EARN.fetch_earnings(deadline_s=1)
    assert ei.value.partial == []
    assert _time.monotonic() - t0 < 5


def test_earnings_total_failure_serves_last_good_labelled(monkeypatch):
    stamp = _dt(2026, 12, 28, 15, 0, tzinfo=_tz.utc)
    monkeypatch.setattr(EARN, "_last_good", ([{"symbol": "NVDA"}], stamp))
    monkeypatch.setattr(EARN, "_fetch_day_earnings",
                        lambda ds, timeout=10: None)
    with pytest.raises(EARN.EarningsPartialError) as ei:
        EARN.fetch_earnings(deadline_s=5)
    assert ei.value.partial == [{"symbol": "NVDA"}]
    assert ei.value.stale is True
    assert ei.value.fetched_at == stamp
