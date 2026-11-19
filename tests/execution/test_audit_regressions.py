"""Fault regressions from the November audit. Fake venues and in-memory SQLite only."""

import asyncio
from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.core.health import Health
from app.domain.market import OrderStatus, Side
from app.domain.trade import TradeState as S
from app.exchanges.base import ExchangeRequestError
from app.exchanges.private.base import AuthError, FundingIncome
from app.execution.paper import PaperFill
from app.workers.runner import Runner
from tests.execution.test_engine import World, enter_fully, run
from tests.execution.test_live import LiveWorld, enter_fully as enter_live
from tests.execution.test_scanner import Rig
from tests.unit.helpers import candles


@pytest.mark.parametrize("failure_state", [S.DEGRADED, S.RECONCILING, S.ERROR])
@pytest.mark.parametrize("mode", ["normal", "controlled", "emergency"])
def test_exit_schedule_survives_a_restart_in_a_failure_state(failure_state, mode):
    w = World()
    enter_fully(w)
    a = w.engine.active["arb0001"]
    run(w.engine._begin_exit(a, mode, "audit"))
    run(w.engine._run_exit(a))
    w.engine._persist_accounts(a)  # the completed cycle's durable account snapshot
    a.resume_state = S.EXITING
    w.repo.merge_context(a.id, resume_state="EXITING")
    w.engine._set(a, S.DEGRADED, "venue outage")
    if failure_state != S.DEGRADED:
        w.engine._set(a, failure_state, "outage continues")
    original_plan = a.exit_plan
    restored = w.new_engine()
    assert run(restored.recover()) == []
    b = restored.active[a.id]
    assert b.exit_plan == original_plan and b.exit_generation == a.exit_generation
    for _ in range(12):
        w.clock.advance(minutes=30)
        w.step(restored)
        if b.state == S.CLOSED:
            break
    assert b.state == S.CLOSED


def test_exit_without_a_persisted_schedule_fails_closed_instead_of_hanging():
    w = World()
    enter_fully(w)
    a = w.engine.active["arb0001"]
    run(w.engine._begin_exit(a, "normal", "audit"))
    w.repo.merge_context(a.id, exit=None)
    restored = w.new_engine()
    assert run(restored.recover()) == [a.id]
    assert w.state() == S.MANUAL_INTERVENTION_REQUIRED


def test_inconsistent_paper_account_snapshot_is_not_silently_treated_as_venue_truth():
    w = World()
    a = w.open()
    w.step()
    state = w.repo.load_paper_account(a.executor.long.venue.paper_key)
    state["positions"] = {}
    w.repo.save_paper_account(a.executor.long.venue.paper_key, state)
    restored = w.new_engine()
    assert run(restored.recover()) == [a.id]
    assert w.state() == S.MANUAL_INTERVENTION_REQUIRED


def test_an_uncertain_repair_is_persisted_and_prevents_additional_repairs_even_after_restart():
    w = World(share_venues=True)
    a = w.open()
    run(a.executor.long.venue.place_order("BTCUSDT", Side.BUY, D(1), client_order_id="seed"))
    sent = []
    short = a.executor.short.venue
    original = short.get_order

    async def delayed(*args, client_order_id, **kwargs):
        sent.append(client_order_id)
        raise ExchangeRequestError("accepted but response and lookup are unavailable")

    async def unavailable(*args, **kwargs):
        raise ExchangeRequestError("lookup unavailable")

    short.place_order, short.get_order = delayed, unavailable
    run(w.engine._heal(a, S.ENTERING, entry=True))
    assert len(sent) == 1 and a.unresolved == {sent[0]: "short"}
    assert w.repo.get_trade(a.id).context["unresolved_orders"] == a.unresolved
    run(w.engine._heal(a, S.ENTERING, entry=True))
    assert len(sent) == 1 and run(a.executor.held_quantity(a.executor.long)) == 1
    restored = w.new_engine()
    assert run(restored.recover()) == []
    assert restored.active[a.id].unresolved == {sent[0]: "short"}
    w.step(restored)
    assert len(sent) == 1
    short.get_order = original


