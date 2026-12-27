"""Manual paper trades: one unfinished trade per route, not per coin (project.md section 86). The bot's own trades and
every live trade keep one per coin (tests/unit/test_manual_live_entry.py)."""

import asyncio

import pytest

from app.domain.trade import TradeState
from app.workers.scanner import ManualEntryRejected, _MarketRoute
from tests.unit.test_telegram_commands import init_market

REQUEST = {"source": "test"}


def both_ways():
    """INIT published as two routes: the Market's own Long L / Short S, and Long S / Short L."""
    rig = init_market()
    (_, route), = rig.scanner._market_routes.items()
    pair = route.pair
    reverse = pair.model_copy(update={"long_leg": pair.short_leg, "short_leg": pair.long_leg})
    rig.scanner._market_routes["reverse"] = _MarketRoute(reverse, route.provider_time, route.histories,
                                                         route.asset_class)
    return rig


def test_a_coin_holds_one_manual_paper_trade_per_route_each_in_its_own_simulated_accounts():
    rig = both_ways()
    first = asyncio.run(rig.scanner.open_route("INIT", "L", "S", request=REQUEST))
    second = asyncio.run(rig.scanner.open_route("INIT", "S", "L", request=REQUEST))
    assert first.state is TradeState.HEDGED_OPEN and second.state is TradeState.HEDGED_OPEN
    assert sorted((t.id, t.asset, t.long_venue, t.short_venue) for t in rig.repo.unfinished_trades()) == [
        (first.id, "INIT", "L", "S"), (second.id, "INIT", "S", "L")]
    # Nothing is shared: each trade has its own simulated account on each venue, holding only its own leg.
    accounts = {leg.venue.paper_key: leg.venue for t in (first, second) for leg in t.legs}
    assert set(accounts) == {f"{first.id}:long", f"{first.id}:short", f"{second.id}:long", f"{second.id}:short"}
    for t in (first, second):
        long_leg, short_leg = t.legs
        long_qty = asyncio.run(long_leg.venue.get_position(long_leg.meta.symbol)).quantity
        short_qty = asyncio.run(short_leg.venue.get_position(short_leg.meta.symbol)).quantity
        assert long_qty > 0 and short_qty == -long_qty

    # The exact same route cannot be opened twice.
    with pytest.raises(ManualEntryRejected, match=rf"INIT Long L / Short S is already open \({first.id}\)\. No paper"):
        asyncio.run(rig.scanner.open_route("INIT", "L", "S", request=REQUEST))
    # The bot's own entries keep one trade per coin.
    with pytest.raises(RuntimeError, match="INIT already has an unfinished trade"):
        asyncio.run(rig.engine.open_trade(first.pair, {}))
    assert len(rig.repo.all_trades()) == 2

    # Both trades are managed and recovered on their own after a restart.
    asyncio.run(rig.engine.run_once())
    rig.engine.active.clear()
    assert asyncio.run(rig.engine.recover()) == []
    assert {i: a.state for i, a in rig.engine.active.items()} == {first.id: TradeState.HEDGED_OPEN,
                                                                   second.id: TradeState.HEDGED_OPEN}


def test_a_sweep_still_publishes_the_routes_of_a_coin_with_an_open_trade():
    """The menu needs the Market: after the next sweep a held coin's routes must still carry an entry id."""
    rig = init_market()
    held = asyncio.run(rig.scanner.open_route("INIT", "L", "S", request=REQUEST))
    report = rig.scan("INIT")
    assert report.opened == [] and len(rig.repo.all_trades()) == 1  # the bot itself stays off the held coin
    row, = [r for r in rig.scanner.last_top_pairs if r["asset"] == "INIT"]
    assert (row["long"], row["short"]) == ("L", "S") and row["entry_id"]
    assert rig.engine.conflicting_trade("INIT", "L", "S", manual=True).id == held.id


def test_a_manual_paper_trade_may_open_beside_the_bots_own_trade_on_another_route():
    rig = both_ways()
    rig.repo.create_trade(id="arb0050", asset="INIT", run_mode="paper", long_venue="L", short_venue="S",
                          long_symbol="INITUSDT", short_symbol="INITUSDT", state="HEDGED_OPEN",
                          opened_at=rig.clock.now(), target_notional_per_leg=500, leverage=4, context={})
    opened = asyncio.run(rig.scanner.open_route("INIT", "S", "L", request=REQUEST))
    assert opened.state is TradeState.HEDGED_OPEN
    assert rig.engine.conflicting_trade("INIT", "S", "L", manual=True).id == opened.id
    # A route with no trade: free for a manual paper trade, but the bot itself still sees the coin as taken.
    assert rig.engine.conflicting_trade("INIT", "X", "Y", manual=True) is None
    assert rig.engine.conflicting_trade("INIT", "X", "Y", manual=False) is not None
