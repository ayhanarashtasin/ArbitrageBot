import math
from datetime import timedelta
from decimal import Decimal

import pytest

from app.market_data.volatility import (
    VolScore,
    entry_allowed,
    log_returns,
    low_vol_score,
    percentile_of_latest,
    rolling_pstdev,
)

from .helpers import candles

D = Decimal


def test_percentile_definition():
    assert percentile_of_latest([D(1), D(2), D(3), D(2)]) == D(25)  # only the 1 is strictly below 2
    assert percentile_of_latest([D(5), D(1)]) == D(0)
    assert percentile_of_latest([D(1), D(9)]) == D(50)
    assert percentile_of_latest([D(4)] * 10) == D(0)  # ties do not count against the latest value
    assert percentile_of_latest([]) is None


def test_rolling_pstdev():
    assert rolling_pstdev([D(1), D(2), D(3), D(4)], 2) == [D("0.5")] * 3
    assert rolling_pstdev([D(1)], 2) == []


def test_log_returns():
    r = log_returns([D(100), D(110)])
    assert abs(float(r[0]) - math.log(1.1)) < 1e-12


def wavy(n, amp_early, amp_late, switch):
    """Price series whose swings change size at index `switch`."""
    p, out = 100.0, []
    for i in range(n):
        amp = amp_early if i < switch else amp_late
        p += amp if i % 2 == 0 else -amp
        out.append(round(p, 6))
    return out


def test_quiet_now_after_wild_history_scores_low():
    c = candles(wavy(400, amp_early=2.0, amp_late=0.01, switch=300))
    s = low_vol_score(c, c, rv_window=20, basis_window=20, min_observations=100)
    assert s.available
    assert s.underlying_rv_percentile < 45
    assert entry_allowed(s, D(60))


def test_wild_now_after_quiet_history_scores_high():
    c = candles(wavy(400, amp_early=0.01, amp_late=2.0, switch=380))
    s = low_vol_score(c, c, rv_window=10, basis_window=10, min_observations=100)
    assert s.available and s.underlying_rv_percentile > 90
    assert not entry_allowed(s, D(60))


def test_basis_volatility_drives_the_score_when_underlying_is_calm():
    base = [100.0 + 0.001 * (i % 2) for i in range(400)]
    other = [b + (0.0 if i < 380 else (1.0 if i % 2 else -1.0)) for i, b in enumerate(base)]
    s = low_vol_score(candles(base), candles(other), rv_window=10, basis_window=10, min_observations=100)
    assert s.available and s.basis_vol_percentile > 90
    assert s.low_vol_score == max(s.underlying_rv_percentile, s.basis_vol_percentile)


def test_too_few_observations_waits():
    c = candles([100 + i * 0.01 for i in range(60)])
    s = low_vol_score(c, c, rv_window=20, basis_window=20, min_observations=500)
    assert not s.available and not entry_allowed(s, D(60))


@pytest.mark.parametrize("score,ok", [("20", True), ("40", True), ("60", True), ("60.0001", False), ("61", False)])
def test_locked_60_boundary(score, ok):
    s = VolScore(True, D(score), D(1), D(score), 1000, 1000)
    assert entry_allowed(s, D(60)) is ok


def test_unavailable_score_never_allows_entry():
    assert not entry_allowed(VolScore(False, None, None, None, 0, 0, "x"), D(60))


def test_unaligned_candles_are_matched_on_time_only():
    a = candles([100 + i for i in range(50)])
    b = candles([100 + i for i in range(50)], start=a[0].open_time + timedelta(minutes=25))
    s = low_vol_score(a, b, rv_window=5, basis_window=5, min_observations=10)
    assert s.rv_observations <= 25


def test_the_candle_request_fits_every_adapters_per_call_limit():
    """A request above a venue's cap raises ValueError before any network call: Bybit legs were never verifiable."""
    from app.core.trading_config import TradingSettings
    from app.exchanges import binance, blofin, bybit, gate, hyperliquid, mexc, okx
    from app.market_data.volatility import candles_needed
    limits = {"bybit": bybit._MAX_KLINES, "binance": binance._MAX_KLINES - 1, "hyperliquid": hyperliquid._MAX_CANDLES - 1,
              "okx": okx._MAX_CANDLES, "gate": gate._MAX_CANDLES, "mexc": mexc._MAX_KLINES, "blofin": blofin._MAX_CANDLES}
    need = candles_needed(TradingSettings(_env_file=None).resolve())
    assert all(need <= cap for cap in limits.values()), {k: v for k, v in limits.items() if need > v}


