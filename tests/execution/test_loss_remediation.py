"""Regression cases from the October fee-churn investigation; no network or production database."""

from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.domain.trade import TradeState
from tests.execution.test_engine import World, enter_fully
from tests.execution.test_scanner import Rig, run
from tests.unit.test_dashboard import make, TOKEN


def save_closed(rig, *, tid="history1", net="-1", asset="BTC", shadow=False, no_fills=False):
    return rig.repo.create_trade(id=tid, asset=asset, run_mode="paper", long_venue="L", short_venue="S",
        long_symbol="BTCUSDT", short_symbol="BTCUSDT", state="CLOSED", opened_at=rig.clock.now(),
        closed_at=rig.clock.now(), target_notional_per_leg=D(500), leverage=D(4),
        baseline_long_equity=D(125), baseline_short_equity=D(125), exit_reason="no_fills" if no_fills else "edge_decayed",
        context={"shadow": shadow}, pnl={"total_realized_pnl": net, "funding_pnl": "0",
        "hedge_trading_pnl": net, "fees": "0", "slippage_estimate": "0"})


def test_positive_but_fee_insufficient_funding_cannot_add_another_profit_gated_slice():
    r = Rig()
    r.scan()
    run(r.engine.run_once())
    active = r.engine.active["arb0001"]
    original_deadline = active.forecast_exit_start
    before = len(r.repo.orders_for(active.id))
    r.src["S"].rate_per_hour = D("0.0000001")  # still positive; old slice checks would let it grow
    r.clock.advance(seconds=active.entry_plan.interval.total_seconds())
    run(r.engine.run_once())
    assert active.gate_wait == "expected_net_edge"
    assert len(r.repo.orders_for(active.id)) == before and active.entry_done == 1
    saved = r.repo.get_trade(active.id).context["last_slice_economics"]["metrics"]
    assert D(saved["forecast_net_usd"]) < 0
    assert active.forecast_exit_start == original_deadline
    restored = r.engine.__class__(params=r.params, repo=r.repo, clock=r.clock, killswitch=r.kill,
                                  notifier=r.notifier, provider=r.engine.provider)
    assert run(restored.recover()) == []
    assert restored.active[active.id].forecast_exit_start == original_deadline


def test_explicit_shadow_research_keeps_its_profitability_only_override():
    r = Rig(params_kw={"shadow_paper_enabled": True, "min_expected_net_edge_bps": 5000})
    r.scan()
    run(r.engine.run_once())
    active = r.engine.active["arb0001"]
    assert active.shadow
    r.src["S"].rate_per_hour = D("0.0000001")
    r.clock.advance(seconds=active.entry_plan.interval.total_seconds())
    run(r.engine.run_once())
    assert active.entry_done == 2
    assert r.repo.get_trade(active.id).context["decision"]["checks"]


def test_loss_guard_is_enforced_inside_engine_admission_and_survives_restart():
    w = World(settings_kw={"max_consecutive_losses": 1})
    save_closed(w)
    with pytest.raises(RuntimeError, match="consecutive_loss_limit"):
        w.open()
    restored = w.new_engine()
    assert restored.admission_block("BTC") == "consecutive_loss_limit"
    assert restored.admission_block("BTC", shadow=True) is None


def test_loss_guard_blocks_additional_exposure_but_never_an_emergency_exit():
    w = World(settings_kw={"max_consecutive_losses": 1})
    active = w.open()
    w.step()
    save_closed(w)
    w.clock.advance(seconds=active.entry_plan.interval.total_seconds())
    w.step()
    assert active.entry_done == 1 and active.gate_wait == "consecutive_loss_limit"
    w.kill.flatten("test", "risk override")
    for _ in range(65):
        w.clock.advance(seconds=1)
        w.step()
        if active.id not in w.engine.active:
            break
    assert w.repo.get_trade(active.id).state == "CLOSED"


def test_an_entry_guard_does_not_prevent_finalizing_already_filled_entry_work():
    w = World(settings_kw={"max_consecutive_losses": 1})
    enter_fully(w)
    active = w.engine.active["arb0001"]
    # Model the instant after all fills but before the entry-completion transition.
    active.state = TradeState.ENTERING
    w.repo.update_trade(active.id, state="ENTERING")
    save_closed(w)
    w.step()
    assert w.repo.get_trade(active.id).state == "HEDGED_OPEN"


