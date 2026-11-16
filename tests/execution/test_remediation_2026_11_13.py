"""Regressions for the fixes of the 2026-11-13 audit (a private report kept on the server, not in this repository).

Each test names the finding it guards."""

import asyncio
import json
import logging
import time
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from app.core.clock import ManualClock
from app.core.health import Health
from app.core.loop_monitor import LoopMonitor
from app.core.trading_config import TradingSettings
from app.domain.trade import TradeState
from app.exchanges._common import PublicHttp, VenueCoolingDown
from app.exchanges.base import ExchangeRequestError
from app.execution.pair_executor import book_mid
from app.persistence import models as m
from app.persistence.evidence import compact, expand, sample_counts
from app.persistence.repository import SELECTIONS_MIGRATION_KEY, Repository
from app.strategy.verification import Check, Decision, Outcome
from app.workers.runner import Runner
from tests.execution.test_engine import World, enter_fully, run
from tests.execution.test_scanner import Rig
from tests.unit.helpers import T0, book, make_pair_analytics

D = Decimal


def observation(ts: str, rate: str) -> dict:
    return {"timestamp": ts, "asset": "BTW", "venue_name": "Bybit USDT", "venue_type": "CEX",
            "market_identifier": "BTW/USDT:USDT", "funding_rate_raw": "0.005", "funding_interval_hours": "4",
            "funding_apr": "11.08", "normalized_funding_rate_per_hour": rate, "price": "1.45", "basis": None,
            "volume": None, "source_time": ts, "funding_kind": "predicted"}


# ---- C1 / H4: saved picks ------------------------------------------------------------------------

def test_h4_evidence_compaction_is_lossless_and_refuses_what_it_cannot_keep():
    evidence = {"Bybit USDT": [observation(f"2026-10-29T{h:02d}:00:00Z", f"0.00{h}") for h in range(5)], "OKX": []}
    packed = compact(evidence)
    assert expand(packed) == evidence and sample_counts(packed) == {"Bybit USDT": 5, "OKX": 0}
    week = {"Bybit USDT": [observation(f"2026-10-29T{h % 24:02d}:00:00Z", "0.00126525") for h in range(337)]}
    assert len(json.dumps(compact(week))) < len(json.dumps(week)) / 2  # a real 14-day leg: well under half
    assert compact({"V": [{**observation("t", "1"), "new_field": 1}]}) is None  # unknown field: kept as it was
    assert compact({"V": [observation("a", "1"), {**observation("b", "2"), "asset": "OTHER"}]}) is None


def _legacy_pick(repo, clock, *, asset, scored=None, pair=True, days_ago=9) -> int:
    detail = {"asset": asset, "long": "Bybit USDT", "short": "OKX",
              "funding_evidence": {"Bybit USDT": [observation("2026-10-29T00:00:00Z", "0.001")]}}
    if pair:
        detail["pair"] = {"asset": asset}
    if scored:
        detail["forward_score"] = scored
    with repo.session() as s:
        row = m.Selection(run_at=clock.now() - timedelta(days=days_ago), kind="tradable", rank=1, asset=asset,
                          long_venue="Bybit USDT", short_venue="OKX", score_apr=D("12.5"), tradable=True,
                          why_not=None, detail=detail)
        s.add(row)
        s.flush()
        return row.id


def test_c1_due_picks_are_found_without_json_and_only_after_old_scores_are_migrated():
    clock = ManualClock(T0 + timedelta(days=30))
    repo = Repository("sqlite://", clock)
    scored = _legacy_pick(repo, clock, asset="WAS", scored={
        "status": "scored", "scored_at": T0.isoformat(), "kind": "out_of_sample_hourly_estimate",
        "result": {"net": -1.5}})
    pairless = _legacy_pick(repo, clock, asset="OLD", pair=False)
    due = _legacy_pick(repo, clock, asset="DUE")
    _legacy_pick(repo, clock, asset="NEW", days_ago=1)
    with repo.session() as s:  # a database that already held saved picks starts unmigrated
        s.delete(s.get(m.KeyValue, SELECTIONS_MIGRATION_KEY))
    repo._kv_cache.pop(SELECTIONS_MIGRATION_KEY, None)
    assert repo.due_selections() == []  # never score anything before the old assessments are known
    legacy = repo.selection_track_record()  # meanwhile the track record still reads them where they were
    assert [r["id"] for r in legacy] == [scored] and legacy[0]["kind"] == "tradable"
    assert legacy[0]["score_kind"] == "out_of_sample_hourly_estimate"
    steps = 0
    while not repo.migrate_selections_step(max_rows=1):
        steps += 1
        assert steps < 10
    assert [r.id for r in repo.due_selections()] == [due]
    track = {r["id"]: r for r in repo.selection_track_record()}
    assert set(track) == {scored, pairless} and track[pairless]["status"] == "unavailable"
    # the assessment's own "kind" no longer overwrites the pick's list (the dashboard filters on it)
    assert track[scored]["kind"] == "tradable" and track[scored]["score_kind"] == "out_of_sample_hourly_estimate"
    assert track[scored]["result"] == {"net": -1.5}
    with repo.session() as s:
        detail = s.get(m.Selection, due).detail
    assert detail["funding_evidence_format"]["format"] == "columns_v1"
    assert expand(detail)["Bybit USDT"] == [observation("2026-10-29T00:00:00Z", "0.001")]
    repo.score_selection(due, {"status": "scored", "kind": "out_of_sample_hourly_estimate", "result": {"net": 2}})
    assert repo.due_selections() == []


