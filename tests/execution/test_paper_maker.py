import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.clock import ManualClock
from app.core.trading_config import TradingSettings
from app.domain.market import OrderStatus, Side
from app.exchanges.base import ExchangeRequestError, OrderNotFound
from app.execution.pair_executor import Leg, PairExecutor, SliceRefused, client_order_id
from app.execution.paper import PaperRejected, PaperVenue
from app.execution.venue_provider import PaperVenueProvider
from tests.unit.helpers import T0, book, deep_book

from .fakes import FakeSource, make_pair

D = Decimal


def run(coro):
    return asyncio.run(coro)


def make_maker_pair(
    *,
    mode: str = "hybrid_maker",
    timeout_s: int = 20,
    poll_s: str = "1",
    adv_bps: str = "1.5",
    long_taker: str = "0.0005",
    long_maker: str = "0.0002",
    short_taker: str = "0.0005",
    short_maker: str = "0.0002",
    mid: int = 100,
    size: int = 1000,
    equity: Decimal = D(2000),
    run_mode: str = "paper",
):
    clock = ManualClock(T0)
    params = TradingSettings(
        _env_file=None,
        paper_execution_mode=mode,
        paper_maker_timeout_seconds=timeout_s,
        paper_maker_poll_seconds=D(poll_s),
        paper_maker_adverse_selection_bps=D(adv_bps),
    ).resolve()
    if run_mode != "paper":
        params = params.model_copy(update={"run_mode": run_mode})
    src_l = FakeSource("venue_long", mid, size=size, clock=clock)
    src_s = FakeSource("venue_short", mid, size=size, clock=clock)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=equity, taker_fee=D(long_taker), maker_fee=D(long_maker))
    sv = PaperVenue(src_s, clock=clock, initial_equity_usd=equity, taker_fee=D(short_taker), maker_fee=D(short_maker))
    events: list = []
    ex = PairExecutor(
        "arb0001",
        Leg("long", lv, src_l._meta),
        Leg("short", sv, src_s._meta),
        clock,
        params,
        events=lambda kind, data: events.append((kind, data)),
    )
    ex.events_log = events
    return ex, lv, sv, src_l, src_s, clock, params


class ScriptedBookSource(FakeSource):
    """FakeSource whose order book updates based on a callback(now, call_index)."""

    def __init__(self, name: str, *, clock: ManualClock, book_fn, mid=100, size=1000):
        super().__init__(name, mid, size=size, clock=clock)
        self._book_fn = book_fn
        self.book_calls = 0

    async def get_order_book(self, symbol: str, depth: int = 50):
        self.book_calls += 1
        return self._book_fn(self._now(), self.book_calls, self.name, symbol)


# ---- PaperVenueProvider fees -----------------------------------------------------------------


def test_paper_venue_provider_hyperliquid_xyz_fees():
    clock = ManualClock(T0)
    params = TradingSettings(_env_file=None).resolve()
    sources = {
        "hyperliquid:xyz": FakeSource("hyperliquid:xyz", clock=clock),
        "binance_usdt_m": FakeSource("binance_usdt_m", clock=clock),
        "unknown_dex": FakeSource("unknown_dex", clock=clock),
    }
    provider = PaperVenueProvider(lambda name: sources.get(name), clock, repo=None)  # type: ignore[arg-type]

    hl_xyz = provider._paper(sources["hyperliquid:xyz"], "arb0001", "long", params)
    hl_fee = run(hl_xyz.get_fee_schedule("BTCUSDT"))
    assert hl_fee.taker_fraction == D("0.00045")
    assert hl_fee.maker_fraction == D("0.00015")
    assert not hl_fee.verified

    bn = provider._paper(sources["binance_usdt_m"], "arb0001", "short", params)
    bn_fee = run(bn.get_fee_schedule("BTCUSDT"))
    assert bn_fee.taker_fraction == D("0.0005")
    assert bn_fee.maker_fraction == D("0.0002")

    unk = provider._paper(sources["unknown_dex"], "arb0001", "long", params)
    unk_fee = run(unk.get_fee_schedule("BTCUSDT"))
    assert unk_fee.taker_fraction == D("0.0006")
    assert unk_fee.maker_fraction == D("0.0002")


# ---- PaperVenue passive post-only lifecycle --------------------------------------------------


def test_passive_post_only_crossing_guard_buy_and_sell():
    _, lv, _, src_l, *_ = make_maker_pair()
    # Default deep_book(mid=100, spread=0.02): best_bid=99.99, best_ask=100.01
    async def go():
        b_eq = await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="b1", limit_price=D("100.01"))
        b_gt = await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="b2", limit_price=D("100.05"))
        s_eq = await lv.place_passive_order("BTCUSDT", Side.SELL, D(1), client_order_id="s1", limit_price=D("99.99"))
        s_lt = await lv.place_passive_order("BTCUSDT", Side.SELL, D(1), client_order_id="s2", limit_price=D("99.90"))
        return b_eq, b_gt, s_eq, s_lt, await lv.get_open_orders("BTCUSDT")

    b_eq, b_gt, s_eq, s_lt, open_orders = run(go())
    for o in (b_eq, b_gt, s_eq, s_lt):
        assert o.status is OrderStatus.CANCELED
        assert o.filled_quantity == 0
        assert o.fee_paid_usd == 0
        assert o.average_fill_price is None
    assert open_orders == []
    assert lv.fills == []
    assert run(lv.get_position("BTCUSDT")) is None


