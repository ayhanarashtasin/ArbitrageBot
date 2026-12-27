from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.strategy.analytics import compute_edge_stats
from app.strategy.economics import forecast_cashflows, supported_horizon_hours
from tests.unit.helpers import T0, book, funding, make_pair_analytics


def forecast(**kw):
    flat = book([(100, 1000)], [(100, 1000)])
    args = dict(now=T0, entries=((T0, D(1)),), exit_start=T0 + timedelta(hours=8),
                exit_minutes=0, child_cap=D(100), long_book=flat, short_book=flat,
                long_funding=funding("0", interval=1), short_funding=funding("0.0003", interval=1),
                long_fee=D("0.0005"), short_fee=D("0.0005"), conservative_edge_per_hour=D("0.0003"))
    args.update(kw)
    return forecast_cashflows(**args)


def test_persistence_uses_observed_run_duration_not_an_arbitrary_72_hour_annuity():
    stats = compute_edge_stats([D(v) for v in [1, 1, 1, 0, 1, 1, 1, 1, 1]])
    assert stats.median_positive_edge_streak_hours == 3  # runs span 2 h and 4 h
    assert supported_horizon_hours(stats, D(72), 168) == 3
    assert supported_horizon_hours(compute_edge_stats([D(1)] * 169), D(72), 168) == 72
    assert supported_horizon_hours(stats, D(72), 2) == 2


def test_asynchronous_clocks_cannot_fabricate_positive_funding_when_conservative_edge_is_non_positive():
    now = T0.replace(hour=10, minute=19)
    lf = funding("-0.0002", interval=8, now=now).model_copy(
        update={"next_funding_time": now.replace(hour=16, minute=0)})
    sf = funding("0.0005", interval=1, now=now).model_copy(
        update={"next_funding_time": now.replace(hour=11, minute=0)})
    result = forecast(now=now, entries=((now, D(1)),), exit_start=now.replace(hour=15, minute=55),
                      long_funding=lf, short_funding=sf, conservative_edge_per_hour=D(0))
    assert result.available
    assert result.funding == D(0)
    assert result.net < 0
    assert result.settlement_breakeven_hours is None


def test_missing_hour_breaks_persistence_without_filling_the_gap():
    stats = compute_edge_stats([D(1)] * 4, [T0 + timedelta(hours=i) for i in (0, 1, 5, 6)])
    assert stats.longest_positive_edge_streak == 2
    assert stats.median_positive_edge_streak_hours == 1


def test_legacy_mixed_history_cannot_invent_a_persistence_duration():
    stats = make_pair_analytics().stats
    assert supported_horizon_hours(stats, D(72), 168) == 72  # wholly positive legacy window
    mixed = stats.model_copy(update={"positive_edge_ratio": D("0.75")})
    assert supported_horizon_hours(mixed, D(72), 168) is None


def test_positive_hourly_edge_can_pay_funding_and_close_before_the_receiving_venue_settles():
    # Same failure as the BZ trades: pay a 4 h short-leg settlement, miss the 8 h long-leg receipt.
    now = T0.replace(hour=10, minute=19)
    lf = funding("-0.0002", interval=8, now=now).model_copy(
        update={"next_funding_time": now.replace(hour=16, minute=0)})
    sf = funding("-0.0001", interval=4, now=now).model_copy(
        update={"next_funding_time": now.replace(hour=12, minute=0)})
    result = forecast(now=now, entries=((now, D(1)),), exit_start=now.replace(hour=15, minute=55),
                      long_funding=lf, short_funding=sf, conservative_edge_per_hour=D("0.0001"))
    assert sf.rate_per_hour - lf.rate_per_hour > 0
    assert result.available and result.funding == D("-0.04")
    assert result.net == D("-0.24") and result.settlement_breakeven_hours is None
    assert {e["leg"] for e in result.events} == {"short"}


def test_twap_only_earns_funding_on_quantity_already_filled():
    result = forecast(entries=tuple((T0 + timedelta(hours=i), D(1)) for i in range(6)),
                      long_fee=D(0), short_fee=D(0))
    full_size_income = D(600) * D("0.0003") * 8
    assert D(0) < result.funding < full_size_income
    assert result.equivalent_hours == D("5.5")
    first = [e for e in result.events if e["leg"] == "short"][0]
    assert first["quantity"] == 1  # the same-time entry at hour 1 has not filled before settlement


def test_only_slices_before_the_forecast_exit_are_charged():
    result = forecast(entries=((T0, D(1)), (T0 + timedelta(hours=6), D(1))),
                      exit_start=T0 + timedelta(hours=2))
    assert result.notional == 100
    assert result.entry_fees == D("0.10") and result.exit_fees == D("0.10")
    assert result.funding == D("0.06")


def test_top_of_book_zero_depth_impact_does_not_hide_bid_ask_exit_costs():
    wide = book([(99, 1000)], [(101, 1000)])
    result = forecast(long_book=wide, short_book=wide, long_fee=D(0), short_fee=D(0))
    assert result.entry_friction == 2 and result.exit_friction == 2
    assert result.adverse_basis == 0 and result.costs == 4
    assert result.net == result.funding - 4  # each crossing is charged once


