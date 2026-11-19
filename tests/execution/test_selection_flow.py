"""Highlighted picks, seven-day replay, and verification of eligible entry alternatives."""

import asyncio
from decimal import Decimal

import pytest

from app.core.clock import ManualClock
from app.exchanges.base import ExchangeRequestError
from app.execution.engine import TradeEngine
from app.persistence.models import Selection, StrategyDecision
from tests.execution.fakes import FakeSource
from tests.execution.test_scanner import NOW, FakeZD, Rig, run
from tests.providers.helpers import hours, response, row, trace

D = Decimal

# APR of each venue's funding (percent). The edge of a pair is the difference, so:
#   A-X 400, B-X 300, A-C 200, C-X 200, A-B 100, B-C 100.  X has NO adapter, so it can be selected but never traded.
APR = {"A": 0.0, "B": 100.0, "C": 200.0, "X": 400.0}


def payload(venues=("A", "B", "C", "X"), asset="BTC"):
    rows, traces = [], []
    for v in venues:
        per_interval_pct = APR[v] / 8760 * 8  # Zero Delta shows percent per 8 h interval
        rows.append(row(v, rate=per_interval_pct, interval=8, symbol=f"{asset}/USDT:USDT"))
        traces.append(trace(v, hours(168), APR[v]))
    return response(rows, traces)


class PerAssetZD(FakeZD):
    """Answers each asset with venues whose markets are for that asset."""

    async def fetch_asset(self, asset, days=None, keep_days=None):
        self.payload = payload(asset=asset)
        return await super().fetch_asset(asset, days, keep_days)


def make_rig(**params_kw):
    clock = ManualClock(NOW)
    zd = PerAssetZD(clock, payload())
    sources = {v: FakeSource(v, 100, clock=None, rate_per_hour=str(D(str(APR[v])) / 8760 / 100)) for v in "ABC"}
    rig = Rig(zd=zd, sources=sources, params_kw={"selection_one_per_asset": False, **params_kw})
    zd.clock = rig.clock
    for s in sources.values():
        s.clock = rig.clock
    return rig


def test_best_pairs_are_selected_with_their_exchanges_and_the_untradable_one_is_flagged():
    r = make_rig(selection_count=3)
    r.scan()
    sel = r.scanner.last_selection
    assert sel["count"] == 3 and sel["metric"] == "mean" and sel["pairs_considered"] == 6
    overall = [(p["long"], p["short"]) for p in sel["overall"]]
    assert overall == [("A", "X"), ("B", "X"), ("A", "C")]  # best three in the whole market, 400 / 300 / 200
    assert [p["rank"] for p in sel["overall"]] == [1, 2, 3]
    top = sel["overall"][0]
    assert top["tradable"] is False and "no adapter yet for X" in top["why_not"]
    assert top["score_apr"] == pytest.approx(400.0)
    assert all(k in top for k in ("long_type", "short_type", "steady", "flips", "min_volume_usd"))
    assert [(p["long"], p["short"]) for p in sel["tradable"]] == [("A", "C"), ("A", "B"), ("B", "C")]
    assert all(p["tradable"] for p in sel["tradable"])


def test_first_pair_to_open_blocks_other_pairs_for_the_same_asset():
    r = make_rig(selection_count=1, selection_one_per_asset=True)
    rep = r.scan()
    assert rep.pairs_found == 6 and rep.executable_pairs == 3
    assert rep.verified == 1  # A-C ranks first and opens; the same-asset guard stops a second trade this scan
    trade = r.repo.get_trade("arb0001")
    assert (trade.long_venue, trade.short_venue) == ("A", "C") and rep.opened == ["arb0001"]
    with r.repo.session() as s:
        decided = {(d.long_venue, d.short_venue) for d in s.query(StrategyDecision)}
    assert decided == {("A", "C")}
    assert r.scanner.watch == []
    assert not r.scan().opened and len(r.repo.all_trades()) == 1


def test_display_limits_do_not_limit_entry_checks():
    r = make_rig(selection_count=1, selection_one_per_asset=True, max_concurrent_trades=1)
    r.kill.pause("op", "just look")  # verification runs, but nothing is opened
    rep = r.scan()
    assert len(r.scanner.last_selection["tradable"]) == 1 and rep.verified == 3
    assert r.scanner.last_selection["tradable"][0]["short"] == "C"
    assert len(r.scanner.watch) == 3 and not r.repo.all_trades()


