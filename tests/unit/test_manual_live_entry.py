"""A manual LIVE trade (project.md section 84): real orders, sent back to back by the risk loop.

The exchanges are simulated behind the signed-client interface (SimPrivate, as in tests/execution/test_live.py), so
the real scanner, engine, pair executor and LiveVenue legs run exactly as they would against an exchange.
"""

import asyncio
from decimal import Decimal as D

import pytest

from app.core.config import ZeroDeltaSettings
from app.core.trading_config import TradingSettings
from app.domain.trade import TradeState
from app.execution.engine import TradeEngine
from app.execution.venue_provider import LiveVenueProvider
from app.workers.scanner import ManualEntryRejected, Scanner
from tests.execution.test_live import SimPrivate
from tests.execution.test_scanner import Rig, calm_closes, wild_closes
from tests.unit.helpers import book
from tests.unit.test_runtime import live_kw
from tests.unit.test_telegram_commands import FakeTelegram, hold, message, tap, telegram

LIVE = "[LIVE] "
REQUEST = {"source": "telegram", "user_id": 1, "update_id": 7}


def live_rig(**params_kw):
    """The scanner rig of the paper tests, switched to live mode with two simulated exchange accounts."""
    rig = Rig(closes=wild_closes())
    kw = {**live_kw(), "target_notional_per_leg_usd": 500, "min_expected_net_edge_bps": 1, "vol_min_observations": 200,
          "sweep_delay_seconds": 0, "max_concurrent_trades": 2, "max_notional_per_venue_usd": 5000,
          "max_notional_per_asset_usd": 5000, "max_total_gross_notional_usd": 10000, **params_kw}
    rig.params = TradingSettings(_env_file=None, **kw).resolve()
    rig.venue = {name: SimPrivate(name, source, rig.clock) for name, source in rig.src.items()}
    rig.provider = LiveVenueProvider(rig.src.get, rig.venue, rig.clock, rig.repo)
    rig.provider.ready = set(rig.venue)
    rig.engine = new_engine(rig)
    rig.scanner = Scanner(params=rig.params, zd_settings=ZeroDeltaSettings(_env_file=None), zd=rig.zd,
                          source_for_venue=rig.src.get, repo=rig.repo, engine=rig.engine, notifier=rig.notifier,
                          clock=rig.clock, execution_venue=rig.provider.tradable_venue)
    assert rig.scan().opened == []  # the bot itself waits for calm
    assert rig.scanner.last_top_pairs[0]["entry_id"]  # live mode publishes the routes its live venues can trade
    for source in rig.src.values():
        source.candle_closes = calm_closes()
    return rig


def new_engine(rig):
    return TradeEngine(params=rig.params, repo=rig.repo, clock=rig.clock, killswitch=rig.kill, notifier=rig.notifier,
                       provider=rig.provider)


def venue_qty(rig, name):
    pos = asyncio.run(rig.venue[name].paper.get_position("BTCUSDT"))
    return pos.quantity if pos else D(0)


def steps(rig, active, n):
    for _ in range(n):
        asyncio.run(rig.engine.run_once())
        if active.state is not TradeState.ENTERING:
            return


def test_a_manual_live_trade_sends_every_slice_now_without_the_strategy_gates_or_slippage_limit():
    rig = live_rig(min_expected_net_edge_bps=5000)  # the bot's own profit gate would refuse this trade
    rig.src["L"].candle_closes = wild_closes()  # and its volatility gate would wait
    # $100 slices walk a second price level: about 13 bps of slippage, above the 4 bps limit, but absorbable.
    rig.src["L"].book_override = book([(99.99, 100)], [(100.01, 0.3), (100.2, 100)], venue="L", now=rig.clock.now())
    active = asyncio.run(rig.scanner.open_route("BTC", "L", "S", request=REQUEST))
    assert active.state is TradeState.ENTERING and active.manual and active.manual_live
    assert {"expected_net_edge", "low_vol_score", "long_slippage"} <= set(active.rules_ignored)
    trade = rig.repo.get_trade(active.id)
    assert trade.run_mode == "live" and trade.context["manual"] and trade.context["manual_mode"] == "live"
    assert trade.context["decision"]["admitted_as"] == "manual_live"
    assert trade.context["manual_request"] == REQUEST
    assert any(a.kind == "manual_live_entry" for a in rig.repo.audit_for(active.id))
    plan = active.entry_plan
    assert plan.slices == 5 and plan.end == plan.start  # $500 in $100 slices, every one due now
    assert rig.engine.recommended_delay() == 2.0
    now = rig.clock.now()
    steps(rig, active, plan.slices + 2)
    assert active.state is TradeState.HEDGED_OPEN and active.entry_done == plan.slices
    assert rig.clock.now() == now  # no scheduled wait between slices
    assert venue_qty(rig, "L") == -venue_qty(rig, "S") > 0  # equal, opposite, on the venues themselves
    orders = rig.repo.orders_for(active.id)
    assert len(orders) == 2 * plan.slices and not any(o.reduce_only for o in orders)