def test_h4_a_pick_saved_twice_in_one_sweep_keeps_one_verified_copy_of_its_evidence():
    clock = ManualClock(T0 + timedelta(days=30))
    repo = Repository("sqlite://", clock)
    first = _legacy_pick(repo, clock, asset="TWIN")
    second = _legacy_pick(repo, clock, asset="TWIN")  # same sweep time and pick: the tradable copy
    different = _legacy_pick(repo, clock, asset="TWIN", days_ago=8)  # another sweep: kept in full
    with repo.session() as s:
        s.delete(s.get(m.KeyValue, SELECTIONS_MIGRATION_KEY))
    while not repo.migrate_selections_step(max_rows=2):
        pass
    with repo.session() as s:
        rows = {i: s.get(m.Selection, i).detail for i in (first, second, different)}
    original = [observation("2026-10-29T00:00:00Z", "0.001")]
    assert expand(rows[first])["Bybit USDT"] == original and expand(rows[different])["Bybit USDT"] == original
    assert "funding_evidence" not in rows[second] and rows[second]["funding_evidence_in"] == f"selection {first}"
    assert rows[second]["evidence_samples"] == {"Bybit USDT": 1}


def test_m3_forward_status_is_saved_apart_from_the_selection_and_laid_over_it():
    repo = Repository("sqlite://", ManualClock(T0))
    repo.set_kv("last_selection", {"at": T0.isoformat(), "overall": [], "tradable": [
        {"asset": "BTW", "long": "A", "short": "B", "forward": {"status": "pending"}}]})
    repo.set_selection_forward(T0.isoformat(), {"BTW|A|B": {"status": "waiting", "reason": "low_vol_score"}})
    assert repo.latest_selection()["tradable"][0]["forward"]["status"] == "waiting"
    repo.set_selection_forward("an older selection", {"BTW|A|B": {"status": "paper"}})
    assert repo.latest_selection()["tradable"][0]["forward"]["status"] == "pending"  # never from another selection


# ---- M1: order times survive a restart -----------------------------------------------------------

def test_m1_a_restart_does_not_rewrite_order_fill_times():
    w = World(share_venues=True)
    enter_fully(w)
    before = {o.client_order_id: o.updated_at for o in w.repo.orders_for("arb0001")}
    w.clock.advance(hours=3)
    engine2 = w.new_engine()
    assert run(engine2.recover()) == []
    w.step(engine2)
    after = {o.client_order_id: o.updated_at for o in w.repo.orders_for("arb0001")}
    assert {k: after[k] for k in before} == before


# ---- H5: no flapping, one page per episode -------------------------------------------------------

def test_h5_a_venue_that_fails_observation_but_answers_reconcile_does_not_flap():
    w = World()
    enter_fully(w)
    source = w.src["S"]
    original = source.get_funding_info

    async def throttled(*args):
        raise ExchangeRequestError("S: access refused (HTTP 403: WAF, IP rate limit or region block)")

    source.get_funding_info = throttled
    w.clock.advance(seconds=5)
    w.step()
    assert w.state() is TradeState.DEGRADED
    for _ in range(3):  # its account reads would succeed, but this cycle's own reads failed: stay degraded
        w.clock.advance(seconds=5)
        w.step()
        assert w.state() is TradeState.DEGRADED
    assert not w.alerts("entry_resumed")
    source.get_funding_info = original
    w.clock.advance(seconds=5)
    w.step()
    assert w.state() is TradeState.HEDGED_OPEN and len(w.alerts("entry_resumed")) == 1
    source.get_funding_info = throttled  # it flaps again within ten minutes: recorded, but no second page
    w.clock.advance(seconds=5)
    w.step()
    disconnects = w.alerts("venue_disconnect")
    assert [a.severity for a in disconnects] == ["critical", "warning"] and "again" in disconnects[-1].message


def test_h5_a_rate_limited_venue_is_left_alone_for_the_time_it_asks():
    now, calls = {"t": 0.0}, []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"}) if len(calls) == 1 else httpx.Response(
            200, json={"ok": 1})

    async def scenario():
        http = PublicHttp("binance_usdt_m", "https://example.invalid", transport=httpx.MockTransport(handler),
                          monotonic=lambda: now["t"])
        with pytest.raises(ExchangeRequestError, match="HTTP 429"):
            await http.get_json("/fapi/v1/depth")
        now["t"] = 10
        with pytest.raises(VenueCoolingDown, match="paused for another 20s"):
            await http.get_json("/fapi/v1/depth")
        assert len(calls) == 1  # nothing was sent while paused
        now["t"] = 31
        assert await http.get_json("/fapi/v1/depth") == {"ok": 1}
        await http.aclose()

    asyncio.run(scenario())


