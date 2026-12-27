"""Manual Market entry uses live-data checks and simulated accounts without a scan or TWAP wait."""

import asyncio
from decimal import Decimal as D
from types import SimpleNamespace

import httpx
import pytest

from app.api.app import create_app
from app.execution.paper import PaperVenue
from app.providers.zerodelta import ZeroDeltaAuthError
from tests.execution.test_scanner import Rig, calm_closes, wild_closes
from tests.unit.helpers import book
from tests.unit.test_dashboard import TOKEN, make

PATH = "/admin/manual-paper-entry"
AUTH = {"X-Admin-Token": TOKEN}


def market_rig(**kw):
    rig = Rig(closes=wild_closes(), **kw)
    report = rig.scan()
    assert not report.opened and not report.shadow_opened
    client, rt = make(rig)
    row, = client.get("/api/opportunities").json()["pairs"]
    for source in rig.src.values():
        source.candle_closes = calm_closes()
    return rig, client, rt, row


def test_market_button_attempts_both_paper_legs_at_once_and_uses_each_book_level_once():
    rig, c, _, row = market_rig()
    assert row["executable"] and row["entry_id"]
    assert c.get("/api/opportunities").json()["manual_entry_enabled"] is True
    assert '["Tradable"], ["Entry"]' in c.get("/dashboard").text
    assert "Open Paper Trade" in c.get("/dashboard").text
    # Enough total depth, but only 1.1 units at the best offer/bid. These units cannot fill each child.
    rig.src["L"].book_override = book([(99.99, 100)], [(100.01, 1.1), (100.02, 100)],
                                      venue="L", now=rig.clock.now())
    rig.src["S"].book_override = book([(99.99, 1.1), (99.98, 100)], [(100.01, 100)],
                                      venue="S", now=rig.clock.now())
    now = rig.clock.now()
    rig.scanner._found = {}  # Market execution does not depend on the scanner's automatic queue
    rig.scanner.watch.clear()
    result = c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH)
    assert result.status_code == 201, result.json()
    assert result.json() == {"trade_id": "arb0001", "run_mode": "paper", "state": "HEDGED_OPEN",
                             "opened": True, "message": "Paper trade opened."}
    assert rig.clock.now() == now and rig.zd.calls == 1  # no scheduled wait or provider scan
    trade = c.get("/api/trades/arb0001").json()
    assert trade["manual"] and not trade["shadow"] and trade["entry_plan"]["interval_s"] == 0
    assert trade["entry_snapshot"]["twap_entry_duration_minutes"] == 0
    assert trade["decision"]["metrics"]["forecast_model"] == "settlement_instant_paper_v1"
    assert trade["entry_progress"]["planned"] == trade["entry_progress"]["filled"] > 1
    assert trade["timing"]["entry_seconds"] == 0
    assert trade["money"]["net"] < 0  # simulated spread/fees are booked, not just a status change
    orders = trade["orders"]
    assert len(orders) == 2 * trade["entry_progress"]["filled"]
    assert all(D(str(o["qty"])) * D(str(o["price"])) <= 100 for o in orders)
    long_orders = [o for o in orders if o["leg"] == "long"]
    short_orders = [o for o in orders if o["leg"] == "short"]
    qty = sum(o["qty"] for o in long_orders)
    assert qty == pytest.approx(sum(o["qty"] for o in short_orders)) and qty > 4.9
    assert sum(o["qty"] * o["price"] for o in long_orders) == pytest.approx(1.1 * 100.01 + (qty - 1.1) * 100.02)
    assert sum(o["qty"] * o["price"] for o in short_orders) == pytest.approx(1.1 * 99.99 + (qty - 1.1) * 99.98)
    assert all(isinstance(leg.venue, PaperVenue) for leg in rig.engine.active["arb0001"].legs)
    assert c.get("/api/overview").json()["open_trade_by_asset"] == {"BTC": "arb0001"}
    assert c.get("/api/overview").json()["open_trade_by_route"] == {"BTC|L|S": "arb0001"}
    perf = c.get("/api/performance").json()
    assert perf["strategy_summary"]["open_trades"] == 0 and perf["manual_summary"]["open_trades"] == 1
    assert rig.repo.funding_observations("arb0001")
    assert any(a.kind == "manual_paper_entry" for a in rig.repo.audit_for("arb0001"))

    # The same market opportunity cannot duplicate an existing hedge. Normal recovery and exits keep working.
    assert c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH).status_code == 409
    rig.engine.active.clear()
    assert asyncio.run(rig.engine.recover()) == []
    assert rig.engine.active["arb0001"].manual and rig.engine.active["arb0001"].state.value == "HEDGED_OPEN"
    rig.kill.flatten("op", "test")
    for source in rig.src.values():
        source.book_override = None
    for _ in range(12):
        rig.clock.advance(seconds=8)
        asyncio.run(rig.engine.run_once())
        if rig.repo.get_trade("arb0001").state == "CLOSED":
            break
    assert rig.repo.get_trade("arb0001").state == "CLOSED"