def test_passive_strict_trade_through_buy_adverse_selection_and_maker_fee():
    _, lv, _, src_l, *_ = make_maker_pair(long_taker="0.0005", long_maker="0.00015")
    # Book: bid=99.99, ask=100.01, mid=100.00
    async def go():
        placed = await lv.place_passive_order(
            "BTCUSDT", Side.BUY, D(1), client_order_id="p_buy",
            limit_price=D("99.99"), adverse_selection_bps=D("1.5"),
        )
        assert placed.status is OrderStatus.NEW
        assert len(await lv.get_open_orders("BTCUSDT")) == 1
        # Unchanged book (touch only): must NOT fill under default strict trade-through
        p1 = await lv.poll_passive_order("p_buy")
        assert p1.status is OrderStatus.NEW
        # Book moves away (higher): must NOT fill
        src_l.book_override = book([(100.05, 100)], [(100.07, 100)], venue="venue_long")
        p2 = await lv.poll_passive_order("p_buy")
        assert p2.status is OrderStatus.NEW
        # A lower best bid could be a cancellation; the ask still cannot trade at the limit.
        src_l.book_override = book([(99.98, 100)], [(100.00, 100)], venue="venue_long")
        assert (await lv.poll_passive_order("p_buy")).status is OrderStatus.NEW
        src_l.book_override = book([(99.97, 100)], [(99.99, 100)], venue="venue_long")
        filled = await lv.poll_passive_order("p_buy")
        return filled, await lv.get_open_orders("BTCUSDT"), await lv.get_position("BTCUSDT")

    filled, open_orders, pos = run(go())
    expected_price = D("99.99") * (D(1) + D("1.5") / D(10_000))
    expected_fee = D(1) * expected_price * D("0.00015")
    assert filled.status is OrderStatus.FILLED
    assert filled.filled_quantity == D(1)
    assert filled.average_fill_price == expected_price
    assert filled.fee_paid_usd == expected_fee
    assert open_orders == []
    assert pos is not None and pos.quantity == D(1) and pos.entry_price == expected_price
    assert len(lv.fills) == 1
    assert lv.fills[0].reference_price == D(100)  # submission mid, not the later book mid
    assert lv.total_fees() == expected_fee
    # Idempotent poll after fill returns the filled order without double-filling
    again = run(lv.poll_passive_order("p_buy"))
    assert again.status is OrderStatus.FILLED and len(lv.fills) == 1


def test_passive_strict_trade_through_sell_and_best_ask_cross_buy():
    _, lv, sv, src_l, src_s, *_ = make_maker_pair(long_maker="0.0002", short_maker="0.00015")

    async def go():
        # Passive SELL at 100.01 (bid=99.99, ask=100.01, mid=100)
        s = await sv.place_passive_order(
            "BTCUSDT", Side.SELL, D(1), client_order_id="p_sell",
            limit_price=D("100.01"), adverse_selection_bps=D("2"),
        )
        assert s.status is OrderStatus.NEW
        # Unchanged book: no fill
        assert (await sv.poll_passive_order("p_sell")).status is OrderStatus.NEW
        # Book moves down (away): no fill
        src_s.book_override = book([(99.90, 100)], [(99.92, 100)], venue="venue_short")
        assert (await sv.poll_passive_order("p_sell")).status is OrderStatus.NEW
        # A higher best ask cannot fill the sell until there is a bid at the limit.
        src_s.book_override = book([(100.00, 100)], [(100.02, 100)], venue="venue_short")
        assert (await sv.poll_passive_order("p_sell")).status is OrderStatus.NEW
        src_s.book_override = book([(100.01, 100)], [(100.03, 100)], venue="venue_short")
        s_filled = await sv.poll_passive_order("p_sell")

        # Also test BUY trade-through via best_ask <= limit_price
        b = await lv.place_passive_order(
            "BTCUSDT", Side.BUY, D(1), client_order_id="p_buy2",
            limit_price=D("99.99"), adverse_selection_bps=D(0),
        )
        assert b.status is OrderStatus.NEW
        src_l.book_override = book([(99.97, 100)], [(99.99, 100)], venue="venue_long")
        b_filled = await lv.poll_passive_order("p_buy2")
        return s_filled, b_filled

    s_filled, b_filled = run(go())
    expected_sell = D("100.01") * (D(1) - D(2) / D(10_000))
    assert s_filled.status is OrderStatus.FILLED
    assert s_filled.average_fill_price == expected_sell
    assert s_filled.fee_paid_usd == expected_sell * D("0.00015")
    assert sv.fills[0].reference_price == D(100)
    assert b_filled.status is OrderStatus.FILLED
    assert b_filled.average_fill_price == D("99.99")
    assert b_filled.fee_paid_usd == D("99.99") * D("0.0002")


def test_passive_maker_fill_on_touch_flag():
    _, lv, sv, *_ = make_maker_pair()
    lv.model.maker_fill_on_touch = True
    sv.model.maker_fill_on_touch = True

    async def go():
        # Below best_bid (99.95 vs 99.99): not touched yet -> stays NEW
        far = await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="far", limit_price=D("99.95"))
        assert (await lv.poll_passive_order("far")).status is OrderStatus.NEW
        # At best_bid (99.99) -> touches -> fills!
        touch_b = await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="tb", limit_price=D("99.99"))
        assert touch_b.status is OrderStatus.NEW
        b_res = await lv.poll_passive_order("tb")
        # At best_ask (100.01) -> touches -> fills!
        touch_s = await sv.place_passive_order("BTCUSDT", Side.SELL, D(1), client_order_id="ts", limit_price=D("100.01"))
        assert touch_s.status is OrderStatus.NEW
        s_res = await sv.poll_passive_order("ts")
        return b_res, s_res

    b_res, s_res = run(go())
    assert b_res.status is OrderStatus.FILLED and s_res.status is OrderStatus.FILLED


