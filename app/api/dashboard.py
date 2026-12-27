"""Read-only dashboard data (no secrets, no actions). Every function returns plain JSON-safe values.

The page in app/api/static/dashboard.html polls these endpoints. Numbers are shown as the bot stores them;
edges are annualised percent (APR) because that is how people compare funding.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.bootstrap import Runtime
from app.domain.trade import TERMINAL, TradeState
from app.execution.engine import LAST_KNOWN_PRICE_MAX_AGE
from app.notifications.entry_messages import ENTRY_CHECK_MESSAGES as PLAIN
from app.persistence.evidence import sample_counts
from app.persistence.models import as_utc

STARTED_AT = datetime.now(UTC)

def _f(x: Any) -> float | None:
    return None if x is None else float(x)


def _iso(dt) -> str | None:
    dt = as_utc(dt)
    return None if dt is None else dt.isoformat()


def overview(rt: Runtime, *, all_scans: bool = False) -> dict[str, Any]:
    now = rt.clock.now()
    decisions = rt.repo.recent_decisions(200)
    blockers: Counter = Counter()
    outcomes: Counter = Counter()
    for d in decisions:
        outcomes[d.outcome] += 1
        missing = {c["name"] for c in d.checks if not c.get("passed", True)}
        for c in d.checks:
            prerequisite = c["name"].replace("_rate_matches", "_reference_available")
            if (not c.get("passed", True) and c.get("blocking") != "info"
                    and (prerequisite == c["name"] or prerequisite not in missing)):
                blockers[c["name"]] += 1

    scans = {}
    for asset, r in rt.scanner.last_report.copy().items():
        # with hundreds of coins only those that matter get a card: something tradable, checked, opened or failing
        if not (r.pairs_found or r.verified or r.opened or r.shadow_opened or not r.zero_delta_ok):
            continue
        scans[asset] = {
            "scanned_at": r.scanned_at, "zero_delta_ok": r.zero_delta_ok, "markets": r.total_markets,
            "eligible_markets": r.zero_delta_eligible_markets, "pairs": r.pairs_found,
            "executable_pairs": r.executable_pairs, "verified": r.verified, "outcomes": r.outcomes,
            "opened": list(r.opened), "shadow_opened": list(r.shadow_opened), "note": r.note,
            "market_validation": r.market_validation,
        }
    trades = rt.repo.all_trades()
    open_trades = [t for t in trades if TradeState(t.state) not in TERMINAL]
    closed = [t for t in trades if TradeState(t.state) is TradeState.CLOSED]
    pnl_total = sum((Decimal(t.pnl["total_realized_pnl"]) for t in closed if t.pnl), Decimal(0))
    scans = sorted(scans.items(), key=lambda kv: (-kv[1]["verified"], -kv[1]["executable_pairs"], kv[0]))
    health = rt.health.snapshot()
    return {
        "now": now.isoformat(),
        "uptime_seconds": (now - STARTED_AT).total_seconds() if now >= STARTED_AT else 0,
        "mode": rt.params.run_mode,
        "live_trading_enabled": rt.params.run_mode == "live",  # the bot refuses to start in live mode unless gated
        "kill_switch": {"pause_new_entries": rt.kill.pause_new_entries, "emergency_flatten": rt.kill.emergency_flatten},
        "blocked_reason": rt.engine.blocked(),
        "health": health, "health_ok": bool(health) and all(c["ok"] for c in health.values() if c["critical"]),
        "database_ok": rt.repo.db_ok, "database_backlog": rt.repo.backlog_size,
        "version": getattr(rt.runner, "version", None),
        "runtime_metrics": {"loops": dict(getattr(rt.runner, "loop_metrics", {})),
                            "event_loop": rt.runner.loop_monitor.metrics() if hasattr(rt.runner, "loop_monitor") else {},
                            "public_http": {a.name: a._http.diagnostics() for a in rt.adapters.values()
                                            if hasattr(a, "_http")},
                            "candle_feeds": {a.name: a.candle_diagnostics() for a in rt.adapters.values()
                                             if hasattr(a, "candle_diagnostics")},
                            "zero_delta_db": rt.zd._postgres.diagnostics()
                                if rt.zd and getattr(rt.zd, "_postgres", None) and hasattr(rt.zd._postgres, "diagnostics")
                                else {}},
        "scan_interval_seconds": rt.params.scan_interval_seconds,
        "data_source": "postgres" if rt.scanner.database_source else "dash",
        "discovery_refresh_minute": rt.scanner.zd_settings.refresh_minute,
        "excluded_venues": sorted(rt.scanner.excluded_venues),
        "allowed_venues": list(rt.scanner.zd_settings.allowed_venues),
        "provider_block": rt.scanner._zd_alerted,
        "selection_at": rt.scanner.last_selection.get("at"),
        "market_at": rt.scanner.last_market_at,
        "ranking_metric": rt.params.selection_metric,
        "discovery": dict(rt.scanner.discovery),
        "assets": rt.settings.scan_assets,
        "scans": dict(scans if all_scans else scans[:24]), "scan_rows_total": len(scans),
        "sweep": {**rt.scanner.sweep, "progress": rt.scanner.progress, "watching": len(rt.scanner.watch)},
        "top_blockers": [{"check": k, "plain": PLAIN.get(k, k), "count": v} for k, v in blockers.most_common(8)],
        "decision_outcomes": dict(outcomes),
        "open_trades": len(open_trades), "closed_trades": len(closed),
        "open_trade_by_asset": {t.asset: t.id for t in open_trades},
        # Paper allows one manual trade per route (project.md section 86): Market checks the exact route.
        "open_trade_by_route": {f"{t.asset}|{t.long_venue}|{t.short_venue}": t.id for t in open_trades},
        "closed_pnl_usd": str(pnl_total),
        "limits": {"max_concurrent_trades": rt.params.max_concurrent_trades,
                    "target_notional_per_leg_usd": str(rt.params.target_notional_per_leg_usd),
                    "min_expected_net_edge_bps": str(rt.params.min_expected_net_edge_bps),
                    "asymmetric_interval_edge_surcharge_bps": str(rt.params.asymmetric_interval_edge_surcharge_bps),
                    "leverage": str(rt.params.target_leverage),
                    "watch_interval_seconds": rt.params.watch_interval_seconds,
                    "shadow_paper_enabled": rt.params.run_mode == "paper" and rt.params.shadow_paper_enabled,
                    "shadow_capacity": rt.params.selection_count},
        "locked": {"max_leverage": str(rt.params.max_allowed_leverage),
                    "twap_minutes": rt.params.twap_entry_duration_minutes,
                    "child_usd": str(rt.params.twap_max_child_notional_usd),
                    "low_vol_percentile": str(rt.params.low_vol_max_percentile),
                    "spread_horizon_hours": rt.params.funding_screening_horizon_minutes // 60,
                    "controlled_exit_ratio": str(rt.params.controlled_exit_equity_ratio),
                    "emergency_exit_ratio": str(rt.params.emergency_exit_equity_ratio),
                    "controlled_exit_minutes": rt.params.controlled_exit_duration_minutes,
                    "emergency_exit_seconds": rt.params.emergency_exit_target_seconds,
                    "earnings_blackout_days": rt.params.earnings_blackout_days},
        "paper_defaults_in_use": sorted(k for k, v in rt.params.provenance.items() if v == "paper_default"),
        "explicit_parameters": sorted(k for k, v in rt.params.provenance.items() if v == "explicit"),
        "entry_guards": {"max_daily_realized_loss_usd": _f(rt.params.max_daily_realized_loss_usd),
                         "max_consecutive_losses": rt.params.max_consecutive_losses,
                         "loss_reentry_cooldown_minutes": rt.params.loss_reentry_cooldown_minutes,
                         "unconfigured": [k for k in ("max_daily_realized_loss_usd", "max_consecutive_losses",
                                                      "loss_reentry_cooldown_minutes") if getattr(rt.params, k) is None],
                         "profit_gated_block": rt.engine.admission_block("", shadow=False),
                         "research_block": rt.engine.admission_block("", shadow=True)},
    }


def decisions(rt: Runtime, limit: int = 60) -> list[dict[str, Any]]:
    out = []
    for d in rt.repo.recent_decisions(limit):
        failed = [c["name"] for c in d.checks if not c.get("passed", True) and c.get("blocking") != "info"]
        out.append({
            "id": d.id, "at": _iso(d.recorded_at), "asset": d.asset, "long": d.long_venue, "short": d.short_venue,
            "outcome": d.outcome, "failed": failed, "failed_plain": [PLAIN.get(n, n) for n in failed],
            "expected_net_edge_bps": d.metrics.get("expected_net_edge_bps"),
            "low_vol_score": d.metrics.get("low_vol_score"),
            "low_vol_limit": next((c["limit"] for c in d.checks if c["name"] == "low_vol_score"), None),
            "entry_spread_pct": d.metrics.get("entry_spread_pct"),
            "net_funding_per_hour": d.metrics.get("net_funding_per_hour"),
            "breakeven_hours": d.metrics.get("breakeven_hours"),
            "expected_hold_hours": d.metrics.get("expected_hold_hours"),
            "round_trip_cost_bps": d.metrics.get("round_trip_cost_bps"),
            "income_assumption": d.metrics.get("income_assumption"),
            "forecast_horizon_hours": d.metrics.get("forecast_horizon_hours"),
            "forecast_equivalent_target_hours": d.metrics.get("forecast_equivalent_target_hours"),
            "settlement_breakeven_hours": d.metrics.get("settlement_breakeven_hours"),
            "forecast_model": d.metrics.get("forecast_model"),
            "trade_id": d.trade_id,
            "checks": [{"name": c["name"], "passed": c["passed"], "value": c["value"], "limit": c["limit"],
                        "blocking": c.get("blocking", "reject")}
                       for c in d.checks],
        })
    return out


def opportunities(rt: Runtime) -> dict[str, Any]:
    """The best pairs across every coin scanned, by 7-day average funding (display order, not a score)."""
    return {"pairs": rt.scanner.last_top_pairs, "source": "postgres" if rt.scanner.database_source else "dash",
             "scope": "history-validated database shortlist" if rt.scanner.database_source else "scanned assets",
             "metric": "mean", "at": rt.scanner.last_market_at, "partial": rt.scanner.last_market_partial,
             "provider_block": rt.scanner._zd_alerted,
             "manual_entry_enabled": (rt.params.run_mode == "paper" and rt.engine.supports_manual_paper
                                      and bool(rt.settings.admin_api_token))}


def selection(rt: Runtime) -> dict[str, Any]:
    """Diagnostic replay, out-of-sample research and actual forward trial status, explicitly distinguished.

    Audit 2026-11-13 (M2): this used to deep-copy the 1.78 MB selection and scan every saved pick's JSON on each
    5-second refresh (about 2.4 s of server time). Rows are now copied shallowly without their evidence, only the
    trades of the selected coins are read, and the track record comes from the small selection_scores table.
    """
    src = rt.scanner.last_selection or rt.repo.latest_selection()
    if not src:
        return {}
    out = dict(src)
    assets = {row["asset"] for kind in ("overall", "tradable") for row in src.get(kind, [])}
    trials = rt.repo.trades_for_assets(assets)
    made_at = datetime.fromisoformat(out["at"]) if out.get("at") else None
    for kind in ("overall", "tradable"):
        out[kind] = []
        for source_row in src.get(kind, []):
            row = {k: v for k, v in source_row.items() if k not in ("funding_evidence", "funding_evidence_format")}
            out[kind].append(row)
            if "evidence_samples" not in row and source_row.get("funding_evidence") is not None:
                row["evidence_samples"] = sample_counts(source_row)
            matches = [t for t in trials if not (t.context or {}).get("manual") and (t.asset, t.long_venue, t.short_venue) ==
                       (row["asset"], row["long"], row["short"])]
            if matches:
                t = matches[-1]
                trial = {"status": t.state, "trade_id": t.id, "shadow": bool((t.context or {}).get("shadow")),
                         "net": _pnl_numbers(rt, t)["net"]}
                if t.closed_at is not None and made_at is not None and as_utc(t.closed_at) < made_at:
                    # Live 2026-10-02: US was picked again a day after its trial closed and the plan showed that old
                    # trial as the new pick's result. A trial that ended before this selection is only history.
                    row["forward"] = {**(row.get("forward") or {}), "previous_trial": trial}
                    continue
                active = rt.engine.active.get(t.id)
                row["forward"] = {**trial, "entry_wait": active.gate_wait if active else None}
    out["track_record"] = rt.repo.selection_track_record()
    return out


def alerts(rt: Runtime, limit: int = 40) -> list[dict[str, Any]]:
    return [{"at": _iso(a.recorded_at), "kind": a.kind, "severity": a.severity, "message": a.message,
             "trade_id": a.trade_id, "delivered": a.delivered} for a in rt.repo.recent_alerts(limit)]


def _timing(rt: Runtime, t, transitions: list[tuple[str, datetime]] | None = None) -> dict[str, Any]:
    """When each phase started, taken from the recorded state transitions (works for live trades too).

    `transitions` comes from Repository.state_transitions_by_trade when many trades are listed: one query for all
    of them instead of one per trade (audit 2026-11-13, M2)."""
    if transitions is None:
        transitions = [(a.data.get("to"), a.recorded_at) for a in rt.repo.audit_for(t.id)
                       if a.kind == "state_transition"]
    at: dict[str, datetime] = {}
    for to, recorded_at in transitions:
        when = as_utc(recorded_at)
        if to == "ENTERING":
            at.setdefault("entering", when)
        elif to == "HEDGED_OPEN":
            at.setdefault("hedged", when)
        elif to in ("EXIT_PENDING", "CONTROLLED_EXIT", "EMERGENCY_EXIT", "EXITING"):
            at.setdefault("exit_start", when)
        elif to == "CLOSED":
            at["closed"] = when
    is_open = TradeState(t.state) not in TERMINAL
    closed = as_utc(t.closed_at) or at.get("closed")
    start = at.get("entering") or (as_utc(t.opened_at) if is_open or t.state == "CLOSED" else None)
    hedged, exit_start = at.get("hedged"), at.get("exit_start")
    until = rt.clock.now() if is_open else closed
    entry_end = hedged or exit_start or closed

    def secs(a, b):
        return None if a is None or b is None else max(0.0, (b - a).total_seconds())

    return {
        "entry_started_at": _iso(start), "entry_ended_at": _iso(entry_end),
        "hedged_at": _iso(hedged), "exit_started_at": _iso(exit_start),
        "closed_at": _iso(closed),
        "entry_seconds": secs(start, entry_end or until),
        "entry_done": hedged is not None,
        "entry_in_progress": is_open and start is not None and entry_end is None,
        "hold_seconds": secs(hedged, exit_start or until),
        "exit_seconds": secs(exit_start, until),
        "total_seconds": secs(start, until),
    }


def _pnl_numbers(rt: Runtime, t) -> dict[str, Any]:
    """Final numbers for a closed trade, mark-to-market numbers (before closing costs) for an open one."""
    active = rt.engine.active.get(t.id)
    if t.pnl:
        p = t.pnl
        return {"live": False, "net": float(p["total_realized_pnl"]), "funding": float(p["funding_pnl"]),
                 "price": float(p["hedge_trading_pnl"]), "fees": float(p["fees"]),
                  "slippage": float(p["slippage_estimate"]),
                  "status": "funding_pending" if (t.context or {}).get("funding_reconciliation", {}).get("status") == "pending" else "final",
                 "estimated_exit_costs": 0.0, "net_after_estimated_exit_costs": float(p["total_realized_pnl"])}
    if active is not None:
        p, how = rt.engine.live_valuation(active)
        if how["status"] == "unavailable":
            # An unvalued open leg would read as a loss of its whole notional (-$99 on a $0.13 reality): no number.
            return {"live": True, "net": None, "funding": float(p.funding_net), "price": None,
                    "fees": float(p.fees), "slippage": float(p.slippage_estimate), "status": "unavailable",
                    "note": f"no recent price for the {' and '.join(how['unpriced_legs'])} leg (venue unreachable)"}
        out = {"live": True, "net": float(p.total), "funding": float(p.funding_net), "price": float(p.hedge_trading),
                "fees": float(p.fees), "slippage": float(p.slippage_estimate), "status": how["status"]}
        closing = rt.engine.estimated_close_costs(active)
        out.update(estimated_exit_costs=_f(closing["total"]),
                   net_after_estimated_exit_costs=_f(p.total - closing["total"]) if closing["total"] is not None else None,
                   close_estimate_status=closing["status"])
        if how["stale_legs_seconds"]:
            out["stale_legs_seconds"] = how["stale_legs_seconds"]
            out["note"] = "valued with last-known prices: " + ", ".join(
                f"{leg} {secs:.0f} s old" for leg, secs in how["stale_legs_seconds"].items())
        return out
    terminal = TradeState(t.state) in TERMINAL
    return {"live": not terminal, "net": None, "funding": None, "price": None, "fees": None, "slippage": None,
            "status": "unavailable", "note": "no recorded P&L" if terminal else "trade not loaded in the engine"}


MIN_HOURS_TO_ANNUALIZE = 1.0  # a few minutes' result scaled to a year is noise, not a rate


def trades(rt: Runtime) -> list[dict[str, Any]]:
    live = {s["id"]: s for s in rt.engine.summary()}
    transitions = rt.repo.state_transitions_by_trade()
    filled = rt.repo.entry_notional_by_trade()
    out = []
    for t in reversed(rt.repo.all_trades()):
        timing = _timing(rt, t, transitions.get(t.id, []))
        num = _pnl_numbers(rt, t)
        # Returns are measured on what was actually bought, not on the planned size: the median trade filled 40 % of
        # its target, so dividing by the target understated every return about 2.5x (audit 2026-11-13, M9).
        position = float(filled[t.id]) if filled.get(t.id) else None
        ret = None if num["net"] is None or position is None else num["net"] / position * 100
        hours = (timing["total_seconds"] or 0) / 3600
        active = rt.engine.active.get(t.id)
        obs = active.last_obs if active else None
        exposure = (_f(obs.delta.long_usd + obs.delta.short_usd) if obs and obs.delta and obs.observed_at
                    and rt.clock.now() - obs.observed_at <= LAST_KNOWN_PRICE_MAX_AGE and num["net"] is not None
                    else None)
        row = {
            "id": t.id, "asset": t.asset, "state": t.state, "long": t.long_venue, "short": t.short_venue,
            "run_mode": t.run_mode, "is_open": TradeState(t.state) not in TERMINAL,
            "shadow": bool((t.context or {}).get("shadow")),
            "manual": bool((t.context or {}).get("manual")),
            "opened_at": _iso(t.opened_at), "closed_at": _iso(t.closed_at),
            "target_per_leg_usd": str(t.target_notional_per_leg), "leverage": str(t.leverage),
            "filled_notional_usd": position, "gross_exposure_usd": exposure,
            "exit_reason": t.exit_reason, "max_delta_imbalance_usd": str(t.max_delta_imbalance_usd),
            "pnl": t.pnl, "timing": timing, "money": num, "return_pct": ret, "return_basis": "filled_notional"
            if position else None,
            "annualized_return_pct": None if ret is None or hours < MIN_HOURS_TO_ANNUALIZE else ret / (hours / 8760),
        }
        row.update({k: v for k, v in live.get(t.id, {}).items() if k not in row})
        out.append(row)
    return out


def performance(rt: Runtime) -> dict[str, Any]:
    rows = list(reversed(trades(rt)))  # oldest first

    def total(key, group):
        return sum((Decimal(str(r["money"][key])) for r in group if r["money"].get(key) is not None), Decimal(0))

    def metrics(group):
        closed_records = [r for r in group if r["state"] == "CLOSED"]
        closed = [r for r in closed_records if r["money"]["net"] is not None]
        open_ = [r for r in group if r["is_open"]]
        priced = [r for r in open_ if r["money"]["net"] is not None]
        no_fills = [r for r in closed if r["exit_reason"] == "no_fills" and r["money"]["net"] == 0]
        wins = sum(r["money"]["net"] > 0 for r in closed)
        losses = sum(r["money"]["net"] < 0 for r in closed)
        executed = len(closed) - len(no_fills)
        net_closed, unrealized = total("net", closed), total("net", priced)
        complete = len(priced) == len(open_) and len(closed) == len(closed_records)

        def avg(key, finished):
            vals = [r["timing"][key] for r in group if finished(r["timing"]) and r["timing"][key] is not None]
            return sum(vals) / len(vals) if vals else None

        exposure_complete = all(r["gross_exposure_usd"] is not None for r in open_)
        exposure = sum(r["gross_exposure_usd"] for r in open_ if r["gross_exposure_usd"] is not None)
        measured = [r for r in closed if r["filled_notional_usd"] is not None]
        notional = sum((Decimal(str(r["filled_notional_usd"])) for r in measured), Decimal(0))
        best = max(closed, key=lambda r: r["money"]["net"], default=None)
        worst = min(closed, key=lambda r: r["money"]["net"], default=None)
        summary = {
            "closed_trades": len(closed_records), "open_trades": len(open_), "wins": wins, "losses": losses,
            "executed_closed_trades": executed, "no_fill_records": len(no_fills),
            "breakeven_trades": executed - wins - losses, "win_rate": wins / executed if executed else None,
            "net_pnl_closed": float(net_closed), "unrealized_pnl_open": float(unrealized) if priced else None,
            "net_pnl_total": float(net_closed + unrealized) if complete else None,
            "known_net_pnl": float(net_closed + unrealized), "valuation_complete": complete,
            "unpriced_open_trades": len(open_) - len(priced), "unpriced_closed_trades": len(closed_records) - len(closed),
            "funding_total": float(total("funding", closed + open_)),
            "fees_total": float(total("fees", closed + open_)),
            "price_pnl_total": float(total("price", closed + priced)),
            "avg_entry_seconds": avg("entry_seconds", lambda t: t["entry_done"]),
            "avg_hold_seconds": avg("hold_seconds", lambda t: t["exit_started_at"] or t["closed_at"]),
            "avg_exit_seconds": avg("exit_seconds", lambda t: t["closed_at"]),
            "exposure_open_usd": exposure if exposure_complete else None,
            "return_on_notional_pct": float(total("net", measured) / notional * 100) if notional else None,
            "best_trade": None if best is None else {"id": best["id"], "net": best["money"]["net"]},
            "worst_trade": None if worst is None else {"id": worst["id"], "net": worst["money"]["net"]},
        }
        curve, running = [], Decimal(0)
        for r in sorted((r for r in closed if r["closed_at"]), key=lambda r: r["closed_at"]):
            running += Decimal(str(r["money"]["net"]))
            curve.append({"at": r["closed_at"], "pnl": float(running), "trade": r["id"]})
        if priced and complete:
            curve.append({"at": rt.clock.now().isoformat(), "pnl": float(running + unrealized),
                          "trade": "open", "live": True})
        return summary, curve

    combined, cumulative = metrics(rows)
    mode_rows = [r for r in rows if r["run_mode"] == rt.params.run_mode]
    mode_summary, _ = metrics(mode_rows)
    standard, standard_curve = metrics([r for r in mode_rows if not r["shadow"] and not r["manual"]])
    research, research_curve = metrics([r for r in mode_rows if r["shadow"]])
    manual, _ = metrics([r for r in mode_rows if r["manual"]])
    standard_all, _ = (metrics([r for r in rows if not r["shadow"] and not r["manual"]])
                       if len(mode_rows) != len(rows) else (standard, []))
    research_all, _ = metrics([r for r in rows if r["shadow"]]) if len(mode_rows) != len(rows) else (research, [])
    manual_all, _ = metrics([r for r in rows if r["manual"]]) if len(mode_rows) != len(rows) else (manual, [])
    combined.update(shadow_trades=sum(r["shadow"] for r in rows),
                     shadow_net_pnl=research_all["net_pnl_total"], standard_net_pnl=standard_all["net_pnl_total"])
    funding, running_f = [], 0.0
    for f in rt.repo.all_funding_payments():
        if f.actual_payment is not None:
            running_f += float(f.actual_payment)
            funding.append({"at": _iso(f.timestamp), "total": running_f})
    groups = {}
    for name, summary in (("shadow_research", research_all), ("profit_gated", standard_all), ("manual_paper", manual_all)):
        groups[name] = {**summary, "trades": summary["closed_trades"] + summary["open_trades"],
                        "net_pnl": summary["net_pnl_total"], "funding": summary["funding_total"],
                        "fees": summary["fees_total"], "price_pnl": summary["price_pnl_total"]}
    return {
        "groups": groups,
        # Retain the combined API for existing observers; never silently rewrite the historical scope.
        "summary": combined, "summary_scope": "all_groups",
        "mode": rt.params.run_mode, "mode_summary": mode_summary, "included_modes": sorted({r["run_mode"] for r in rows}),
        "strategy_summary": standard, "research_summary": research, "manual_summary": manual,
        "strategy_cumulative": standard_curve, "research_cumulative": research_curve,
        "cumulative": cumulative,
        "funding_cumulative": funding,
        "per_trade": [{"id": r["id"], "asset": r["asset"], "live": r["is_open"], "state": r["state"],
                         "run_mode": r["run_mode"], "shadow": r["shadow"], "manual": r["manual"],
                       "funding": r["money"]["funding"], "price": r["money"]["price"], "fees": r["money"]["fees"],
                       "net": r["money"]["net"]} for r in rows if r["money"]["net"] is not None],
    }


def _avg_price(orders, leg: str, exit_: bool) -> dict[str, Any] | None:
    picked = [o for o in orders if o.leg == leg and bool(o.reduce_only) == exit_ and o.filled_quantity > 0
              and o.average_fill_price]
    qty = sum((o.filled_quantity for o in picked), Decimal(0))
    if not picked or qty == 0:
        return None
    notional = sum((o.filled_quantity * o.average_fill_price for o in picked), Decimal(0))
    return {"avg_price": float(notional / qty), "quantity": float(qty), "notional_usd": float(notional)}


def _funding_average_14d(t, observations) -> dict[str, Any]:
    """Mean of the saved hourly percent rates; keep the trade's original long/short direction."""
    end = ((t.context or {}).get("zero_delta") or {}).get("window_end")
    out = {"available": False, "start": None, "end": None, "expected_samples_per_leg": 337,
           "legs": [], "net_rate_per_hour_pct": None, "net_apr_pct": None,
           "reason": "The entry-time funding history window was not recorded."}
    if not end:
        return out
    try:
        end = as_utc(datetime.fromisoformat(str(end)))
    except ValueError:
        return out
    start = end - timedelta(days=14)
    out.update(start=_iso(start), end=_iso(end))
    expected = {start + timedelta(hours=i) for i in range(337)}
    means, incomplete = {}, []
    for role in ("long", "short"):
        venue = getattr(t, role + "_venue")
        series, conflicting = {}, False
        for obs in observations:
            at = as_utc(obs.timestamp)
            if obs.venue_name != venue or not start <= at <= end:
                continue
            rate = obs.normalized_funding_rate_per_hour  # percent/hour, not a fraction or settlement rate
            if at in series and series[at] != rate:
                conflicting = True
            series[at] = rate
        complete = series.keys() == expected and not conflicting
        mean = sum(series.values(), Decimal(0)) / len(series) if complete else None
        means[role] = mean
        out["legs"].append({"leg": role, "venue": venue, "samples": len(series),
                            "mean_rate_per_hour_pct": _f(mean),
                            "mean_apr_pct": None if mean is None else float(mean * 8760)})
        if not complete:
            incomplete.append(venue)
    if incomplete:
        out["reason"] = "Missing or inconsistent hourly history for " + ", ".join(incomplete) + "."
        return out
    net = means["short"] - means["long"]
    out.update(available=True, reason=None, net_rate_per_hour_pct=float(net), net_apr_pct=float(net * 8760))
    return out