def test_post_requires_operator_token_and_never_uses_a_live_broker(monkeypatch):
    rig, c, rt, row = market_rig()
    body = {"opportunity_id": row["entry_id"]}
    assert c.post(PATH, json=body).status_code == 401
    assert c.post(PATH, json=body, headers={"X-Admin-Token": "wrong"}).status_code == 401
    rt.settings.admin_api_token = None
    assert c.get("/api/opportunities").json()["manual_entry_enabled"] is False
    assert c.post(PATH, json=body, headers=AUTH).status_code == 403
    rt.settings.admin_api_token = TOKEN
    rt.params = rt.params.model_copy(update={"run_mode": "live"})

    async def must_not_verify(*args):
        pytest.fail("manual live-mode requests must not even reach verification")

    monkeypatch.setattr(rig.scanner, "open_market_paper", must_not_verify)
    assert c.get("/api/opportunities").json()["manual_entry_enabled"] is False
    assert c.post(PATH, json=body, headers=AUTH).status_code == 409
    assert rig.repo.all_trades() == []


@pytest.mark.parametrize("case", ["paused", "replaced_snapshot", "provider_outage", "stale_book", "other_underlying",
                                  "unfillable", "blocked"])
def test_manual_entry_refuses_unsafe_stale_or_unavailable_routes(case):
    rig, c, _, row = market_rig()
    if case == "paused":
        rig.kill.pause("operator", "test")
    elif case == "replaced_snapshot":
        rig.src["L"].candle_closes = wild_closes()
        rig.scan()
        assert c.get("/api/opportunities").json()["pairs"][0]["entry_id"] != row["entry_id"]
    elif case == "provider_outage":
        rig.zd.error = ZeroDeltaAuthError(401)
        rig.scan()
    elif case == "stale_book":
        rig.src["L"].book_override = book([(99.99, 100)], [(100.01, 100)], venue="L",
                                           age_ms=10_000, now=rig.clock.now())
    elif case == "other_underlying":  # a ticker shared by two assets: 20 % apart is not a hedge
        rig.src["S"].book_override = book([(119.99, 100)], [(120.01, 100)], venue="S", now=rig.clock.now())
    elif case == "unfillable":  # the visible bids cannot take the whole short leg
        rig.src["S"].book_override = book([(99.99, 2)], [(100.01, 100)], venue="S", now=rig.clock.now())
    else:
        rig.repo.set_kv("block_new_trades", {"reason": "trade arb0009 needs manual intervention"})
    res = c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH)
    assert res.status_code == 409, res.json()
    assert not rig.repo.all_trades()


