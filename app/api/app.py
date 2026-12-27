"""HTTP API: health, state, and authenticated operator actions (project.md sections 49, 50).

/health and /state are read-only and contain no secrets. Admin actions need the X-Admin-Token header to match
ADMIN_API_TOKEN; when that variable is unset the admin endpoints are disabled entirely.
"""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app.api import dashboard as dash
from app.bootstrap import Runtime, build_runtime
from app.core.instance_lock import InstanceLock
from app.domain.trade import TradeState
from app.exchanges.base import ExchangeError
from app.persistence.repository import DB_OUTAGE_ERRORS
from app.workers.scanner import ManualEntryRejected

STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger(__name__)

RUNNER_STOP_WAIT_SECONDS = 20  # how long shutdown waits for the loops to finish their current step
RUNNER_CANCEL_WAIT_SECONDS = 5  # and, once they are cancelled, for the cancellation to take effect


async def stop_runner(runner, task: asyncio.Task | None) -> None:
    """Ask the runner to stop and wait for it. Never raises for the runner's own outcome.

    A runner that overruns is cancelled and a failed one is logged. Neither may stop the caller from closing the
    connections afterwards: before this, a sweep still running at shutdown made it time out, fail with a traceback and
    skip the close.
    """
    runner.stop()
    if task is None:
        return
    done, _ = await asyncio.wait({task}, timeout=RUNNER_STOP_WAIT_SECONDS)
    if not done:
        log.warning("the runner did not stop within %s s and is being cancelled", RUNNER_STOP_WAIT_SECONDS)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=RUNNER_CANCEL_WAIT_SECONDS)
        if not done:
            log.error("the runner ignored the cancellation; closing without it")
            return
    if not task.cancelled() and task.exception() is not None:
        log.error("the runner ended with an error", exc_info=task.exception())


class AdminAction(BaseModel):
    actor: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=3, max_length=300)


class ManualPaperEntryAction(BaseModel):
    opportunity_id: str = Field(pattern=r"^[0-9a-f]{32}$")