def _entry_snapshot(t, observations=()) -> dict[str, Any]:
    """Frozen discovery rates and thresholds, never today's selection or configuration."""
    ctx = t.context or {}
    pair, params = ctx.get("zero_delta") or {}, ctx.get("params") or {}
    metrics = (ctx.get("decision") or {}).get("metrics") or {}
    breakeven = metrics.get("breakeven_hours")
    funding = []
    for role in ("long", "short"):
        leg = pair.get(role + "_leg") or {}
        rate, interval = leg.get("current_funding_per_hour"), leg.get("funding_interval_hours")
        funding.append({
            "leg": role, "venue": leg.get("venue_name") or getattr(t, role + "_venue"),
            "interval_hours": _f(interval), "as_of": leg.get("funding_as_of"),
            "rate_pct": None if rate is None or interval is None else float(Decimal(str(rate)) * Decimal(str(interval))),
        })
    stats = pair.get("stats") or {}
    mean, median = stats.get("mean"), stats.get("median")
    return {
        "funding": funding, "history_ends_at": pair.get("window_end"),
        "funding_as_of": min((leg["as_of"] for leg in funding), default=None) if all(leg["as_of"] for leg in funding) else None,
        "mean_funding_apr_pct": None if mean is None else float(Decimal(str(mean)) * 8760),
        "median_funding_apr_pct": None if median is None else float(Decimal(str(median)) * 8760),
        "average_funding_14d": _funding_average_14d(t, observations),
        "selection_metric": params.get("selection_metric"),
        "min_expected_net_edge_bps": _f(params.get("min_expected_net_edge_bps")),
        "low_vol_max_percentile": _f(params.get("low_vol_max_percentile")),
        "expected_hold_hours": _f(params.get("expected_hold_hours")),
        "breakeven_hours": _f(breakeven) if breakeven not in (None, "unreachable") else None,
        "twap_entry_duration_minutes": 0 if ctx.get("manual") else params.get("twap_entry_duration_minutes"),
    }


