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


def supported_horizon_hours(stats: EdgeStats | None, expected: Decimal, maximum: int) -> Decimal | None:
    """Cap the discretionary horizon by historical positive-run duration; keep mean ranking unchanged.

    Legacy evidence can support a run only if EVERY observation was positive. Mixed legacy windows
    lack run-duration evidence: fail closed for new profit-gated exposure rather than assume 72 h.
    """
    if stats is None:
        return None
    duration = stats.median_positive_edge_streak_hours
    if duration is None and stats.positive_edge_ratio == 1:
        duration = D(max(0, stats.longest_positive_edge_streak - 1))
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
) -> CashflowForecast:
    """Project a NEW incremental hedge, not the entire existing position.

    Settlements happen before same-time entry/reduction orders, matching the engine's cycle ordering.
    Future clocks repeat the venue's currently published interval and rates remain estimates. The
    conservative edge cap raises long-side funding cost only; neither venue's cashflow is improved.
    Basis convergence is not credited. Adverse mid-basis is a separate conservative cost buffer;
    entry/exit bid-ask spreads and depth impact are charged once, against each venue's own mid.
    """
    if exit_start < now:
        return CashflowForecast(False, "forecast_horizon_expired")
    if exit_minutes < 0 or not child_cap.is_finite() or child_cap <= 0:
        return CashflowForecast(False, "invalid_execution_schedule")
    for info in (long_funding, short_funding):
        if (not info.interval_hours.is_finite() or info.interval_hours <= 0
                or info.next_funding_time is None or info.next_funding_time <= now
                or not info.funding_rate.is_finite()):
            return CashflowForecast(False, "funding_clock_unavailable")
    if any(not v.is_finite() for v in (long_fee, short_fee, conservative_edge_per_hour)):
        return CashflowForecast(False, "invalid_forecast_input")
    if min(long_fee, short_fee) < 0:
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
    entry_fees = quantity * (lb * long_fee + ss * short_fee)
    exit_fees = quantity * (ls * long_fee + sb * short_fee)
    basis = quantity * max(D(0), lm - sm)
    entry_friction = quantity * (max(D(0), lb - lm) + max(D(0), sm - ss))
    exit_friction = quantity * (max(D(0), lm - ls) + max(D(0), sb - sm))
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
    running, breakeven = D(0), None
    # Both venues' cashflows at a common timestamp must be added before claiming break-even.
    for at, same_time in groupby(events, key=lambda event: event["at"]):
        running += sum((e["payment"] for e in same_time), D(0))
        if breakeven is None and running >= costs:
            breakeven = D(str((at - now).total_seconds())) / 3600
    qty_hours = sum((q * D(str((final - t).total_seconds())) / 3600 for t, q in planned), D(0))
    qty_hours -= sum((q * D(str((final - t).total_seconds())) / 3600 for t, q in reductions), D(0))
    return CashflowForecast(True, notional=notional, funding=running, entry_fees=entry_fees,
        exit_fees=exit_fees, adverse_basis=basis, entry_friction=entry_friction,
        exit_friction=exit_friction, equivalent_hours=qty_hours / quantity,
        settlement_breakeven_hours=breakeven, events=tuple(events),
        quotes={"long_entry": lb, "short_entry": ss, "long_exit": ls, "short_exit": sb,
                "long_mid": lm, "short_mid": sm, "child_quantity": quote_qty,
                "projected_long_rate_per_interval": adjusted_long * long_funding.interval_hours})