def test_break_even_combines_both_legs_at_the_same_settlement():
    result = forecast(long_funding=funding("-0.003", interval=1),
                      short_funding=funding("-0.0029", interval=1), conservative_edge_per_hour=D("0.0001"))
    # The long's individual $0.30 receipt is NOT break-even before paying the short's $0.29 debit.
    assert result.settlement_breakeven_hours is None
    assert result.funding == D("0.08")


@pytest.mark.parametrize("bad", [None, T0, T0 - timedelta(hours=1)])
def test_absent_or_past_funding_clocks_fail_closed(bad):
    result = forecast(long_funding=funding("0").model_copy(update={"next_funding_time": bad}))
    assert not result.available and result.reason == "funding_clock_unavailable"


def test_missing_exit_depth_is_not_represented_as_free_liquidation():
    result = forecast(long_book=book([(100, 0.1)], [(100, 100)]))
    assert not result.available and result.reason == "round_trip_book_depth_unavailable"


def test_estimate_does_not_improve_either_venue_rate_to_meet_the_historical_cap():
    result = forecast(long_funding=funding("0", interval=1), short_funding=funding("0.001", interval=1),
                      conservative_edge_per_hour=D("0.0001"), long_fee=D(0), short_fee=D(0))
    assert result.funding == D("0.08")
    assert sum(e["payment"] for e in result.events if e["leg"] == "long") < 0


def test_no_scheduled_exposure_has_no_invented_income():
    result = forecast(exit_start=T0)
    assert result.available and result.notional == result.net == 0


def test_invalid_money_is_not_allowed_into_a_forecast():
    assert not forecast(long_fee=D("NaN")).available
    assert not forecast(entries=((T0, D("NaN")),)).available


def test_forecast_freezes_all_four_quotes_and_does_not_mislabel_the_historical_cap():
    import json
    from app.core.trading_config import TradingSettings
    from app.strategy.verification import entry_economics
    from tests.unit.test_verification import data
    result, metrics = entry_economics(make_pair_analytics(), data("0"), data("0.0003"),
                                     TradingSettings(_env_file=None).resolve(), now=T0)
    assert result.available
    assert D(metrics["historical_positive_run_hours"]) == 168
    assert D(metrics["forecast_horizon_cap_hours"]) == 72
    assert {"long_entry", "short_entry", "long_exit", "short_exit"} <= json.loads(metrics["forecast_quotes"]).keys()


def test_positive_run_segments_recorded_and_json_roundtrippable():
    from app.strategy.analytics import EdgeStats
    stats = compute_edge_stats([D(v) for v in [1, 1, 1, 0, 1, 1, 1, 1, 1]])
    assert stats.median_positive_edge_streak_hours == 3
    assert stats.positive_run_segments == ((0, 2), (4, 8))
    reloaded = EdgeStats.model_validate(stats.model_dump(mode="json"))
    assert reloaded.positive_run_segments == ((0, 2), (4, 8))

    gapped = compute_edge_stats([D(1)] * 4, [T0 + timedelta(hours=i) for i in (0, 1, 5, 6)])
    assert gapped.median_positive_edge_streak_hours == 1
    assert gapped.positive_run_segments == ((0, 1), (5, 6))

    none_pos = compute_edge_stats([D(0), D(-1), D(0)])
    assert none_pos.positive_run_segments == ()
    assert supported_horizon_hours(none_pos, D(72), 168, estimator="gap_tolerant") == D(0)


