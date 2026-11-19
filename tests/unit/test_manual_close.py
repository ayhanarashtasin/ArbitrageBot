"""The operator's /close: one trade, closed now with paired reduce-only slices, in any mode (project.md section 85)."""

import asyncio
from datetime import timedelta

import pytest

from app.domain.trade import TradeState
from app.execution import engine as engine_module
from app.execution.engine import ManualCloseRefused
from tests.execution.test_scanner import Rig
from tests.unit.test_telegram_commands import PAPER, FakeTelegram, init_market, message, tap, telegram


def opened_trade():
    rig = init_market()
    active = asyncio.run(rig.scanner.open_route("INIT", "L", "S", request={"source": "test"}))
    assert active.state is TradeState.HEDGED_OPEN
    return rig, active


def run_until_closed(rig, trade_id, steps=40):
    for _ in range(steps):
        asyncio.run(rig.engine.run_once())  # no clock advance: every manual slice is already due
        if rig.repo.get_trade(trade_id).state == "CLOSED":
            return rig.repo.get_trade(trade_id)
    pytest.fail(f"{trade_id} did not close")


def test_manual_close_reduces_both_legs_now_and_closes_the_trade():
    rig, active = opened_trade()
    now = rig.clock.now()
    assert asyncio.run(rig.engine.request_close(active.id, actor="telegram:1")) == "closing"
    assert active.state is TradeState.EXITING and active.exit_mode == "manual"
    assert active.exit_plan.slices > 1 and active.exit_plan.end == now  # every slice due at once
    assert asyncio.run(rig.engine.request_close(active.id, actor="telegram:1")) == "already_closing"
    assert rig.engine.recommended_delay() == 2.0
    trade = run_until_closed(rig, active.id)
    assert trade.exit_reason == "manual_close" and rig.clock.now() == now
    orders = rig.repo.orders_for(active.id)
    for leg in ("long", "short"):
        opened = sum(o.filled_quantity for o in orders if o.leg == leg and not o.reduce_only)
        closed = sum(o.filled_quantity for o in orders if o.leg == leg and o.reduce_only)
        assert opened == closed > 0
    audit, = [a for a in rig.repo.audit_for(active.id) if a.kind == "manual_close"]
    assert audit.data == {"actor": "telegram:1", "from_state": "HEDGED_OPEN"}
    with pytest.raises(ManualCloseRefused, match="not an open trade"):
        asyncio.run(rig.engine.request_close(active.id, actor="telegram:1"))


def test_a_manual_close_survives_a_restart():
    rig, active = opened_trade()
    asyncio.run(rig.engine.request_close(active.id, actor="telegram:1"))
    asyncio.run(rig.engine.run_once())
    rig.engine.active.clear()
    assert asyncio.run(rig.engine.recover()) == []
    restored = rig.engine.active[active.id]
    assert restored.state is TradeState.EXITING and restored.exit_mode == "manual"
    assert restored.exit_plan.interval == timedelta(0) and restored.exit_done >= 1
    assert run_until_closed(rig, active.id).exit_reason == "manual_close"


def test_closing_a_bot_trade_mid_entry_stops_the_entry_and_closes_what_it_holds():
    rig = Rig()
    assert rig.scan().opened == ["arb0001"]
    for _ in range(3):  # a few of the six-hour entry's slices
        rig.clock.advance(minutes=40)
        asyncio.run(rig.engine.run_once())
    active = rig.engine.active["arb0001"]
    assert active.state is TradeState.ENTERING and 0 < active.entry_done < active.entry_plan.slices
    assert asyncio.run(rig.engine.request_close("arb0001", actor="telegram:1")) == "closing"
    trade = run_until_closed(rig, "arb0001")
    assert trade.exit_reason == "manual_close"
    entered = len([o for o in rig.repo.orders_for("arb0001") if not o.reduce_only])
    for _ in range(3):
        rig.clock.advance(minutes=40)
        asyncio.run(rig.engine.run_once())
    assert len([o for o in rig.repo.orders_for("arb0001") if not o.reduce_only]) == entered  # no entry after close


def test_manual_close_refuses_busy_or_unconfirmed_trades(monkeypatch):
    rig, active = opened_trade()
    active.unresolved["cid-1"] = "long"
    with pytest.raises(ManualCloseRefused, match="orders still being confirmed"):
        asyncio.run(rig.engine.request_close(active.id, actor="t"))
    active.unresolved.clear()
    monkeypatch.setattr(engine_module, "MANUAL_CLOSE_LOCK_SECONDS", 0.05)

    async def busy():
        async with active.step_lock:
            await rig.engine.request_close(active.id, actor="t")

    with pytest.raises(ManualCloseRefused, match="busy"):
        asyncio.run(busy())
    assert active.state is TradeState.HEDGED_OPEN and active.exit_mode is None


def test_close_from_telegram_lists_trades_closes_on_tap_and_reports_the_result():
    rig, active = opened_trade()
    fake = FakeTelegram([[message(rig.clock, "/close", update_id=1), message(rig.clock, "/close arb9", update_id=2)],
                         tap("Close arb0001", update_id=3)])
    fake.hold = lambda: rig.repo.get_trade(active.id).state != "CLOSED"
    commands = telegram(rig, fake, settle_seconds=10, poll_seconds=0.01)

    async def run():
        async def drive():  # stands in for the runner's per-trade loop
            while rig.repo.get_trade(active.id).state != "CLOSED":
                await rig.engine.run_once()
                await asyncio.sleep(0.01)

        driver = asyncio.create_task(drive())
        await commands.run(fake.stop)
        await asyncio.wait_for(driver, 10)

    asyncio.run(run())
    assert [b["text"] for b in fake.menus[0]["buttons"]] == ["Close arb0001 INIT (Long L / Short S)", "Cancel"]
    assert fake.replies[1] == PAPER + "No open trade arb9. See /trades."
    assert fake.answers == ["Closing…"]
    assert PAPER + "Closing arb0001 now with paired reduce-only orders." in fake.replies
    assert fake.replies[-1].startswith(PAPER + "Closed arb0001 (INIT). Result: ") and " USD (funding " in fake.replies[-1]
    assert rig.repo.get_trade(active.id).exit_reason == "manual_close"


def test_close_with_nothing_open_says_so():
    rig = Rig()
    fake = FakeTelegram([[message(rig.clock, "/close")]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.replies == [PAPER + "No open trades to close."] and fake.menus == []