@pytest.mark.parametrize(("case", "ignored"), [
    ("stale_snapshot", {"zero_delta_data_fresh"}),
    ("volatility", {"low_vol_score"}),
    ("profitability", {"expected_net_edge"}),
    ("aggregate_depth", set()),  # 5x depth multiplier and slippage limits are the strategy's, not a manual trade's
    ("portfolio", set()),
    ("loss_guard", set()),
])
def test_manual_entry_skips_the_strategy_rules_and_limits_and_says_which(case, ignored):
    kw = {}
    if case == "portfolio":
        kw = {"params_kw": {"max_total_gross_notional_usd": 500, "max_concurrent_trades": 1}}
    elif case == "profitability":
        kw = {"params_kw": {"min_expected_net_edge_bps": 5000}}
    elif case == "loss_guard":
        kw = {"params_kw": {"max_consecutive_losses": 1}}
    rig, c, _, row = market_rig(**kw)
    if case == "stale_snapshot":
        rig.clock.advance(seconds=rig.params.zero_delta_max_age_seconds + 1)
    elif case == "volatility":
        rig.src["L"].candle_closes = wild_closes()
    elif case == "aggregate_depth":
        # A $100 child has enough visible depth under the normal rule; the full batch does not meet the 5x multiplier.
        rig.src["S"].book_override = book([(99.99, 6)], [(100.01, 100)], venue="S", now=rig.clock.now())
    elif case == "loss_guard":
        rig.repo.create_trade(id="arb0099", asset="ETH", run_mode="paper", long_venue="L", short_venue="S",
                              long_symbol="ETHUSDT", short_symbol="ETHUSDT", state="CLOSED", opened_at=rig.clock.now(),
                              closed_at=rig.clock.now(), target_notional_per_leg=500, leverage=4,
                              pnl={"total_realized_pnl": "-3"}, context={})
        assert rig.engine.admission_block("BTC") == "consecutive_loss_limit"
    res = c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH)
    assert res.status_code == 201, res.json()
    trade = rig.repo.get_trade(res.json()["trade_id"])
    assert trade.state == "HEDGED_OPEN" and trade.context["manual"] and trade.context["manual_mode"] == "paper"
    assert ignored <= set(trade.context["decision"]["rules_ignored"])
    assert rig.engine.active[trade.id].rules_ignored == tuple(trade.context["decision"]["rules_ignored"])


def test_manual_trades_leave_the_bots_trade_slots_and_loss_guards_alone():
    rig = Rig(params_kw={"max_concurrent_trades": 1, "max_total_gross_notional_usd": 2500,
                         "max_consecutive_losses": 1})
    pair = SimpleNamespace(asset="BTC", long_leg=SimpleNamespace(venue_name="L"),
                           short_leg=SimpleNamespace(venue_name="S"))

    def trade(tid, asset, state, *, manual, pnl=None):
        rig.repo.create_trade(id=tid, asset=asset, run_mode="paper", long_venue="L", short_venue="S",
                              long_symbol=asset, short_symbol=asset, state=state, opened_at=rig.clock.now(),
                              closed_at=rig.clock.now() if state == "CLOSED" else None, target_notional_per_leg=500,
                              leverage=4, pnl=None if pnl is None else {"total_realized_pnl": pnl},
                              context={"manual": True} if manual else {})

    trade("arb0001", "ETH", "HEDGED_OPEN", manual=True)
    trade("arb0002", "SOL", "CLOSED", manual=True, pnl="-25")
    assert rig.engine.portfolio_room(pair) == (True, "")  # the operator's trade takes none of the bot's slots
    assert rig.engine.admission_block("BTC") is None  # and its loss is not the strategy's loss
    trade("arb0003", "XRP", "HEDGED_OPEN", manual=True)
    assert rig.engine.portfolio_room(pair) == (False, "max_total_gross_notional_usd")  # but its money counts
    trade("arb0004", "ADA", "CLOSED", manual=False, pnl="-1")
    assert rig.engine.admission_block("BTC") == "consecutive_loss_limit"


