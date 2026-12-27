from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.clock import ManualClock
from app.core.trading_config import TradingSettings
from app.execution.delta import DeltaState
from app.risk.engine import RiskAction, RiskInputs, evaluate
from app.risk.exit_policy import EdgeDecayMonitor, UnknownExitPolicy
from app.risk.killswitch import KillSwitch
from tests.unit.helpers import T0

D = Decimal
P = TradingSettings(_env_file=None).resolve()


def inputs(long_eq=1000, short_eq=1000, **kw):
    return RiskInputs(now=T0, baseline_long_equity=D(1000), baseline_short_equity=D(1000),
                      long_equity=None if long_eq is None else D(str(long_eq)),
                      short_equity=None if short_eq is None else D(str(short_eq)), **kw)


def action(**kw):
    return evaluate(inputs(**kw), P)


# ---- equity thresholds (LOCKED) --------------------------------------------------------------

@pytest.mark.parametrize("pct,expected", [
    (100, RiskAction.CONTINUE), (31, RiskAction.CONTINUE), (30.01, RiskAction.CONTINUE),
    (30, RiskAction.CONTROLLED_EXIT), (29, RiskAction.CONTROLLED_EXIT),
    (10, RiskAction.CONTROLLED_EXIT),  # emergency is strictly below 10 %
    (9.99, RiskAction.EMERGENCY_EXIT), (0, RiskAction.EMERGENCY_EXIT),
])
def test_equity_boundaries_on_either_side(pct, expected):
    eq = D(str(pct)) * 10
    assert evaluate(inputs(long_eq=eq), P).action is expected
    assert evaluate(inputs(short_eq=eq), P).action is expected


def test_the_worse_side_decides():
    d = evaluate(inputs(long_eq=250, short_eq=50), P)
    assert d.action is RiskAction.EMERGENCY_EXIT
    assert d.long_equity_ratio == D("0.25") and d.short_equity_ratio == D("0.05")


def test_emergency_is_checked_before_controlled():
    d = action(long_eq=290, short_eq=90)
    assert d.action is RiskAction.EMERGENCY_EXIT and d.priority == 2
    assert "equity_at_or_below_controlled_ratio" in d.reasons  # still reported


# ---- liquidation / margin override -----------------------------------------------------------

def test_liquidation_distance_forces_emergency_before_equity_trigger():
    # paper default 1 %: a backstop behind the spec's equity exits (at 4x liquidation is about 24.5 % away)
    d = action(long_liquidation_distance_pct=D("0.9"))
    assert d.action is RiskAction.EMERGENCY_EXIT and d.priority == 1
    assert action(long_liquidation_distance_pct=D(1)).action is RiskAction.CONTINUE  # limit is inclusive-safe
    assert action(long_liquidation_distance_pct=D("24.5")).action is RiskAction.CONTINUE  # a fresh 4x position
    assert action(short_liquidation_distance_pct=D("0.5")).action is RiskAction.EMERGENCY_EXIT


def test_margin_utilization_forces_emergency():
    # margin ratio = maintenance margin / equity; the venues liquidate at 100 %, the backstop is 80 %
    assert action(short_margin_utilization_pct=D(81)).action is RiskAction.EMERGENCY_EXIT
    assert action(short_margin_utilization_pct=D(80)).action is RiskAction.CONTINUE
    assert action(short_margin_utilization_pct=D(2)).action is RiskAction.CONTINUE  # a fresh 4x position


# ---- delta -----------------------------------------------------------------------------------

def test_moderate_imbalance_heals_severe_flattens():
    bad = DeltaState(D(100), D(40))
    d = action(delta=bad, delta_unsafe_since=T0 - timedelta(milliseconds=5000))
    assert d.action is RiskAction.HEAL_DELTA and d.priority == 5
    d = action(delta=bad, delta_unsafe_since=T0 - timedelta(milliseconds=P.delta_hedge_timeout_ms + 1))
    assert d.action is RiskAction.EMERGENCY_EXIT and d.priority == 3 and "severe_unresolved_delta_imbalance" in d.reasons
    assert action(delta=bad, delta_unsafe_since=T0 - timedelta(milliseconds=P.delta_hedge_timeout_ms)).action \
        is RiskAction.HEAL_DELTA  # exactly at the timeout is not yet "beyond"