def _decay_then_restart(*, keep_window: bool):
    """30 minutes of zero net funding, a restart, then 31 more minutes: 61 minutes of readings at the floor."""
    w = World()
    active = w.open()
    w.step()
    w.src["S"].rate_per_hour = D(0)
    for _ in range(30):
        w.clock.advance(minutes=1)
        w.step()
    assert w.repo.get_trade(active.id).context.get("edge_window", {}).get("buckets")
    if not keep_window:
        w.repo.merge_context(active.id, edge_window=None)
    restored = w.new_engine()
    assert run(restored.recover()) == []
    for _ in range(31):
        w.clock.advance(minutes=1)
        w.step(engine=restored)
    return w.repo.get_trade(active.id).context


def test_edge_decay_window_is_not_reset_by_a_restart():
    assert _decay_then_restart(keep_window=True)["entry_stopped"]["reason"] == "edge_decayed"


def test_without_the_saved_window_a_restart_would_need_a_fresh_hour():
    # The control for the test above: the saved readings are what let the stop come on time.
    assert _decay_then_restart(keep_window=False).get("entry_stopped") is None


def test_loss_guard_reset_needs_auth_is_audited_and_does_not_resume_the_kill_switch():
    r = Rig(params_kw={"max_consecutive_losses": 1})
    save_closed(r)
    r.kill.pause("test", "review losses")
    client, _ = make(r)
    body = {"actor": "operator", "reason": "reviewed fee-churn incident"}
    assert client.post("/admin/reset-loss-guards", json=body).status_code == 401
    headers = {"X-Admin-Token": TOKEN}
    assert client.post("/admin/reset-loss-guards", json={}, headers=headers).status_code == 422
    assert r.engine.admission_block("BTC") == "consecutive_loss_limit"
    assert client.post("/admin/reset-loss-guards", json=body, headers=headers).status_code == 200
    assert r.engine.admission_block("BTC") is None and r.kill.pause_new_entries
    assert r.repo.get_kv("entry_loss_guard_reset:paper")["actor"] == "operator"
    from app.persistence.models import AuditLog
    with r.repo.session() as s:
        assert s.query(AuditLog).filter(AuditLog.kind == "entry_loss_guard_reset").count() == 1


def test_a_failed_reset_is_not_buffered_for_a_surprise_later_acknowledgement(monkeypatch):
    from sqlalchemy.exc import OperationalError
    r = Rig()
    client, _ = make(r)

    def offline():
        raise OperationalError("offline", {}, RuntimeError("offline"))

    before = r.repo.backlog_size
    with monkeypatch.context() as patch:
        patch.setattr(r.repo, "session", offline)
        response = client.post("/admin/reset-loss-guards", json={"actor": "operator", "reason": "reviewed incident"},
                               headers={"X-Admin-Token": TOKEN})
    assert response.status_code == 503 and r.repo.backlog_size == before
    assert r.repo.get_kv("entry_loss_guard_reset:paper") is None


def test_no_fill_records_are_neither_losses_nor_executed_win_rate_denominators():
    r = Rig()
    save_closed(r, tid="loss", net="-1")
    save_closed(r, tid="flat", net="0", no_fills=True)
    save_closed(r, tid="win", net="2")
    client, _ = make(r)
    summary = client.get("/api/performance").json()["summary"]
    assert summary["closed_trades"] == 3 and summary["executed_closed_trades"] == 2
    assert summary["wins"] == summary["losses"] == summary["no_fill_records"] == 1
    assert summary["win_rate"] == 0.5 and summary["breakeven_trades"] == 0


def test_research_and_strategy_curves_remain_separate_without_rewriting_combined_history():
    r = Rig()
    save_closed(r, tid="standard", net="-1")
    save_closed(r, tid="research", net="-9", shadow=True)
    client, _ = make(r)
    p = client.get("/api/performance").json()
    assert p["summary_scope"] == "all_groups" and p["summary"]["net_pnl_total"] == -10
    assert p["strategy_summary"]["net_pnl_total"] == -1
    assert p["research_summary"]["net_pnl_total"] == -9
    assert {v["trade"] for v in p["strategy_cumulative"]} == {"standard"}
    assert {v["trade"] for v in p["research_cumulative"]} == {"research"}


