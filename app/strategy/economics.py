"""Pure, settlement-aware estimates. These are forecasts, NEVER booked funding or guaranteed income.

Use real next-settlement clocks, equal-base TWAP slices, executable prices on all four sides, and
an explicit end to income. No AI, exchange calls, guessed settlement offsets, or sunk entry fees.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby

from app.domain.market import FundingInfo, OrderBook, Side
from app.execution.twap import make_exit_plan
from app.strategy.analytics import EdgeStats
from app.strategy.executable import vwap_for_quantity

D = Decimal
BPS = D(10_000)
MAX_PROJECTED_SETTLEMENTS = 10_000


_HORIZON_ESTIMATORS = ("strict_median", "gap_tolerant")
_EXECUTION_MODES = ("taker", "hybrid_maker", "maker")


def _weighted_median(weighted: list[tuple[int, Decimal]]) -> Decimal:
    """Exact median of values repeated by their positive integer observation weights."""
    ordered = sorted(weighted, key=lambda item: item[1])
    total = sum(weight for weight, _ in ordered)
    left_idx = (total - 1) // 2
    right_idx = total // 2
    lo = hi = ordered[-1][1]
    seen = 0
    for weight, value in ordered:
        next_seen = seen + weight
        if seen <= left_idx < next_seen:
            lo = value
        if seen <= right_idx < next_seen:
            hi = value
            break
        seen = next_seen
    return (lo + hi) / D(2)


def historical_positive_run_hours(
    stats: EdgeStats | None,
    *,
    estimator: str = "strict_median",
    bridge_max_gap_hours: int = 2,
) -> Decimal | None:
    """Historical positive-run duration (hours, uncapped) for the selected persistence estimator."""
    if estimator not in _HORIZON_ESTIMATORS:
        raise ValueError(f"unsupported horizon estimator: {estimator!r}")
    if bridge_max_gap_hours < 0:
        raise ValueError("bridge_max_gap_hours must be non-negative")
    if stats is None:
        return None
    if estimator == "strict_median":
        duration = stats.median_positive_edge_streak_hours
        if duration is None and stats.positive_edge_ratio == 1:
            duration = D(max(0, stats.longest_positive_edge_streak - 1))
        if duration is None or not duration.is_finite() or duration < 0:
            return None
        return duration

    # gap_tolerant: bridge adjacent positive segments separated by <= bridge_max_gap_hours
    # non-positive or missing hours, counting ONLY positive observations (positive_obs - 1)
    # and weighting each bridged run by its positive observation count.
    segments = stats.positive_run_segments
    if segments is None:
        if stats.positive_edge_ratio == 1 and stats.median_positive_edge_streak_hours is None:
            duration = D(max(0, stats.longest_positive_edge_streak - 1))
            return duration if duration.is_finite() and duration >= 0 else None
        return None
    if not segments:
        return D(0)

    bridged: list[tuple[int, Decimal]] = []
    prev_end: int | None = None
    cur_obs = 0
    for start, end in segments:
        if end < start or (prev_end is not None and start <= prev_end):
            return None
        seg_obs = end - start + 1
        if prev_end is None:
            cur_obs = seg_obs
        elif start - prev_end - 1 <= bridge_max_gap_hours:
            cur_obs += seg_obs
        else:
            bridged.append((cur_obs, D(max(0, cur_obs - 1))))
            cur_obs = seg_obs
        prev_end = end
    bridged.append((cur_obs, D(max(0, cur_obs - 1))))
    return _weighted_median(bridged)


def supported_horizon_hours(
    stats: EdgeStats | None,
    expected: Decimal,
    maximum: int,
    *,
    estimator: str = "strict_median",
    bridge_max_gap_hours: int = 2,
) -> Decimal | None:
    """Cap the discretionary horizon by historical positive-run duration; keep mean ranking unchanged.

    Legacy evidence can support a run only if EVERY observation was positive. Mixed legacy windows
    lack run-duration evidence: fail closed for new profit-gated exposure rather than assume 72 h.
    """
    duration = historical_positive_run_hours(
        stats, estimator=estimator, bridge_max_gap_hours=bridge_max_gap_hours,
    )
    if duration is None or not duration.is_finite() or duration < 0:
        return None
    return min(expected, D(maximum), duration)


@dataclass(frozen=True)
class CashflowForecast:
    available: bool
    reason: str = ""
    notional: Decimal = D(0)  # one leg's reference notional, only for the quantity actually planned
    funding: Decimal = D(0)
    entry_fees: Decimal = D(0)
    exit_fees: Decimal = D(0)
    adverse_basis: Decimal = D(0)
    entry_friction: Decimal = D(0)
    exit_friction: Decimal = D(0)
    equivalent_hours: Decimal = D(0)
    settlement_breakeven_hours: Decimal | None = None
    events: tuple[dict, ...] = field(default_factory=tuple)
    quotes: dict[str, Decimal] = field(default_factory=dict)

    @property
    def costs(self) -> Decimal:
        return self.entry_fees + self.exit_fees + self.adverse_basis + self.entry_friction + self.exit_friction

    @property
    def net(self) -> Decimal:
        return self.funding - self.costs

    def bps(self, amount: Decimal) -> Decimal:
        return amount / self.notional * BPS if self.notional > 0 else D(0)

    @property
    def net_bps(self) -> Decimal:
        return self.bps(self.net)


def forecast_cashflows(
    *, now: datetime, entries: tuple[tuple[datetime, Decimal], ...], exit_start: datetime,
    exit_minutes: int, child_cap: Decimal, long_book: OrderBook, short_book: OrderBook,
    long_funding: FundingInfo, short_funding: FundingInfo, long_fee: Decimal, short_fee: Decimal,
    conservative_edge_per_hour: Decimal, instant_entry: bool = False,
    long_maker_fee: Decimal | None = None, short_maker_fee: Decimal | None = None,
    execution_mode: str = "taker", maker_adverse_selection_bps: Decimal = D(0),
) -> CashflowForecast:
    """Project a NEW incremental hedge, not the entire existing position.

    Settlements happen before same-time entry/reduction orders, matching the engine's cycle ordering.
    Future clocks repeat the venue's currently published interval and rates remain estimates. The
    conservative edge cap raises long-side funding cost only; neither venue's cashflow is improved.
    Basis convergence is not credited. Adverse mid-basis is a separate conservative cost buffer;
    entry/exit bid-ask spreads and depth impact are charged once, against each venue's own mid.
    In passive modes, budget for the most expensive allowed fill path at the quoted prices:
    an entry can need a taker hedge, and an exit can take on both venues after a timeout.
    """
    if execution_mode not in _EXECUTION_MODES:
        return CashflowForecast(False, "invalid_execution_mode")
    if exit_start < now:
        return CashflowForecast(False, "forecast_horizon_expired")
    if exit_minutes < 0 or not child_cap.is_finite() or child_cap <= 0:
        return CashflowForecast(False, "invalid_execution_schedule")
    for info in (long_funding, short_funding):
        if (not info.interval_hours.is_finite() or info.interval_hours <= 0
                or info.next_funding_time is None or info.next_funding_time <= now
                or not info.funding_rate.is_finite()):
            return CashflowForecast(False, "funding_clock_unavailable")
    if any(not v.is_finite() for v in (long_fee, short_fee, conservative_edge_per_hour, maker_adverse_selection_bps)):
        return CashflowForecast(False, "invalid_forecast_input")
    if any(v is not None and not v.is_finite() for v in (long_maker_fee, short_maker_fee)):
        return CashflowForecast(False, "invalid_forecast_input")
    if maker_adverse_selection_bps < 0:
        return CashflowForecast(False, "invalid_forecast_input")
    lm_fee = long_fee if long_maker_fee is None else long_maker_fee
    sm_fee = short_fee if short_maker_fee is None else short_maker_fee
    if min(long_fee, short_fee, lm_fee, sm_fee) < 0:
        return CashflowForecast(False, "invalid_fee_schedule")
    if any(not q.is_finite() or q < 0 for _, q in entries):
        return CashflowForecast(False, "invalid_execution_schedule")
    planned = [(at, q) for at, q in entries if now <= at < exit_start and q > 0]
    if not planned:
        return CashflowForecast(True, "no_earning_exposure")
    quantity = sum((q for _, q in planned), D(0))
    quote_qty = max(q for _, q in planned)
    entry_qty = quantity if instant_entry else quote_qty
    prices = (
        vwap_for_quantity(long_book, Side.BUY, entry_qty),
        vwap_for_quantity(short_book, Side.SELL, entry_qty),
        vwap_for_quantity(long_book, Side.SELL, quote_qty),
        vwap_for_quantity(short_book, Side.BUY, quote_qty),
    )
    if any(price is None or price <= 0 for price in prices):
        return CashflowForecast(False, "round_trip_book_depth_unavailable")
    lb, ss, ls, sb = prices
    lm = (long_book.best_bid + long_book.best_ask) / 2
    sm = (short_book.best_bid + short_book.best_ask) / 2
    ref = (lm + sm) / 2
    notional = quantity * ref
    basis = quantity * max(D(0), lm - sm)
    if execution_mode == "taker":
        entry_fees = quantity * (lb * long_fee + ss * short_fee)
        exit_fees = quantity * (ls * long_fee + sb * short_fee)
        entry_friction = quantity * (max(D(0), lb - lm) + max(D(0), sm - ss))
        exit_friction = quantity * (max(D(0), lm - ls) + max(D(0), sb - sm))
    else:
        adv = maker_adverse_selection_bps / BPS
        l_entry_taker_fee, l_entry_taker_fric = quantity * lb * long_fee, quantity * max(D(0), lb - lm)
        s_entry_taker_fee, s_entry_taker_fric = quantity * ss * short_fee, quantity * max(D(0), sm - ss)
        l_exit_taker_fee, l_exit_taker_fric = quantity * ls * long_fee, quantity * max(D(0), lm - ls)
        s_exit_taker_fee, s_exit_taker_fric = quantity * sb * short_fee, quantity * max(D(0), sb - sm)

        l_maker_fee, l_maker_fric = quantity * lm * lm_fee, quantity * lm * adv
        s_maker_fee, s_maker_fric = quantity * sm * sm_fee, quantity * sm * adv

        entry_costs = [
            (l_maker_fee + s_entry_taker_fee, l_maker_fric + s_entry_taker_fric),
            (l_entry_taker_fee + s_maker_fee, l_entry_taker_fric + s_maker_fric),
        ]
        exit_costs = [
            (l_maker_fee + s_exit_taker_fee, l_maker_fric + s_exit_taker_fric),
            (l_exit_taker_fee + s_maker_fee, l_exit_taker_fric + s_maker_fric),
            (l_exit_taker_fee + s_exit_taker_fee, l_exit_taker_fric + s_exit_taker_fric),
        ]
        if execution_mode == "maker":
            both_maker = (l_maker_fee + s_maker_fee, l_maker_fric + s_maker_fric)
            entry_costs.append(both_maker)
            exit_costs.append(both_maker)

        entry_fees, entry_friction = max(entry_costs, key=sum)
        exit_fees, exit_friction = max(exit_costs, key=sum)
    costs = entry_fees + exit_fees + basis + entry_friction + exit_friction
    exit_plan = make_exit_plan(quantity * max(lm, sm), child_cap, exit_minutes * 60, exit_start)
    reductions = [(exit_plan.due_time(i), quantity / exit_plan.slices) for i in range(exit_plan.slices)]
    final = reductions[-1][0]
    adjusted_long = max(long_funding.rate_per_hour, short_funding.rate_per_hour - conservative_edge_per_hour)
    events = []
    for role, info, mark, rate, sign in (
        ("long", long_funding, lm, adjusted_long * long_funding.interval_hours, D(-1)),
        ("short", short_funding, sm, short_funding.funding_rate, D(1)),
    ):
        try:
            period = timedelta(seconds=float(info.interval_hours * 3600))
        except OverflowError:
            return CashflowForecast(False, "invalid_funding_interval")
        if period <= timedelta(0):
            return CashflowForecast(False, "invalid_funding_interval")
        at = info.next_funding_time
        count = 0
        while at <= final:
            count += 1
            if count > MAX_PROJECTED_SETTLEMENTS:
                return CashflowForecast(False, "funding_projection_too_large")
            held = sum((q for t, q in planned if t < at), D(0)) - sum(
                (q for t, q in reductions if t < at), D(0))
            held = max(D(0), held)
            if held > 0:
                events.append({"at": at, "leg": role, "quantity": held,
                               "payment": sign * held * mark * rate})
            at += period
    events.sort(key=lambda event: (event["at"], event["leg"]))
    qty_hours = sum((q * D(str((final - t).total_seconds())) / 3600 for t, q in planned), D(0))
    qty_hours -= sum((q * D(str((final - t).total_seconds())) / 3600 for t, q in reductions), D(0))
    async_clocks = (
        long_funding.interval_hours != short_funding.interval_hours
        or long_funding.next_funding_time != short_funding.next_funding_time
    )
    running, breakeven = D(0), None
    # Both venues' cashflows at a common timestamp must be added before claiming break-even.
    # When venue clocks differ, also cap credited income at continuous accrual on conservative_edge_per_hour
    # so asynchronous offsets cannot manufacture positive funding when conservative edge <= 0.
    for at, same_time in groupby(events, key=lambda event: event["at"]):
        running += sum((e["payment"] for e in same_time), D(0))
        if async_clocks:
            if conservative_edge_per_hour > 0 and breakeven is None:
                qh_at = (
                    sum((q * D(str((at - t).total_seconds())) / 3600 for t, q in planned if t < at), D(0))
                    - sum((q * D(str((at - t).total_seconds())) / 3600 for t, q in reductions if t < at), D(0))
                )
                effective_at = min(running, conservative_edge_per_hour * max(D(0), qh_at) * ref)
                if effective_at >= costs:
                    breakeven = D(str((at - now).total_seconds())) / 3600
        elif breakeven is None and running >= costs:
            breakeven = D(str((at - now).total_seconds())) / 3600
    projected_funding = min(running, conservative_edge_per_hour * qty_hours * ref) if async_clocks else running
    return CashflowForecast(True, notional=notional, funding=projected_funding, entry_fees=entry_fees,
        exit_fees=exit_fees, adverse_basis=basis, entry_friction=entry_friction,
        exit_friction=exit_friction, equivalent_hours=qty_hours / quantity,
        settlement_breakeven_hours=breakeven, events=tuple(events),
        quotes={"long_entry": lb, "short_entry": ss, "long_exit": ls, "short_exit": sb,
                "long_mid": lm, "short_mid": sm, "child_quantity": quote_qty,
                "projected_long_rate_per_interval": adjusted_long * long_funding.interval_hours})