def create_app(runtime: Runtime | None = None, *, start_runner: bool = True) -> FastAPI:
    holder: dict[str, Runtime] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # A real start (no ready-made runtime) takes the one-bot lock before it reads the database or calls a venue.
        lock = InstanceLock() if runtime is None else None
        if lock is not None:
            lock.acquire()
        try:
            rt = runtime or build_runtime()
            holder["rt"] = rt
            task = asyncio.create_task(rt.runner.run()) if start_runner else None
            try:
                yield
            finally:
                try:
                    await stop_runner(rt.runner, task)
                finally:
                    await rt.aclose()
        finally:
            if lock is not None:
                lock.release()

    app = FastAPI(title="Funding arbitrage bot", lifespan=lifespan)

    def rt() -> Runtime:
        if "rt" not in holder:
            if runtime is None:
                raise HTTPException(503, "starting")
            holder["rt"] = runtime
        return holder["rt"]

    def admin(x_admin_token: str | None = Header(default=None)) -> None:
        expected = rt().settings.admin_api_token
        if not expected:
            raise HTTPException(403, "admin API is disabled: ADMIN_API_TOKEN is not set")
        if x_admin_token is None or not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
            raise HTTPException(401, "invalid admin token")

    @app.get("/", include_in_schema=False)
    def home():
        r = rt()
        return {
            "bot": "funding arbitrage bot",
            "run_mode": r.params.run_mode,
            "live_trading_enabled": r.params.run_mode == "live",
            "active_trades": len(r.engine.active),
            "entries_allowed": r.kill.entries_allowed,
            "links": {"dashboard": "/dashboard", "health": "/health", "state": "/state", "api_docs": "/docs"},
        }

    # ---- dashboard page and read-only snapshots ------------------------------------------------
    @app.get("/dashboard", include_in_schema=False)
    def dashboard_page():
        return FileResponse(STATIC / "dashboard.html", headers={"Cache-Control": "no-store"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    @app.get("/api/overview")
    def api_overview(all_scans: bool = False):
        return dash.overview(rt(), all_scans=all_scans)

    @app.get("/api/decisions")
    def api_decisions(limit: int = 60):
        return dash.decisions(rt(), max(1, min(limit, 300)))

    @app.get("/api/opportunities")
    async def api_opportunities():
        return dash.opportunities(rt())

    @app.get("/api/selection")
    def api_selection():
        return dash.selection(rt())

    @app.get("/api/entry-candidates")
    async def api_entry_candidates():
        return rt().scanner.entry_candidates_view()

    @app.get("/api/selection/track-record")
    def api_selection_track_record(limit: int = 60):
        return rt().repo.selection_track_record(max(1, min(limit, 300)))

    @app.get("/api/alerts")
    def api_alerts(limit: int = 40):
        return dash.alerts(rt(), max(1, min(limit, 200)))

    @app.get("/api/performance")
    def api_performance():
        return dash.performance(rt())

    @app.get("/api/trades")
    def api_trades():
        return dash.trades(rt())

    @app.get("/api/trades/{trade_id}")
    def api_trade(trade_id: str):
        try:
            return dash.trade_detail(rt(), trade_id)
        except KeyError as exc:
            raise HTTPException(404, "unknown trade") from exc

    @app.get("/health")
    def health():
        r = rt()
        return {"ok": r.health.all_ok, "run_mode": r.params.run_mode,
                "live_trading_enabled": r.params.run_mode == "live", "version": getattr(r.runner, "version", None),
                "components": r.health.snapshot()}

    @app.get("/state")
    def state():
        r = rt()
        blocked = r.engine.blocked()
        return {
            "run_mode": r.params.run_mode,
            "kill_switch": {"pause_new_entries": r.kill.pause_new_entries, "emergency_flatten": r.kill.emergency_flatten},
            "new_trades_blocked": blocked,
            "entry_guard_blocks": {"profit_gated": r.engine.admission_block("", shadow=False),
                                    "shadow_research": r.engine.admission_block("", shadow=True)},
            "discovery": dict(r.scanner.discovery),
            "active_trades": r.engine.summary(),
            "last_scans": {a: {"pairs": s.pairs_found, "verified": s.verified, "opened": s.opened,
                                "outcomes": s.outcomes, "note": s.note,
                                "market_validation": s.market_validation} for a, s in r.scanner.last_report.items()},
            "paper_defaults_in_use": sorted(k for k, v in r.params.provenance.items() if v == "paper_default"),
            "unconfigured_entry_guards": [k for k in ("max_daily_realized_loss_usd", "max_consecutive_losses",
                                                       "loss_reentry_cooldown_minutes")
                                           if getattr(r.params, k) is None],
        }

    @app.post("/admin/manual-paper-entry", status_code=201, dependencies=[Depends(admin)])
    async def manual_paper_entry(body: ManualPaperEntryAction, response: Response):
        r = rt()
        if r.params.run_mode != "paper" or not r.engine.supports_manual_paper:
            raise HTTPException(409, "Manual entry is available only in paper mode.")
        try:
            active = await r.scanner.open_market_paper(body.opportunity_id)
        except ManualEntryRejected as exc:
            raise HTTPException(409, {"message": str(exc), "checks": [dash.PLAIN.get(c, c) for c in exc.checks]}) from exc
        except DB_OUTAGE_ERRORS as exc:
            raise HTTPException(503, "The database is unavailable. Check Trades before trying again.") from exc
        except ExchangeError as exc:
            raise HTTPException(503, "Exchange data became unavailable. Check Trades before trying again.") from exc
        except RuntimeError as exc:
            raise HTTPException(409, r.notifier.scrub(str(exc))) from exc
        opened = active.state is TradeState.HEDGED_OPEN
        if not opened:
            response.status_code = 409 if active.state is TradeState.CLOSED else 202
        return {"trade_id": active.id, "run_mode": "paper", "state": active.state.value, "opened": opened,
                "message": ("Paper trade opened." if opened else active.gate_wait or "Paper entry did not complete.")}

    @app.post("/admin/pause-new-entries", dependencies=[Depends(admin)])
    def pause(body: AdminAction):
        rt().kill.pause(body.actor, body.reason)
        return {"pause_new_entries": True}

    @app.post("/admin/resume-entries", dependencies=[Depends(admin)])
    def resume(body: AdminAction):
        try:
            rt().kill.resume(body.actor, body.reason)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"pause_new_entries": False}

    @app.post("/admin/emergency-flatten", dependencies=[Depends(admin)])
    def flatten(body: AdminAction):
        rt().kill.flatten(body.actor, body.reason)
        return {"emergency_flatten": True}

    @app.post("/admin/clear-emergency-flatten", dependencies=[Depends(admin)])
    def clear(body: AdminAction):
        rt().kill.clear_flatten(body.actor, body.reason)
        return {"emergency_flatten": False, "note": "new entries stay paused until resume-entries"}

    @app.post("/admin/clear-block-new-trades", dependencies=[Depends(admin)])
    def clear_block_new_trades(body: AdminAction):
        r = rt()
        try:
            return r.engine.clear_block_new_trades(body.actor, body.reason)
        except DB_OUTAGE_ERRORS as exc:
            raise HTTPException(503, "cannot clear block_new_trades while the database is unavailable") from exc
        except RuntimeError as exc:
            raise HTTPException(409, r.notifier.scrub(str(exc))) from exc

    @app.post("/admin/reset-loss-guards", dependencies=[Depends(admin)])
    def reset_loss_guards(body: AdminAction):
        # One real transaction, not buffered: a failed acknowledgement must never clear a guard later.
        from app.persistence.models import AuditLog, KeyValue
        r = rt()
        value = {"at": r.clock.now().isoformat(), "actor": body.actor, "reason": body.reason}
        key = "entry_loss_guard_reset:" + r.params.run_mode
        try:
            with r.repo.session() as session:
                row = session.get(KeyValue, key)
                if row is None:
                    session.add(KeyValue(key=key, value=value, updated_at=r.clock.now()))
                else:
                    row.value, row.updated_at = value, r.clock.now()
                session.add(AuditLog(kind="entry_loss_guard_reset", data={**value, "run_mode": r.params.run_mode},
                                     recorded_at=r.clock.now()))
        except DB_OUTAGE_ERRORS as exc:
            raise HTTPException(503, "cannot acknowledge loss guards while the database is unavailable") from exc
        return {"reset_at": value["at"], "run_mode": r.params.run_mode,
                "note": "entry guard observation baseline reset; kill switch and all trading safety gates unchanged"}

    return app