def test_gap_tolerant_bridges_small_gaps_without_counting_gap_hours():
    # 3 positive + 2 zero + 5 positive: gap=2 bridged when max_gap=2, total positive obs = 8 -> duration = 7 (not 9).
    stats = compute_edge_stats([D(1)] * 3 + [D(0)] * 2 + [D(1)] * 5)
    assert stats.median_positive_edge_streak_hours == 3  # strict untouched
    assert supported_horizon_hours(stats, D(72), 168, estimator="strict_median") == 3
    assert supported_horizon_hours(stats, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 7
    assert supported_horizon_hours(stats, D(5), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 5
    assert supported_horizon_hours(stats, D(72), 4, estimator="gap_tolerant", bridge_max_gap_hours=2) == 4
    # With max_gap=1, the 2-hour gap is NOT bridged; runs are (obs=3, dur=2) and (obs=5, dur=4) -> weighted median 4.
    assert supported_horizon_hours(stats, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=1) == 4

    # Missing-hour timestamps: gap=2 hours (hours 2 and 3 absent) bridged at max_gap=2 -> 4 positive obs -> dur=3.
    ts_gap2 = compute_edge_stats([D(1)] * 4, [T0 + timedelta(hours=i) for i in (0, 1, 4, 5)])
    assert supported_horizon_hours(ts_gap2, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 3
    # Gap=3 hours (hours 2, 3, 4 absent) NOT bridged at max_gap=2 -> two runs of obs=2, dur=1 -> dur=1.
    ts_gap3 = compute_edge_stats([D(1)] * 4, [T0 + timedelta(hours=i) for i in (0, 1, 5, 6)])
    assert supported_horizon_hours(ts_gap3, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 1


def test_gap_tolerant_fixes_single_blip_cliff_and_rejects_flippy_pairs():
    # Single-hour positive blips after a long 100h run crush strict_median to 0, but observation-weighted median stays 99 -> capped 72.
    blip = compute_edge_stats([D(1)] * 100 + [D(0)] * 5 + [D(1)] + [D(0)] * 5 + [D(1)])
    assert supported_horizon_hours(blip, D(72), 168, estimator="strict_median") == 0
    assert supported_horizon_hours(blip, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 72

    # Flippy pair (2h positive / 3h negative repeating) still gets short horizon (1h).
    flippy = compute_edge_stats(([D(1), D(1), D(0), D(0), D(0)] * 30))
    assert supported_horizon_hours(flippy, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 1

    # Equal total weights across distinct run lengths average the two middle observations:
    # two runs of (w=2, dur=1) + one run of (w=4, dur=3) => total weight 8, middle elements (1, 3) => 2.
    balanced = compute_edge_stats([D(1)] * 2 + [D(0)] * 4 + [D(1)] * 2 + [D(0)] * 4 + [D(1)] * 4)
    assert supported_horizon_hours(balanced, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=2) == 2


def test_gap_tolerant_fails_closed_on_legacy_records_missing_segments():
    stats = make_pair_analytics().stats
    assert supported_horizon_hours(stats, D(72), 168, estimator="gap_tolerant") == 72  # wholly positive legacy
    mixed = stats.model_copy(update={"positive_edge_ratio": D("0.75")})
    assert supported_horizon_hours(mixed, D(72), 168, estimator="gap_tolerant") is None
    # Pre-amendment record with median_positive_edge_streak_hours but lacking positive_run_segments fails closed.
    pre_amend = compute_edge_stats([D(1)] * 10 + [D(0)] + [D(1)] * 10).model_copy(
        update={"positive_run_segments": None}
    )
    assert supported_horizon_hours(pre_amend, D(72), 168, estimator="gap_tolerant") is None

    with pytest.raises(ValueError, match="estimator"):
        supported_horizon_hours(stats, D(72), 168, estimator="bogus")
    with pytest.raises(ValueError, match="bridge_max_gap_hours"):
        supported_horizon_hours(stats, D(72), 168, estimator="gap_tolerant", bridge_max_gap_hours=-1)


def test_forecast_cashflows_hybrid_maker_and_maker_modes():
    # Long book tight (bid 99.98, ask 100.02 -> mid 100, half-spread 0.02 = 2 bps);
    # Short book wide (bid 99.90, ask 100.10 -> mid 100, half-spread 0.10 = 10 bps).
    long_b = book([(99.98, 1000)], [(100.02, 1000)])
    short_b = book([(99.90, 1000)], [(100.10, 1000)])
    common = dict(
        long_book=long_b, short_book=short_b,
        long_fee=D("0.0005"), short_fee=D("0.00075"),
        long_maker_fee=D("0.0002"), short_maker_fee=D("0.0002"),
        maker_adverse_selection_bps=D("1.5"),
    )
    taker = forecast(**common, execution_mode="taker")
    hybrid = forecast(**common, execution_mode="hybrid_maker")
    maker = forecast(**common, execution_mode="maker")
    assert taker.available and hybrid.available and maker.available

    # Both passive modes can need a taker hedge at entry. The short venue is costlier to cross.
    for passive in (hybrid, maker):
        assert passive.entry_fees == D(100) * D("0.0002") + D("99.90") * D("0.00075")
        assert passive.entry_friction == D("0.015") + D("0.10")
        assert passive.exit_fees == taker.exit_fees
        assert passive.exit_friction == taker.exit_friction
        assert passive.costs < taker.costs

    # With an unusually large haircut, both maker fills can be the costliest outcome.
    expensive_maker = forecast(**{**common, "maker_adverse_selection_bps": D(50)}, execution_mode="maker")
    assert expensive_maker.entry_fees == expensive_maker.exit_fees == D("0.04")
    assert expensive_maker.entry_friction == expensive_maker.exit_friction == D(1)

    # Adverse mid-basis (lm > sm) is still charged in all modes.
    adverse_short = book([(98.90, 1000)], [(99.10, 1000)])  # sm=99 vs lm=100 -> basis = $1
    for mode in ("taker", "hybrid_maker", "maker"):
        res = forecast(**{**common, "short_book": adverse_short}, execution_mode=mode)
        assert res.available and res.adverse_basis == D(1)

    # Missing maker fees fall back conservatively to taker fees; invalid mode/inputs fail closed.
    fallback = forecast(long_book=long_b, short_book=short_b, execution_mode="maker",
                        maker_adverse_selection_bps=D("1.5"))
    assert fallback.available and fallback.entry_fees == D("0.09995")
    assert not forecast(execution_mode="unknown").available
    assert not forecast(execution_mode="maker", maker_adverse_selection_bps=D("-1")).available
    assert not forecast(execution_mode="maker", long_maker_fee=D("-0.0001")).available