def test_safe_delta_and_dust_do_not_trigger():
    assert action(delta=DeltaState(D(100), D(98))).action is RiskAction.CONTINUE
    assert action(delta=DeltaState(D(0), D("0.1")), delta_dust_usd=D(5)).action is RiskAction.CONTINUE


# ---- failures and stale data -----------------------------------------------------------------

def test_unreachable_venue_or_unknown_state_is_degraded_not_assumed():
    assert action(venues_reachable={"long": False, "short": True}).action is RiskAction.DEGRADED
    assert action(unresolved_orders=True).action is RiskAction.DEGRADED
    assert action(long_eq=None).action is RiskAction.DEGRADED  # equity unreadable: never assume it is fine


def test_stale_market_data_pauses_slices():
    d = action(data_age_ms={"long": P.max_market_data_age_ms + 1, "short": 10})
    assert d.action is RiskAction.PAUSE_SLICES
    assert action(data_age_ms={"long": P.max_market_data_age_ms, "short": 10}).action is RiskAction.CONTINUE


def test_failure_outranks_controlled_exit_per_section_37():
    d = action(long_eq=200, venues_reachable={"long": False, "short": True})
    assert d.action is RiskAction.DEGRADED and d.priority == 4
    assert "equity_at_or_below_controlled_ratio" in d.reasons


def test_emergency_outranks_degraded():
    d = action(long_eq=50, venues_reachable={"long": True, "short": False})
    assert d.action is RiskAction.EMERGENCY_EXIT


def test_normal_exit_is_lowest_priority():
    assert action(normal_exit_signal=True).action is RiskAction.NORMAL_EXIT
    assert action(normal_exit_signal=True, long_eq=250).action is RiskAction.CONTROLLED_EXIT


def test_zero_baseline_is_not_divided():
    d = evaluate(RiskInputs(now=T0, baseline_long_equity=D(0), baseline_short_equity=D(1000),
                            long_equity=D(10), short_equity=D(1000)), P)
    assert d.long_equity_ratio is None  # invalid baseline is never turned into a ratio


# ---- normal exit policy ----------------------------------------------------------------------

def _feed(m, values, *, every=timedelta(minutes=1), start=T0):
    """One reading per step; returns the first signal and the minute it came at."""
    for i, v in enumerate(values):
        sig = m.update(start + every * i, T0, D(v))
        if sig is not None:
            return sig, i
    return None, None


def test_edge_decay_needs_a_full_window_of_readings():
    m = EdgeDecayMonitor(P)
    confirm = P.normal_exit_confirm_minutes
    sig, _ = _feed(m, ["0"] * (confirm - 10))  # at the floor, but not yet a full window of evidence
    assert sig is None
    sig, at = _feed(m, ["0"] * 30, start=T0 + timedelta(minutes=confirm - 10))
    assert sig is not None and sig.reason == "edge_decayed" and at <= 10


def test_edge_decay_holds_while_the_average_stays_positive():
    # Brief dips below the floor do not end a trade whose readings average above it.
    m = EdgeDecayMonitor(P)
    sig, _ = _feed(m, ["0.0002", "0.0002", "-0.0001"] * 100)
    assert sig is None
    assert m.average() > 0


def test_flickering_readings_cannot_hide_a_negative_average():
    # Live arb0058 (IOST long OKX / short Bybit, 25 Oct to 1 Nov): the pair's net reading swung around zero, so under the
    # old rule (every reading at or below the floor for the whole window) a single positive reading restarted the hour
    # and the trade paid net funding for six days without an exit.
    m = EdgeDecayMonitor(P)
    sig, at = _feed(m, ["-0.0010", "0.0001", "-0.0001", "0.0002", "0.0002", "-0.0001"] * 40)
    assert sig is not None and sig.reason == "edge_decayed"
    assert at <= P.normal_exit_confirm_minutes + 1


def test_edge_window_survives_a_snapshot_and_drops_readings_that_aged_out():
    m = EdgeDecayMonitor(P)
    _feed(m, ["0"] * 40)
    saved = m.snapshot()
    again = EdgeDecayMonitor(P)
    again.restore(saved)
    assert again.average() == 0
    # Two hours later every saved reading is outside the window: one new reading alone never decides.
    later = T0 + timedelta(hours=3)
    assert again.update(later, T0, D("-0.001")) is None
    assert not again.window.covered(later)


