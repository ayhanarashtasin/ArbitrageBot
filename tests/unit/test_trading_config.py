from decimal import Decimal as D
from pathlib import Path

import pytest

from app.core.trading_config import (
    DEFAULT_PAPER_FEE_BPS,
    DESIGN_DEFAULTS,
    LIVE_CONFIRMATION_PHRASE,
    LOCKED_TWAP_ENTRY_MINUTES,
    PAPER_FEES_BPS,
    REQUIRED_BEFORE_LIVE,
    LiveGateError,
    TradingSettings,
    check_live_gate,
    paper_fee_bps,
    paper_fee_fractions,
)


def settings(**kw):
    return TradingSettings(_env_file=None, **kw)


def full_live_values():
    return dict(
        target_notional_per_leg_usd=500, target_leverage=2, rv_window_minutes=30, basis_vol_window_minutes=30,
        vol_percentile_lookback_days=1, vol_min_observations=300, min_expected_net_edge_bps=12,
        max_allowed_slippage_bps=4, min_required_book_depth_multiplier=4, max_market_data_age_ms=2000,
        max_delta_imbalance_usd=40, max_delta_imbalance_ratio="0.04", delta_hedge_timeout_ms=8000,
        min_liquidation_distance_pct=35, max_margin_utilization_pct=50, max_concurrent_trades=1,
        max_total_gross_notional_usd=2000, max_notional_per_venue_usd=1000, max_notional_per_asset_usd=1000,
        normal_exit_policy="edge_decay",
        max_daily_realized_loss_usd=10, max_consecutive_losses=3, loss_reentry_cooldown_minutes=60,
    )


def test_defaults_are_paper_and_live_off():
    s = settings()
    assert s.run_mode == "paper" and s.live_trading_enabled is False
    check_live_gate(s)  # paper always passes


def test_paper_resolves_with_labelled_defaults():
    p = settings().resolve()
    assert p.provenance["target_leverage"] == "paper_default"
    assert p.provenance["max_allowed_leverage"] == "locked"
    assert p.target_leverage <= p.max_allowed_leverage == 4
    assert p.low_vol_max_percentile == 60
    assert p.funding_screening_horizon_minutes == 480


def test_explicit_values_are_marked_explicit():
    p = settings(target_leverage=3).resolve()
    assert p.provenance["target_leverage"] == "explicit" and p.target_leverage == 3


def test_target_leverage_cannot_exceed_locked_cap():
    with pytest.raises(ValueError):
        settings(target_leverage=5).resolve()
    with pytest.raises(ValueError):
        settings(max_allowed_leverage=5)


@pytest.mark.parametrize("field,value", [
    ("controlled_exit_equity_ratio", "0.5"),
    ("emergency_exit_equity_ratio", "0.2"), ("controlled_exit_duration_minutes", 60),
    ("emergency_exit_target_seconds", 30), ("funding_screening_horizon_minutes", 60),
    ("funding_screening_horizon_minutes", 120),
    ("twap_max_child_notional_usd", 150), ("low_vol_max_percentile", 61),
])
def test_locked_values_cannot_be_loosened(field, value):
    with pytest.raises(ValueError):
        settings(**{field: value})


def test_twap_entry_duration_is_locked_in_live_and_configurable_in_paper():
    default_paper = settings().resolve()
    assert default_paper.twap_entry_duration_minutes == LOCKED_TWAP_ENTRY_MINUTES == 360
    assert default_paper.provenance["twap_entry_duration_minutes"] == "locked"

    explicit_360 = settings(twap_entry_duration_minutes=360).resolve()
    assert explicit_360.twap_entry_duration_minutes == 360
    assert explicit_360.provenance["twap_entry_duration_minutes"] == "locked"

    custom_paper = settings(twap_entry_duration_minutes=60).resolve()
    assert custom_paper.twap_entry_duration_minutes == 60
    assert custom_paper.provenance["twap_entry_duration_minutes"] == "explicit"

    min_paper = settings(twap_entry_duration_minutes=1).resolve()
    assert min_paper.twap_entry_duration_minutes == 1
    assert min_paper.provenance["twap_entry_duration_minutes"] == "explicit"

    assert settings(run_mode="testnet", twap_entry_duration_minutes=90).resolve().provenance[
        "twap_entry_duration_minutes"
    ] == "explicit"

    for bad in (0, -10, 361):
        with pytest.raises(ValueError, match="TWAP_ENTRY_DURATION_MINUTES"):
            settings(twap_entry_duration_minutes=bad)

    for bad_live in (0, 120, 359, 361):
        with pytest.raises(ValueError, match="TWAP_ENTRY_DURATION_MINUTES"):
            settings(run_mode="live", twap_entry_duration_minutes=bad_live, **full_live_values())

    live_ok = settings(run_mode="live", twap_entry_duration_minutes=360, **full_live_values()).resolve()
    assert live_ok.twap_entry_duration_minutes == 360
    assert live_ok.provenance["twap_entry_duration_minutes"] == "locked"