def test_an_authentication_failure_is_not_confirmation_that_an_order_was_absent():
    w = World()
    a = w.open()

    async def denied(*args, **kwargs):
        raise AuthError("permission revoked")

    a.executor.long.venue.get_order = denied
    order, status = run(a.executor._query_final(a.executor.long, "unknown"))
    assert order is None and status == "UNRESOLVED"


@pytest.mark.parametrize("flatten", [False, True])
def test_pause_or_flatten_arriving_during_entry_gates_prevents_submission(flatten):
    w = World()
    a = w.open()
    w.engine.params = w.params.model_copy(update={"entry_slice_gates": True})

    async def pause(*args):
        (w.kill.flatten if flatten else w.kill.pause)("audit", "operator action during gate")
        return None

    w.engine._slice_gates = pause
    w.step()
    assert w.repo.orders_for(a.id) == [] and a.entry_done == 0


def test_a_pause_during_executors_book_fetch_also_prevents_submission():
    w = World()
    a = w.open()
    original = a.executor.books

    async def paused_books():
        result = await original()
        w.kill.pause("audit", "pause during last sizing request")
        return result

    a.executor.books = paused_books
    w.step()
    assert w.repo.orders_for(a.id) == [] and a.entry_done == 0


def test_live_equity_protection_uses_the_current_book_not_a_cached_mark():
    w = LiveWorld()
    enter_live(w)
    a = w.engine.active["arb0001"]
    w.src["L"].mid = w.src["S"].mid = D(82)
    w.clock.advance(seconds=15)
    obs = run(w.engine.observe(a))
    assert obs.long_equity / a.baseline_long < D("0.30")
    assert obs.long_equity == run(a.executor.long.venue.get_account_equity()).equity_usd
    w.step()
    assert a.exit_mode == "controlled"


def test_later_executions_update_one_ledger_aggregate_without_double_counting():
    w = LiveWorld()
    a = w.open()
    leg, private = a.executor.long, w.venue["L"]
    private.paper.model.fill_ratio = D("0.5")
    cid = "arb0001-s0000-L-a01"
    run(leg.venue.place_order("BTCUSDT", Side.BUY, D(1), client_order_id=cid))
    run(w.engine._sync_orders(a))
    assert sum(o.quantity for o in a.ledger) == D("0.5")
    w.clock.advance(seconds=1)
    price, fee = D("100.01"), D("0.0250025")
    private.paper._apply_fill("BTCUSDT", Side.BUY, D("0.5"), price, fee)
    private.paper.fills.append(PaperFill(cid, "BTCUSDT", Side.BUY, D("0.5"), price, fee, w.clock.now(), D(100)))
    old = private.paper._orders[cid]
    private.paper._orders[cid] = old.model_copy(update={"status": OrderStatus.FILLED,
        "filled_quantity": D(1), "fee_paid_usd": fee * 2})
    leg.venue._position_cache = None
    for _ in range(3):
        run(w.engine._sync_orders(a))
    assert len(a.ledger) == 1 and a.ledger[0].quantity == 1 and a.ledger[0].fee == fee * 2
    assert w.repo.orders_for(a.id)[0].filled_quantity == 1
    from app.persistence.models import Fill
    with w.repo.session() as session:
        saved = session.query(Fill).filter(Fill.client_order_id == cid).all()
    assert len(saved) == 1 and saved[0].quantity == 1


def test_emergency_exit_closes_readable_leg_and_retries_missing_leg_without_abandoning_it():
    w = World()
    a = w.open()
    w.step()
    short = a.executor.short.venue
    short.connected = False
    w.kill.flatten("audit", "explicit emergency during outage")
    for _ in range(20):
        w.step()
        w.clock.advance(seconds=10)
    assert a.state == S.EXITING and a.exit_wait
    assert run(a.executor.held_quantity(a.executor.long)) == 0
    assert short._positions["BTCUSDT"].quantity < 0
    short.connected = True
    for _ in range(5):
        w.step()
        w.clock.advance(seconds=5)
    assert a.state == S.CLOSED and run(a.executor.held_quantity(a.executor.short)) == 0