def test_edge_window_weights_each_minute_equally_regardless_of_sampling_cadence():
    m = EdgeDecayMonitor(P)
    # Minute 0 (e.g. during ENTERING, polled every 5 s): 12 readings of -0.0010.
    for sec in range(0, 60, 5):
        m.update(T0 + timedelta(seconds=sec), T0, D("-0.0010"))
    # Minutes 1..59 (HEDGED_OPEN, polled every 15 s): 4 readings per minute of +0.0002.
    for minute in range(1, 60):
        for sec in (0, 15, 30, 45):
            m.update(T0 + timedelta(minutes=minute, seconds=sec), T0, D("0.0002"))
    # Per-minute average weights 1 minute at -0.0010 against 59 minutes at +0.0002 -> positive (+0.00018).
    avg = m.average()
    assert avg is not None and avg > 0
    assert not m.window.decayed(T0 + timedelta(minutes=59, seconds=45))


def test_max_hold_forces_exit_even_with_good_edge():
    m = EdgeDecayMonitor(P)
    sig = m.update(T0 + timedelta(hours=P.max_hold_hours), T0, D("0.001"))
    assert sig is not None and sig.reason == "max_hold_reached"
    assert m.update(T0 + timedelta(hours=P.max_hold_hours - 1), T0, D("0.001")) is None


def test_unknown_policy_fails_closed():
    params = P.model_copy(update={"normal_exit_policy": "hold_forever"})
    with pytest.raises(UnknownExitPolicy):
        EdgeDecayMonitor(params)


# ---- kill switch -----------------------------------------------------------------------------

def test_kill_switch_states_and_audit():
    log = []
    ks = KillSwitch(ManualClock(T0), audit=lambda k, d: log.append((k, d)))
    assert ks.entries_allowed
    ks.pause("alice", "maintenance")
    assert not ks.entries_allowed and not ks.emergency_flatten
    ks.resume("alice", "done")
    assert ks.entries_allowed
    ks.flatten("bob", "venue incident")
    assert ks.emergency_flatten and not ks.entries_allowed
    with pytest.raises(RuntimeError):
        ks.resume("bob", "oops")  # a latched flatten cannot be quietly undone by resume
    ks.clear_flatten("bob", "all clear")
    ks.resume("bob", "back")
    assert ks.entries_allowed
    assert [e["action"] for e in ks.history] == ["PAUSE_NEW_ENTRIES", "RESUME_ENTRIES", "EMERGENCY_FLATTEN",
                                                 "CLEAR_EMERGENCY_FLATTEN", "RESUME_ENTRIES"]
    assert len(log) == 5 and all(d["actor"] and d["reason"] for _, d in log)


def test_moderate_imbalance_yields_to_an_equity_exit_but_outranks_normal_exit():
    bad = DeltaState(D(100), D(40))
    assert action(delta=bad, long_eq=250).action is RiskAction.CONTROLLED_EXIT  # the exit repairs delta itself
    assert action(delta=bad, normal_exit_signal=True).action is RiskAction.HEAL_DELTA  # repair before a normal exit


# ---- fast edge decay and settlement grace ----------------------------------------------------

def test_edge_window_retention_covered_for_and_mean_for():
    from app.risk.exit_policy import EdgeWindow
    w = EdgeWindow(timedelta(minutes=30), D(0), retention=timedelta(minutes=60))
    for i in range(60):
        # Minutes 0..43 strongly positive, minutes 44..59 negative (with uneven sampling cadence).
        # At now=T0+59m30s, 15m window starts at _minute(now-15m)=T0+44m, covering minutes 44..59.
        val = D("0.0010") if i < 44 else D("-0.0005")
        repeats = 4 if i >= 44 else 1
        for k in range(repeats):
            w.add(T0 + timedelta(minutes=i, seconds=k * 10), val)
    now = T0 + timedelta(minutes=59, seconds=30)
    assert w.covered_for(now, timedelta(minutes=60))
    assert w.covered_for(now, timedelta(minutes=15))
    assert w.mean_for(now, timedelta(minutes=15)) == D("-0.0005")
    # 30m window (minutes 29..59 -> 15 positive + 16 negative minutes) stays positive -> not decayed.
    assert w.mean_for(now, timedelta(minutes=30)) > 0
    assert not w.decayed(now)
    # After snapshot/restore, sub-window queries remain intact.
    restored = EdgeWindow(timedelta(minutes=30), D(0), retention=timedelta(minutes=60))
    restored.restore(w.snapshot())
    assert restored.covered_for(now, timedelta(minutes=15))
    assert restored.mean_for(now, timedelta(minutes=15)) == D("-0.0005")