def test_a_manual_live_entry_that_cannot_finish_stops_at_its_deadline_and_keeps_the_hedged_part():
    rig = live_rig()
    active = asyncio.run(rig.scanner.open_route("BTC", "L", "S", request=REQUEST))
    steps(rig, active, 2)
    assert active.entry_done == 2
    rig.src["L"].book_override = book([(99.99, 100)], [(100.01, D("0.01"))], venue="L", now=rig.clock.now())
    steps(rig, active, 3)  # the book cannot absorb a slice: the entry waits instead of sending a one-sided order
    assert active.state is TradeState.ENTERING and active.entry_done == 2
    rig.clock.advance(minutes=5)
    rig.src["L"].book_override = None
    steps(rig, active, 2)
    assert active.state is TradeState.HEDGED_OPEN and active.entry_done == 2
    stopped = rig.repo.get_trade(active.id).context["entry_stopped"]
    assert stopped["reason"] == "manual_entry_time_limit" and stopped["slices_done"] == 2
    assert venue_qty(rig, "L") == -venue_qty(rig, "S") > 0


def test_a_restart_mid_entry_finishes_a_live_manual_entry_instead_of_unwinding_it():
    rig = live_rig()
    active = asyncio.run(rig.scanner.open_route("BTC", "L", "S", request=REQUEST))
    steps(rig, active, 2)
    rig.engine = new_engine(rig)  # a new process on the same database and the same venues
    assert asyncio.run(rig.engine.recover()) == []
    restored = rig.engine.active[active.id]
    assert restored.manual and restored.manual_live and restored.state is TradeState.ENTERING
    steps(rig, restored, 6)
    assert restored.state is TradeState.HEDGED_OPEN and restored.entry_done == restored.entry_plan.slices
    assert not any(o.reduce_only for o in rig.repo.orders_for(active.id))


@pytest.mark.parametrize(("case", "reason"), [
    ("paused", "paused by the kill switch"),
    ("venue_not_ready", "no longer available"),
    ("blocked", r"New trades are blocked: live: 1 venue\(s\) passed"),
    ("other_underlying", "Safety checks did not pass. No orders were sent."),
    ("dashboard", "only in paper mode"),
])
def test_a_manual_live_trade_is_refused_by_the_kill_switch_readiness_and_safety_checks(case, reason):
    rig = live_rig()
    if case == "paused":
        rig.kill.pause("operator", "test")
    elif case == "venue_not_ready":
        rig.provider.ready = {"L"}
    elif case == "blocked":
        rig.engine.entry_block = "live: 1 venue(s) passed the readiness check, two are needed"
    elif case == "other_underlying":
        rig.src["S"].book_override = book([(119.99, 100)], [(120.01, 100)], venue="S", now=rig.clock.now())
    with pytest.raises(ManualEntryRejected, match=reason):
        if case == "dashboard":
            asyncio.run(rig.scanner.open_market_paper(rig.scanner.last_top_pairs[0]["entry_id"]))
        else:
            asyncio.run(rig.scanner.open_route("BTC", "L", "S", request=REQUEST))
    assert rig.repo.all_trades() == [] and all(not v.placed for v in rig.venue.values())