@pytest.mark.parametrize("kind", ["gap", "duplicate", "unordered", "future", "stale", "invalid_price"])
def test_invalid_live_candle_evidence_never_produces_an_entry_score(kind):
    from tests.unit.helpers import T0
    c = candles([100] * 650, start=T0 - timedelta(minutes=650))
    if kind == "gap":
        c.pop(100)
    elif kind == "duplicate":
        c.insert(100, c[100])
    elif kind == "unordered":
        c.reverse()
    elif kind == "future":
        c.append(c[-1].model_copy(update={"open_time": T0}))
    elif kind == "stale":
        c = [v.model_copy(update={"open_time": v.open_time - timedelta(days=1)}) for v in c]
    else:
        c[20] = c[20].model_copy(update={"close": D(0)})
    score = low_vol_score(c, c, rv_window=60, basis_window=60, min_observations=500, now=T0)
    assert not score.available and not entry_allowed(score, D(60))


def test_max_missing_tolerates_bounded_gaps_without_interpolating_or_crossing_gaps():
    from tests.unit.helpers import T0
    # 650 bars with calm early (100.0) and calm late (120.0) separated by a missing bar at index 100.
    # A 20% price jump sits across the missing bar: because rolling windows stay strictly inside
    # contiguous 1m segments without interpolating or crossing the gap, RV stays 0 (not blown up by the jump).
    prices = [100.0] * 101 + [120.0] * 549
    c = candles(prices, start=T0 - timedelta(minutes=650))
    c_gap = c[:100] + c[101:]  # 1 missing bar at index 100; segments are 100 bars + 549 bars

    assert not low_vol_score(c_gap, c_gap, rv_window=60, basis_window=60, min_observations=500, now=T0).available
    ok = low_vol_score(c_gap, c_gap, rv_window=60, basis_window=60, min_observations=500, now=T0, max_missing=1)
    assert ok.available and ok.low_vol_score == D(0)
    assert ok.rv_observations == (100 - 60) + (549 - 60)  # 40 + 489 = 529
    assert ok.basis_observations == 529

    # Distinct single missing bars on long vs short (1 missing per leg, 2 gaps in aligned intersection) also work.
    c_gap_other = c[:200] + c[201:]
    both = low_vol_score(c_gap, c_gap_other, rv_window=60, basis_window=60, min_observations=400, now=T0, max_missing=1)
    assert both.available
    assert both.rv_observations == (100 - 60) + (99 - 60) + (449 - 60)  # 40 + 39 + 389 = 468

    # Exceeding max_missing on a leg fails closed.
    c_two_gaps = c[:100] + c[102:]  # 2 missing bars
    too_many = low_vol_score(c_two_gaps, c, rv_window=60, basis_window=60, min_observations=400, now=T0, max_missing=1)
    assert not too_many.available and "too many missing" in (too_many.reason or "")

    # Gap inside the latest window (trailing segment < max(rv_window, basis_window) + 1 = 61 bars) fails closed.
    c_recent_gap = c[:600] + c[601:]  # trailing segment has 49 bars < 61
    recent = low_vol_score(c_recent_gap, c_recent_gap, rv_window=60, basis_window=60, min_observations=400,
                           now=T0, max_missing=5)
    assert not recent.available and "latest volatility window" in (recent.reason or "")


@pytest.mark.parametrize("kind", ["duplicate", "unordered", "future", "stale", "invalid_price"])
def test_max_missing_never_relaxes_non_gap_integrity_checks(kind):
    from tests.unit.helpers import T0
    c = candles([100] * 650, start=T0 - timedelta(minutes=650))
    if kind == "duplicate":
        c.insert(100, c[100])
    elif kind == "unordered":
        c.reverse()
    elif kind == "future":
        c.append(c[-1].model_copy(update={"open_time": T0}))
    elif kind == "stale":
        c = [v.model_copy(update={"open_time": v.open_time - timedelta(days=1)}) for v in c]
    else:
        c[20] = c[20].model_copy(update={"close": D(0)})
    score = low_vol_score(c, c, rv_window=60, basis_window=60, min_observations=500, now=T0, max_missing=10)
    assert not score.available and not entry_allowed(score, D(60))


def test_public_check_uses_max_1m_candles_cap():
    import inspect
    from app.market_data.volatility import MAX_1M_CANDLES
    from app.tools import public_check
    assert MAX_1M_CANDLES == 999
    assert "MAX_1M_CANDLES" in inspect.getsource(public_check.check)
    assert "1500" not in inspect.getsource(public_check.check)