def test_child_size_and_vol_percentile_may_be_tightened():
    s = settings(twap_max_child_notional_usd=50, low_vol_max_percentile=30)
    assert s.twap_max_child_notional_usd == 50


def test_live_needs_flag_phrase_and_every_required_value():
    with pytest.raises(LiveGateError) as e:
        check_live_gate(settings(run_mode="live"))
    msg = str(e.value)
    assert "LIVE_TRADING_ENABLED" in msg and "CONFIRMATION" in msg and "TARGET_LEVERAGE" in msg
    with pytest.raises(LiveGateError):
        settings(run_mode="live").resolve()  # never fills defaults in live mode


def test_live_passes_only_when_everything_explicit():
    s = settings(run_mode="live", live_trading_enabled=True, live_trading_confirmation=LIVE_CONFIRMATION_PHRASE,
                 **full_live_values())
    check_live_gate(s)
    assert all(v == "explicit" for k, v in s.resolve().provenance.items() if k in REQUIRED_BEFORE_LIVE)


def test_live_requires_explicit_loss_controls_and_cannot_disable_slice_checks():
    values = full_live_values()
    del values["max_daily_realized_loss_usd"]
    with pytest.raises(LiveGateError, match="MAX_DAILY_REALIZED_LOSS_USD"):
        settings(run_mode="live", **values).resolve()
    with pytest.raises(LiveGateError, match="ENTRY_SLICE_GATES"):
        settings(run_mode="live", entry_slice_gates=False, **full_live_values()).resolve()


def test_live_fails_with_wrong_phrase():
    with pytest.raises(LiveGateError):
        check_live_gate(settings(run_mode="live", live_trading_enabled=True,
                                 live_trading_confirmation="yes", **full_live_values()))