def test_h5_waf_refusals_pause_the_venue_longer_each_time():
    now = {"t": 0.0}

    async def scenario():
        http = PublicHttp("bybit_linear", "https://example.invalid",
                          transport=httpx.MockTransport(lambda r: httpx.Response(403, text="Forbidden")),
                          monotonic=lambda: now["t"])
        for expected in (60, 120, 240):
            with pytest.raises(ExchangeRequestError, match="HTTP 403"):
                await http.get_json("/v5/market/orderbook")
            assert http.cooldown_left() == pytest.approx(expected)
            now["t"] += expected
        await http.aclose()

    asyncio.run(scenario())


# ---- M4: informational health --------------------------------------------------------------------

def test_m4_an_informational_component_never_makes_the_bot_unhealthy():
    h = Health(ManualClock(T0))
    h.mark("engine", True, "ok")
    h.mark("venue:Bybit USDT/OKX", False, "rate limit", critical=False)
    assert h.all_ok and h.snapshot()["venue:Bybit USDT/OKX"]["ok"] is False
    h.mark("engine", False, "stuck")
    assert not h.all_ok


# ---- M7 / M10: scanner ---------------------------------------------------------------------------

def test_m7_a_pair_that_keeps_disagreeing_with_zero_delta_is_set_aside_after_three_sweeps_in_a_row():
    s = Rig().scanner
    pair = make_pair_analytics()
    mismatch = Decision(Outcome.MISMATCH, [Check("long_funding_rate_matches", False, "zd=1", "<= 0.00002",
                                                 "mismatch")])
    for _ in range(2):
        s._count_mismatch(pair, mismatch)
        assert not s._park_if_permanent(pair, mismatch)
    s._count_mismatch(pair, mismatch)
    assert s._park_if_permanent(pair, mismatch) and "mismatch" in s._parked_reason(pair)
    other = make_pair_analytics(asset="ETH")
    for decision in (mismatch, Decision(Outcome.WAIT, []), mismatch, mismatch):  # not three IN A ROW
        s._count_mismatch(other, decision)
    assert not s._park_if_permanent(other, mismatch)


def test_m10_a_research_trial_keeps_the_outcome_the_validator_reached():
    rig = Rig(params_kw={"shadow_paper_enabled": True, "min_expected_net_edge_bps": 5000})
    rig.scan()
    decision = rig.repo.get_trade("arb0001").context["decision"]
    assert decision["outcome"] == "REJECT" and decision["admitted_as"] == "shadow_research"


# ---- L4 / M8: execution ----------------------------------------------------------------------------

def test_l4_one_sided_and_empty_books():
    assert book_mid(book([(99, 1)], [(101, 1)])) == 100
    assert book_mid(book([(99, 1)], [])) == 99
    with pytest.raises(ExchangeRequestError, match="empty order book"):
        book_mid(book([], []))


def test_m8_an_entry_slice_is_not_sent_when_its_own_book_breaks_the_slippage_limit():
    w = World(settings_kw={"max_allowed_slippage_bps": 5})
    w.open()
    a = w.engine.active["arb0001"]
    # a thin top of book on the long venue: the slice would walk almost 3 % up the book
    w.src["L"].book_override = book([(D("99.9"), 100)], [(D(100), D("0.05")), (D(103), 1000)], venue="L")
    w.step()
    assert w.repo.orders_for("arb0001") == []  # neither leg was sent
    assert a.gate_wait == "slippage_at_submission" and w.alerts("entry_paused")


# ---- C1 detection / L6: runner -------------------------------------------------------------------

def test_c1_the_watchdog_reports_a_blocked_event_loop_and_where_it_was_stuck(caplog):
    health = Health(ManualClock(T0))
    monitor = LoopMonitor(health, interval=0.02, threshold=0.2, red_for=60)

    async def scenario():
        task = asyncio.create_task(monitor.heartbeat())
        await asyncio.sleep(0.1)
        time.sleep(1.8)  # synchronous work on the loop: what froze the bot every hour
        await asyncio.sleep(0.1)
        monitor.stop()
        await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    snap = health.snapshot()["event_loop"]
    assert snap["ok"] is False and "blocked" in snap["detail"]
    assert monitor.pauses == 1 and monitor.max_pause >= 1.0
    assert "busy in" in caplog.text and "scenario" in caplog.text


def test_l6_an_error_outside_the_sweep_does_not_end_the_scan_loop():
    rig = Rig()
    health = Health(rig.clock)
    runner = Runner(settings=TradingSettings(_env_file=None), params=rig.params, repo=rig.repo, engine=rig.engine,
                    scanner=rig.scanner, notifier=rig.notifier, health=health, clock=rig.clock)

    async def broken(*args):
        raise RuntimeError("coin list exploded")

    async def one_round(seconds):
        runner.stop()

    rig.scanner.resolve_assets = broken
    runner._sleep = one_round
    run(runner.scan_loop())  # returns normally: the loop survived and would retry in a minute
    assert health.snapshot()["scanner"]["ok"] is False and "coin list exploded" in health.snapshot()["scanner"]["detail"]
