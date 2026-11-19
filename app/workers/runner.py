"""Run loops. Two independent tasks so scanning can never starve risk management (section 54):

  engine loop   monitors and drives every open trade; fast during exits, slower while just holding
  scan loop     looks for new opportunities; paused by the kill switch, a manual-intervention block or an outage

Neither loop can die from an exception: failures are logged, alerted (rate limited) and retried.
"""

import asyncio
import logging
import time

from app.core.clock import Clock
from app.core.health import Health
from app.core.loop_monitor import LoopMonitor
from app.core.version import code_version, describe
from app.core.trading_config import ResolvedParams, TradingSettings
from app.domain.trade import TradeState
from app.execution.engine import TradeEngine
from app.notifications.notifier import Notifier
from app.notifications.telegram_commands import TelegramCommands
from app.persistence.repository import SELECTIONS_MIGRATION_KEY, Repository
from app.workers.scanner import Scanner, scan_stale_seconds

log = logging.getLogger(__name__)
ERROR_ALERT_EVERY_SECONDS = 300
# The engine loop reports every 1-15 s; three minutes of silence means it is stuck, not slow.
ENGINE_STALE_SECONDS = 180.0
TRADE_STEP_WARNING_SECONDS = 30.0
# Live mode: every venue's readiness check is repeated this often, so a venue the user fixes becomes usable and a venue
# that breaks stops opening trades, without a restart.
LIVE_READINESS_EVERY_SECONDS = 1800

# Trade states that mean "not healthy right now": the engine health turns red and names the trade.
UNHEALTHY_TRADE_STATES = frozenset({TradeState.DEGRADED, TradeState.RECONCILING, TradeState.ERROR,
                                    TradeState.MANUAL_INTERVENTION_REQUIRED})


def _brief(exc: BaseException) -> str:
    """Type and first line of an error, for health and alerts (the senior could not see what "OperationalError" was).

    SQLAlchemy appends the whole statement and its parameters after " [SQL:"; that part is dropped.
    """
    text = str(exc).splitlines()[0] if str(exc) else ""
    text = text.split(" [SQL:")[0].strip()
    return (f"{type(exc).__name__}: {text}" if text else type(exc).__name__)[:160]