def test_passive_idempotency_qty_step_reduce_only_and_fault_injection():
    _, lv, _, src_l, *_ = make_maker_pair()
    src_l._meta = src_l._meta.model_copy(update={"qty_step": D("0.1")})

    async def go():
        # Fault injection: timeout_before_fill_next & reject_next
        lv.model.timeout_before_fill_next = 1
        with pytest.raises(ExchangeRequestError):
            await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="to1", limit_price=D("99.99"))
        with pytest.raises(OrderNotFound):
            await lv.get_order(client_order_id="to1")

        lv.model.reject_next = 1
        with pytest.raises(PaperRejected):
            await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="rej1", limit_price=D("99.99"))
        assert (await lv.get_order(client_order_id="rej1")).status is OrderStatus.REJECTED

        # entry_permitted() blocks non-reduce-only placement
        lv.entry_permitted = lambda: False
        with pytest.raises(PaperRejected):
            await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="paused1", limit_price=D("99.99"))
        lv.entry_permitted = lambda: True

        # reduce_only rejected when flat
        with pytest.raises(PaperRejected):
            await lv.place_passive_order(
                "BTCUSDT", Side.SELL, D(1), client_order_id="ro_flat", limit_price=D("100.01"), reduce_only=True
            )

        # qty_step rounds 1.27 -> 1.2, and idempotency returns same order
        a = await lv.place_passive_order("BTCUSDT", Side.BUY, D("1.27"), client_order_id="step1", limit_price=D("99.99"))
        b = await lv.place_passive_order("BTCUSDT", Side.BUY, D("1.27"), client_order_id="step1", limit_price=D("99.99"))
        assert a is b and a.requested_quantity == D("1.2")

        # entry_permitted() flips False before fill -> cancels & raises PaperRejected
        lv.entry_permitted = lambda: False
        src_l.book_override = book([(99.95, 100)], [(99.97, 100)], venue="venue_long")
        with pytest.raises(PaperRejected):
            await lv.poll_passive_order("step1")
        assert (await lv.get_order(client_order_id="step1")).status is OrderStatus.CANCELED
        assert await lv.get_open_orders("BTCUSDT") == []
        lv.entry_permitted = lambda: True

        # Open a 0.5 position, then place reduce_only for 2.0 -> capped at 0.5
        src_l.book_override = None
        await lv.place_order("BTCUSDT", Side.BUY, D("0.5"), client_order_id="open_half")
        ro = await lv.place_passive_order(
            "BTCUSDT", Side.SELL, D(2), client_order_id="ro_cap", limit_price=D("100.01"), reduce_only=True
        )
        assert ro.requested_quantity == D("0.5") and ro.status is OrderStatus.NEW
        src_l.book_override = book([(100.01, 100)], [(100.03, 100)], venue="venue_long")
        ro_filled = await lv.poll_passive_order("ro_cap")
        return ro_filled, await lv.get_position("BTCUSDT")

    ro_filled, pos = run(go())
    assert ro_filled.status is OrderStatus.FILLED and ro_filled.filled_quantity == D("0.5")
    assert pos is None


def test_passive_fill_ratio_and_liquidity_fraction():
    _, lv, _, src_l, *_ = make_maker_pair()

    async def go():
        await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="pr1", limit_price=D("99.99"))
        lv.model.fill_ratio = D("0.4")
        src_l.book_override = book([(99.95, 100)], [(99.98, 100)], venue="venue_long")
        o1 = await lv.poll_passive_order("pr1")

        lv.model.fill_ratio = D(1)
        lv.model.liquidity_fraction = D("0.05")  # 5% of visible 10 = 0.5
        src_l.book_override = None
        await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="pr2", limit_price=D("99.99"))
        src_l.book_override = book([(99.95, 10)], [(99.98, 10), (100.01, 1000)], venue="venue_long")
        o2 = await lv.poll_passive_order("pr2")
        return o1, o2

    o1, o2 = run(go())
    assert o1.status is OrderStatus.PARTIALLY_FILLED and o1.filled_quantity == D("0.4")
    assert o2.status is OrderStatus.PARTIALLY_FILLED and o2.filled_quantity == D("0.5")
    assert run(lv.get_open_orders("BTCUSDT")) == []