@pytest.mark.parametrize("failure", ["entry spread", "venue unavailable"])
def test_failed_top_pair_does_not_block_a_lower_ranked_pair_for_the_same_coin(failure):
    r = make_rig(selection_count=1, selection_one_per_asset=True)
    if failure == "entry spread":
        r.src["A"].mid = D("100.6")  # A-C and A-B fail the locked spread rule, but B-C can enter.
    else:
        async def unavailable(*args, **kwargs):
            raise ExchangeRequestError("A: order book unavailable")
        r.src["A"].get_order_book = unavailable

    report = r.scan()
    pick, = r.scanner.last_selection["tradable"]
    assert (pick["long"], pick["short"]) == ("A", "C")
    trade, = r.repo.all_trades()
    assert report.opened == [trade.id] and (trade.long_venue, trade.short_venue) == ("B", "C")
    assert pick["forward"]["reason"] == "another pair for this coin opened a trade"
    assert not r.scanner.watch
    with r.repo.session() as session:
        decisions = session.query(StrategyDecision).order_by(StrategyDecision.id).all()
    if failure == "entry spread":
        assert report.outcomes == {"REJECT": 2, "ENTER": 1}
        assert any(c["name"] == "negative_spread_within_8h_median_funding" and not c["passed"]
                   for c in decisions[0].checks)
    assert (decisions[-1].long_venue, decisions[-1].short_venue, decisions[-1].outcome) == ("B", "C", "ENTERED")


def test_watch_rechecks_an_alternative_and_opens_only_one_trade():
    r = make_rig(selection_count=1, selection_one_per_asset=True)
    r.src["A"].mid = D("100.6")
    r.src["B"].candle_closes = []  # B-C first waits because volatility evidence is unavailable.
    assert not r.scan().opened
    assert [(p.pair.long_leg.venue_name, p.pair.short_leg.venue_name) for p in r.scanner.watch] == [
        ("A", "C"), ("A", "B"), ("B", "C")]

    r.src["B"].candle_closes = r.src["C"].candle_closes
    assert run(r.scanner.recheck_watch()) == 1
    assert not r.scanner.watch and run(r.scanner.recheck_watch()) == 0
    trade, = r.repo.all_trades()
    assert (trade.long_venue, trade.short_venue) == ("B", "C")


def test_waiting_watch_pass_does_not_reuse_candidates_replaced_by_a_sweep():
    r = make_rig()
    r.kill.pause("op", "collect waiting candidates")
    r.scan()
    r.kill.resume("op", "recheck")
    assert r.scanner.watch

    async def overlap():
        async with r.scanner._enter_lock:
            old_watch = asyncio.create_task(r.scanner.recheck_watch())
            await asyncio.sleep(0)  # let the old watch reach the held lock
            r.scanner._found, r.scanner.watch = {}, []
        return await old_watch

    assert run(overlap()) == 0 and not r.repo.all_trades()


def test_candidate_that_goes_stale_during_setup_never_creates_a_trade():
    r = make_rig(selection_count=1, zero_delta_max_age_seconds=15)
    build = r.engine.provider.build

    async def slow_build(*args):
        r.clock.advance(seconds=16)
        return await build(*args)

    r.engine.provider.build = slow_build
    r.scan()
    assert not r.repo.all_trades()
    assert "no longer has valid verification data" in r.scanner.last_selection["tradable"][0]["forward"]["reason"]


def test_provider_outage_during_setup_stops_admission_and_clears_the_plan():
    r = make_rig(selection_count=1)
    build = r.engine.provider.build

    async def lost_provider(*args):
        await r.scanner._zd_failure("zero_delta_outage", "provider stopped answering")
        return await build(*args)

    r.engine.provider.build = lost_provider
    r.scan()
    plan = r.scanner.entry_candidates_view()
    assert not r.repo.all_trades() and not r.scanner.watch
    assert plan["provider_block"] == "zero_delta_outage" and plan["rows"] == []


def test_failed_route_joins_the_other_leg_before_it_tries_the_next_route():
    r = make_rig(selection_count=1)
    started, cancelled = asyncio.Event(), asyncio.Event()
    book = r.src["C"].get_order_book

    async def unavailable(*args):
        await started.wait()
        raise ExchangeRequestError("A: order book unavailable")

    async def delayed_once(*args):
        if not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        assert cancelled.is_set()
        return await book(*args)

    r.src["A"].get_order_book = unavailable
    r.src["C"].get_order_book = delayed_once
    r.scan()
    trade, = r.repo.all_trades()
    assert cancelled.is_set() and (trade.long_venue, trade.short_venue) == ("B", "C")