def test_unpriced_open_trade_cannot_disappear_from_a_complete_headline_total():
    r = Rig()
    r.scan()
    run(r.engine.run_once())
    a = r.engine.active["arb0001"]
    a.last_marks.clear()
    a.last_obs = None
    client, _ = make(r)
    summary = client.get("/api/performance").json()["strategy_summary"]
    assert summary["unpriced_open_trades"] == 1
    assert not summary["valuation_complete"] and summary["net_pnl_total"] is None


def test_open_trade_close_estimate_includes_fees_and_becomes_unavailable_when_books_age():
    r = Rig()
    r.scan()
    run(r.engine.run_once())
    a = r.engine.active["arb0001"]
    run(r.engine.observe(a))
    client, _ = make(r)
    money = client.get("/api/trades/arb0001").json()["money"]
    assert money["estimated_exit_costs"] > 0
    assert money["net_after_estimated_exit_costs"] < money["net"]
    r.clock.advance(seconds=20)  # re-priced every 15 s: the latest check's books still give the estimate
    assert client.get("/api/trades/arb0001").json()["money"]["estimated_exit_costs"] > 0
    r.clock.advance(seconds=41)
    money = client.get("/api/trades/arb0001").json()["money"]
    assert money["estimated_exit_costs"] is None  # never promise a close from an old book


def test_pending_funding_survives_restart_without_dropping_or_double_paying(monkeypatch):
    from app.persistence.models import as_utc
    from tests.unit.helpers import funding
    w = World()
    settle_at = w.clock.now() + timedelta(hours=8)
    next_time = settle_at

    def custom_funding(src):
        async def get_funding_info(symbol: str):
            return funding(src.rate_per_hour, interval=1, venue=src.name, now=w.clock.now()).model_copy(
                update={"symbol": symbol, "next_funding_time": next_time})

        monkeypatch.setattr(src, "get_funding_info", get_funding_info)

    custom_funding(w.src["L"])
    custom_funding(w.src["S"])
    w.src["L"].rate_per_hour = D(0)
    w.src["S"].rate_per_hour = D("0.0005")
    active = w.open()
    enter_fully(w, active)
    assert active.pending_funding["short"][0] == settle_at
    saved = w.repo.get_trade(active.id).context.get("pending_funding")
    assert saved and "short" in saved

    # Simulate restart straddling `settle_at`: venue already rolled next_funding_time forward by 2 h.
    restored = w.new_engine()
    assert run(restored.recover()) == []
    r_active = restored.active[active.id]
    assert r_active.pending_funding["short"][0] == settle_at
    w.clock.advance(seconds=(settle_at - w.clock.now()).total_seconds() + 5)
    next_time = settle_at + timedelta(hours=2)
    w.step(engine=restored)
    short_payments = [p for p in w.repo.funding_payments(active.id) if p.venue == "S"]
    assert len(short_payments) == 1 and as_utc(short_payments[0].timestamp) == settle_at
    w.clock.advance(seconds=15)
    w.step(engine=restored)
    assert len([p for p in w.repo.funding_payments(active.id) if p.venue == "S"]) == 1


def test_reset_loss_guards_clears_legacy_closed_trade_with_null_closed_at_via_opened_at():
    r = Rig(params_kw={"max_consecutive_losses": 1})
    old_open = r.clock.now() - timedelta(days=1)
    r.repo.create_trade(
        id="legacy_null_close", asset="BTC", run_mode="paper", long_venue="L", short_venue="S",
        long_symbol="BTCUSDT", short_symbol="BTCUSDT", state="CLOSED", opened_at=old_open,
        closed_at=None, target_notional_per_leg=D(500), leverage=D(4),
        baseline_long_equity=D(125), baseline_short_equity=D(125), exit_reason="edge_decayed",
        context={"shadow": False}, pnl={"total_realized_pnl": "-5", "funding_pnl": "0",
        "hedge_trading_pnl": "-5", "fees": "0", "slippage_estimate": "0"},
    )
    outcomes = r.repo.closed_trade_outcomes("paper")
    assert outcomes and "opened_at" in outcomes[0] and outcomes[0]["closed_at"] is None
    assert r.engine.admission_block("BTC") == "entry_loss_evidence_unavailable"

    client, _ = make(r)
    headers = {"X-Admin-Token": TOKEN}
    resp = client.post("/admin/reset-loss-guards", json={"actor": "operator", "reason": "cleared legacy null closed_at"},
                       headers=headers)
    assert resp.status_code == 200
    assert r.engine.admission_block("BTC") is None

    # A broken record opened AFTER reset_at still fails closed.
    r.clock.advance(minutes=1)
    r.repo.create_trade(
        id="new_null_close", asset="BTC", run_mode="paper", long_venue="L", short_venue="S",
        long_symbol="BTCUSDT", short_symbol="BTCUSDT", state="CLOSED", opened_at=r.clock.now(),
        closed_at=None, target_notional_per_leg=D(500), leverage=D(4),
        baseline_long_equity=D(125), baseline_short_equity=D(125), exit_reason="edge_decayed",
        context={"shadow": False}, pnl={"total_realized_pnl": "-5", "funding_pnl": "0",
        "hedge_trading_pnl": "-5", "fees": "0", "slippage_estimate": "0"},
    )
    assert r.engine.admission_block("BTC") == "entry_loss_evidence_unavailable"