def test_passive_cancel_open_orders_and_snapshot_restore():
    _, lv, _, src_l, *_ = make_maker_pair(long_maker="0.00015")

    async def go():
        o1 = await lv.place_passive_order(
            "BTCUSDT", Side.BUY, D(1), client_order_id="r1",
            limit_price=D("99.99"), adverse_selection_bps=D("1.5"),
        )
        o2 = await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="r2", limit_price=D("99.98"))
        assert {o.client_order_id for o in await lv.get_open_orders("BTCUSDT")} == {"r1", "r2"}
        canceled = await lv.cancel_order("BTCUSDT", client_order_id="r2")
        assert canceled.status is OrderStatus.CANCELED
        assert [o.client_order_id for o in await lv.get_open_orders("BTCUSDT")] == ["r1"]
        # Polling a canceled order stays CANCELED with 0 fill
        src_l.book_override = book([(99.90, 100)], [(99.92, 100)], venue="venue_long")
        assert (await lv.poll_passive_order("r2")).status is OrderStatus.CANCELED

        # Snapshot with r1 resting, restore into a fresh PaperVenue, then fill r1 on trade-through
        src_l.book_override = None
        snap = lv.snapshot()
        assert "r1" in snap["resting"] and "r2" not in snap["resting"]

        restored = PaperVenue(src_l, clock=ManualClock(T0), initial_equity_usd=D(2000),
                              taker_fee=D("0.0005"), maker_fee=D("0.00015"))
        restored.restore(snap)
        assert [o.client_order_id for o in await restored.get_open_orders("BTCUSDT")] == ["r1"]
        src_l.book_override = book([(99.95, 100)], [(99.98, 100)], venue="venue_long")
        filled = await restored.poll_passive_order("r1")
        assert filled.status is OrderStatus.FILLED
        assert restored.fills[0].reference_price == D(100)
        assert filled.average_fill_price == D("99.99") * (D(1) + D("1.5") / D(10_000))
        assert await restored.get_open_orders("BTCUSDT") == []

        # Backwards compatibility: legacy snapshot without "resting" restores cleanly
        legacy_snap = dict(snap)
        legacy_snap.pop("resting")
        legacy_venue = PaperVenue(src_l, clock=ManualClock(T0), initial_equity_usd=D(2000),
                                  taker_fee=D("0.0005"), maker_fee=D("0.00015"))
        legacy_venue.restore(legacy_snap)
        assert await legacy_venue.get_open_orders("BTCUSDT") == []

    run(go())


def test_passive_cancel_while_quote_is_pending_does_not_fill(monkeypatch):
    _, lv, _, src_l, *_ = make_maker_pair()

    async def go():
        await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id="race", limit_price=D("99.99"))
        requested, released = asyncio.Event(), asyncio.Event()

        async def delayed_book(symbol, depth=50):
            requested.set()
            await released.wait()
            return book([(99.97, 100)], [(99.99, 100)], venue="venue_long")

        monkeypatch.setattr(src_l, "get_order_book", delayed_book)
        poll = asyncio.create_task(lv.poll_passive_order("race"))
        await requested.wait()
        await lv.cancel_order("BTCUSDT", client_order_id="race")
        released.set()
        assert (await poll).status is OrderStatus.CANCELED
        assert not lv.fills

    run(go())


# ---- PairExecutor: hybrid_maker --------------------------------------------------------------


def test_hybrid_maker_passive_leg_selection_determinism():
    # 1. Wider half-spread bps wins
    ex, lv, sv, src_l, src_s, *_ = make_maker_pair(mode="hybrid_maker")
    narrow = deep_book(mid=100, spread=D("0.02"), venue="venue_long")  # 1 bps half-spread
    wide = deep_book(mid=100, spread=D("0.10"), venue="venue_short")  # 5 bps half-spread
    assert run(ex._pick_passive_leg(narrow, wide)) == "short"
    assert run(ex._pick_passive_leg(wide, narrow)) == "long"

    # 2. Equal half-spread -> larger taker-maker saving wins
    ex2, *_ = make_maker_pair(
        mode="hybrid_maker",
        long_taker="0.0005", long_maker="0.0002",   # 3 bps saving
        short_taker="0.00075", short_maker="0.0002",  # 5.5 bps saving
    )
    b_l = deep_book(mid=100, spread=D("0.04"), venue="venue_long")
    b_s = deep_book(mid=100, spread=D("0.04"), venue="venue_short")
    assert run(ex2._pick_passive_leg(b_l, b_s)) == "short"

    # 3. Exact tie on both spread and saving -> defaults to "long"
    ex3, *_ = make_maker_pair(mode="hybrid_maker")
    assert run(ex3._pick_passive_leg(b_l, b_s)) == "long"


