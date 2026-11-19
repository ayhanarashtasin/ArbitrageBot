"""Paper-only entry: plan capped paired orders against a single, shared depth budget per leg."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.core.trading_config import ResolvedParams
from app.domain.market import BookLevel, FundingInfo, InstrumentMeta, OrderBook, Side
from app.execution.delta import compute_delta, is_unsafe
from app.execution.twap import TwapPlan, make_lot_entry_plan
from app.strategy.executable import common_lot, depth_notional, equal_quantity, vwap_for_quantity

D = Decimal
MAX_INSTANT_SLICES = 100  # a dashboard request is a bounded attempt, never a large background job


@dataclass(frozen=True)
class InstantPaperEntry:
    plan: TwapPlan
    books: tuple[OrderBook, OrderBook]
    metas: tuple[InstrumentMeta, InstrumentMeta]
    funding: tuple[FundingInfo, FundingInfo]
    child_books: tuple[tuple[OrderBook, OrderBook], ...]


def _take(levels: tuple[BookLevel, ...], qty: Decimal) -> tuple[tuple[BookLevel, ...], tuple[BookLevel, ...]]:
    """Allocate levels to one child; the next child sees only the remaining quantity."""
    taken = []
    for i, level in enumerate(levels):
        amount = min(qty, level.quantity)
        if amount <= 0:
            continue
        taken.append(level.model_copy(update={"quantity": amount}))
        qty -= amount
        if qty == 0:
            rest = levels[i + 1:]
            if amount < level.quantity:
                rest = (level.model_copy(update={"quantity": level.quantity - amount}), *rest)
            return tuple(taken), rest
    raise ValueError("The order books cannot fill the full paper position at the configured size.")


def plan_instant_entry(params: ResolvedParams, now: datetime, *, books: tuple[OrderBook, OrderBook],
                       metas: tuple[InstrumentMeta, InstrumentMeta],
                       funding: tuple[FundingInfo, FundingInfo]) -> InstantPaperEntry:
    lb, sb = books
    lm, sm = metas
    prices = (lb.best_bid, lb.best_ask, sb.best_bid, sb.best_ask)
    if any(px is None or px <= 0 for px in prices):
        raise ValueError("Both exchanges need a two-sided order book.")
    lot = common_lot(lm.qty_step, sm.qty_step)
    ref = max(prices)
    qty = equal_quantity(params.target_notional_per_leg_usd, ref, ref, lot)
    if qty <= 0:
        raise ValueError("The configured size is smaller than one quantity step shared by both venues.")
    # The highest price an actual child could pay is bounded by the last ask needed for the entire entry.
    asks, _ = _take(lb.asks, qty)
    ref = max(ref, asks[-1].price)
    cap = min([params.twap_max_child_notional_usd] +
              [m.max_qty * ref for m in metas if m.max_qty is not None])
    if cap <= 0 or params.target_notional_per_leg_usd > cap * MAX_INSTANT_SLICES:
        raise ValueError("The configured size needs too many orders for an immediate paper entry.")
    plan = make_lot_entry_plan(params.target_notional_per_leg_usd, cap, 0, now, lot=lot, price=ref)
    if plan.slices > MAX_INSTANT_SLICES:
        raise ValueError("The configured size needs too many orders for an immediate paper entry.")
    qty = sum(plan.slice_qty, D(0))
    delta = compute_delta(qty, (lb.best_bid + lb.best_ask) / 2, qty, (sb.best_bid + sb.best_ask) / 2)
    dust = max(lm.min_notional or D(0), sm.min_notional or D(0))
    if min(delta.long_usd, delta.short_usd) <= dust:
        raise ValueError("The paper position is too small to hedge on both exchanges.")
    if is_unsafe(delta, params.max_delta_imbalance_usd, params.max_delta_imbalance_ratio, dust):
        raise ValueError("The full position would exceed the hedge imbalance limit.")
    for book, side in ((lb, Side.BUY), (sb, Side.SELL)):
        vwap = vwap_for_quantity(book, side, qty)
        if vwap is None or depth_notional(book, side, 20) < plan.total_notional * params.min_required_book_depth_multiplier:
            raise ValueError(f"{book.venue} does not have enough depth for the full paper position.")

    children = []
    asks, bids = lb.asks, sb.bids
    for size in plan.slice_qty:
        child_asks, asks = _take(asks, size)
        child_bids, bids = _take(bids, size)
        for meta, levels, best, sign in ((lm, child_asks, lb.best_ask, 1), (sm, child_bids, sb.best_bid, -1)):
            notional = sum((level.price * level.quantity for level in levels), D(0))
            if size < meta.min_qty or (meta.min_notional and min(notional, size * levels[0].price) < meta.min_notional):
                raise ValueError(f"A paired order is below the minimum on {meta.venue}.")
            if sign * (notional / size - best) / best * 10_000 > params.max_allowed_slippage_bps:
                raise ValueError(f"The full paper position would exceed the slippage limit on {meta.venue}.")
        children.append((lb.model_copy(update={"asks": child_asks}), sb.model_copy(update={"bids": child_bids})))
    return InstantPaperEntry(plan, books, metas, funding, tuple(children))
