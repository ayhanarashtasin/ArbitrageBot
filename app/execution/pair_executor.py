"""Paired execution: one hedge slice = a long leg and a short leg sent together (project.md sections 26-30).

Rules enforced here:
- both legs are submitted concurrently (asyncio.gather) and the submit-time gap is recorded;
- client order ids are deterministic:  <tradeId>-s<slice>-<L|S>-a<attempt>  (section 30);
- a timed-out order is NEVER assumed failed: its real state is queried by client id first (sections 30, 53);
- fills, not requests, drive delta (section 27);
- a missing hedge is completed or the excess is flattened (sections 28, 29). No blind retries.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from app.core.clock import Clock
from app.core.trading_config import ResolvedParams
from app.domain.market import InstrumentMeta, OrderBook, OrderState, OrderStatus, Side
from app.exchanges.base import ExchangeAdapter, ExchangeError, ExchangeRequestError, OrderNotFound
from app.execution.delta import DeltaState, compute_delta, is_flat, is_unsafe
from app.execution.paper import PaperVenue
from app.strategy.executable import common_lot, equal_quantity, vwap_for_notional, vwap_for_quantity

D = Decimal
EventSink = Callable[[str, dict], None]
MAKER_HEDGE_GRACE_SECONDS = 5.0


class SliceTooSmall(Exception):
    """The child order would fall below the venue's minimum quantity or notional."""


class SliceRefused(ExchangeError):
    """Not sent: the books read just before submission break a pre-trade limit (neither leg was sent)."""


@dataclass
class Leg:
    role: str  # "long" or "short"
    venue: ExchangeAdapter  # a PaperVenue in paper mode
    meta: InstrumentMeta

    @property
    def entry_side(self) -> Side:
        return Side.BUY if self.role == "long" else Side.SELL

    @property
    def exit_side(self) -> Side:
        return Side.SELL if self.role == "long" else Side.BUY


@dataclass
class Submission:
    leg: str
    client_order_id: str
    quantity: Decimal
    side: Side
    submitted_at: datetime
    order: OrderState | None
    status: str  # OK | REJECTED | NOT_PLACED | UNRESOLVED | SKIPPED
    error: str | None = None

    @property
    def filled_quantity(self) -> Decimal:
        return self.order.filled_quantity if self.order else D(0)

    @property
    def filled_usd(self) -> Decimal:
        if not self.order or not self.order.average_fill_price:
            return D(0)
        return self.order.filled_quantity * self.order.average_fill_price


@dataclass
class SliceResult:
    index: int
    phase: str  # entry | exit
    long: Submission
    short: Submission
    submit_diff_ms: float
    reference: dict[str, Decimal] = field(default_factory=dict)  # best prices used for sizing

    @property
    def unresolved(self) -> bool:
        return "UNRESOLVED" in (self.long.status, self.short.status)

    @property
    def fully_filled(self) -> bool:
        return all(s.order is not None and s.order.status is OrderStatus.FILLED for s in (self.long, self.short))


@dataclass
class HealResult:
    healed: bool
    steps: int
    flattened: bool
    delta: DeltaState


def client_order_id(trade_id: str, slice_index: int, leg: str, attempt: int, phase: str = "s") -> str:
    """tradeId-sliceId-leg-attempt. phase: s = entry slice, x = exit slice, h = healing order."""
    return f"{trade_id}-{phase}{slice_index:04d}-{'L' if leg == 'long' else 'S'}-a{attempt:02d}"