def test_stopped_observations_age_from_live_to_last_known_to_unavailable():
    w = World()
    enter_fully(w)
    a = w.engine.active["arb0001"]
    run(w.engine.observe(a))
    assert w.engine.live_valuation(a)[1]["status"] == "live"
    # A hedged trade is re-priced every 15 s: between checks the latest prices are current, not "last-known"
    # (final check 2026-11-19: the 3 s order-data limit labelled every open trade last-known).
    w.clock.advance(seconds=20)
    assert w.engine.live_valuation(a)[1]["status"] == "live"
    w.clock.advance(seconds=41)  # 61 s without a check: the checks stopped
    assert w.engine.live_valuation(a)[1]["status"] == "last_known_prices"
    w.clock.advance(hours=1)
    pnl, how = w.engine.live_valuation(a)
    assert not pnl.complete and how["status"] == "unavailable"


def test_old_candles_cannot_open_a_trade_or_add_a_slice():
    r = Rig()
    old = candles([100] * 650, start=r.clock.now() - timedelta(days=30))

    async def stale(*args, **kwargs):
        return old

    r.src["L"].get_closed_candles = stale
    assert r.scan().opened == []
    assert not r.repo.all_trades()
    r = Rig()
    r.scan()
    a = r.engine.active["arb0001"]
    r.src["L"].get_closed_candles = stale
    run(r.engine.run_once())
    assert a.entry_done == 0 and a.gate_wait == "volatility_score_unavailable"


def test_recovered_manual_and_unmanaged_trades_keep_engine_health_red():
    w = World()
    enter_fully(w)
    a = w.engine.active["arb0001"]
    w.engine._set(a, S.MANUAL_INTERVENTION_REQUIRED, "requires operator")
    restored = w.new_engine()
    assert run(restored.recover()) == [a.id]
    health = Health(w.clock)
    runner = Runner(settings=None, params=w.params, repo=w.repo, engine=restored,
                    scanner=None, notifier=w.notifier, health=health, clock=w.clock)
    runner.mark_engine_health()
    assert not health.snapshot()["engine"]["ok"]
    assert a.id in health.snapshot()["engine"]["detail"]


def test_service_monitoring_repeats_fast_trades_while_another_trade_is_still_blocked():
    from tests.execution.fakes import FakeSource
    from tests.execution.test_engine import HangingSource
    from tests.unit.helpers import make_pair_analytics

    w = World()
    hanging = HangingSource("L", 100, clock=w.clock)
    w.src.update({"L": hanging, "L2": FakeSource("L2", clock=w.clock, asset="ETH"),
                  "S2": FakeSource("S2", clock=w.clock, rate_per_hour="0.0001", asset="ETH")})

    async def scenario():
        first = await w.engine.open_trade(make_pair_analytics("L", "S"), {})
        second = await w.engine.open_trade(make_pair_analytics("L2", "S2", asset="ETH"), {})
        runner = Runner(settings=None, params=w.params, repo=w.repo, engine=w.engine, scanner=None,
                        notifier=w.notifier, health=Health(w.clock), clock=w.clock)
        hanging.block = asyncio.Event()
        repeated = asyncio.Event()
        counts = {first.id: 0, second.id: 0}
        original = w.engine.step

        async def counted(active):
            counts[active.id] += 1
            result = await original(active)
            if counts[second.id] >= 3:
                repeated.set()
            return result

        async def yield_only(seconds):
            await asyncio.sleep(0)

        w.engine.step, runner._sleep = counted, yield_only
        supervisor = asyncio.create_task(runner.engine_loop())
        try:
            await asyncio.wait_for(repeated.wait(), timeout=5)
            assert counts[first.id] == 1 and counts[second.id] >= 3
            assert first.last_obs is None and second.last_obs is not None
        finally:
            runner.stop()
            hanging.block.set()
            await asyncio.wait_for(supervisor, timeout=5)
        assert all(t.done() for t in runner._trade_tasks.values())

    run(scenario())