def test_clear_block_new_trades_enforces_auth_manual_checks_cache_eviction_and_audit(monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app.persistence.models import AuditLog

    r = Rig()
    r.kill.pause("test", "keep paused")
    r.repo.set_kv("block_new_trades", {"reason": "trade arb0009 needs manual intervention"})
    r.repo.create_trade(
        id="arb0009", asset="BTC", run_mode="paper", long_venue="L", short_venue="S",
        long_symbol="BTCUSDT", short_symbol="BTCUSDT", state="MANUAL_INTERVENTION_REQUIRED",
        opened_at=r.clock.now(), target_notional_per_leg=D(500), leverage=D(4), context={},
    )
    client, _ = make(r)
    headers = {"X-Admin-Token": TOKEN}
    body = {"actor": "operator", "reason": "verified positions flat"}

    # Auth and validation checks.
    assert client.post("/admin/clear-block-new-trades", json=body).status_code == 401
    assert client.post("/admin/clear-block-new-trades", json={}, headers=headers).status_code == 422

    # Refused while an unfinished trade is in MANUAL_INTERVENTION_REQUIRED.
    assert client.post("/admin/clear-block-new-trades", json=body, headers=headers).status_code == 409
    assert r.engine.blocked() == "trade arb0009 needs manual intervention"

    # Mark trade closed, but leave recovery_issues non-empty -> still refused (409).
    r.repo.update_trade("arb0009", state="CLOSED", closed_at=r.clock.now())
    r.engine.recovery_issues["arb0009"] = "manual intervention required"
    assert client.post("/admin/clear-block-new-trades", json=body, headers=headers).status_code == 409
    assert r.engine.blocked() == "trade arb0009 needs manual intervention"

    # DB outage during clear -> 503, non-buffered, cache preserved.
    r.engine.recovery_issues.clear()
    before_backlog = r.repo.backlog_size

    def offline():
        raise OperationalError("offline", {}, RuntimeError("offline"))

    with monkeypatch.context() as patch:
        patch.setattr(r.repo, "session", offline)
        resp = client.post("/admin/clear-block-new-trades", json=body, headers=headers)
    assert resp.status_code == 503 and r.repo.backlog_size == before_backlog
    assert "block_new_trades" in r.repo._kv_cache

    # Succeeds once DB is up and no manual/recovery issues remain.
    resp = client.post("/admin/clear-block-new-trades", json=body, headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["cleared"] is True and data["was_blocked"] is True
    assert data["previous_reason"] == "trade arb0009 needs manual intervention"
    assert data["new_trades_blocked"] is None
    assert r.engine.blocked() is None and r.kill.pause_new_entries  # kill switch untouched
    assert "block_new_trades" not in r.repo._kv_cache  # evicted even if DB drops later
    with r.repo.session() as s:
        audits = s.query(AuditLog).filter(AuditLog.kind == "clear_block_new_trades").all()
    assert len(audits) == 1 and audits[0].data["actor"] == "operator" and audits[0].data["was_blocked"] is True

    # Verify Repository.delete_kv also evicts cache and returns deleted status accurately.
    r.repo.set_kv("temp_flag", {"k": "v"})
    assert "temp_flag" in r.repo._kv_cache
    assert r.repo.delete_kv("temp_flag") is True
    assert "temp_flag" not in r.repo._kv_cache and r.repo.get_kv("temp_flag") is None
    assert r.repo.delete_kv("temp_flag") is False