def round_down(qty: Decimal, step: Decimal) -> Decimal:
    return (qty // step) * step if step > 0 else qty


def book_mid(book: OrderBook) -> Decimal:
    """Mid price; a one-sided book uses its one side. An empty book is a venue data failure, not a crash.

    Audit 2026-11-13 (L4): `(best_bid + best_ask) / 2` raised TypeError on a one-sided book of a thin coin, which put
    the trade in ERROR instead of treating the venue's data as unavailable.
    """
    if book.best_bid and book.best_ask:
        return (book.best_bid + book.best_ask) / 2
    side = book.best_bid or book.best_ask
    if not side:
        raise ExchangeRequestError(f"{book.venue}: empty order book for {book.symbol}")
    return side


def _half_spread_bps(book: OrderBook) -> Decimal:
    if book.best_bid is None or book.best_ask is None:
        return D(0)
    mid = (book.best_bid + book.best_ask) / 2
    if mid <= 0:
        return D(0)
    return (book.best_ask - book.best_bid) / (D(2) * mid) * D(10_000)


class PairExecutor:
    def __init__(self, trade_id: str, long: Leg, short: Leg, clock: Clock, params: ResolvedParams,
                 events: EventSink | None = None, heal_seq_start: int = 0,
                 entry_permitted: Callable[[], bool] | None = None):
        self.trade_id = trade_id
        self._heal_seq = heal_seq_start  # every healing order gets a fresh id: a reused id would be a no-op
        self.max_delta_usd = D(0)
        self.long, self.short = long, short
        self.clock, self.params = clock, params
        self._emit = events or (lambda kind, data: None)
        self.pending_orders: dict[str, str] = {}  # includes uncertain repairs, shared with the engine
        self.entry_permitted = entry_permitted or (lambda: True)

    # ---- data ----------------------------------------------------------------------------------
    async def books(self) -> tuple[OrderBook, OrderBook]:
        return tuple(await asyncio.gather(  # type: ignore[return-value]
            self.long.venue.get_order_book(self.long.meta.symbol),
            self.short.venue.get_order_book(self.short.meta.symbol)))

    @staticmethod
    def _price(book: OrderBook, side: Side) -> Decimal:
        price = book.best_ask if side is Side.BUY else book.best_bid
        if price is None:
            raise ExchangeError("empty order book side")
        return price

    async def held_quantity(self, leg: Leg) -> Decimal:
        pos = await leg.venue.get_position(leg.meta.symbol)
        return abs(pos.quantity) if pos else D(0)

    async def delta(self) -> DeltaState:
        lq, sq = await asyncio.gather(self.held_quantity(self.long), self.held_quantity(self.short))
        lb, sb = await self.books()
        state = compute_delta(lq, book_mid(lb), sq, book_mid(sb))
        self.max_delta_usd = max(self.max_delta_usd, abs(state.net_usd))
        return state

    @property
    def lot(self) -> Decimal:
        """Smallest quantity both venues accept: every entry and exit slice is a multiple of it on BOTH legs."""
        return common_lot(self.long.meta.qty_step, self.short.meta.qty_step)

    def _check_min(self, qty: Decimal, prices: dict[str, Decimal]) -> None:
        for leg, price in ((self.long, prices["long"]), (self.short, prices["short"])):
            if qty <= 0 or qty < leg.meta.min_qty or (leg.meta.min_notional and qty * price < leg.meta.min_notional):
                raise SliceTooSmall(f"{leg.role}: {qty} at {price} is below the venue minimum")

    def _check_slippage(self, lb: OrderBook, sb: OrderBook, qty: Decimal, *, enforce_limit: bool = True) -> None:
        """MAX_ALLOWED_SLIPPAGE_BPS on the very books this slice is sent against, for BOTH legs before either order.

        Audit 2026-11-13 (M8): live entries are MARKET orders, and the limit was only checked on books read earlier in
        the cycle. Checking both legs here means a refusal never leaves one leg filled and the other not. Exits and
        repairs are never held back by this (a position must always be closable). A manual trade (the operator's
        decision, project.md section 84) skips only the bps limit: both books must still be able to absorb the slice.
        """
        limit = self.params.max_allowed_slippage_bps
        for role, book, side in (("long", lb, Side.BUY), ("short", sb, Side.SELL)):
            best = book.best_ask if side is Side.BUY else book.best_bid
            vwap = vwap_for_quantity(book, side, qty)
            if vwap is None or not best:
                raise SliceRefused(f"{role}: the {book.venue} book cannot absorb {qty} right now")
            slip = ((vwap - best) if side is Side.BUY else (best - vwap)) / best * D(10_000)
            if enforce_limit and slip > limit:
                raise SliceRefused(f"{role}: expected slippage {slip:.1f} bps on {book.venue} exceeds {limit} bps")

    @property
    def dust_usd(self) -> Decimal:
        """Smallest tradable amount on either venue: anything below it cannot be corrected or closed."""
        return max(self.long.meta.min_notional or D(0), self.short.meta.min_notional or D(0))

    def unsafe(self, state: DeltaState) -> bool:
        return is_unsafe(state, self.params.max_delta_imbalance_usd, self.params.max_delta_imbalance_ratio,
                         self.dust_usd)

    def flat(self, state: DeltaState) -> bool:
        return is_flat(state, self.dust_usd)

    # ---- order submission ----------------------------------------------------------------------
    async def _query_final(self, leg: Leg, cid: str) -> tuple[OrderState | None, str]:
        """Ask the venue what really happened to `cid`. Returns (order, status)."""
        for _ in range(3):
            try:
                order = await leg.venue.get_order(client_order_id=cid)
                return order, "OK" if leg.venue.is_order_final(order) else "UNRESOLVED"
            except OrderNotFound:
                return None, "NOT_PLACED"
            except ExchangeError:
                await self.clock.sleep(0.5)  # could not even ask: try again, then report UNRESOLVED
        return None, "UNRESOLVED"

    def _pending(self, leg: Leg, cid: str) -> None:
        self.pending_orders[cid] = leg.role
        # The engine persists intent BEFORE an order can reach a venue, including repair orders.
        self._emit("order_pending", {"leg": leg.role, "cid": cid})

    def _resolved(self, cid: str) -> None:
        self.pending_orders.pop(cid, None)
        self._emit("order_resolved", {"cid": cid})

    async def resolve_pending(self, role: str | None = None, *, cancel_open: bool = False) -> bool:
        """Only explicit absence or a final, fully accounted order resolves uncertainty."""
        ok = True
        for cid, pending_role in list(self.pending_orders.items()):
            if role is not None and pending_role != role:
                continue
            leg = self._leg(pending_role)
            try:
                order = await leg.venue.get_order(client_order_id=cid)
                if cancel_open and order.status in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED, OrderStatus.UNKNOWN):
                    await leg.venue.cancel_order(leg.meta.symbol, client_order_id=cid)
                    order = await leg.venue.get_order(client_order_id=cid)
                if not leg.venue.is_order_final(order):
                    ok = False
                    continue
            except OrderNotFound:
                pass
            except ExchangeError:
                ok = False
                continue
            self._resolved(cid)
        return ok

    async def _submit(self, leg: Leg, side: Side, qty: Decimal, cid: str, reduce_only: bool) -> Submission:
        submitted_at = self.clock.now()
        if qty <= 0:
            return Submission(leg.role, cid, qty, side, submitted_at, None, "SKIPPED")
        if not reduce_only and not self.entry_permitted():
            return Submission(leg.role, cid, qty, side, submitted_at, None, "SKIPPED", "entries paused")
        if cid in self.pending_orders:
            order, status = await self._query_final(leg, cid)
            if status != "UNRESOLVED":
                self._resolved(cid)
            return Submission(leg.role, cid, qty, side, submitted_at, order, status)
        self._pending(leg, cid)
        try:
            order = await leg.venue.place_order(leg.meta.symbol, side, qty, client_order_id=cid,
                                                reduce_only=reduce_only)
            status = "OK" if leg.venue.is_order_final(order) else "UNRESOLVED"
        except ExchangeRequestError as exc:  # timeout or transport failure: outcome unknown
            order, status = await self._query_final(leg, cid)
            if status != "UNRESOLVED":
                self._resolved(cid)
            return Submission(leg.role, cid, qty, side, submitted_at, order, status, str(exc))
        except ExchangeError as exc:  # explicit rejection
            self._resolved(cid)
            return Submission(leg.role, cid, qty, side, submitted_at, None, "REJECTED", str(exc))
        if status != "UNRESOLVED":
            self._resolved(cid)
        return Submission(leg.role, cid, qty, side, submitted_at, order, status)

    def _size(self, leg: Leg, notional: Decimal, price: Decimal) -> Decimal:
        qty = round_down(notional / price, leg.meta.qty_step)
        if qty < leg.meta.min_qty or (leg.meta.min_notional and qty * price < leg.meta.min_notional):
            raise SliceTooSmall(f"{leg.role}: {qty} at {price} is below the venue minimum")
        return qty

    def _emit_slice(self, index: int, phase: str, long_sub: Submission, short_sub: Submission,
                    reference: dict[str, Decimal]) -> SliceResult:
        diff = abs((long_sub.submitted_at - short_sub.submitted_at).total_seconds()) * 1000
        result = SliceResult(index, phase, long_sub, short_sub, diff, reference)
        self._emit("slice_result", {
            "index": index, "phase": phase, "submit_diff_ms": diff,
            "long_submit": long_sub.submitted_at.isoformat(), "short_submit": short_sub.submitted_at.isoformat(),
            "long": {"cid": long_sub.client_order_id, "status": long_sub.status,
                     "filled_qty": str(long_sub.filled_quantity), "filled_usd": str(long_sub.filled_usd)},
            "short": {"cid": short_sub.client_order_id, "status": short_sub.status,
                      "filled_qty": str(short_sub.filled_quantity), "filled_usd": str(short_sub.filled_usd)},
        })
        return result

    async def _pair(self, index: int, phase: str, long_args, short_args, reference) -> SliceResult:
        long_sub, short_sub = await asyncio.gather(self._submit(*long_args), self._submit(*short_args))
        return self._emit_slice(index, phase, long_sub, short_sub, reference)

    # ---- paper passive maker helpers -----------------------------------------------------------
    def _resolve_execution_mode(
        self,
        execution_mode: str | None,
        *,
        force_taker: bool = False,
        exact_quantity: bool = False,
    ) -> str:
        if (
            force_taker
            or exact_quantity
            or self.params.run_mode != "paper"
            or not isinstance(self.long.venue, PaperVenue)
            or not isinstance(self.short.venue, PaperVenue)
        ):
            return "taker"
        mode = execution_mode or self.params.paper_execution_mode
        if mode not in ("taker", "hybrid_maker", "maker"):
            raise ValueError(f"unsupported execution_mode: {mode!r}")
        return mode

    @staticmethod
    def _passive_price(book: OrderBook, side: Side) -> Decimal | None:
        return book.best_bid if side is Side.BUY else book.best_ask

    @staticmethod
    def _hedge_qty(
        filled_qty: Decimal,
        passive_planned: Decimal,
        other_planned: Decimal,
        *,
        reduce_only: bool,
        slices_left: int = 0,
    ) -> Decimal:
        if reduce_only and slices_left <= 1 and filled_qty >= passive_planned:
            return other_planned
        return min(other_planned, filled_qty) if reduce_only else filled_qty

    async def _pick_passive_leg(self, lb: OrderBook, sb: OrderBook) -> str:
        """Deterministically choose the passive leg: wider half-spread bps, then larger taker-maker saving, then long."""
        l_spread, s_spread = _half_spread_bps(lb), _half_spread_bps(sb)
        lf, sf = await asyncio.gather(
            self.long.venue.get_fee_schedule(self.long.meta.symbol),
            self.short.venue.get_fee_schedule(self.short.meta.symbol),
        )
        l_saving = lf.taker_fraction - lf.maker_fraction
        s_saving = sf.taker_fraction - sf.maker_fraction
        if (s_spread, s_saving) > (l_spread, l_saving):
            return "short"
        return "long"

    async def _next_passive_cid(self, leg: Leg, index: int, attempt: int, phase_code: str) -> str:
        """Advance passive attempt number only past 0-fill CANCELED attempts so entry retries can re-quote."""
        att = attempt
        while True:
            cid = client_order_id(self.trade_id, index, leg.role, att, phase_code)
            if cid in self.pending_orders:
                return cid
            try:
                existing = await leg.venue.get_order(client_order_id=cid)
            except OrderNotFound:
                return cid
            if existing.status is OrderStatus.CANCELED and existing.filled_quantity == 0:
                att += 1
                continue
            return cid

    async def _place_passive(
        self, leg: Leg, side: Side, qty: Decimal, cid: str, limit_price: Decimal, reduce_only: bool
    ) -> Submission:
        submitted_at = self.clock.now()
        if qty <= 0:
            return Submission(leg.role, cid, qty, side, submitted_at, None, "SKIPPED")
        if not reduce_only and not self.entry_permitted():
            return Submission(leg.role, cid, qty, side, submitted_at, None, "SKIPPED", "entries paused")
        if cid in self.pending_orders:
            order, status = await self._query_final(leg, cid)
            if status != "UNRESOLVED":
                self._resolved(cid)
                return Submission(leg.role, cid, qty, side, submitted_at, order, status)
            if order is not None and order.status is OrderStatus.NEW:
                return Submission(leg.role, cid, qty, side, submitted_at, order, "OPEN")
            return Submission(leg.role, cid, qty, side, submitted_at, order, "UNRESOLVED")
        self._pending(leg, cid)
        venue: PaperVenue = leg.venue  # type: ignore[assignment]
        try:
            order = await venue.place_passive_order(
                leg.meta.symbol,
                side,
                qty,
                client_order_id=cid,
                limit_price=limit_price,
                reduce_only=reduce_only,
                adverse_selection_bps=self.params.paper_maker_adverse_selection_bps,
            )
        except ExchangeRequestError as exc:
            order, status = await self._query_final(leg, cid)
            if status != "UNRESOLVED":
                self._resolved(cid)
                return Submission(leg.role, cid, qty, side, submitted_at, order, status, str(exc))
            if order is not None and order.status is OrderStatus.NEW:
                return Submission(leg.role, cid, qty, side, submitted_at, order, "OPEN", str(exc))
            return Submission(leg.role, cid, qty, side, submitted_at, order, "UNRESOLVED", str(exc))
        except ExchangeError as exc:
            self._resolved(cid)
            return Submission(leg.role, cid, qty, side, submitted_at, None, "REJECTED", str(exc))
        if order.status is OrderStatus.NEW:
            return Submission(leg.role, cid, qty, side, submitted_at, order, "OPEN")
        if leg.venue.is_order_final(order):
            self._resolved(cid)
            return Submission(leg.role, cid, qty, side, submitted_at, order, "OK")
        return Submission(leg.role, cid, qty, side, submitted_at, order, "UNRESOLVED")

    async def _poll_passive(self, leg: Leg, sub: Submission) -> Submission:
        venue: PaperVenue = leg.venue  # type: ignore[assignment]
        try:
            order = await venue.poll_passive_order(sub.client_order_id)
        except ExchangeRequestError as exc:
            order, status = await self._query_final(leg, sub.client_order_id)
            if status != "UNRESOLVED":
                self._resolved(sub.client_order_id)
                return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                                  order, status, str(exc))
            if order is not None and order.status is OrderStatus.NEW:
                return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                                  order, "OPEN", str(exc))
            return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                              order, "UNRESOLVED", str(exc))
        except ExchangeError as exc:
            order, status = await self._query_final(leg, sub.client_order_id)
            if status != "UNRESOLVED":
                self._resolved(sub.client_order_id)
            return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                              order, "REJECTED" if status == "NOT_PLACED" else status, str(exc))
        if order.status is OrderStatus.NEW:
            return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                              order, "OPEN")
        if leg.venue.is_order_final(order):
            self._resolved(sub.client_order_id)
            return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                              order, "OK")
        return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                          order, "UNRESOLVED")

    async def _cancel_passive(self, leg: Leg, sub: Submission) -> Submission:
        try:
            order = await leg.venue.cancel_order(leg.meta.symbol, client_order_id=sub.client_order_id)
            if leg.venue.is_order_final(order):
                self._resolved(sub.client_order_id)
                return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                                  order, "OK", sub.error)
            return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                              order, "UNRESOLVED", sub.error)
        except ExchangeError as exc:
            order, status = await self._query_final(leg, sub.client_order_id)
            if status != "UNRESOLVED":
                self._resolved(sub.client_order_id)
            return Submission(leg.role, sub.client_order_id, sub.quantity, sub.side, sub.submitted_at,
                              order, status, str(exc))

    async def _hybrid_maker_slice(
        self,
        index: int,
        phase: str,
        attempt: int,
        lq: Decimal,
        sq: Decimal,
        lb: OrderBook,
        sb: OrderBook,
        reference: dict[str, Decimal],
        *,
        reduce_only: bool,
        slices_left: int = 0,
    ) -> SliceResult:
        passive_phase = "q" if reduce_only else "p"
        taker_phase = "x" if reduce_only else "s"
        long_side = Side.SELL if reduce_only else Side.BUY
        short_side = Side.BUY if reduce_only else Side.SELL
        long_taker_args = (self.long, long_side, lq,
                           client_order_id(self.trade_id, index, "long", attempt, taker_phase), reduce_only)
        short_taker_args = (self.short, short_side, sq,
                            client_order_id(self.trade_id, index, "short", attempt, taker_phase), reduce_only)

        passive_role = await self._pick_passive_leg(lb, sb)
        if passive_role == "long":
            passive_leg, hedge_leg = self.long, self.short
            passive_side, hedge_side = long_side, short_side
            passive_qty, other_qty = lq, sq
            passive_book = lb
        else:
            passive_leg, hedge_leg = self.short, self.long
            passive_side, hedge_side = short_side, long_side
            passive_qty, other_qty = sq, lq
            passive_book = sb

        limit_price = self._passive_price(passive_book, passive_side)
        if limit_price is None:
            if reduce_only:
                return await self._pair(index, phase, long_taker_args, short_taker_args, reference)
            raise SliceRefused(f"passive_maker_timeout: {passive_role} has no passive quote")

        passive_cid = await self._next_passive_cid(passive_leg, index, attempt, passive_phase)
        passive_sub = await self._place_passive(passive_leg, passive_side, passive_qty, passive_cid,
                                                limit_price, reduce_only)

        timeout_s = float(self.params.paper_maker_timeout_seconds)
        poll_s = float(self.params.paper_maker_poll_seconds)
        deadline = self.clock.now() + timedelta(seconds=timeout_s)
        while passive_sub.status == "OPEN":
            if not reduce_only and not self.entry_permitted():
                break
            remaining = (deadline - self.clock.now()).total_seconds()
            if remaining <= 0:
                break
            await self.clock.sleep(min(poll_s, remaining))
            if not reduce_only and not self.entry_permitted():
                break
            passive_sub = await self._poll_passive(passive_leg, passive_sub)

        if passive_sub.status == "OPEN":
            passive_sub = await self._cancel_passive(passive_leg, passive_sub)

        hedge_cid = client_order_id(self.trade_id, index, hedge_leg.role, attempt, taker_phase)
        if passive_sub.filled_quantity > 0:
            hedge_qty = self._hedge_qty(passive_sub.filled_quantity, passive_qty, other_qty,
                                        reduce_only=reduce_only, slices_left=slices_left)
            hedge_sub = await self._submit(hedge_leg, hedge_side, hedge_qty, hedge_cid, reduce_only)
            long_sub, short_sub = (passive_sub, hedge_sub) if passive_role == "long" else (hedge_sub, passive_sub)
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        now = self.clock.now()
        if passive_sub.status == "UNRESOLVED":
            hedge_sub = Submission(hedge_leg.role, hedge_cid, other_qty, hedge_side, now, None, "SKIPPED")
            long_sub, short_sub = (passive_sub, hedge_sub) if passive_role == "long" else (hedge_sub, passive_sub)
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if passive_sub.status == "SKIPPED" or (not reduce_only and not self.entry_permitted()):
            p_skip = Submission(passive_leg.role, passive_cid, passive_qty, passive_side, now, None,
                                "SKIPPED", "entries paused")
            h_skip = Submission(hedge_leg.role, hedge_cid, other_qty, hedge_side, now, None,
                                "SKIPPED", "entries paused")
            long_sub, short_sub = (p_skip, h_skip) if passive_role == "long" else (h_skip, p_skip)
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if passive_sub.status in ("REJECTED", "NOT_PLACED"):
            hedge_sub = Submission(hedge_leg.role, hedge_cid, other_qty, hedge_side, now, None, "SKIPPED")
            long_sub, short_sub = (passive_sub, hedge_sub) if passive_role == "long" else (hedge_sub, passive_sub)
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if reduce_only:
            return await self._pair(index, phase, long_taker_args, short_taker_args, reference)
        raise SliceRefused(
            f"passive_maker_timeout: {passive_role} unfilled after {self.params.paper_maker_timeout_seconds}s"
        )

    async def _dual_maker_slice(
        self,
        index: int,
        phase: str,
        attempt: int,
        lq: Decimal,
        sq: Decimal,
        lb: OrderBook,
        sb: OrderBook,
        reference: dict[str, Decimal],
        *,
        reduce_only: bool,
        slices_left: int = 0,
    ) -> SliceResult:
        passive_phase = "q" if reduce_only else "p"
        taker_phase = "x" if reduce_only else "s"
        long_side = Side.SELL if reduce_only else Side.BUY
        short_side = Side.BUY if reduce_only else Side.SELL
        long_taker_args = (self.long, long_side, lq,
                           client_order_id(self.trade_id, index, "long", attempt, taker_phase), reduce_only)
        short_taker_args = (self.short, short_side, sq,
                            client_order_id(self.trade_id, index, "short", attempt, taker_phase), reduce_only)

        long_limit = self._passive_price(lb, long_side)
        short_limit = self._passive_price(sb, short_side)
        if long_limit is None or short_limit is None:
            if reduce_only:
                return await self._pair(index, phase, long_taker_args, short_taker_args, reference)
            raise SliceRefused("passive_maker_timeout: missing passive quote on one or both legs")

        long_cid, short_cid = await asyncio.gather(
            self._next_passive_cid(self.long, index, attempt, passive_phase),
            self._next_passive_cid(self.short, index, attempt, passive_phase),
        )
        long_sub, short_sub = await asyncio.gather(
            self._place_passive(self.long, long_side, lq, long_cid, long_limit, reduce_only),
            self._place_passive(self.short, short_side, sq, short_cid, short_limit, reduce_only),
        )

        timeout_s = float(self.params.paper_maker_timeout_seconds)
        poll_s = float(self.params.paper_maker_poll_seconds)
        deadline = self.clock.now() + timedelta(seconds=timeout_s)
        hedge_deadline: datetime | None = None
        abort_states = ("UNRESOLVED", "REJECTED", "NOT_PLACED")

        while True:
            l_open = long_sub.status == "OPEN"
            s_open = short_sub.status == "OPEN"
            l_filled = long_sub.filled_quantity > 0
            s_filled = short_sub.filled_quantity > 0

            if not l_open and not s_open:
                break
            if long_sub.status in abort_states or short_sub.status in abort_states:
                break
            if not reduce_only and not self.entry_permitted():
                break

            now = self.clock.now()
            if (l_filled and s_open) or (s_filled and l_open):
                if hedge_deadline is None:
                    rem_total = max(0.0, (deadline - now).total_seconds())
                    grace = min(MAKER_HEDGE_GRACE_SECONDS, rem_total)
                    hedge_deadline = now + timedelta(seconds=grace)
                active_deadline = hedge_deadline
            else:
                active_deadline = deadline

            remaining = (active_deadline - now).total_seconds()
            if remaining <= 0:
                break

            await self.clock.sleep(min(poll_s, remaining))
            if not reduce_only and not self.entry_permitted():
                break

            if l_open and s_open:
                long_sub, short_sub = await asyncio.gather(
                    self._poll_passive(self.long, long_sub),
                    self._poll_passive(self.short, short_sub),
                )
            elif l_open:
                long_sub = await self._poll_passive(self.long, long_sub)
            elif s_open:
                short_sub = await self._poll_passive(self.short, short_sub)

        if long_sub.status == "OPEN" and short_sub.status == "OPEN":
            long_sub, short_sub = await asyncio.gather(
                self._cancel_passive(self.long, long_sub),
                self._cancel_passive(self.short, short_sub),
            )
        elif long_sub.status == "OPEN":
            long_sub = await self._cancel_passive(self.long, long_sub)
        elif short_sub.status == "OPEN":
            short_sub = await self._cancel_passive(self.short, short_sub)

        l_filled = long_sub.filled_quantity > 0
        s_filled = short_sub.filled_quantity > 0

        if l_filled and s_filled:
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if long_sub.status == "UNRESOLVED" or short_sub.status == "UNRESOLVED":
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if l_filled and not s_filled:
            hedge_qty = self._hedge_qty(long_sub.filled_quantity, lq, sq,
                                        reduce_only=reduce_only, slices_left=slices_left)
            hedge_cid = client_order_id(self.trade_id, index, "short", attempt, taker_phase)
            short_sub = await self._submit(self.short, short_side, hedge_qty, hedge_cid, reduce_only)
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if s_filled and not l_filled:
            hedge_qty = self._hedge_qty(short_sub.filled_quantity, sq, lq,
                                        reduce_only=reduce_only, slices_left=slices_left)
            hedge_cid = client_order_id(self.trade_id, index, "long", attempt, taker_phase)
            long_sub = await self._submit(self.long, long_side, hedge_qty, hedge_cid, reduce_only)
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if long_sub.status == short_sub.status == "SKIPPED":
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if not reduce_only and not self.entry_permitted():
            now = self.clock.now()
            return self._emit_slice(
                index, phase,
                Submission("long", long_sub.client_order_id, lq, long_side, now, None, "SKIPPED", "entries paused"),
                Submission("short", short_sub.client_order_id, sq, short_side, now, None, "SKIPPED", "entries paused"),
                reference,
            )

        if long_sub.status in ("REJECTED", "NOT_PLACED") or short_sub.status in ("REJECTED", "NOT_PLACED"):
            return self._emit_slice(index, phase, long_sub, short_sub, reference)

        if reduce_only:
            return await self._pair(index, phase, long_taker_args, short_taker_args, reference)
        raise SliceRefused(
            f"passive_maker_timeout: neither leg filled after {self.params.paper_maker_timeout_seconds}s"
        )

    # ---- slices --------------------------------------------------------------------------------
    async def entry_slice(self, index: int, notional: Decimal, attempt: int = 1,
                          quantity: Decimal | None = None, *, exact_quantity: bool = False,
                          enforce_slippage: bool = True, execution_mode: str | None = None) -> SliceResult:
        """Open one hedge slice: buy the long leg and sell the short leg at the same time, the SAME quantity on each.

        `quantity` is the planned slice size (whole common lots). It is cut back if prices rose above the child cap,
        except for an exact paper quote: in that case refuse both legs instead of shrinking the pair.
        `enforce_slippage=False` (manual trades only) skips the bps limit, never the depth check.
        """
        lb, sb = await self.books()
        lp, sp = self._price(lb, Side.BUY), self._price(sb, Side.SELL)
        child_cap = self.params.twap_max_child_notional_usd
        if exact_quantity:
            if quantity is None or any(
                price is None or price * quantity > child_cap
                for price in (vwap_for_quantity(lb, Side.BUY, quantity), vwap_for_quantity(sb, Side.SELL, quantity))
            ):
                raise SliceRefused("The planned quantity no longer fits both books and the child order cap.")
            qty = quantity
        else:
            cap = equal_quantity(child_cap, lp, sp, self.lot)
            # The cap is on executable NOTIONAL, not the best quote. Walking deeper levels costs more.
            lv = vwap_for_notional(lb, Side.BUY, child_cap)
            sv = vwap_for_notional(sb, Side.SELL, child_cap)
            if lv.sufficient_depth and sv.sufficient_depth:
                cap = min(cap, round_down(min(lv.filled_quantity, sv.filled_quantity), self.lot))
            qty = equal_quantity(notional, lp, sp, self.lot) if quantity is None else min(quantity, cap)
        self._check_min(qty, {"long": lp, "short": sp})
        self._check_slippage(lb, sb, qty, enforce_limit=enforce_slippage)
        lq = sq = qty
        reference = {"long_price": lp, "short_price": sp}
        mode = self._resolve_execution_mode(execution_mode, exact_quantity=exact_quantity)
        if mode == "hybrid_maker":
            return await self._hybrid_maker_slice(
                index, "entry", attempt, lq, sq, lb, sb, reference, reduce_only=False
            )
        if mode == "maker":
            return await self._dual_maker_slice(
                index, "entry", attempt, lq, sq, lb, sb, reference, reduce_only=False
            )
        return await self._pair(
            index, "entry",
            (self.long, Side.BUY, lq, client_order_id(self.trade_id, index, "long", attempt), False),
            (self.short, Side.SELL, sq, client_order_id(self.trade_id, index, "short", attempt), False),
            reference)

    async def exit_slice(self, index: int, slices_left: int, attempt: int = 1, *,
                         execution_mode: str | None = None, force_taker: bool = False) -> SliceResult:
        """Reduce both legs by the SAME quantity with reduce-only orders; the last slice closes whatever is left.

        The quantity is a whole number of common lots, taken from the smaller leg, so an exit never opens an
        imbalance. If a leg holds more (after a repair), the difference goes in the last slice or to the healer.
        """
        lheld, sheld = await asyncio.gather(self.held_quantity(self.long), self.held_quantity(self.short))
        lb, sb = await self.books()
        if slices_left <= 1:
            lq, sq = lheld, sheld
        else:
            smaller, lot = min(lheld, sheld), self.lot
            q = round_down(smaller / slices_left, lot)
            if q <= 0 and smaller >= lot:
                q = lot  # slices smaller than one lot: close one lot now, the plan finishes early
            lq = sq = min(q, smaller)
        if lq <= 0 and sq <= 0:
            raise SliceTooSmall("nothing left to close")
        reference = {"long_price": self._price(lb, Side.SELL), "short_price": self._price(sb, Side.BUY)}
        mode = self._resolve_execution_mode(execution_mode, force_taker=force_taker)
        if mode != "taker" and lq > 0 and sq > 0:
            if mode == "hybrid_maker":
                return await self._hybrid_maker_slice(
                    index, "exit", attempt, lq, sq, lb, sb, reference, reduce_only=True, slices_left=slices_left
                )
            if mode == "maker":
                return await self._dual_maker_slice(
                    index, "exit", attempt, lq, sq, lb, sb, reference, reduce_only=True, slices_left=slices_left
                )
        long_args = (self.long, Side.SELL, lq, client_order_id(self.trade_id, index, "long", attempt, "x"), True)
        short_args = (self.short, Side.BUY, sq, client_order_id(self.trade_id, index, "short", attempt, "x"), True)
        return await self._pair(index, "exit", long_args, short_args, reference)

    # ---- imbalance repair ----------------------------------------------------------------------
    async def emergency_exit_slice(self, index: int, slices_left: int, attempt: int = 1) -> SliceResult:
        """Independently reduce readable legs; never guess a missing position or an uncertain order.

        A market close needs a confirmed position, not the other venue's book. An uncertain order
        must resolve/cancel before that leg sends another close; the other leg remains manageable.
        """
        async def close(leg):
            cid = client_order_id(self.trade_id, index, leg.role, attempt, "x")
            now = self.clock.now()
            try:
                if not await self.resolve_pending(leg.role, cancel_open=True):
                    return Submission(leg.role, cid, D(0), leg.exit_side, now, None, "UNAVAILABLE",
                                      "previous order outcome unknown")
                held = await self.held_quantity(leg)
                qty = held if slices_left <= 1 else min(held, max(self.lot, round_down(held / slices_left, self.lot)))
                return await self._submit(leg, leg.exit_side, qty, cid, True)
            except ExchangeError as exc:
                return Submission(leg.role, cid, D(0), leg.exit_side, now, None, "UNAVAILABLE", str(exc))

        long, short = await asyncio.gather(close(self.long), close(self.short))
        return SliceResult(index, "exit", long, short,
                           abs((long.submitted_at - short.submitted_at).total_seconds()) * 1000)

    async def heal(self, mode: str, deadline: datetime, start_attempt: int = 0) -> HealResult:
        """Bring delta back inside the limits.

        mode "entry": complete the missing hedge on the lagging leg until `deadline`, then flatten
                      the excess on the heavy leg (reduce-only).
        mode "exit":  reduce the heavy leg (reduce-only), because an exit must never open exposure.
        """
        steps = 0
        while True:
            state = await self.delta()
            if self.pending_orders:
                return HealResult(False, steps, False, state)
            if not self.unsafe(state):
                return HealResult(True, steps, False, state)
            if self.clock.now() >= deadline:
                break
            steps += 1
            if mode == "entry":
                await self._correct_lagging(state)
            else:
                await self._reduce_heavy(state)
            if self.pending_orders:
                return HealResult(False, steps, False, state)
            await self.clock.sleep(1)

        for _ in range(3):  # deadline passed: flatten the excess
            state = await self.delta()
            if self.pending_orders:
                return HealResult(False, steps, False, state)
            if not self.unsafe(state):
                break
            steps += 1
            await self._reduce_heavy(state)
            if self.pending_orders:
                return HealResult(False, steps, False, state)
            await self.clock.sleep(1)
        state = await self.delta()
        self._emit("heal_flatten", {"healed": not self.unsafe(state), "net_usd": str(state.net_usd)})
        return HealResult(not self.unsafe(state), steps, True, state)

    def _leg(self, role: str) -> Leg:
        return self.long if role == "long" else self.short

    async def _correct_lagging(self, state: DeltaState) -> None:
        leg = self._leg(state.lagging_leg)
        book = await leg.venue.get_order_book(leg.meta.symbol)
        price = self._price(book, leg.entry_side)
        try:
            qty = self._size(leg, abs(state.net_usd), price)
        except SliceTooSmall:
            return
        self._heal_seq += 1
        cid = client_order_id(self.trade_id, self._heal_seq, leg.role, 1, "h")
        sub = await self._submit(leg, leg.entry_side, qty, cid, False)
        self._emit("heal_order", {"leg": leg.role, "cid": cid, "status": sub.status, "filled": str(sub.filled_quantity)})

    async def _reduce_heavy(self, state: DeltaState) -> None:
        leg = self._leg(state.heavy_leg)
        book = await leg.venue.get_order_book(leg.meta.symbol)
        price = self._price(book, leg.exit_side)
        held = await self.held_quantity(leg)
        try:
            qty = min(held, self._size(leg, abs(state.net_usd), price))
        except SliceTooSmall:
            return
        self._heal_seq += 1
        cid = client_order_id(self.trade_id, self._heal_seq, leg.role, 1, "h")
        sub = await self._submit(leg, leg.exit_side, qty, cid, True)
        self._emit("heal_order", {"leg": leg.role, "cid": cid, "status": sub.status, "filled": str(sub.filled_quantity)})