def test_hybrid_maker_entry_fill_and_immediate_taker_hedge():
    clock = ManualClock(T0)
    params = TradingSettings(
        _env_file=None,
        paper_execution_mode="hybrid_maker",
        paper_maker_timeout_seconds=10,
        paper_maker_poll_seconds=D("1"),
        paper_maker_adverse_selection_bps=D("1.5"),
    ).resolve()

    # Long book trades through at T0 + 3s (wider spread -> picked as passive leg)
    def long_book(now, call, venue, symbol):
        if now >= T0 + timedelta(seconds=3):
            return deep_book(mid=D("99.90"), spread=D("0.04"), size=1000, venue=venue, symbol=symbol, now=now)
        return deep_book(mid=D("100"), spread=D("0.08"), size=1000, venue=venue, symbol=symbol, now=now)

    src_l = ScriptedBookSource("venue_long", clock=clock, book_fn=long_book)
    src_s = FakeSource("venue_short", mid=100, size=1000, clock=clock)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    sv = PaperVenue(src_s, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    ex = PairExecutor("arb0001", Leg("long", lv, src_l._meta), Leg("short", sv, src_s._meta), clock, params)

    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    assert r.long.client_order_id == "arb0001-p0000-L-a01"  # passive entry phase "p"
    assert r.short.client_order_id == "arb0001-s0000-S-a01"  # taker hedge phase "s"
    assert clock.now() == T0 + timedelta(seconds=3)
    assert ex.pending_orders == {}
    assert run(lv.get_open_orders()) == [] and run(sv.get_open_orders()) == []
    # Long paid maker fee (1.5 bps), short paid taker fee (5 bps)
    assert lv.total_fees() == r.long.filled_quantity * r.long.order.average_fill_price * D("0.00015")
    assert sv.total_fees() == r.short.filled_quantity * r.short.order.average_fill_price * D("0.0005")
    # Delta neutral
    delta = run(ex.delta())
    assert not ex.unsafe(delta) and r.long.filled_quantity == r.short.filled_quantity


def test_hybrid_maker_partial_passive_fill_hedges_exact_qty_and_hedge_partial_heals():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="hybrid_maker", timeout_s=5)
    lv.model.maker_fill_on_touch = True
    lv.model.fill_ratio = D("0.6")
    # Short taker hedge also only fills 50% of the 0.6 -> leaves imbalance for heal()
    sv.model.fill_ratio = D("0.5")

    r = run(ex.entry_slice(0, D(100)))
    assert r.long.order.status is OrderStatus.PARTIALLY_FILLED
    assert r.short.quantity == r.long.filled_quantity  # hedged exact filled_quantity, NOT original slice qty!
    assert r.short.filled_quantity < r.long.filled_quantity
    d = run(ex.delta())
    assert ex.unsafe(d) and d.lagging_leg == "short"

    # Existing delta-heal completes the missing hedge (§27 preserved)
    sv.model.fill_ratio = D(1)
    heal_res = run(ex.heal("entry", clock.now() + timedelta(seconds=10)))
    assert heal_res.healed and not heal_res.flattened
    assert not ex.unsafe(run(ex.delta()))


def test_hybrid_maker_entry_timeout_cancels_and_refuses_then_retry_succeeds():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="hybrid_maker", timeout_s=5, poll_s="1")

    with pytest.raises(SliceRefused, match=r"^passive_maker_timeout:"):
        run(ex.entry_slice(0, D(100)))

    assert clock.now() == T0 + timedelta(seconds=5)
    assert ex.pending_orders == {}
    assert run(lv.get_open_orders()) == [] and run(sv.get_open_orders()) == []
    assert lv.fills == [] and sv.fills == []
    assert run(lv.get_order(client_order_id="arb0001-p0000-L-a01")).status is OrderStatus.CANCELED

    # Retrying slice 0 after timeout advances passive attempt to a02 and fills cleanly when market moves
    lv.model.maker_fill_on_touch = True
    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    assert r.long.client_order_id == "arb0001-p0000-L-a02"
    assert r.short.client_order_id == "arb0001-s0000-S-a01"
    assert not ex.unsafe(run(ex.delta()))


def test_hybrid_maker_exit_timeout_falls_back_to_paired_taker():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="hybrid_maker", timeout_s=4, poll_s="1")
    # Open a position first using taker override
    run(ex.entry_slice(0, D(100), execution_mode="taker"))
    assert run(ex.held_quantity(ex.long)) > 0 and run(ex.held_quantity(ex.short)) > 0

    # Normal exit with stationary book -> passive leg times out after 4s, cancels, falls back to paired taker
    r = run(ex.exit_slice(0, 1))
    assert r.fully_filled
    assert clock.now() == T0 + timedelta(seconds=4)
    assert r.long.client_order_id == "arb0001-x0000-L-a01"
    assert r.short.client_order_id == "arb0001-x0000-S-a01"
    assert r.long.order.reduce_only and r.short.order.reduce_only
    assert run(lv.get_order(client_order_id="arb0001-q0000-L-a01")).status is OrderStatus.CANCELED
    assert run(ex.held_quantity(ex.long)) == 0 and run(ex.held_quantity(ex.short)) == 0
    assert ex.pending_orders == {}


def test_hybrid_maker_poll_timeout_after_fill_still_hedges_immediately():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="hybrid_maker", timeout_s=5, poll_s="1")
    lv.model.maker_fill_on_touch = True
    lv.model.timeout_after_fill_next = 1  # poll fills, then raises ExchangeRequestError!

    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    assert r.long.order.status is OrderStatus.FILLED
    assert r.short.order.status is OrderStatus.FILLED
    assert len(lv.fills) == 1 and len(sv.fills) == 1
    assert ex.pending_orders == {}
    assert not ex.unsafe(run(ex.delta()))


# ---- PairExecutor: dual-passive ("maker") ----------------------------------------------------