def test_cancelling_an_inflight_submission_keeps_durable_order_intent_for_recovery():
    w = World(share_venues=True)
    a = w.open()

    async def scenario():
        sent = asyncio.Event()

        async def hanging(*args, **kwargs):
            sent.set()
            await asyncio.Event().wait()

        a.executor.long.venue.place_order = hanging
        task = asyncio.create_task(a.executor.entry_slice(0, D(100)))
        await sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    cid = "arb0001-s0000-L-a01"
    assert a.unresolved.get(cid) == "long"
    assert w.repo.get_trade(a.id).context["unresolved_orders"][cid] == "long"


def test_a_slow_risk_step_is_not_hidden_by_the_supervisors_heartbeat():
    import time
    w = World()
    a = w.open()
    health = Health(w.clock)
    runner = Runner(settings=None, params=w.params, repo=w.repo, engine=w.engine, scanner=None,
                    notifier=w.notifier, health=health, clock=w.clock)
    runner._step_started[a.id] = time.monotonic() - 31
    runner.mark_engine_health()
    assert not health.snapshot()["engine"]["ok"]
    assert "risk step running" in health.snapshot()["engine"]["detail"]


def test_a_payment_between_poll_and_close_is_booked_and_later_payments_reconcile_after_restart():
    w = LiveWorld()
    enter_live(w)
    a = w.engine.active["arb0001"]
    w.step()
    w.clock.advance(seconds=1)
    at = w.clock.now()
    w.venue["S"].funding.append(FundingIncome(at, "BTCUSDT", D("0.42"), "USDT", "first"))
    w.kill.flatten("audit", "close just after settlement")
    for _ in range(20):
        w.step()
        if a.state == S.CLOSED:
            break
        w.clock.advance(seconds=10)
    assert a.state == S.CLOSED
    before = w.repo.get_trade(a.id).pnl
    assert D(before["funding_pnl"]) == D("0.42")
    # The venue publishes another transaction later, with its original settlement timestamp.
    w.venue["S"].funding.append(FundingIncome(at, "BTCUSDT", D("-0.12"), "USDT", "late"))
    w.venue["S"].funding.append(FundingIncome(w.clock.now() + timedelta(hours=1), "BTCUSDT", D(50), "USDT", "next-trade"))
    restored = w.new_engine()
    for _ in range(2):
        run(restored.reconcile_closed_funding(force=True))
    after = w.repo.get_trade(a.id).pnl
    assert D(after["funding_pnl"]) == D("0.30")
    assert D(after["total_realized_pnl"]) == D(before["total_realized_pnl"]) - D("0.12")
    assert len(w.repo.funding_payments(a.id)) == 2
    assert a.id not in restored.active


def test_legacy_timestamp_only_funding_is_adopted_without_booking_it_twice():
    w = LiveWorld()
    enter_live(w)
    a = w.engine.active["arb0001"]
    at = w.clock.now()
    # Old engine saved a payment, then crashed before saving its venue account snapshot.
    w.repo.add_funding_payment(a.id, "S", "BTCUSDT", at, D(0), D(0), D("0.42"), D("0.42"))
    w.venue["S"].funding.append(FundingIncome(at, "BTCUSDT", D("0.42"), "USDT", "legacy-ref"))
    assert w.restart() == []
    restored = w.engine.active[a.id]
    w.advance_and_step(minutes=11)
    assert sum(record.actual for record in restored.funding_ledger) == D("0.42")
    assert len(w.repo.funding_payments(a.id)) == 1
    assert w.repo.get_trade(a.id).context["live_funding_refs"]["short"] == ["legacy-ref"]


def test_distinct_live_funding_records_at_the_same_timestamp_are_both_counted_once():
    w = LiveWorld()
    enter_live(w)
    a = w.engine.active["arb0001"]
    at = w.clock.now()
    for ref in ("one", "two"):
        w.venue["S"].funding.append(FundingIncome(at, "BTCUSDT", D("0.1"), "USDT", ref))
    for _ in range(2):
        w.advance_and_step(minutes=11)
    assert sum(record.actual for record in a.funding_ledger) == D("0.2")
    assert len(w.repo.funding_payments(a.id)) == 2