def test_a_live_coin_keeps_one_manual_trade_whatever_the_route():
    """Paper allows one manual trade per route (project.md section 86); live does not. A real venue holds one position
    per coin, so two routes sharing a venue would merge or cancel their legs."""
    rig = live_rig()
    hold(rig, "arb0009", "Gate", "OKX", asset="BTC", run_mode="live")
    with pytest.raises(ManualEntryRejected,
                       match=r"BTC Long Gate / Short OKX is already open \(arb0009\)\. One live trade per coin\."):
        asyncio.run(rig.scanner.open_route("BTC", "L", "S", request=REQUEST))
    assert [t.id for t in rig.repo.all_trades()] == ["arb0009"] and all(not v.placed for v in rig.venue.values())
    fake = FakeTelegram([[message(rig.clock, "/open live btc")]])
    asyncio.run(telegram(rig, fake, live_trading=True).run(fake.stop))
    assert fake.menus == [] and fake.replies == [
        LIVE + "BTC already has an open trade arb0009 (Long Gate / Short OKX). One live trade per coin. "
        "Nothing was opened."]


def test_open_live_from_telegram_reports_the_filled_entry():
    rig = live_rig()
    fake = FakeTelegram([[message(rig.clock, "/open live btc")], tap("1)")])
    fake.hold = lambda: not rig.repo.all_trades() or rig.repo.all_trades()[0].state == "ENTERING"
    commands = telegram(rig, fake, live_trading=True, settle_seconds=10, poll_seconds=0.01)

    async def run():
        async def drive():  # stands in for the runner's per-trade loop
            while not rig.repo.all_trades() or rig.repo.all_trades()[0].state == "ENTERING":
                await rig.engine.run_once()
                await asyncio.sleep(0.01)

        driver = asyncio.create_task(drive())
        await commands.run(fake.stop)
        await asyncio.wait_for(driver, 10)

    asyncio.run(run())
    menu, = fake.menus
    assert menu["text"].startswith(LIVE + "BTC: choose a route") and "real money" in menu["text"]
    assert [b["text"] for b in menu["buttons"]] == ["1) LIVE: Long L / Short S", "Cancel"]
    assert any(r.startswith(LIVE + "BTC live entry arb0001 started: 5 paired orders of up to $100 per leg")
               for r in fake.replies)
    assert fake.replies[-1].startswith(LIVE + "Opened BTC live trade arb0001.\nLong: L\nShort: S\n"
                                       "5 of 5 paired orders filled.")


@pytest.mark.parametrize(("text", "reply"), [
    ("/open live BTC", "Live trading from Telegram is off. Set TELEGRAM_LIVE_COMMANDS_ENABLED=true"),
    ("/open paper BTC", "Refused: this bot runs in LIVE mode and has no paper account."),
    ("/resume", "Live trading from Telegram is off, so /resume is not available here."),
])
def test_a_live_bot_without_the_telegram_live_switch_refuses_real_money_commands(text, reply):
    rig = live_rig()
    rig.kill.pause("operator", "test")
    fake = FakeTelegram([[message(rig.clock, text)]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.replies == [LIVE + fake.replies[0][len(LIVE):]] and reply in fake.replies[0]
    assert fake.menus == [] and rig.repo.all_trades() == [] and not rig.kill.entries_allowed


def test_a_live_bot_still_lets_the_operator_pause_and_close_without_the_live_switch():
    rig = live_rig()
    active = asyncio.run(rig.scanner.open_route("BTC", "L", "S", request=REQUEST))
    steps(rig, active, 6)
    fake = FakeTelegram([[message(rig.clock, "/pause", update_id=1), message(rig.clock, "/close", update_id=2)],
                         tap("Close arb0001", update_id=3)])
    asyncio.run(telegram(rig, fake, settle_seconds=0, poll_seconds=0).run(fake.stop))
    assert not rig.kill.entries_allowed and fake.replies[0].startswith(LIVE + "New trades paused")
    assert active.state is TradeState.EXITING and active.exit_mode == "manual"


def test_a_venue_refusal_before_any_order_is_reported_with_its_reason():
    from app.domain.market import Side
    rig = live_rig()
    asyncio.run(rig.venue["L"].paper.place_order("BTCUSDT", Side.BUY, D("0.5"), client_order_id="by-hand"))
    fake = FakeTelegram([[message(rig.clock, "/open live BTC")], tap("1)")])
    asyncio.run(telegram(rig, fake, live_trading=True).run(fake.stop))
    assert fake.replies[-1].startswith(LIVE + "BTC (Long L / Short S) not opened: L: an existing BTCUSDT position")
    assert fake.replies[-1].endswith("Check /trades before retrying.")
    assert rig.repo.all_trades() == [] and rig.venue["S"].placed == []
