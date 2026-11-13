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
