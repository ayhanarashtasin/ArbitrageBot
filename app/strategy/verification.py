"""Direct venue verification and the deterministic entry decision (project.md sections 15, 18-22, 43).

The decision is assembled from independent checks. Each check records what was measured and the
limit it was compared with, so a trade can always be explained afterwards (section 43).
No AI and no Zero Delta signal can approve an entry on its own: every check here reads direct venue
data, and a disagreement with Zero Delta blocks the trade (ZERO_DELTA_EXCHANGE_MISMATCH).
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from app.core.trading_config import ResolvedParams
from app.domain.market import FundingInfo, InstrumentMeta, OrderBook, Side, utcnow
from app.market_data.volatility import VolScore, entry_allowed
from app.execution.twap import TwapPlan, make_lot_entry_plan
from app.strategy.economics import (
    CashflowForecast,
    forecast_cashflows,
    historical_positive_run_hours,
    supported_horizon_hours,
)
from app.strategy.executable import (
    VwapResult,
    leg_price_gap_pct,
    common_lot,
    depth_notional,
    equal_quantity,
    entry_spread,
    spread_rule,
    vwap_for_notional,
    vwap_for_quantity,
)
from app.strategy.pairs import PairAnalytics

D = Decimal


class Outcome(StrEnum):
    ENTER = "ENTER"
    WAIT = "WAIT"  # temporary: try again (volatility, stale data)
    REJECT = "REJECT"
    MISMATCH = "EXCHANGE_MISMATCH"


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    value: str  # what was measured
    limit: str  # what it was compared with
    # "reject", "wait" or "mismatch": the outcome if this check fails. "info" is shown but never blocks.
    blocking: str = "reject"


@dataclass
class Decision:
    outcome: Outcome
    checks: list[Check] = field(default_factory=list)
    metrics: dict[str, str] = field(default_factory=dict)

    @property
    def reasons(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]


@dataclass(frozen=True)
class LegData:
    """Everything read directly from one venue for one leg."""

    meta: InstrumentMeta
    funding: FundingInfo
    book: OrderBook
    taker_fee: Decimal  # fraction
    fee_verified: bool
    settled_rate_per_hour: Decimal | None = None  # the venue's LAST SETTLED rate (fraction / h); None = not read
    settled_history: tuple[tuple[datetime, Decimal], ...] = ()  # fractions per settlement, with actual times
    predicted_history: tuple[FundingInfo, ...] = ()  # previously observed direct estimates, never settlements
    maker_fee: Decimal | None = None  # fraction; None falls back to taker_fee in maker forecasts


def _fmt(x: Decimal | None, places: int = 8) -> str:
    return "n/a" if x is None else f"{x:.{places}f}"


def zero_delta_mismatch(
    pair: PairAnalytics, long_funding: FundingInfo, short_funding: FundingInfo, tolerance_per_hour: Decimal,
    settled: tuple[Decimal | None, Decimal | None] = (None, None),
    histories: tuple[tuple, tuple] = ((), ()),
    predictions: tuple[tuple[FundingInfo, ...], tuple[FundingInfo, ...]] = ((), ()),
) -> list[Check]:
    """Compare Zero Delta's current funding (percent per interval) with the venue's own (fraction).

    The Dash source shows the LAST SETTLED rate (live 2026-09-30: Binance ONEUSDT, Zero Delta -0.034797 %/h against the
    10:00 settlement -0.034536 %/h), while the venues' current rate is the running estimate for the NEXT settlement
    (-0.023171 %/h at the same moment). Comparing only with the estimate flagged every coin with fast-moving funding,
    i.e. the best opportunities, as a mismatch. The rate therefore agrees when it matches EITHER the venue's estimate
    OR its last settled rate. PostgreSQL retains its explicit funding kind and source timestamp: a changed later
    estimate waits for comparable evidence, and a final settlement never stands in for a historical prediction.
    """
    checks: list[Check] = []
    for label, leg, direct, last, history, estimates in (
        ("long", pair.long_leg, long_funding, settled[0], histories[0], predictions[0]),
        ("short", pair.short_leg, short_funding, settled[1], histories[1], predictions[1])):
        interval_ok = leg.funding_interval_hours == direct.interval_hours
        checks.append(Check(
            f"{label}_funding_interval_matches", interval_ok,
            f"zerodelta={leg.funding_interval_hours}h direct={direct.interval_hours}h", "equal", "mismatch"))
        zd_per_hour = leg.current_funding_per_hour / 100  # percent -> fraction
        if leg.source == "postgres":
            reference = None
            reference_at = None
            reference_kind = "unavailable"
            comparable = True
            if leg.funding_kind == "settled" and leg.funding_as_of:
                matching = [(t, r) for t, r in history if t <= leg.funding_as_of + timedelta(seconds=5)
                            and leg.funding_as_of - t < timedelta(hours=float(leg.funding_interval_hours))]
                if matching:
                    reference_at, rate = max(matching, key=lambda p: p[0])
                    reference = rate / leg.funding_interval_hours
                    reference_kind = "settled"
            elif leg.funding_kind == "predicted" and leg.funding_as_of:
                def same_period(info, leg=leg):
                    end = info.next_funding_time
                    if end is None or info.interval_hours != leg.funding_interval_hours:
                        return False
                    return (leg.next_funding_time is None or end == leg.next_funding_time) and (
                        end - timedelta(hours=float(info.interval_hours)) <= leg.funding_as_of < end)

                matching = [info for info in estimates if info.is_predicted and same_period(info)
                    and abs(((info.source_time or info.received_at) - leg.funding_as_of).total_seconds()) <= 60]
                if matching:
                    info = min(matching, key=lambda i: abs(((i.source_time or i.received_at) - leg.funding_as_of).total_seconds()))
                    reference, reference_at = info.rate_per_hour, info.source_time or info.received_at
                    reference_kind = "recorded_estimate"
                elif same_period(direct):
                    reference, reference_at = direct.rate_per_hour, direct.source_time or direct.received_at
                    comparable = abs((reference_at - leg.funding_as_of).total_seconds()) <= 60
                    reference_kind = "current_estimate" if comparable else "later_estimate"
                else:
                    # A predicted snapshot taken immediately before settlement (e.g. HH:59:xx right before HH+1:00:00)
                    # can be verified against that period's finalized settlement once the clock rolls over.
                    # Settlements hours later still cannot validate an earlier running estimate.
                    near_end = [
                        (t, r) for t, r in history
                        if (leg.next_funding_time is None
                            or abs((t - leg.next_funding_time).total_seconds()) <= 5)
                        and timedelta(seconds=-5) <= t - leg.funding_as_of <= timedelta(minutes=2)
                    ]
                    if near_end:
                        reference_at, rate = min(near_end, key=lambda p: abs((p[0] - leg.funding_as_of).total_seconds()))
                        reference = rate / leg.funding_interval_hours
                        reference_kind = "settled_at_period_end"
                        # Final-minute premium drift is not a hard mismatch; wait if it exceeds tolerance.
                        comparable = False
                # A final settled payment is not the historical running estimate. Missing comparable evidence waits.
            checks.append(Check(f"{label}_funding_reference_available", reference is not None,
                f"kind={leg.funding_kind} as_of={leg.funding_as_of} next={leg.next_funding_time}",
                "same settlement/estimate period", "wait"))
            diff = None if reference is None else abs(zd_per_hour - reference)
            checks.append(Check(f"{label}_funding_rate_matches", diff is not None and diff <= tolerance_per_hour,
                f"zd={_fmt(zd_per_hour)} direct={_fmt(reference)} difference={_fmt(diff)} per hour; "
                f"reference={reference_kind} at={reference_at}; source={leg.funding_as_of}; "
                f"next={leg.next_funding_time or direct.next_funding_time}", f"<= {tolerance_per_hour}",
                "wait" if reference is None or not comparable else "mismatch"))
            continue
        diff = abs(zd_per_hour - direct.rate_per_hour)
        diff_settled = None if last is None else abs(zd_per_hour - last)
        best = diff if diff_settled is None else min(diff, diff_settled)
        checks.append(Check(
            f"{label}_funding_rate_matches", best <= tolerance_per_hour,
            f"|zd-estimate|={_fmt(diff)} |zd-settled|={_fmt(diff_settled)} per hour", f"<= {tolerance_per_hour}",
            "mismatch"))
    return checks


def entry_economics(
    pair: PairAnalytics, long: LegData, short: LegData, params: ResolvedParams, *, now: datetime,
    entries: tuple[tuple[datetime, Decimal], ...] | None = None, exit_start: datetime | None = None,
    instant_entry: bool = False,
) -> tuple[CashflowForecast, dict[str, str]]:
    """Shared admission/incremental-slice estimate. Never extend the original deadline after a wait."""
    exec_mode = params.paper_execution_mode if (params.run_mode == "paper" and not instant_entry) else "taker"
    horizon = supported_horizon_hours(
        pair.stats, params.expected_hold_hours, params.max_hold_hours,
        estimator=params.horizon_estimator, bridge_max_gap_hours=params.horizon_bridge_max_gap_hours,
    )
    net_h = short.funding.rate_per_hour - long.funding.rate_per_hour
    conservative = min(net_h, pair.stats.mean / 100, pair.stats.median / 100) if pair.stats else net_h
    metrics = {"forecast_model": "settlement_twap_v1", "expected_hold_hours": str(params.expected_hold_hours),
               "conservative_net_funding_per_hour": str(conservative),
               "execution_mode": exec_mode, "horizon_estimator": params.horizon_estimator,
               "income_assumption": "estimated venue settlement cashflows on scheduled equal-base TWAP exposure; "
                                     "historical positive-run horizon cap; future rates, intervals and exit books may change"}
    if instant_entry:
        metrics.update(forecast_model="settlement_instant_paper_v1",
                        income_assumption="estimated venue settlement cashflows after immediate paired paper entry; "
                                          "future rates, intervals and exit books may change")
    elif exec_mode != "taker":
        metrics["forecast_model"] = "settlement_twap_maker_fallback_v1"
        metrics["income_assumption"] += "; costs budget for taker fallback on the quoted books"
    if horizon is None:
        return CashflowForecast(False, "funding_persistence_unavailable"), metrics
    historical_run = historical_positive_run_hours(
        pair.stats, estimator=params.horizon_estimator, bridge_max_gap_hours=params.horizon_bridge_max_gap_hours,
    )
    if historical_run is None:
        historical_run = D(max(0, pair.stats.longest_positive_edge_streak - 1))
    exit_start = exit_start or now + timedelta(seconds=float(horizon * 3600))
    metrics.update(forecast_horizon_hours=str(max(D(0), D(str((exit_start - now).total_seconds())) / 3600)),
                   forecast_exit_start=exit_start.isoformat(),
                   historical_positive_run_hours=str(historical_run),
                   forecast_horizon_cap_hours=str(horizon),
                   long_taker_fee=str(long.taker_fee), short_taker_fee=str(short.taker_fee),
                   fees_verified=str(long.fee_verified and short.fee_verified))
    if long.maker_fee is not None:
        metrics["long_maker_fee"] = str(long.maker_fee)
    if short.maker_fee is not None:
        metrics["short_maker_fee"] = str(short.maker_fee)
    if entries is None:
        ref = max(p for p in (long.book.best_bid, long.book.best_ask, short.book.best_bid, short.book.best_ask) if p)
        try:
            plan = make_lot_entry_plan(params.target_notional_per_leg_usd, params.twap_max_child_notional_usd,
                params.twap_entry_duration_minutes, now,
                lot=common_lot(long.meta.qty_step, short.meta.qty_step), price=ref)
        except ValueError:
            return CashflowForecast(False, "equal_quantity_plan_unavailable"), metrics
        entries = tuple((plan.due_time(i), plan.qty_for(i)) for i in range(plan.slices))
    forecast = forecast_cashflows(now=now, entries=entries, exit_start=exit_start,
        exit_minutes=params.normal_exit_duration_minutes, child_cap=params.twap_max_child_notional_usd,
        long_book=long.book, short_book=short.book, long_funding=long.funding, short_funding=short.funding,
        long_fee=long.taker_fee, short_fee=short.taker_fee, conservative_edge_per_hour=conservative,
        instant_entry=instant_entry, long_maker_fee=long.maker_fee, short_maker_fee=short.maker_fee,
        execution_mode=exec_mode, maker_adverse_selection_bps=params.paper_maker_adverse_selection_bps)
    metrics.update(forecast_status="available" if forecast.available else "unavailable", forecast_reason=forecast.reason)
    if not forecast.available:
        return forecast, metrics
    metrics.update({
        "expected_net_edge_bps": str(forecast.net_bps),
        "expected_funding_income_bps": str(forecast.bps(forecast.funding)),
        "round_trip_cost_bps": str(forecast.bps(forecast.costs)),
        "entry_fees_bps": str(forecast.bps(forecast.entry_fees)),
        "exit_fees_bps": str(forecast.bps(forecast.exit_fees)),
        "adverse_spread_bps": str(forecast.bps(forecast.adverse_basis)),
        "entry_slippage_bps": str(forecast.bps(forecast.entry_friction)),
        "exit_slippage_estimate_bps": str(forecast.bps(forecast.exit_friction)),
        "breakeven_hours": str(forecast.bps(forecast.costs) / (conservative * D(10_000)))
            if conservative > 0 else "unreachable",
        "settlement_breakeven_hours": str(forecast.settlement_breakeven_hours)
            if forecast.settlement_breakeven_hours is not None else "unreachable",
        "forecast_notional_usd": str(forecast.notional),
        "forecast_net_usd": str(forecast.net), "forecast_funding_usd": str(forecast.funding),
        "forecast_equivalent_position_hours": str(forecast.equivalent_hours),
        "forecast_equivalent_target_hours": str(forecast.equivalent_hours * forecast.notional
                                                 / params.target_notional_per_leg_usd),
        "forecast_settlement_count": str(len(forecast.events)),
        "forecast_long_funding_usd": str(sum((e["payment"] for e in forecast.events if e["leg"] == "long"), D(0))),
        "forecast_short_funding_usd": str(sum((e["payment"] for e in forecast.events if e["leg"] == "short"), D(0))),
        "forecast_entry_schedule": json.dumps([(t.isoformat(), str(q)) for t, q in entries]),
        "forecast_quotes": json.dumps({k: str(v) for k, v in forecast.quotes.items()}),
        "long_direct_rate_per_interval": str(long.funding.funding_rate),
        "short_direct_rate_per_interval": str(short.funding.funding_rate),
        "long_next_funding_time": long.funding.next_funding_time.isoformat(),
        "short_next_funding_time": short.funding.next_funding_time.isoformat(),
        "long_funding_interval_hours": str(long.funding.interval_hours),
        "short_funding_interval_hours": str(short.funding.interval_hours),
    })
    return forecast, metrics


def evaluate_entry(
    pair: PairAnalytics,
    long: LegData,
    short: LegData,
    vol: VolScore | None,
    params: ResolvedParams,
    *,
    child_notional: Decimal | None = None,
    now: datetime | None = None,
    zero_delta_age_seconds: float | None = None,
    earnings_block: str | None = None,
    instant_plan: TwapPlan | None = None,
) -> Decision:
    """Run every gate for opening `pair` and return one auditable Decision."""
    now = now or utcnow()
    child = min(child_notional or params.twap_max_child_notional_usd, params.twap_max_child_notional_usd)
    checks: list[Check] = []
    metrics: dict[str, str] = {}

    def add(name, passed, value, limit, blocking="reject"):
        checks.append(Check(name, bool(passed), str(value), str(limit), blocking))

    # 0. Stocks: no entry within the earnings blackout (task spec). Crypto has no such condition.
    add("earnings_blackout", earnings_block is None, earnings_block or "clear", "no earnings within the window")

    # 0b. Zero Delta freshness and provider/direct agreement
    if zero_delta_age_seconds is not None:
        add("zero_delta_data_fresh", zero_delta_age_seconds <= params.zero_delta_max_age_seconds,
            f"{zero_delta_age_seconds:.0f}s", f"<= {params.zero_delta_max_age_seconds}s", "wait")
    checks += zero_delta_mismatch(pair, long.funding, short.funding, params.zero_delta_mismatch_tolerance_per_hour,
                                    (long.settled_rate_per_hour, short.settled_rate_per_hour),
                                    (long.settled_history, short.settled_history),
                                    (long.predicted_history, short.predicted_history))

    # 1. Tradability and metadata
    for label, leg in (("long", long), ("short", short)):
        add(f"{label}_tradable", leg.meta.is_tradable, leg.meta.is_tradable, "True")
        add(f"{label}_linear_perpetual", leg.meta.is_linear and leg.meta.is_perpetual,
            f"linear={leg.meta.is_linear} perpetual={leg.meta.is_perpetual}", "both True")
        add(f"{label}_child_meets_min_notional",
            leg.meta.min_notional is None or child >= leg.meta.min_notional,
            child, f">= {leg.meta.min_notional}")

    # 2. Fresh books (never trade from stale data)
    for label, leg in (("long", long), ("short", short)):
        age = leg.book.age_ms(now)
        add(f"{label}_book_fresh", age <= params.max_market_data_age_ms,
            f"{age:.0f}ms", f"<= {params.max_market_data_age_ms}ms", "wait")

    # 2b. Both legs must be the SAME underlying: a ticker shared by two assets is not a hedge
    gap = leg_price_gap_pct(long.book, short.book)
    add("legs_track_same_underlying", gap is not None and gap <= params.max_leg_price_gap_pct,
        "n/a" if gap is None else f"{gap:.3f}%", f"<= {params.max_leg_price_gap_pct}%")

    if instant_plan is None:
        # 3. Executable VWAP for one child slice: long buys asks, short sells bids
        lv: VwapResult = vwap_for_notional(long.book, Side.BUY, child)
        sv: VwapResult = vwap_for_notional(short.book, Side.SELL, child)
        add("long_book_depth_sufficient", lv.sufficient_depth, f"{lv.filled_notional}", f">= {child}")
        add("short_book_depth_sufficient", sv.sufficient_depth, f"{sv.filled_notional}", f">= {child}")
        for label, leg, res, side in (("long", long, lv, Side.BUY), ("short", short, sv, Side.SELL)):
            depth = depth_notional(leg.book, side, 20)
            need = child * params.min_required_book_depth_multiplier
            add(f"{label}_depth_multiplier", depth >= need, f"{depth:.2f}", f">= {need}")
            if res.slippage_bps is not None:
                add(f"{label}_slippage", res.slippage_bps <= params.max_allowed_slippage_bps,
                    f"{res.slippage_bps:.3f}bps", f"<= {params.max_allowed_slippage_bps}bps")
        lp, sp = lv.vwap, sv.vwap
        if lp is None or sp is None:
            return Decision(Outcome.REJECT, checks, metrics)
        long_slippage, short_slippage = lv.slippage_bps, sv.slippage_bps

        # 3b. Both legs must be able to hold the SAME quantity within the child cap.
        lot = common_lot(long.meta.qty_step, short.meta.qty_step)
        q = equal_quantity(child, lp, sp, lot)
        slice_q = q
        fits = (q > 0 and q >= long.meta.min_qty and q >= short.meta.min_qty
                and (long.meta.min_notional is None or q * lp >= long.meta.min_notional)
                and (short.meta.min_notional is None or q * sp >= short.meta.min_notional))
        add("legs_can_be_sized_equally", fits, f"{q} per slice (lot {lot})",
            f"> 0, >= both venues' minimums, <= ${child} on each leg")
    else:
        # The immediate paper planner already checked venue minimums, shared depth, slippage and child caps.
        qty = sum(instant_plan.slice_qty, D(0))
        slice_q = max(instant_plan.slice_qty, default=D(0))
        lp = vwap_for_quantity(long.book, Side.BUY, qty)
        sp = vwap_for_quantity(short.book, Side.SELL, qty)
        add("instant_entry_depth", lp is not None and sp is not None, qty, "full paired quantity available")
        if lp is None or sp is None:
            return Decision(Outcome.REJECT, checks, metrics)
        long_slippage = (lp / long.book.best_ask - 1) * 10_000
        short_slippage = (1 - sp / short.book.best_bid) * 10_000

    # 4. Spread rule (LOCKED): positive current edge, with up to 8 h of the 7-day median covering the spread
    spread, neg_cost = entry_spread(lp, sp)
    horizon_h = D(params.funding_screening_horizon_minutes) / 60
    long_h, short_h = long.funding.rate_per_hour, short.funding.rate_per_hour
    net_h = short_h - long_h
    median_net_h = pair.stats.median / 100 if pair.stats else None  # Zero Delta statistics are percent per hour
    passes, expected_median_funding = spread_rule(neg_cost, net_h, median_net_h, horizon_h)
    add("net_funding_positive_now", net_h > 0, _fmt(net_h), "> 0")
    add("median_funding_positive", median_net_h is not None and median_net_h > 0,
        _fmt(median_net_h), "> 0 (7-day median)")
    add("negative_spread_within_8h_median_funding", passes, f"cost={_fmt(neg_cost)}",
        f"<= {_fmt(expected_median_funding)} (8 h of 7-day median)")

    # 4b. Optional entry quality, microstructure and settlement-window gates (all no-ops at default config)
    if params.min_positive_edge_ratio is not None:
        ratio = pair.stats.positive_edge_ratio if pair.stats else None
        add("positive_edge_ratio", ratio is not None and ratio >= params.min_positive_edge_ratio,
            _fmt(ratio, 4), f">= {params.min_positive_edge_ratio}")
    if params.min_median_7d_apr_pct is not None:
        med_apr = pair.stats.median * D(8760) if pair.stats else None
        add("median_7d_apr_min", med_apr is not None and med_apr >= params.min_median_7d_apr_pct,
            "n/a" if med_apr is None else f"{med_apr:.2f}%", f">= {params.min_median_7d_apr_pct}%")
    if params.require_same_funding_interval:
        add("funding_intervals_match", long.funding.interval_hours == short.funding.interval_hours,
            f"long={long.funding.interval_hours}h short={short.funding.interval_hours}h", "equal")

    rt_crossing_spread_bps: Decimal | None = None
    entry_mid_basis_bps: Decimal | None = None
    if (long.book.best_bid is not None and long.book.best_ask is not None
            and short.book.best_bid is not None and short.book.best_ask is not None):
        lm = (long.book.best_bid + long.book.best_ask) / 2
        sm = (short.book.best_bid + short.book.best_ask) / 2
        if lm > 0 and sm > 0:
            entry_mid_basis_bps = (sm - lm) / ((lm + sm) / 2) * D(10_000)
            metrics["entry_mid_basis_bps"] = _fmt(entry_mid_basis_bps, 4)
            if slice_q > 0:
                lb_1 = vwap_for_quantity(long.book, Side.BUY, slice_q)
                ls_1 = vwap_for_quantity(long.book, Side.SELL, slice_q)
                sb_1 = vwap_for_quantity(short.book, Side.BUY, slice_q)
                ss_1 = vwap_for_quantity(short.book, Side.SELL, slice_q)
            else:
                lb_1 = lp
                ls_1 = vwap_for_notional(long.book, Side.SELL, child).vwap
                sb_1 = vwap_for_notional(short.book, Side.BUY, child).vwap
                ss_1 = sp
            if lb_1 is not None and ls_1 is not None and sb_1 is not None and ss_1 is not None:
                rt_crossing_spread_bps = ((lb_1 - ls_1) / lm + (sb_1 - ss_1) / sm) * D(10_000)
                metrics["rt_crossing_spread_bps"] = _fmt(rt_crossing_spread_bps, 4)
    if params.max_round_trip_crossing_spread_bps is not None:
        add("round_trip_crossing_spread",
            rt_crossing_spread_bps is not None
            and rt_crossing_spread_bps <= params.max_round_trip_crossing_spread_bps,
            "n/a" if rt_crossing_spread_bps is None else f"{rt_crossing_spread_bps:.3f}bps",
            f"<= {params.max_round_trip_crossing_spread_bps}bps")
    if params.min_entry_mid_basis_bps is not None:
        add("entry_mid_basis",
            entry_mid_basis_bps is not None and entry_mid_basis_bps >= params.min_entry_mid_basis_bps,
            "n/a" if entry_mid_basis_bps is None else f"{entry_mid_basis_bps:.3f}bps",
            f">= {params.min_entry_mid_basis_bps}bps")

    if params.entry_settlement_buffer_minutes > 0 or params.entry_max_hours_to_first_settlement is not None:
        window_ok = True
        window_val_parts: list[str] = []
        window_lim_parts: list[str] = []
        if params.entry_settlement_buffer_minutes > 0:
            buf = timedelta(minutes=params.entry_settlement_buffer_minutes)
            window_lim_parts.append(f"> {params.entry_settlement_buffer_minutes}m buffer")
            times = (long.funding.next_funding_time, short.funding.next_funding_time)
            if any(t is None for t in times):
                window_ok = False
                window_val_parts.append("next_funding_time unavailable")
            else:
                rems = [t - now for t in times]
                near = [r for r in rems if timedelta(0) < r <= buf]
                if near:
                    window_ok = False
                    min_m = min(near).total_seconds() / 60
                    window_val_parts.append(f"settlement in {min_m:.1f}m")
                else:
                    min_m = min(r.total_seconds() / 60 for r in rems)
                    window_val_parts.append(f"nearest settlement in {min_m:.1f}m")
        if params.entry_max_hours_to_first_settlement is not None:
            receiving = []
            if short.funding.funding_rate > 0:
                receiving.append(short.funding)
            if long.funding.funding_rate < 0:
                receiving.append(long.funding)
            if not receiving:
                receiving = [long.funding, short.funding]
            valid_rec = [f for f in receiving if f.next_funding_time is not None and f.next_funding_time > now]
            if not valid_rec:
                window_ok = False
                window_val_parts.append("receiving next_funding_time unavailable")
                window_lim_parts.append(f"<= {params.entry_max_hours_to_first_settlement}h")
            else:
                earliest = min(f.next_funding_time for f in valid_rec)
                min_interval = min(f.interval_hours for f in valid_rec)
                effective_limit = max(params.entry_max_hours_to_first_settlement, min_interval / D(2))
                hours_to_first = D(str((earliest - now).total_seconds())) / D(3600)
                if hours_to_first > effective_limit:
                    window_ok = False
                window_val_parts.append(f"{hours_to_first:.2f}h to first receiving settlement")
                window_lim_parts.append(f"<= {effective_limit}h")
        add("entry_settlement_window", window_ok, "; ".join(window_val_parts), "; ".join(window_lim_parts), "wait")

    # Live orders may only be sized on fees read from the venue's account API (section 20). Paper may assume.
    if params.run_mode == "live":
        add("fees_verified", long.fee_verified and short.fee_verified,
            f"long={long.fee_verified} short={short.fee_verified}", "both True")

    # 5. Only scheduled settlement cashflows can pay costs. No full-size 72-hour annuity is assumed.
    entries = tuple((now, q) for q in instant_plan.slice_qty) if instant_plan is not None else None
    forecast, economics = entry_economics(pair, long, short, params, now=now, entries=entries,
                                        instant_entry=instant_plan is not None)
    metrics.update(economics)
    add("profit_forecast_available", forecast.available, forecast.reason or "available",
        "funding clocks, persistence evidence and executable entry/exit books available", "wait")
    surcharge = (
        params.asymmetric_interval_edge_surcharge_bps
        if long.funding.interval_hours != short.funding.interval_hours
        else D(0)
    )
    required_net_edge_bps = params.min_expected_net_edge_bps + surcharge
    edge_limit = (
        f">= {required_net_edge_bps}bps (base {params.min_expected_net_edge_bps}bps + "
        f"{surcharge}bps asymmetric interval surcharge) and positive estimated net income"
        if surcharge > 0
        else f">= {params.min_expected_net_edge_bps}bps and positive estimated net income"
    )
    add("expected_net_edge", forecast.available and forecast.notional > 0 and forecast.net > 0
        and forecast.net_bps >= required_net_edge_bps,
        f"{forecast.net_bps:.2f}bps" if forecast.available else "unavailable",
        edge_limit,
        "reject" if forecast.available else "wait")

    # 6. Volatility filter (LOCKED, 60): a failure means WAIT, not reject
    if vol is None or not vol.available:
        add("volatility_score_available", False, vol.reason if vol else "not computed", "available", "wait")
    else:
        add("low_vol_score", entry_allowed(vol, params.low_vol_max_percentile),
            f"{vol.low_vol_score:.1f} (rv {vol.underlying_rv_percentile:.1f}, basis {vol.basis_vol_percentile:.1f})",
            f"<= {params.low_vol_max_percentile}", "wait")

    metrics.update({
        "p_long_buy": str(lp), "p_short_sell": str(sp),
        "entry_spread_pct": _fmt(spread * 100), "negative_spread_cost_pct": _fmt(neg_cost * 100),
        "expected_net_funding_8h_median": _fmt(expected_median_funding),
        "median_net_funding_per_hour_7d": _fmt(median_net_h), "net_funding_per_hour": _fmt(net_h),
        "long_taker_fee": str(long.taker_fee), "short_taker_fee": str(short.taker_fee),
        "fees_verified": str(long.fee_verified and short.fee_verified),
        "long_slippage_bps": _fmt(long_slippage, 4), "short_slippage_bps": _fmt(short_slippage, 4),
    })
    if vol and vol.available:
        metrics["low_vol_score"] = f"{vol.low_vol_score:.2f}"

    failed = [c for c in checks if not c.passed and c.blocking != "info"]
    if not failed:
        return Decision(Outcome.ENTER, checks, metrics)
    if any(c.blocking == "mismatch" for c in failed):
        return Decision(Outcome.MISMATCH, checks, metrics)
    if any(c.blocking == "reject" for c in failed):
        return Decision(Outcome.REJECT, checks, metrics)
    return Decision(Outcome.WAIT, checks, metrics)