def test_partial_fill_is_not_reported_as_open_and_does_not_queue_new_entries(monkeypatch):
    rig, c, _, row = market_rig()
    build = rig.engine.provider.build_verified

    def reject_short(*args):
        long, short = build(*args)
        short.venue.model.reject_next = 1
        return long, short

    monkeypatch.setattr(rig.engine.provider, "build_verified", reject_short)
    result = c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH)
    assert result.status_code in (202, 409), result.json()
    assert not result.json()["opened"] and result.json()["trade_id"] == "arb0001"
    rig.engine.active.clear()
    assert asyncio.run(rig.engine.recover()) == []
    for _ in range(12):
        rig.clock.advance(seconds=8)
        asyncio.run(rig.engine.run_once())
        if rig.repo.get_trade("arb0001").state == "CLOSED":
            break
    trade = c.get("/api/trades/arb0001").json()
    assert trade["state"] == "CLOSED" and trade["exit_reason"] == "manual_entry_incomplete"
    assert trade["entry_progress"]["processed"] == 1
    assert any(o["reduce_only"] for o in trade["orders"])
    assert sum(not o["reduce_only"] for o in trade["orders"]) == 1


def test_a_slow_server_still_fills_the_whole_paper_batch_from_its_one_checked_snapshot(monkeypatch):
    """Every child is cut from the one snapshot checked before the trade is recorded. On the busy VPS, saving each paired
    order took 0.2-1 s, and a re-check of that snapshot before every child stopped INIT after 6/10 (arb0100) and 2/10
    (arb0102) children, then unwound them (2026-11-19/20)."""
    rig, c, _, row = market_rig()
    record = rig.engine._record_slice

    def slow_record(*args, **kwargs):
        rig.clock.advance(seconds=1)  # each saved child costs a second: the batch outlasts the 3 s quote limit
        return record(*args, **kwargs)

    monkeypatch.setattr(rig.engine, "_record_slice", slow_record)
    result = c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH)
    assert result.status_code == 201, result.json()
    trade = c.get("/api/trades/arb0001").json()
    progress = trade["entry_progress"]
    assert trade["state"] == "HEDGED_OPEN" and progress["filled"] == progress["planned"]
    assert progress["planned"] * 1000 > rig.params.max_market_data_age_ms
    assert "manual_entry_failure" not in rig.repo.get_trade("arb0001").context
    # The normal checks read new books afterwards: the entry's old snapshot is never judged as current market data.
    for _ in range(3):
        rig.clock.advance(seconds=15)
        asyncio.run(rig.engine.run_once())
    assert rig.repo.get_trade("arb0001").state == "HEDGED_OPEN"
    assert c.get("/api/trades/arb0001").json()["money"]["status"] == "live"


def test_quotes_too_old_before_the_trade_is_recorded_open_nothing(monkeypatch):
    """The one quote check: when admission itself is slow, nothing is recorded, sent or unwound."""
    rig, c, _, row = market_rig()
    equity = PaperVenue.get_account_equity

    async def slow_equity(self):
        rig.clock.advance(seconds=2)  # two legs: 4 s of account reads between the quote and the first order
        return await equity(self)

    monkeypatch.setattr(PaperVenue, "get_account_equity", slow_equity)
    result = c.post(PATH, json={"opportunity_id": row["entry_id"]}, headers=AUTH)
    assert result.status_code >= 400 and "Try again for fresh quotes" in str(result.json())
    assert rig.repo.all_trades() == []


def test_concurrent_requests_dont_open_twice(monkeypatch):
    rig, _, rt, row = market_rig()
    original = rig.scanner._verification_data

    async def race():
        started, proceed = asyncio.Event(), asyncio.Event()

        async def hold(*a, **kw):
            started.set()
            await proceed.wait()
            return await original(*a, **kw)

        monkeypatch.setattr(rig.scanner, "_verification_data", hold)
        body = {"opportunity_id": row["entry_id"]}
        transport = httpx.ASGITransport(app=create_app(rt, start_runner=False))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = asyncio.create_task(client.post(PATH, json=body, headers=AUTH))
            await started.wait()
            try:
                assert (await client.post(PATH, json=body, headers=AUTH)).status_code == 409
            finally:
                proceed.set()
            assert (await first).status_code == 201

    asyncio.run(race())
    assert len(rig.repo.all_trades()) == 1