def _exposure_hours(orders, context, until, fill_times: dict[str, datetime] | None = None) -> dict[str, float | None]:
    """Integrate filled base quantity over real fill times, as hours at the originally planned full quantity.

    Fill times come from the fills table: an order's `updated_at` was rewritten by every restart before the
    2026-11-13 fix (audit M1), which made positions look younger than they were."""
    quantities = (context.get("entry_plan") or {}).get("slice_qty") or []
    target = sum((Decimal(q) for q in quantities), Decimal(0))
    if target <= 0:
        return {"long": None, "short": None}
    out = {}
    for leg in ("long", "short"):
        filled = [o for o in orders if o.leg == leg and o.filled_quantity > 0]
        if any(o.client_order_id not in (fill_times or {}) for o in filled):
            out[leg] = None
            continue
        hours = sum(((Decimal(1) if o.side == "BUY" else Decimal(-1)) * o.filled_quantity
                     * Decimal(str(max(0, (until - as_utc(fill_times[o.client_order_id])).total_seconds()))) / 3600
                     for o in filled), Decimal(0))
        out[leg] = float(abs(hours) / target)
    return out


def trade_detail(rt: Runtime, trade_id: str) -> dict[str, Any]:
    t = rt.repo.get_trade(trade_id)
    eq = rt.repo.equity_series(trade_id)
    audit = rt.repo.audit_for(trade_id)
    ctx = t.context or {}
    funding = sorted(rt.repo.funding_payments(trade_id), key=lambda f: (as_utc(f.timestamp), f.id))
    orders = rt.repo.orders_for(trade_id)
    slices = rt.repo.all_slices(trade_id)
    entry_slices = [s for s in slices if s.phase == "entry"]
    roles = {(leg.venue, leg.symbol): leg.role for leg in rt.repo.trade_legs(trade_id)}
    roles.update({(o.venue, o.symbol): o.leg for o in orders})
    roles.update({(t.long_venue, t.long_symbol): "long", (t.short_venue, t.short_symbol): "short"})
    fill_times: dict[str, datetime] = {}
    for f in sorted(rt.repo.fills_for(trade_id), key=lambda f: as_utc(f.filled_at)):
        fill_times.setdefault(f.client_order_id, f.filled_at)
    orders.sort(key=lambda o: (as_utc(fill_times.get(o.client_order_id) or o.updated_at), o.client_order_id))
    active = rt.engine.active.get(trade_id)
    base = (t.baseline_long_equity or 0) + (t.baseline_short_equity or 0)
    pnl_series = [{"at": _iso(e.recorded_at), "pnl": float(e.long_equity + e.short_equity - base)}
                  for e in eq if e.long_equity is not None and e.short_equity is not None and base]
    cum, running = [], Decimal(0)
    for f in funding:
        if f.actual_payment is not None:
            running += f.actual_payment
            cum.append({"at": _iso(f.timestamp), "total": float(running)})
    settled_count = sum(f.actual_payment is not None for f in funding)
    return {
        "id": t.id, "asset": t.asset, "state": t.state, "long": t.long_venue, "short": t.short_venue,
        "run_mode": t.run_mode, "is_open": TradeState(t.state) not in TERMINAL,
        "shadow": bool(ctx.get("shadow")),
        "manual": bool(ctx.get("manual")),
        "opened_at": _iso(t.opened_at), "closed_at": _iso(t.closed_at), "exit_reason": t.exit_reason,
        "target_per_leg_usd": float(t.target_notional_per_leg), "leverage": float(t.leverage),
        "max_delta_imbalance_usd": float(max(t.max_delta_imbalance_usd, active.max_delta_usd) if active
                                         else t.max_delta_imbalance_usd),
        "baseline_long_equity": _f(t.baseline_long_equity), "baseline_short_equity": _f(t.baseline_short_equity),
        "pnl": t.pnl, "money": _pnl_numbers(rt, t), "timing": _timing(rt, t), "pnl_series": pnl_series,
         "valuation_marks": {role: {"price": float(price), "at": _iso(at)}
                             for role, (at, price) in active.last_marks.items()
                             if rt.clock.now() - at <= LAST_KNOWN_PRICE_MAX_AGE} if active else {},
        "economics": {"forecast": (ctx.get("decision") or {}).get("metrics") or {},
                       "last_slice": ctx.get("last_slice_economics"),
                       "funding_basis": "simulated_cashflows_not_exchange_account_payments" if t.run_mode == "paper"
                                        else "venue_account_transactions",
                      "equivalent_full_size_hours": _exposure_hours(orders, ctx, as_utc(t.closed_at) or rt.clock.now(),
                                                                    fill_times),
                       "group": "manual_paper" if ctx.get("manual") else
                                "shadow_research" if ctx.get("shadow") else "profit_gated"},
        "funding_cumulative": cum,
        "funding_totals": {"recorded": settled_count, "unknown": len(funding) - settled_count,
                           "net_usd": float(running) if settled_count else None},
        "prices": {"long_entry": _avg_price(orders, "long", False), "short_entry": _avg_price(orders, "short", False),
                   "long_exit": _avg_price(orders, "long", True), "short_exit": _avg_price(orders, "short", True)},
        "decision": ctx.get("decision"),
        "entry_snapshot": _entry_snapshot(t, rt.repo.funding_observations(trade_id)),
        "entry_plan": ctx.get("entry_plan"), "entry_stopped": ctx.get("entry_stopped"), "exit": ctx.get("exit"),
        "entry_progress": {"planned": (ctx.get("entry_plan") or {}).get("slices"),
                           "processed": len(entry_slices), "filled": sum(s.status == "FILLED" for s in entry_slices)},
        "safety": {"controlled_exit_ratio": _f((ctx.get("params") or {}).get("controlled_exit_equity_ratio")),
                   "emergency_exit_ratio": _f((ctx.get("params") or {}).get("emergency_exit_equity_ratio"))},
        "equity": [{"at": _iso(e.recorded_at), "long_ratio": _f(e.long_ratio), "short_ratio": _f(e.short_ratio),
                    "net_delta_usd": _f(e.net_delta_usd)} for e in eq],
        "slices": [{"phase": s.phase, "index": s.slice_index, "status": s.status,
                    "planned_usd": _f(s.planned_notional), "submit_gap_ms": s.submission_time_difference_ms,
                     "at": _iso(s.long_submit_time)} for s in slices],
        "orders": [{"id": o.client_order_id, "leg": o.leg, "side": o.side, "qty": _f(o.filled_quantity),
                    "price": _f(o.average_fill_price), "fee_usd": _f(o.fee_usd), "status": o.status,
                     "reduce_only": o.reduce_only, "at": _iso(fill_times.get(o.client_order_id) or o.updated_at),
                     "time_kind": "fill" if o.client_order_id in fill_times else "record update"}
                    for o in orders],
        "funding": [{"at": _iso(f.timestamp), "venue": f.venue, "leg": roles.get((f.venue, f.symbol)),
                     "rate": _f(f.rate), "payment_usd": _f(f.actual_payment)}
                    for f in funding],
        "timeline": [{"at": _iso(a.recorded_at), "kind": a.kind, "detail": a.data} for a in audit
                     if a.kind in ("state_transition", "heal_flatten", "trade_created")],
        "risk_events": [{"at": _iso(r.recorded_at), "action": r.action, "priority": r.priority, "reasons": r.reasons}
                        for r in rt.repo.risk_events(trade_id)],
    }