def test_dual_maker_both_legs_fill_passively_with_maker_fees():
    clock = ManualClock(T0)
    params = TradingSettings(
        _env_file=None,
        paper_execution_mode="maker",
        paper_maker_timeout_seconds=15,
        paper_maker_poll_seconds=D("1"),
        paper_maker_adverse_selection_bps=D("1.5"),
    ).resolve()

    def long_book(now, call, venue, symbol):
        if now >= T0 + timedelta(seconds=2):
            return deep_book(mid=D("99.90"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)
        return deep_book(mid=D("100"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)

    def short_book(now, call, venue, symbol):
        if now >= T0 + timedelta(seconds=4):  # fills 2s after long (inside 5s grace window!)
            return deep_book(mid=D("100.10"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)
        return deep_book(mid=D("100"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)

    src_l = ScriptedBookSource("venue_long", clock=clock, book_fn=long_book)
    src_s = ScriptedBookSource("venue_short", clock=clock, book_fn=short_book)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    sv = PaperVenue(src_s, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    ex = PairExecutor("arb0001", Leg("long", lv, src_l._meta), Leg("short", sv, src_s._meta), clock, params)

    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    assert r.long.client_order_id == "arb0001-p0000-L-a01"
    assert r.short.client_order_id == "arb0001-p0000-S-a01"
    assert clock.now() == T0 + timedelta(seconds=4)
    # BOTH legs paid maker fee!
    assert lv.total_fees() == r.long.filled_quantity * r.long.order.average_fill_price * D("0.00015")
    assert sv.total_fees() == r.short.filled_quantity * r.short.order.average_fill_price * D("0.00015")
    assert ex.pending_orders == {}
    assert not ex.unsafe(run(ex.delta()))


def test_dual_maker_single_fill_cancels_unfilled_and_hedges_immediately_after_grace():
    clock = ManualClock(T0)
    params = TradingSettings(
        _env_file=None,
        paper_execution_mode="maker",
        paper_maker_timeout_seconds=20,
        paper_maker_poll_seconds=D("1"),
        paper_maker_adverse_selection_bps=D("1.5"),
    ).resolve()

    # Long fills at T0 + 3s; short NEVER trades through
    def long_book(now, call, venue, symbol):
        if now >= T0 + timedelta(seconds=3):
            return deep_book(mid=D("99.90"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)
        return deep_book(mid=D("100"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)

    src_l = ScriptedBookSource("venue_long", clock=clock, book_fn=long_book)
    src_s = FakeSource("venue_short", mid=100, size=1000, clock=clock)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    sv = PaperVenue(src_s, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    ex = PairExecutor("arb0001", Leg("long", lv, src_l._meta), Leg("short", sv, src_s._meta), clock, params)

    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    # 3s fill + 5s grace = 8s (NOT full 20s timeout!)
    assert clock.now() == T0 + timedelta(seconds=8)
    assert r.long.client_order_id == "arb0001-p0000-L-a01"
    assert r.short.client_order_id == "arb0001-s0000-S-a01"  # taker hedge
    assert run(sv.get_order(client_order_id="arb0001-p0000-S-a01")).status is OrderStatus.CANCELED
    assert lv.total_fees() == r.long.filled_quantity * r.long.order.average_fill_price * D("0.00015")
    assert sv.total_fees() == r.short.filled_quantity * r.short.order.average_fill_price * D("0.0005")
    assert ex.pending_orders == {}
    assert run(lv.get_open_orders()) == [] and run(sv.get_open_orders()) == []
    assert not ex.unsafe(run(ex.delta()))


def test_dual_maker_grace_never_exceeds_remaining_timeout():
    clock = ManualClock(T0)
    params = TradingSettings(
        _env_file=None,
        paper_execution_mode="maker",
        paper_maker_timeout_seconds=10,
        paper_maker_poll_seconds=D("1"),
    ).resolve()

    # Short fills at T0 + 8s (only 2s left of 10s timeout -> grace capped to 2s!)
    def short_book(now, call, venue, symbol):
        if now >= T0 + timedelta(seconds=8):
            return deep_book(mid=D("100.10"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)
        return deep_book(mid=D("100"), spread=D("0.02"), size=1000, venue=venue, symbol=symbol, now=now)

    src_l = FakeSource("venue_long", mid=100, size=1000, clock=clock)
    src_s = ScriptedBookSource("venue_short", clock=clock, book_fn=short_book)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    sv = PaperVenue(src_s, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    ex = PairExecutor("arb0001", Leg("long", lv, src_l._meta), Leg("short", sv, src_s._meta), clock, params)

    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    assert clock.now() == T0 + timedelta(seconds=10)
    assert r.short.client_order_id == "arb0001-p0000-S-a01"
    assert r.long.client_order_id == "arb0001-s0000-L-a01"
    assert run(lv.get_order(client_order_id="arb0001-p0000-L-a01")).status is OrderStatus.CANCELED
    assert not ex.unsafe(run(ex.delta()))


def test_dual_maker_neither_fills_entry_refuses_and_exit_falls_back_to_taker():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="maker", timeout_s=4, poll_s="1")

    with pytest.raises(SliceRefused, match=r"^passive_maker_timeout:"):
        run(ex.entry_slice(0, D(100)))
    assert clock.now() == T0 + timedelta(seconds=4)
    assert run(lv.get_order(client_order_id="arb0001-p0000-L-a01")).status is OrderStatus.CANCELED
    assert run(sv.get_order(client_order_id="arb0001-p0000-S-a01")).status is OrderStatus.CANCELED
    assert lv.fills == [] and sv.fills == [] and ex.pending_orders == {}

    # Open position via taker, then test dual-maker exit timeout fallback to paired taker
    run(ex.entry_slice(0, D(100), execution_mode="taker"))
    t_before = clock.now()
    r = run(ex.exit_slice(0, 1))
    assert r.fully_filled
    assert clock.now() == t_before + timedelta(seconds=4)
    assert r.long.client_order_id == "arb0001-x0000-L-a01"
    assert r.short.client_order_id == "arb0001-x0000-S-a01"
    assert run(lv.get_order(client_order_id="arb0001-q0000-L-a01")).status is OrderStatus.CANCELED
    assert run(sv.get_order(client_order_id="arb0001-q0000-S-a01")).status is OrderStatus.CANCELED
    assert run(ex.held_quantity(ex.long)) == 0 and run(ex.held_quantity(ex.short)) == 0


# ---- Safety bypasses: force_taker, exact_quantity, non-paper, emergency_exit, heal -----------


def test_force_taker_and_emergency_exit_bypass_maker_mode():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="maker", timeout_s=15, poll_s="1")
    # exact_quantity=True forces immediate taker (zero clock advance, phase="s")
    r_entry = run(ex.entry_slice(0, D(100), quantity=D("0.5"), exact_quantity=True))
    assert r_entry.fully_filled
    assert clock.now() == T0
    assert r_entry.long.client_order_id == "arb0001-s0000-L-a01"
    assert r_entry.short.client_order_id == "arb0001-s0000-S-a01"

    # force_taker=True on exit_slice bypasses maker mode (zero clock advance, phase="x")
    r_exit = run(ex.exit_slice(0, 2, force_taker=True))
    assert r_exit.fully_filled
    assert clock.now() == T0
    assert r_exit.long.client_order_id == "arb0001-x0000-L-a01"
    assert r_exit.short.client_order_id == "arb0001-x0000-S-a01"

    # emergency_exit_slice ALWAYS uses immediate taker (zero clock advance, phase="x")
    r_emerg = run(ex.emergency_exit_slice(1, 1))
    assert r_emerg.fully_filled
    assert clock.now() == T0
    assert r_emerg.long.client_order_id == "arb0001-x0001-L-a01"
    assert r_emerg.short.client_order_id == "arb0001-x0001-S-a01"
    assert run(ex.held_quantity(ex.long)) == 0 and run(ex.held_quantity(ex.short)) == 0


def test_non_paper_run_mode_always_forces_taker():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="maker", run_mode="testnet")
    r = run(ex.entry_slice(0, D(100)))
    assert r.fully_filled
    assert clock.now() == T0
    assert r.long.client_order_id == "arb0001-s0000-L-a01"
    assert r.short.client_order_id == "arb0001-s0000-S-a01"
    # Default make_pair() remains 100% taker backwards-compatible
    ex_def, lv_def, sv_def, *_ = make_pair()
    r_def = run(ex_def.entry_slice(0, D(100)))
    assert r_def.fully_filled
    assert r_def.long.client_order_id == "arb0001-s0000-L-a01"
    assert lv_def.total_fees() == r_def.long.filled_quantity * r_def.long.order.average_fill_price * D("0.0005")


def test_passive_sell_fill_is_capped_by_bids_at_or_above_limit():
    _, _, sv, _, src_s, *_ = make_maker_pair(short_maker="0.00015")

    async def go():
        o = await sv.place_passive_order(
            "BTCUSDT", Side.SELL, D(1), client_order_id="s_bid",
            limit_price=D("100.01"), adverse_selection_bps=D("1"),
        )
        assert o.status is OrderStatus.NEW
        src_s.book_override = book([(100.01, 0.25), (100.00, 100)], [(100.03, 100)], venue="venue_short")
        return await sv.poll_passive_order("s_bid")

    filled = run(go())
    expected = D("100.01") * (D(1) - D(1) / D(10_000))
    assert filled.status is OrderStatus.PARTIALLY_FILLED
    assert filled.filled_quantity == D("0.25")
    assert filled.average_fill_price == expected
    assert filled.fee_paid_usd == D("0.25") * expected * D("0.00015")


def test_hybrid_maker_short_passive_leg_entry_and_exit_fill():
    clock = ManualClock(T0)
    params = TradingSettings(
        _env_file=None,
        paper_execution_mode="hybrid_maker",
        paper_maker_timeout_seconds=10,
        paper_maker_poll_seconds=D("1"),
        paper_maker_adverse_selection_bps=D("1.5"),
    ).resolve()

    phase_flag = {"phase": "entry"}

    # Short has wider spread -> picked as passive leg for both entry (SELL) and exit (BUY)
    def short_book(now, call, venue, symbol):
        if phase_flag["phase"] == "entry":
            if now >= T0 + timedelta(seconds=2):
                return deep_book(mid=D("100.10"), spread=D("0.04"), size=1000, venue=venue, symbol=symbol, now=now)
            return deep_book(mid=D("100"), spread=D("0.10"), size=1000, venue=venue, symbol=symbol, now=now)
        # Exit: short buys passively at best_bid; drop book after 2s to trade through
        if now >= T0 + timedelta(seconds=4):
            return deep_book(mid=D("99.90"), spread=D("0.04"), size=1000, venue=venue, symbol=symbol, now=now)
        return deep_book(mid=D("100"), spread=D("0.10"), size=1000, venue=venue, symbol=symbol, now=now)

    src_l = FakeSource("venue_long", mid=100, size=1000, clock=clock)
    src_s = ScriptedBookSource("venue_short", clock=clock, book_fn=short_book)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    sv = PaperVenue(src_s, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.00015"))
    ex = PairExecutor("arb0001", Leg("long", lv, src_l._meta), Leg("short", sv, src_s._meta), clock, params)

    r_in = run(ex.entry_slice(0, D(100)))
    assert r_in.fully_filled
    assert r_in.short.client_order_id == "arb0001-p0000-S-a01"  # short passive
    assert r_in.long.client_order_id == "arb0001-s0000-L-a01"   # long taker hedge
    assert sv.fills[0].fee == sv.fills[0].quantity * sv.fills[0].price * D("0.00015")
    assert lv.fills[0].fee == lv.fills[0].quantity * lv.fills[0].price * D("0.0005")

    phase_flag["phase"] = "exit"
    r_out = run(ex.exit_slice(0, 1))
    assert r_out.fully_filled
    assert r_out.short.client_order_id == "arb0001-q0000-S-a01"  # short passive exit
    assert r_out.long.client_order_id == "arb0001-x0000-L-a01"   # long taker exit hedge
    assert r_out.short.order.reduce_only and r_out.long.order.reduce_only
    assert sv.fills[1].fee == sv.fills[1].quantity * sv.fills[1].price * D("0.00015")
    assert lv.fills[1].fee == lv.fills[1].quantity * lv.fills[1].price * D("0.0005")
    assert run(ex.held_quantity(ex.long)) == 0 and run(ex.held_quantity(ex.short)) == 0


def test_dual_maker_exit_dual_fill_and_single_fill_hedge():
    # Part 1: dual-passive exit where BOTH legs fill passively
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(
        mode="maker", timeout_s=10, poll_s="1", long_maker="0.00015", short_maker="0.00015"
    )
    run(ex.entry_slice(0, D(100), execution_mode="taker"))
    run(ex.entry_slice(1, D(100), execution_mode="taker"))
    lv.model.maker_fill_on_touch = True
    sv.model.maker_fill_on_touch = True
    r1 = run(ex.exit_slice(0, 2))
    assert r1.fully_filled
    assert r1.long.client_order_id == "arb0001-q0000-L-a01"
    assert r1.short.client_order_id == "arb0001-q0000-S-a01"
    assert lv.fills[-1].fee == lv.fills[-1].quantity * lv.fills[-1].price * D("0.00015")
    assert sv.fills[-1].fee == sv.fills[-1].quantity * sv.fills[-1].price * D("0.00015")

    # Part 2: dual-passive exit where only long fills passively -> short hedges via taker after 5s grace
    sv.model.maker_fill_on_touch = False
    t_before = clock.now()
    r2 = run(ex.exit_slice(1, 1))
    assert r2.fully_filled
    assert clock.now() == t_before + timedelta(seconds=6)  # 1s long fill + 5s grace
    assert r2.long.client_order_id == "arb0001-q0001-L-a01"
    assert r2.short.client_order_id == "arb0001-x0001-S-a01"
    assert run(sv.get_order(client_order_id="arb0001-q0001-S-a01")).status is OrderStatus.CANCELED
    assert run(ex.held_quantity(ex.long)) == 0 and run(ex.held_quantity(ex.short)) == 0


def test_entry_permitted_pause_mid_poll_cancels_cleanly():
    for mode in ("hybrid_maker", "maker"):
        ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode=mode, timeout_s=15, poll_s="1")
        permitted = lambda: clock.now() < T0 + timedelta(seconds=2)
        ex.entry_permitted = permitted
        lv.entry_permitted = permitted
        sv.entry_permitted = permitted

        r = run(ex.entry_slice(0, D(100)))
        assert r.long.status == "SKIPPED" and r.short.status == "SKIPPED"
        assert clock.now() == T0 + timedelta(seconds=2)  # stopped early on pause, did not wait 15s
        assert ex.pending_orders == {}
        assert run(lv.get_open_orders()) == [] and run(sv.get_open_orders()) == []
        assert lv.fills == [] and sv.fills == []


def test_resolve_pending_cancels_restored_passive_order():
    ex, lv, sv, src_l, src_s, clock, params = make_maker_pair(mode="hybrid_maker")

    async def go():
        cid = client_order_id("arb0001", 0, "long", 1, "p")
        await lv.place_passive_order("BTCUSDT", Side.BUY, D(1), client_order_id=cid, limit_price=D("99.99"))
        snap = lv.snapshot()

        # Simulate restart into a fresh PaperVenue + PairExecutor with cid still in pending_orders
        lv2 = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.0002"))
        lv2.restore(snap)
        ex2 = PairExecutor("arb0001", Leg("long", lv2, src_l._meta), Leg("short", sv, src_s._meta), clock, params)
        ex2.pending_orders[cid] = "long"

        assert len(await lv2.get_open_orders("BTCUSDT")) == 1
        ok = await ex2.resolve_pending(cancel_open=True)
        assert ok is True
        assert ex2.pending_orders == {}
        assert await lv2.get_open_orders("BTCUSDT") == []
        assert (await lv2.get_order(client_order_id=cid)).status is OrderStatus.CANCELED

    run(go())


def test_non_paper_venue_forces_taker():
    clock = ManualClock(T0)
    params = TradingSettings(_env_file=None, paper_execution_mode="maker").resolve()
    src_l = FakeSource("venue_long", clock=clock)
    src_s = FakeSource("venue_short", clock=clock)
    lv = PaperVenue(src_l, clock=clock, initial_equity_usd=D(2000), taker_fee=D("0.0005"), maker_fee=D("0.0002"))
    # Short leg is a raw non-PaperVenue ExchangeAdapter
    ex = PairExecutor("arb0001", Leg("long", lv, src_l._meta), Leg("short", src_s, src_s._meta), clock, params)
    assert ex._resolve_execution_mode(None) == "taker"
    assert ex._resolve_execution_mode("maker") == "taker"
    assert ex._resolve_execution_mode("hybrid_maker") == "taker"