def test_restart_keeps_alternate_trade_and_rebuilds_entry_candidates_from_fresh_data():
    r = make_rig(selection_count=1, selection_one_per_asset=True)
    r.src["A"].mid = D("100.6")
    assert r.scan().opened == ["arb0001"]
    run(r.engine.run_once())
    before = r.repo.orders_for("arb0001")
    assert len(before) == 2 and {o.venue for o in before} == {"B", "C"}

    restored = TradeEngine(params=r.params, repo=r.repo, clock=r.clock, killswitch=r.kill, notifier=r.notifier,
                           provider=r.engine.provider)
    assert run(restored.recover()) == []
    active = restored.active["arb0001"]
    assert active.entry_done == 1
    assert (active.pair.long_leg.venue_name, active.pair.short_leg.venue_name) == ("B", "C")
    r.scanner.engine = restored
    r.scanner.restore_highlights()
    assert r.scanner.last_selection["tradable"][0]["long"] == "A"
    assert r.scanner.entry_candidates_view()["rows"] == [] and run(r.scanner.recheck_watch()) == 0
    assert r.scan().verified == 0 and len(r.scanner.entry_candidates_view()["rows"]) == 3
    assert len(r.repo.all_trades()) == 1

    r.kill.flatten("test", "prove the recovered fallback trade uses its original legs")
    for _ in range(r.params.emergency_exit_target_seconds + 15):
        r.clock.advance(seconds=1)
        run(restored.run_once())
        if r.repo.get_trade(active.id).state == "CLOSED":
            break
    assert r.repo.get_trade(active.id).state == "CLOSED"
    assert {o.venue for o in r.repo.orders_for(active.id) if o.reduce_only} == {"B", "C"}


def test_each_selected_pair_is_simulated_over_the_week_with_costs():
    r = make_rig(selection_count=3)
    r.scan()
    for group in ("overall", "tradable"):
        for p in r.scanner.last_selection[group]:
            s = p["simulation"]
            assert s is not None and s["fees_assumed"] is True and s["slices"] == 5  # $500 in slices of $100
            assert s["hours"] == 168 and s["notional_usd"] == 500
            assert s["net"] == pytest.approx(s["funding_income"] - s["entry_fees"] - s["exit_fees"] - s["slippage_cost"])
            assert len(s["curve"]) > 100 and s["curve"][-1]["net"] == pytest.approx(s["net"])
    ac = next(p for p in r.scanner.last_selection["tradable"] if (p["long"], p["short"]) == ("A", "C"))["simulation"]
    # 200 % APR before the entry ramp; the ramp costs about 3 hours of exposure out of 168
    assert 190 < ac["gross_apr_pct"] < 200 and ac["net_apr_pct"] < ac["gross_apr_pct"]
    assert ac["breakeven_hours"] is not None and ac["breakeven_hours"] < 60  # $500 x 0.00023/h = $0.11/h vs $0.9 costs
    assert ac["positive_hours_ratio"] == 1.0
    bx = next(p for p in r.scanner.last_selection["overall"] if p["short"] == "X")["simulation"]
    assert bx["net"] > ac["net"] * 0.9  # the untradable best pair is simulated too, so its value is visible


def test_selection_is_saved_to_the_database_for_every_scan():
    r = make_rig(selection_count=3)
    r.scan()
    with r.repo.session() as s:
        rows = s.query(Selection).all()
    assert len(rows) == 6 and {x.kind for x in rows} == {"overall", "tradable"}
    first = next(x for x in rows if x.kind == "overall" and x.rank == 1)
    assert (first.long_venue, first.short_venue, first.tradable) == ("A", "X", False)
    assert first.detail["simulation"]["net"] is not None and first.why_not


def test_selection_ranks_across_assets_not_per_asset():
    r = make_rig(selection_count=4)
    r.kill.pause("op", "only look, the fake venues cannot open ETH")
    run(r.scanner.scan_all(["BTC", "ETH"]))
    overall = r.scanner.last_selection["overall"]
    assert {p["asset"] for p in overall} == {"BTC", "ETH"} and len(overall) == 4
    assert [p["score_apr"] for p in overall] == sorted((p["score_apr"] for p in overall), reverse=True)
    assert r.scanner.last_selection["pairs_considered"] == 12


def test_median_metric_can_be_chosen():
    r = make_rig(selection_metric="median", selection_count=1)
    r.scan()
    assert r.scanner.last_selection["metric"] == "median"


def test_no_selection_when_zero_delta_is_down():
    from app.providers.zerodelta import ZeroDeltaAuthError
    clock = ManualClock(NOW)
    r = Rig(zd=FakeZD(clock, error=ZeroDeltaAuthError(401)))
    r.scan()
    assert r.scanner.last_selection == {} and r.repo.all_trades() == []


def test_invalid_selection_settings_are_refused():
    from app.core.trading_config import TradingSettings
    with pytest.raises(ValueError):
        TradingSettings(_env_file=None, selection_metric="best")
    with pytest.raises(ValueError):
        TradingSettings(_env_file=None, selection_count=0)
    with pytest.raises(ValueError):
        TradingSettings(_env_file=None, selection_count=11)