def test_fast_edge_decay_fires_before_normal_window_and_is_never_deferred():
    params = TradingSettings(
        _env_file=None,
        normal_exit_confirm_minutes=60,
        normal_exit_edge_floor_bps_per_hour=D(0),
        fast_exit_edge_floor_bps_per_hour=D("-2"),  # -0.0002/h
        fast_exit_confirm_minutes=15,
        exit_settlement_grace_minutes=10,
    ).resolve()
    m = EdgeDecayMonitor(params)
    # 10 minutes of severe negative funding: not yet covered for 15m fast window.
    for i in range(10):
        assert m.update(T0 + timedelta(minutes=i), T0, D("-0.0005")) is None
    # Moderate negative funding (-0.0001/h > -0.0002/h fast floor) does not trigger fast exit.
    m_mod = EdgeDecayMonitor(params)
    for i in range(20):
        assert m_mod.update(T0 + timedelta(minutes=i), T0, D("-0.0001")) is None
    # Severe negative funding (-0.0005/h <= -0.0002/h) triggers fast exit even with positive settlement 2m away!
    sig = None
    for i in range(10, 20):
        now = T0 + timedelta(minutes=i)
        sig = m.update(now, T0, D("-0.0005"), next_positive_settlement_at=now + timedelta(minutes=2))
        if sig is not None:
            break
    assert sig is not None and sig.reason == "edge_decayed_fast"


def test_normal_edge_decay_settlement_grace_deferral_and_boundaries():
    params = TradingSettings(
        _env_file=None,
        normal_exit_confirm_minutes=60,
        normal_exit_edge_floor_bps_per_hour=D(0),
        exit_settlement_grace_minutes=10,
    ).resolve()
    m = EdgeDecayMonitor(params)
    # Build 54 minutes of zero edge (slack is 5m on a 60m window, so minute 55 is the first covered minute).
    for i in range(54):
        assert m.update(T0 + timedelta(minutes=i), T0, D(0)) is None
    t60 = T0 + timedelta(minutes=60)
    # Minutes 54..59: deferred whenever an imminent positive settlement is within 10m.
    for i in range(54, 60):
        t = T0 + timedelta(minutes=i)
        assert m.update(t, T0, D(0), next_positive_settlement_at=t + timedelta(minutes=5)) is None
    # Positive settlement strictly inside (now, now + 10m] -> deferred.
    assert m.update(t60, T0, D(0), next_positive_settlement_at=t60 + timedelta(minutes=5)) is None
    # Exact upper boundary (now + 10m) -> deferred.
    assert m.update(t60, T0, D(0), next_positive_settlement_at=t60 + timedelta(minutes=10)) is None
    # Beyond grace window (now + 10m + 1s) -> NOT deferred.
    sig = m.update(t60, T0, D(0), next_positive_settlement_at=t60 + timedelta(minutes=10, seconds=1))
    assert sig is not None and sig.reason == "edge_decayed"
    # None (no positive settlement) -> NOT deferred.
    sig = m.update(t60, T0, D(0), next_positive_settlement_at=None)
    assert sig is not None and sig.reason == "edge_decayed"
    # Settlement at or before now (already passed) -> NOT deferred.
    sig = m.update(t60, T0, D(0), next_positive_settlement_at=t60)
    assert sig is not None and sig.reason == "edge_decayed"
    sig = m.update(t60 + timedelta(seconds=1), T0, D(0), next_positive_settlement_at=t60)
    assert sig is not None and sig.reason == "edge_decayed"


def test_max_hold_is_never_deferred_by_settlement_grace():
    params = TradingSettings(_env_file=None, exit_settlement_grace_minutes=15).resolve()
    m = EdgeDecayMonitor(params)
    now = T0 + timedelta(hours=params.max_hold_hours)
    sig = m.update(now, T0, D("0.001"), next_positive_settlement_at=now + timedelta(minutes=1))
    assert sig is not None and sig.reason == "max_hold_reached"