def test_api_keys_do_not_enable_live(monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", "x")
    monkeypatch.setenv("BINANCE_API_SECRET", "y")
    s = TradingSettings(_env_file=None)
    assert s.run_mode == "paper" and not s.live_trading_enabled


def test_scan_assets_comma_separated(monkeypatch):
    monkeypatch.setenv("SCAN_ASSETS", "btc, eth")
    assert TradingSettings(_env_file=None).scan_assets == ["BTC", "ETH"]


def test_an_entry_time_limit_shorter_than_the_locked_twap_is_refused():
    from app.core.trading_config import TradingSettings

    assert TradingSettings(_env_file=None).resolve().max_entry_hours == 12
    with pytest.raises(ValueError, match="MAX_ENTRY_HOURS"):
        TradingSettings(_env_file=None, max_entry_hours=5).resolve()
    assert TradingSettings(_env_file=None, max_entry_hours=6).resolve().max_entry_hours == 6


def test_exclude_venues_is_comma_separated_and_checked(monkeypatch):
    monkeypatch.setenv("EXCLUDE_VENUES", "BloFin, Bitget")
    assert TradingSettings(_env_file=None).exclude_venues == ["BloFin", "Bitget"]
    monkeypatch.setenv("EXCLUDE_VENUES", "bolfin")
    with pytest.raises(ValueError, match="not a supported venue"):
        TradingSettings(_env_file=None)


def test_max_entry_hours_tracks_custom_paper_twap_duration():
    assert settings(twap_entry_duration_minutes=60, max_entry_hours=1).resolve().max_entry_hours == 1
    with pytest.raises(ValueError, match="MAX_ENTRY_HOURS"):
        settings(twap_entry_duration_minutes=90, max_entry_hours=1).resolve()
    assert settings(twap_entry_duration_minutes=90, max_entry_hours=2).resolve().max_entry_hours == 2


def test_paper_fee_helpers_and_hyperliquid_xyz():
    assert PAPER_FEES_BPS["hyperliquid:xyz"] == (D("4.5"), D("1.5"))
    assert paper_fee_bps("hyperliquid:xyz") == (D("4.5"), D("1.5"))
    assert paper_fee_fractions("hyperliquid:xyz") == (D("0.00045"), D("0.00015"))
    assert paper_fee_bps("binance_usdt_m") == (D(5), D(2))
    assert paper_fee_fractions("binance_usdt_m") == (D("0.0005"), D("0.0002"))
    for unknown in (None, "", "unknown_venue"):
        assert paper_fee_bps(unknown) == DEFAULT_PAPER_FEE_BPS
        assert paper_fee_fractions(unknown) == (D("0.0006"), D("0.0002"))


def test_new_profitability_defaults_provenance_and_not_required_before_live():
    expected_non_null = {
        "paper_execution_mode": "taker",
        "paper_maker_timeout_seconds": 20,
        "paper_maker_poll_seconds": D("1"),
        "paper_maker_adverse_selection_bps": D("1.5"),
        "horizon_estimator": "strict_median",
        "horizon_bridge_max_gap_hours": 2,
        "require_same_funding_interval": False,
        "asymmetric_interval_edge_surcharge_bps": D(0),
        "entry_settlement_buffer_minutes": 0,
        "fast_exit_confirm_minutes": 15,
        "exit_settlement_grace_minutes": 0,
        "vol_max_missing_1m_candles": 0,
    }
    expected_nullable = (
        "min_positive_edge_ratio",
        "min_median_7d_apr_pct",
        "max_round_trip_crossing_spread_bps",
        "min_entry_mid_basis_bps",
        "entry_max_hours_to_first_settlement",
        "fast_exit_edge_floor_bps_per_hour",
    )
    p = settings().resolve()
    for name, expected in expected_non_null.items():
        assert name not in REQUIRED_BEFORE_LIVE
        assert DESIGN_DEFAULTS[name][0] == expected
        assert getattr(p, name) == expected
        assert p.provenance[name] == "paper_default"
    for name in expected_nullable:
        assert name not in REQUIRED_BEFORE_LIVE
        assert getattr(p, name) is None
        assert p.provenance[name] == "unconfigured"


@pytest.mark.parametrize("field,valid_values,invalid_values", [
    ("paper_execution_mode", ["taker", "hybrid_maker", "maker"], ["passive", ""]),
    ("paper_maker_timeout_seconds", [1, 20, 120], [0, -1, 121]),
    ("paper_maker_poll_seconds", [D("0.1"), D("1"), D("10")], [D("0.09"), D("10.01"), D("NaN"), D("Infinity")]),
    ("paper_maker_adverse_selection_bps", [D(0), D("1.5"), D(50)], [D("-0.1"), D("50.1"), D("NaN")]),
    ("horizon_estimator", ["strict_median", "gap_tolerant"], ["median", ""]),
    ("horizon_bridge_max_gap_hours", [0, 2, 12], [-1, 13]),
    ("require_same_funding_interval", [False, True], []),
    ("asymmetric_interval_edge_surcharge_bps", [D(0), D("5.5")], [D("-0.01"), D("Infinity")]),
    ("entry_settlement_buffer_minutes", [0, 15, 30], [-1, 31]),
    ("fast_exit_confirm_minutes", [1, 15, 1440], [0, -1, 1441]),
    ("exit_settlement_grace_minutes", [0, 10, 30], [-1, 31]),
    ("vol_max_missing_1m_candles", [0, 5, 60], [-1, 61]),
    ("min_positive_edge_ratio", [D(0), D("0.75"), D(1)], [D("-0.01"), D("1.01"), D("NaN")]),
    ("min_median_7d_apr_pct", [D(0), D("25.5")], [D("-0.01"), D("Infinity")]),
    ("max_round_trip_crossing_spread_bps", [D("0.1"), D(12)], [D(0), D("-1"), D("NaN")]),
    ("min_entry_mid_basis_bps", [D("-5"), D(0), D("3.2")], [D("NaN"), D("Infinity"), D("-Infinity")]),
    ("entry_max_hours_to_first_settlement", [D("0.25"), D(4)], [D(0), D("-0.5"), D("NaN")]),
    ("fast_exit_edge_floor_bps_per_hour", [D("-5"), D(0)], [D("NaN"), D("Infinity"), D("-Infinity")]),
])
def test_new_field_bounds_and_explicit_provenance(field, valid_values, invalid_values):
    for val in valid_values:
        p = settings(**{field: val}).resolve()
        assert getattr(p, field) == val
        assert p.provenance[field] == "explicit"
    for bad in invalid_values:
        with pytest.raises(ValueError):
            settings(**{field: bad}).resolve()


@pytest.mark.parametrize("field,bad_value,safe_value,pattern", [
    ("paper_execution_mode", "hybrid_maker", "taker", "PAPER_EXECUTION_MODE"),
    ("paper_execution_mode", "maker", "taker", "PAPER_EXECUTION_MODE"),
    ("horizon_estimator", "gap_tolerant", "strict_median", "HORIZON_ESTIMATOR"),
    ("vol_max_missing_1m_candles", 1, 0, "VOL_MAX_MISSING_1M_CANDLES"),
])
def test_live_mode_guards_paper_only_features(field, bad_value, safe_value, pattern):
    live_base = dict(
        run_mode="live",
        live_trading_enabled=True,
        live_trading_confirmation=LIVE_CONFIRMATION_PHRASE,
        **full_live_values(),
    )
    bad_settings = settings(**live_base, **{field: bad_value})
    with pytest.raises(LiveGateError, match=pattern):
        check_live_gate(bad_settings)
    with pytest.raises(LiveGateError, match=pattern):
        bad_settings.resolve()

    ok_settings = settings(**live_base, **{field: safe_value})
    check_live_gate(ok_settings)
    assert getattr(ok_settings.resolve(), field) == safe_value


def test_fast_exit_cross_validation_against_normal_exit():
    # Disabled fast exit must not constrain normal_exit_confirm_minutes below default fast_exit_confirm_minutes (15).
    disabled = settings(normal_exit_confirm_minutes=10).resolve()
    assert disabled.fast_exit_edge_floor_bps_per_hour is None
    assert disabled.normal_exit_confirm_minutes == 10

    # Valid fast exit: floor <= normal floor and confirm <= normal confirm.
    ok = settings(
        normal_exit_edge_floor_bps_per_hour=D("0.5"),
        normal_exit_confirm_minutes=60,
        fast_exit_edge_floor_bps_per_hour=D("-1.0"),
        fast_exit_confirm_minutes=15,
    ).resolve()
    assert ok.fast_exit_edge_floor_bps_per_hour == D("-1.0")
    assert ok.fast_exit_confirm_minutes == 15

    # Equal floor and equal confirm are permitted.
    equal = settings(
        normal_exit_edge_floor_bps_per_hour=D("-0.5"),
        normal_exit_confirm_minutes=20,
        fast_exit_edge_floor_bps_per_hour=D("-0.5"),
        fast_exit_confirm_minutes=20,
    ).resolve()
    assert equal.fast_exit_edge_floor_bps_per_hour == D("-0.5")

    # Fast floor above normal floor is rejected.
    with pytest.raises(ValueError, match="FAST_EXIT_EDGE_FLOOR_BPS_PER_HOUR"):
        settings(
            normal_exit_edge_floor_bps_per_hour=D(0),
            fast_exit_edge_floor_bps_per_hour=D("0.1"),
        ).resolve()
    with pytest.raises(ValueError, match="FAST_EXIT_EDGE_FLOOR_BPS_PER_HOUR"):
        settings(
            normal_exit_edge_floor_bps_per_hour=D("-2"),
            fast_exit_edge_floor_bps_per_hour=D("-1"),
        ).resolve()

    # Fast confirm above normal confirm (when normal confirm > 0) is rejected.
    with pytest.raises(ValueError, match="FAST_EXIT_CONFIRM_MINUTES"):
        settings(
            normal_exit_confirm_minutes=30,
            fast_exit_edge_floor_bps_per_hour=D("-1"),
            fast_exit_confirm_minutes=31,
        ).resolve()

    # When normal_exit_confirm_minutes == 0, fast_exit_confirm_minutes is not blocked by the <= normal rule.
    zero_normal = settings(
        normal_exit_confirm_minutes=0,
        fast_exit_edge_floor_bps_per_hour=D("-1"),
        fast_exit_confirm_minutes=15,
    ).resolve()
    assert zero_normal.normal_exit_confirm_minutes == 0
    assert zero_normal.fast_exit_confirm_minutes == 15


def test_new_env_vars_load_end_to_end(monkeypatch):
    env_values = {
        "TWAP_ENTRY_DURATION_MINUTES": "60",
        "PAPER_EXECUTION_MODE": "hybrid_maker",
        "PAPER_MAKER_TIMEOUT_SECONDS": "25",
        "PAPER_MAKER_POLL_SECONDS": "0.5",
        "PAPER_MAKER_ADVERSE_SELECTION_BPS": "2.0",
        "HORIZON_ESTIMATOR": "gap_tolerant",
        "HORIZON_BRIDGE_MAX_GAP_HOURS": "3",
        "REQUIRE_SAME_FUNDING_INTERVAL": "true",
        "ASYMMETRIC_INTERVAL_EDGE_SURCHARGE_BPS": "4.5",
        "ENTRY_SETTLEMENT_BUFFER_MINUTES": "10",
        "FAST_EXIT_CONFIRM_MINUTES": "10",
        "EXIT_SETTLEMENT_GRACE_MINUTES": "12",
        "VOL_MAX_MISSING_1M_CANDLES": "3",
        "MIN_POSITIVE_EDGE_RATIO": "0.75",
        "MIN_MEDIAN_7D_APR_PCT": "20",
        "MAX_ROUND_TRIP_CROSSING_SPREAD_BPS": "12.5",
        "MIN_ENTRY_MID_BASIS_BPS": "-5",
        "ENTRY_MAX_HOURS_TO_FIRST_SETTLEMENT": "4",
        "FAST_EXIT_EDGE_FLOOR_BPS_PER_HOUR": "-2.5",
    }
    for key, value in env_values.items():
        monkeypatch.setenv(key, value)
    p = TradingSettings(_env_file=None).resolve()
    assert p.twap_entry_duration_minutes == 60
    assert p.paper_execution_mode == "hybrid_maker"
    assert p.paper_maker_timeout_seconds == 25
    assert p.paper_maker_poll_seconds == D("0.5")
    assert p.paper_maker_adverse_selection_bps == D("2.0")
    assert p.horizon_estimator == "gap_tolerant"
    assert p.horizon_bridge_max_gap_hours == 3
    assert p.require_same_funding_interval is True
    assert p.asymmetric_interval_edge_surcharge_bps == D("4.5")
    assert p.entry_settlement_buffer_minutes == 10
    assert p.fast_exit_confirm_minutes == 10
    assert p.exit_settlement_grace_minutes == 12
    assert p.vol_max_missing_1m_candles == 3
    assert p.min_positive_edge_ratio == D("0.75")
    assert p.min_median_7d_apr_pct == D("20")
    assert p.max_round_trip_crossing_spread_bps == D("12.5")
    assert p.min_entry_mid_basis_bps == D("-5")
    assert p.entry_max_hours_to_first_settlement == D("4")
    assert p.fast_exit_edge_floor_bps_per_hour == D("-2.5")
    for key in env_values:
        assert p.provenance[key.lower()] == "explicit"


def test_env_example_parses_with_safe_defaults(monkeypatch):
    # Clear any inherited env overrides that could interfere with reading .env.example directly.
    for key in (
        "RUN_MODE", "TWAP_ENTRY_DURATION_MINUTES", "PAPER_EXECUTION_MODE", "PAPER_MAKER_TIMEOUT_SECONDS",
        "PAPER_MAKER_POLL_SECONDS", "PAPER_MAKER_ADVERSE_SELECTION_BPS", "HORIZON_ESTIMATOR",
        "HORIZON_BRIDGE_MAX_GAP_HOURS", "REQUIRE_SAME_FUNDING_INTERVAL", "ASYMMETRIC_INTERVAL_EDGE_SURCHARGE_BPS",
        "ENTRY_SETTLEMENT_BUFFER_MINUTES", "FAST_EXIT_CONFIRM_MINUTES", "EXIT_SETTLEMENT_GRACE_MINUTES",
        "VOL_MAX_MISSING_1M_CANDLES", "MIN_POSITIVE_EDGE_RATIO", "MIN_MEDIAN_7D_APR_PCT",
        "MAX_ROUND_TRIP_CROSSING_SPREAD_BPS", "MIN_ENTRY_MID_BASIS_BPS",
        "ENTRY_MAX_HOURS_TO_FIRST_SETTLEMENT", "FAST_EXIT_EDGE_FLOOR_BPS_PER_HOUR",
    ):
        monkeypatch.delenv(key, raising=False)
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    p = TradingSettings(_env_file=env_example).resolve()
    assert p.run_mode == "paper"
    assert p.twap_entry_duration_minutes == 360
    assert p.paper_execution_mode == "taker"
    assert p.horizon_estimator == "strict_median"
    assert p.vol_max_missing_1m_candles == 0
    assert p.min_positive_edge_ratio is None
    assert p.fast_exit_edge_floor_bps_per_hour is None