class Runner:
    def __init__(self, *, settings: TradingSettings, params: ResolvedParams, repo: Repository, engine: TradeEngine,
                 scanner: Scanner, notifier: Notifier, health: Health, clock: Clock,
                 telegram_commands: TelegramCommands | None = None):
        self.settings, self.params, self.repo = settings, params, repo
        self.engine, self.scanner, self.notifier, self.health, self.clock = engine, scanner, notifier, health, clock
        self.telegram_commands = telegram_commands
        self._stop = asyncio.Event()
        self._last_error_alert = 0.0
        self._readiness_at = 0.0
        self.loop_metrics: dict[str, dict] = {}
        self._trade_tasks: dict[str, asyncio.Task] = {}
        self._step_started: dict[str, float] = {}
        self.loop_monitor = LoopMonitor(health)
        self.version: dict = {"commit": "unknown", "dirty": None}

    def stop(self) -> None:
        self._stop.set()
        self.loop_monitor.stop()
        if self.scanner is not None:
            self.scanner.stopping = True  # a sweep in progress ends early instead of holding up the shutdown

    async def startup(self) -> list[str]:
        """Recover unfinished trades before anything else. Returns trades that need a human."""
        provenance = {k: v for k, v in self.params.provenance.items() if v == "paper_default"}
        live = self.params.run_mode == "live"
        self.version = code_version()
        await self.notifier.alert(
            "startup", f"mode={self.params.run_mode}, {'LIVE TRADING ENABLED: real orders' if live else 'live disabled'}, "
                       f"assets={self.settings.scan_assets}, {len(provenance)} parameters use paper defaults, "
                       f"code {describe(self.version)}",
            severity="warning" if live else "info")
        unconfigured = [name.upper() for name in ("max_daily_realized_loss_usd", "max_consecutive_losses",
                        "loss_reentry_cooldown_minutes") if getattr(self.params, name) is None]
        if unconfigured:
            await self.notifier.alert("startup", "Entry loss controls are UNCONFIGURED: " + ", ".join(unconfigured),
                                      severity="warning")
        if self._live:
            await self.check_live_venues()  # first: it also measures each venue's clock for the signed requests
        manual = await self.engine.recover()
        self.scanner.restore_highlights()
        self.mark_database_health()
        self.health.mark("engine", not manual, "manual intervention needed" if manual else "recovered",
                         stale_after=ENGINE_STALE_SECONDS)
        return manual

    @property
    def _live(self) -> bool:
        from app.execution.venue_provider import LiveVenueProvider
        return isinstance(self.engine.provider, LiveVenueProvider)

    async def check_live_venues(self) -> set[str]:
        """Run every live venue's read-only readiness check. Only venues that pass may open NEW trades; with fewer
        than two, new trades are blocked (open trades are always managed and exited)."""
        provider = self.engine.provider
        names = list(provider.clients)
        results = await asyncio.gather(*(provider.clients[n].readiness() for n in names), return_exceptions=True)
        ready, report = set(), {}
        for name, result in zip(names, results, strict=True):
            if isinstance(result, BaseException):
                self.health.mark(f"live:{name}", False, _brief(result), stale_after=2 * LIVE_READINESS_EVERY_SECONDS)
                report[name] = {"ok": False, "checks": [{"name": "readiness", "ok": False, "detail": _brief(result)}]}
                continue
            failing = [c for c in result.checks if not c.ok]
            self.health.mark(f"live:{name}", result.ok,
                             "ready for live orders" if result.ok else "; ".join(f"{c.name}: {c.detail}" for c in failing),
                             stale_after=2 * LIVE_READINESS_EVERY_SECONDS)
            report[name] = {"ok": result.ok, "checks": [c.__dict__ for c in result.checks]}
            if result.ok:
                ready.add(name)
        changed = ready != provider.ready
        provider.ready = ready
        self.engine.entry_block = None if len(ready) >= 2 else (
            f"live: {len(ready)} venue(s) passed the readiness check, two are needed (see /health live:*)")
        self.repo.set_kv("live_readiness", {"at": self.clock.now().isoformat(), "venues": report})
        self._readiness_at = time.monotonic()
        if changed or self.engine.entry_block:
            await self.notifier.alert(
                "startup", f"live venues ready: {sorted(ready) or 'none'}; not ready: "
                           f"{sorted(set(names) - ready) or 'none'}", severity="warning" if self.engine.entry_block else "info")
        return ready

    async def _guard(self, name: str, coro) -> bool:
        """Run one iteration. True when it completed; False (health red, alert rate limited) when it raised."""
        started = time.monotonic()
        try:
            await coro
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the loop must survive
            log.exception("%s iteration failed", name)
            self.health.mark(name, False, _brief(exc), stale_after=self._stale_after(name))
            if time.monotonic() - self._last_error_alert > ERROR_ALERT_EVERY_SECONDS:
                self._last_error_alert = time.monotonic()
                await self.notifier.alert("critical_error", f"{name} failed: {_brief(exc)}", severity="critical")
            return False
        finally:
            ms = (time.monotonic() - started) * 1000
            previous = self.loop_metrics.get(name, {})
            self.loop_metrics[name] = {"iterations": previous.get("iterations", 0) + 1,
                                      "last_duration_ms": round(ms, 1),
                                      "max_duration_ms": round(max(ms, previous.get("max_duration_ms", 0)), 1)}

    def mark_engine_health(self) -> None:
        """Green only when the loop completed AND every active trade is in a normal state.

        Senior review 2026-09-30: the engine was marked green straight after a failed iteration, and trades that were
        DEGRADED or in ERROR never showed. A green engine must mean every active trade is healthy.
        """
        active = self.engine.active.values()
        troubled = [f"{t.id} {self.engine.state_of(t).value}" for t in active
                    if self.engine.state_of(t) in UNHEALTHY_TRADE_STATES]
        troubled += [f"{trade_id} not rebuilt after the restart" for trade_id in self.engine.recovery_pending]
        troubled += [f"{trade_id}: {reason}" for trade_id, reason in self.engine.recovery_issues.items()]
        troubled += [f"{t.id}: exit waiting on {', '.join(t.exit_wait)}" for t in self.engine.active.values()
                     if t.exit_wait]
        troubled += [f"{tid}: risk step running for {time.monotonic() - started:.0f}s"
                     for tid, started in self._step_started.items()
                     if time.monotonic() - started > TRADE_STEP_WARNING_SECONDS]
        detail = f"{len(self.engine.active)} active trades"
        if troubled:
            self.health.mark("engine", False, detail + "; not healthy: " + ", ".join(troubled),
                             stale_after=ENGINE_STALE_SECONDS)
        else:
            self.health.mark("engine", True, detail, stale_after=ENGINE_STALE_SECONDS)

    def mark_database_health(self) -> None:
        """The database as the repository sees it right now (it was marked "ok" once at startup and never again)."""
        if self.repo.db_ok:
            self.health.mark("database", True, "ok", stale_after=ENGINE_STALE_SECONDS)
        else:
            self.health.mark("database", False, f"unavailable: {self.repo.backlog_size} writes buffered, trading "
                             "continues from memory", stale_after=ENGINE_STALE_SECONDS)

    def _stale_after(self, name: str) -> float:
        """How long each loop may stay silent before its health turns red (a hung loop must not stay green)."""
        if name == "watch":
            return 10 * self.params.watch_interval_seconds
        if name == "scanner":
            return scan_stale_seconds(self.params)
        return ENGINE_STALE_SECONDS

    async def engine_loop(self) -> None:
        """Supervise independent trade loops, rather than a barrier at the slowest venue every cycle."""
        try:
            while not self._stop.is_set():
                for tid, task in list(self._trade_tasks.items()):
                    if task.done():
                        if not task.cancelled() and task.exception() is not None:
                            log.error("trade loop %s failed", tid, exc_info=task.exception())
                        self._trade_tasks.pop(tid)
                for tid, active in list(self.engine.active.items()):
                    if tid not in self._trade_tasks and tid not in self.engine.recovering:
                        self._trade_tasks[tid] = asyncio.create_task(self._trade_loop(active))
                self.mark_engine_health()
                self.mark_database_health()
                await self._sleep(1)
        finally:
            # On graceful stop, let in-flight submissions finish and persist their outcomes. The
            # application's bounded shutdown cancels this supervisor only if that takes too long.
            tasks = list(self._trade_tasks.values())
            if asyncio.current_task().cancelling():
                for task in tasks:
                    if not task.done():
                        task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _trade_loop(self, active) -> None:
        name = "trade:" + active.id
        while not self._stop.is_set() and self.engine.active.get(active.id) is active:
            self._step_started[active.id] = time.monotonic()
            try:
                ok = await self._guard(name, self.engine.step(active))
                if ok:
                    self.health.mark(name, True, active.state.value, expire_after=ENGINE_STALE_SECONDS)
            finally:
                self._step_started.pop(active.id, None)
            if active.id not in self.engine.active:
                break
            # The operator's own close (and a manual live entry) is "now": a slice every 2 s, not every 5 s. Not 1 s:
            # several venue calls per step, and Bybit throttles the shared IP (audit 2026-11-16).
            operator_now = ((active.exit_mode == "manual" and active.state is TradeState.EXITING)
                            or (active.manual_live and active.state is TradeState.ENTERING))
            delay = 1 if active.exit_mode == "emergency" else 2 if operator_now else (
                5 if active.state in (TradeState.ENTERING, TradeState.EXITING, TradeState.DEGRADED,
                                      TradeState.RECONCILING, TradeState.ERROR) else 15)
            await self._sleep(delay)

    async def maintenance_loop(self) -> None:
        """Recovery and late settlements never form a barrier in front of active-trade management."""
        while not self._stop.is_set():
            if await self._guard("recovery", self.engine._retry_pending_recovery()):
                self.health.mark("recovery", True, "checked", stale_after=ENGINE_STALE_SECONDS)
            if await self._guard("funding reconciliation", self.engine.reconcile_closed_funding()):
                self.health.mark("funding reconciliation", True, "checked", stale_after=ENGINE_STALE_SECONDS)
            await self._sleep(30)

    async def scan_loop(self) -> None:
        database_retries = 0
        while not self._stop.is_set():
            delay: float = self.params.scan_interval_seconds
            try:  # audit 2026-11-13 (L6): an error outside the sweep itself must not end this loop for good
                if self._live and time.monotonic() - self._readiness_at > LIVE_READINESS_EVERY_SECONDS:
                    await self._guard("live readiness", self.check_live_venues())
                if self.scanner.database_source or (self.engine.kill.entries_allowed and not self.engine.blocked()):
                    assets = await self.scanner.resolve_assets(self.settings.scan_assets, self.settings.exclude_assets)
                    await self._guard("scanner", self.scanner.scan_all(assets))
                else:  # paused on purpose: say so, rather than let the last sweep's report go stale and red
                    self.health.mark("scanner", True, "not scanning: new entries are paused or blocked",
                                     stale_after=scan_stale_seconds(self.params))
                if self.scanner.database_source:
                    from app.providers.zerodelta.postgres import next_refresh
                    delay = (next_refresh(self.clock.now(), self.scanner.zd_settings.refresh_minute)
                             - self.clock.now()).total_seconds()
                    database_retries = database_retries + 1 if (self.scanner._zd_alerted or self.scanner.sweep.get("partial")) else 0
                    if 0 < database_retries <= self.scanner.zd_settings.max_retries:
                        delay = min(delay, 60)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the scan loop must survive; retry in a minute
                log.exception("scan loop iteration failed outside the sweep")
                self.health.mark("scanner", False, _brief(exc), stale_after=scan_stale_seconds(self.params))
                delay = 60
            await self._sleep(delay)

    async def migration_loop(self) -> None:
        """One-time conversion of selections saved before selection_scores existed, in small batches off the event
        loop. Until it finishes no saved pick is due for its week-later assessment (see Repository.due_selections)."""
        outcome: dict[str, bool] = {}

        async def step() -> None:
            outcome["done"] = await self.repo.offload(self.repo.migrate_selections_step)

        while not self._stop.is_set():
            outcome.clear()
            if not await self._guard("selection migration", step()):
                await self._sleep(30)  # a locked or unavailable database: try again later, never in a tight loop
                continue
            state = self.repo.get_kv(SELECTIONS_MIGRATION_KEY) or {}
            if outcome.get("done"):
                if state.get("end_id"):
                    log.info("saved selections converted: %s evidence sets compacted, %s duplicates replaced by a "
                             "pointer, %s assessments moved to selection_scores", state.get("compacted", 0),
                             state.get("deduplicated", 0), state.get("scores", 0))
                self.health.mark("selection migration", True, "done", expire_after=600)
                return
            self.health.mark("selection migration", True,
                             f"converting saved selections: {state.get('next_id', 0)}/{state.get('end_id', 0)}",
                             stale_after=ENGINE_STALE_SECONDS)
            await self._sleep(0.2)

    async def watch_loop(self) -> None:
        while not self._stop.is_set():
            if await self._guard("watch", self.scanner.recheck_watch()):
                # without this, one failed re-check left the watch (and overall health) red forever
                self.health.mark("watch", True, f"{len(self.scanner.watch)} candidate pairs waiting",
                                 stale_after=self._stale_after("watch"))
            await self._sleep(self.params.watch_interval_seconds)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def run(self) -> None:
        monitor = asyncio.create_task(self.loop_monitor.heartbeat())
        try:
            await self.startup()
            loops = [self.engine_loop(), self.scan_loop(), self.watch_loop(), self.maintenance_loop(),
                     self.migration_loop()]
            if self.telegram_commands is not None:
                loops.append(self.telegram_commands.run(self._stop))
            await asyncio.gather(*loops)
        finally:
            self.loop_monitor.stop()
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
