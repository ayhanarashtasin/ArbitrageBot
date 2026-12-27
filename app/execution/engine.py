"""TradeEngine: runs hedged trades from entry to close (project.md sections 25-37, 47, 52, 55, 63).

Each call to `step(trade)` is one monitoring-and-execution cycle. It observes both venues, evaluates the risk
engine, and then does exactly one of: repair delta, pause, enter a slice, begin or continue an exit, or hold.
All time comes from the injected Clock, so the whole life of a trade can be simulated deterministically.

Zero Delta is not used anywhere in this file: an outage there can never stop risk management or an exit.
"""

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.accounting.pnl import FundingRecord, OrderRecord, compute_pnl
from app.core.clock import Clock
from app.core.trading_config import ResolvedParams
from app.domain.market import FundingInfo, OrderBook, OrderStatus, Side
from app.domain.trade import EXPOSED, TERMINAL, TradeState, check_transition
from app.exchanges.base import ExchangeError, ExchangeRequestError
from app.execution.delta import DeltaState
from app.execution.instant_entry import InstantPaperEntry
from app.execution.pair_executor import Leg, PairExecutor, SliceRefused, SliceResult, SliceTooSmall, book_mid
from app.execution.live import LiveVenue
from app.execution.paper import PaperVenue
from app.execution.twap import TwapPlan, make_exit_plan, make_lot_entry_plan
from app.execution.venue_provider import LiveVenueProvider, PaperVenueProvider, UnsupportedVenue, VenueProvider
from app.market_data.volatility import candles_needed, entry_allowed, low_vol_score
from app.market_data.earnings import CRYPTO, EarningsCalendar, asset_class
from app.notifications.notifier import Notifier
from app.persistence.models import Trade, as_utc
from app.persistence.repository import DB_OUTAGE_ERRORS, Repository
from app.risk.admission import configured as admission_configured, entry_block_reason
from app.risk.engine import RiskAction, RiskDecision, RiskInputs, evaluate
from app.risk.exit_policy import EdgeDecayMonitor
from app.risk.killswitch import KillSwitch
from app.strategy.executable import common_lot, leg_price_gap_pct, depth_notional, entry_spread, spread_rule, vwap_for_notional, vwap_for_quantity
from app.strategy.economics import supported_horizon_hours
from app.strategy.pairs import PairAnalytics
from app.strategy.verification import LegData, entry_economics

log = logging.getLogger(__name__)
D = Decimal
S = TradeState


@dataclass
class Observation:
    observed_at: datetime | None = None
    long_equity: Decimal | None = None
    short_equity: Decimal | None = None
    delta: DeltaState | None = None
    long_liq_pct: Decimal | None = None
    short_liq_pct: Decimal | None = None
    long_margin_pct: Decimal | None = None
    short_margin_pct: Decimal | None = None
    data_age_ms: dict[str, float] = field(default_factory=dict)
    reachable: dict[str, bool] = field(default_factory=lambda: {"long": True, "short": True})
    funding: dict[str, FundingInfo | None] = field(default_factory=lambda: {"long": None, "short": None})
    marks: dict[str, Decimal] = field(default_factory=dict)  # mid price per leg, for mark-to-market P&L
    errors: dict[str, str] = field(default_factory=dict)
    books: dict[str, OrderBook] = field(default_factory=dict)

    @property
    def net_funding_per_hour(self) -> Decimal | None:
        lf, sf = self.funding["long"], self.funding["short"]
        if lf is None or sf is None:
            return None
        return sf.rate_per_hour - lf.rate_per_hour


@dataclass
class ActiveTrade:
    id: str
    asset: str
    executor: PairExecutor
    opened_at: datetime
    entry_plan: TwapPlan
    monitor: EdgeDecayMonitor
    baseline_long: Decimal
    baseline_short: Decimal
    state: TradeState = TradeState.ENTERING  # in-memory truth: the process never depends on the database to know this
    ledger: list[OrderRecord] = field(default_factory=list)  # every fill, for P&L without the database
    funding_ledger: list[FundingRecord] = field(default_factory=list)
    entry_done: int = 0
    exit_plan: TwapPlan | None = None
    exit_mode: str | None = None  # normal | controlled | emergency
    exit_reason: str | None = None
    exit_done: int = 0
    cleanup_attempts: int = 0
    exit_generation: int = 0  # bumps with every new exit plan so client order ids never repeat
    resume_state: TradeState | None = None
    delta_unsafe_since: datetime | None = None
    unresolved: dict[str, str] = field(default_factory=dict)  # client order id -> leg
    synced: set[str] = field(default_factory=set)
    ledger_index: dict[str, int] = field(default_factory=dict)  # one cumulative ledger record per order
    order_versions: dict[str, tuple] = field(default_factory=dict)
    pending_funding: dict[str, tuple[datetime, Decimal]] = field(default_factory=dict)
    last_settled: dict[str, datetime] = field(default_factory=dict)  # leg -> last settlement time paid
    max_delta_usd: Decimal = D(0)
    last_action: RiskAction | None = None
    last_obs: Observation | None = None
    asset_class: str | None = None  # the sweep's stock/crypto classification, for the per-slice earnings check
    last_marks: dict[str, tuple[datetime, Decimal]] = field(default_factory=dict)  # leg -> (seen at, last mid)
    action_changed: bool = True  # the risk action differs from the previous cycle's (alerts fire on changes)
    entry_delay: timedelta = field(default_factory=timedelta)  # how far waiting slices pushed the schedule back
    gate_wait: str | None = None  # why the next entry slice is waiting (spread rule / volatility), None = not waiting
    gate_next_check: datetime | None = None
    entry_stop: str | None = None  # why the entry should end early with what it holds (edge decayed / max hold)
    stale_since: datetime | None = None  # start of the current stale-data episode (slices are paused meanwhile)
    stale_alerted: bool = False
    funding_polled: dict[str, datetime] = field(default_factory=dict)  # live legs: when funding was last read
    funding_refs: dict[str, set[str]] = field(default_factory=dict)
    legacy_funding: dict[str, list[tuple[datetime, Decimal, int]]] = field(default_factory=dict)
    median_net_funding_per_hour_7d: Decimal | None = None
    pair: PairAnalytics | None = None
    shadow: bool = False
    manual: bool = False  # the operator opened it (Market or Telegram); strategy rules were not enforced
    manual_live: bool = False  # a manual LIVE trade: its entry is run by the risk loop, not by the request
    rules_ignored: tuple[str, ...] = ()  # entry checks that failed and were not enforced for this manual trade
    forecast_exit_start: datetime | None = None
    fee_fractions: dict[str, Decimal] = field(default_factory=dict)
    last_books: dict[str, OrderBook] = field(default_factory=dict)
    exit_wait: dict[str, str] = field(default_factory=dict)
    cleanup_sequence: int = 0
    error_signature: tuple[str, str] | None = None
    disconnect_alerted_at: datetime | None = None  # last CRITICAL venue_disconnect alert for this trade
    disconnects: int = 0  # DEGRADED entries since that alert
    edge_saved_at: datetime | None = None  # when the edge-decay readings were last saved with the trade
    step_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def legs(self) -> tuple[Leg, Leg]:
        return self.executor.long, self.executor.short


MAX_CLEANUP_ATTEMPTS = 5
# A book older than the limit is fetched ONCE more after this pause before it counts as stale. Measured live
# 2026-09-30: MEXC's REST depth sometimes returns a cached snapshot older than the one before it, and a quiet book
# keeps the time of its last change, so one stale-looking reply is common while the next is fresh. A venue whose
# data really is old stays stale after the retry and still blocks, as before.
STALE_BOOK_RETRY_SECONDS = 0.5
# A venue that misses a cycle keeps its last price for the open-trade valuation this long, labelled with its age.
LAST_KNOWN_PRICE_MAX_AGE = timedelta(minutes=5)
# Display only: an open trade's result is current while its prices come from the latest check. A hedged trade is
# re-priced every 15 s (runner._trade_loop), so judging it by the 3 s order-data limit labelled every result between
# checks "last-known" and hid the exit-cost estimate (final check 2026-11-19). A price older than this means checks
# stopped; it is then labelled with its age. Orders, slices and exits keep max_market_data_age_ms.
CURRENT_PRICE_MAX_AGE = timedelta(seconds=60)
# Stale data pauses slices at once, but the WARNING waits until the episode has lasted this long. Live 2026-10-02:
# MEXC's cached snapshots crossed the 3 s limit for a single cycle about every 8 minutes (133 warnings in 17 h, each
# cleared by the next cycle), which buried the alerts that needed attention.
STALE_ALERT_AFTER = timedelta(seconds=30)
# Live legs: funding is read from the venue's own account records (venues post a settlement within minutes).
LIVE_FUNDING_POLL = timedelta(minutes=10)
# How often an open trade's edge-decay readings are saved (they survive a restart, see EdgeWindow).
EDGE_WINDOW_SAVE_EVERY = timedelta(minutes=5)
# Operational reconciliation window, not a holding rule: positions are already flat during these reads.
LIVE_FUNDING_RECONCILE_WINDOW = timedelta(hours=24)
# A trade that degrades again within this long after a critical venue_disconnect alert gets a warning, not another
# critical alert: one page per episode, a reminder at most this often while a venue keeps flapping (audit H5).
DISCONNECT_REALERT = timedelta(minutes=10)
# Risk reasons that mean this cycle's own observation of a venue failed (as opposed to, say, an unresolved order).
_OBSERVATION_FAILURES = ("_venue_unreachable", "equity_unknown")
# The operator's /close waits at most this long for the trade's current step (an order in flight) to finish.
MANUAL_CLOSE_LOCK_SECONDS = 30
# A manual LIVE entry sends its $100 slices back to back. One that cannot finish in this time (books too thin to absorb
# a slice, a venue refusing orders, entries paused) ends early and keeps what it holds, hedged.
MANUAL_LIVE_ENTRY_LIMIT = timedelta(minutes=5)


class ManualCloseRefused(RuntimeError):
    """The operator's close request cannot start now; the message says why in plain words."""


def _observation_failed(decision: RiskDecision) -> bool:
    return any(r.endswith(_OBSERVATION_FAILURES) for r in decision.reasons)


def _plain(value: Decimal) -> str:
    """A readable number for the API: at most 8 decimals, no trailing zeros ("253.10227025", not 28 digits)."""
    try:
        return format(value.quantize(D("0.00000001")).normalize(), "f")
    except ArithmeticError:
        return str(value)


SETTLEMENT_JITTER_TOLERANCE = timedelta(seconds=5)


def _next_positive_settlement(obs: Observation, now: datetime) -> datetime | None:
    """Earliest future settlement timestamp in `obs.funding` with strictly positive net cashflow.

    Timestamps within 5 s of each other are combined into one settlement event so millisecond
    reporting jitter between venues never splits a shared boundary into separate cashflows.
    """
    now_utc = as_utc(now)
    events: list[tuple[datetime, Decimal]] = []
    for role, sign in (("short", D(1)), ("long", D(-1))):
        info = obs.funding.get(role)
        if info is None or info.next_funding_time is None:
            continue
        t = as_utc(info.next_funding_time)
        if t > now_utc:
            events.append((t, sign * info.funding_rate))
    if not events:
        return None
    events.sort(key=lambda item: item[0])
    grouped: list[tuple[datetime, Decimal]] = []
    for t, cf in events:
        if grouped and (t - grouped[-1][0]) <= SETTLEMENT_JITTER_TOLERANCE:
            prev_t, prev_cf = grouped[-1]
            grouped[-1] = (prev_t, prev_cf + cf)
        else:
            grouped.append((t, cf))
    positive = [t for t, net in grouped if net > 0]
    return min(positive) if positive else None


# Restart recovery. A venue that does not answer while a trade is rebuilt is retried after these pauses (3 attempts),
# then again every RECOVERY_RETRY_EVERY; the trade is not sent to MANUAL_INTERVENTION_REQUIRED for a dropped connection.
RECOVERY_RETRY_PAUSES = (1.0, 3.0)
RECOVERY_RETRY_EVERY = timedelta(seconds=30)
# What recovering one trade came to.
_RECOVERED, _PENDING, _MANUAL, _UNMANAGED, _SKIPPED = "recovered", "pending", "manual", "unmanaged", "skipped"


class TradeEngine:
    def __init__(self, *, params: ResolvedParams, repo: Repository, clock: Clock, killswitch: KillSwitch,
                 notifier: Notifier, provider: VenueProvider, owner: str = "worker-1",
                 earnings: EarningsCalendar | None = None):
        self.params, self.repo, self.clock = params, repo, clock
        self.kill, self.notifier, self.provider = killswitch, notifier, provider
        self.owner = owner
        self.earnings = earnings
        self.active: dict[str, ActiveTrade] = {}
        # In-memory reason that stops NEW trades without a database flag (live readiness: fewer than two venues ready).
        # Open trades are always managed and exited regardless.
        self.entry_block: str | None = None
        # Trades that could not be rebuilt after a restart (trade id -> last error); retried by run_once().
        self.recovery_pending: dict[str, str] = {}
        self.recovery_issues: dict[str, str] = {}  # manual/unmanaged trades must remain visible to health
        self.recovering: set[str] = set()
        self._recovery_retry_at: datetime | None = None
        self._admission_lock = asyncio.Lock()  # serialize new trade records, never management of existing trades

    # ==== admission ==============================================================================
    def blocked(self) -> str | None:
        flag = self.repo.get_kv("block_new_trades")
        return flag.get("reason") if flag else self.entry_block

    def clear_block_new_trades(self, actor: str, reason: str) -> dict[str, Any]:
        """Clear the persistent `block_new_trades` flag once no manual intervention or recovery issues remain.

        Runs in one non-buffered database transaction so a failed clear is never buffered to apply later.
        """
        from sqlalchemy import select
        from app.persistence.models import AuditLog, KeyValue

        if self.recovery_issues:
            issues = ", ".join(f"{tid}: {msg}" for tid, msg in sorted(self.recovery_issues.items()))
            raise RuntimeError(f"cannot clear block_new_trades while recovery issues remain: {issues}")
        manual_active = sorted(tid for tid, a in self.active.items()
                               if self.state_of(a) is S.MANUAL_INTERVENTION_REQUIRED)
        if manual_active:
            raise RuntimeError(
                f"cannot clear block_new_trades while trades require manual intervention: {', '.join(manual_active)}"
            )
        now = self.clock.now()
        previous_reason: str | None = None
        was_blocked = False
        with self.repo.session() as session:
            manual_rows = list(session.scalars(
                select(Trade.id).where(Trade.state == S.MANUAL_INTERVENTION_REQUIRED.value)
            ))
            if manual_rows:
                raise RuntimeError(
                    "cannot clear block_new_trades while trades require manual intervention: "
                    + ", ".join(sorted(manual_rows))
                )
            row = session.get(KeyValue, "block_new_trades")
            if row is not None:
                was_blocked = True
                previous_reason = (row.value or {}).get("reason") if isinstance(row.value, dict) else str(row.value)
                session.delete(row)
            session.add(AuditLog(
                kind="clear_block_new_trades",
                data={
                    "at": now.isoformat(),
                    "actor": actor,
                    "reason": reason,
                    "was_blocked": was_blocked,
                    "previous_reason": previous_reason,
                },
                recorded_at=now,
            ))
        self.repo._kv_cache.pop("block_new_trades", None)
        return {
            "cleared": True,
            "was_blocked": was_blocked,
            "previous_reason": previous_reason,
            "new_trades_blocked": self.blocked(),
            "cleared_at": now.isoformat(),
        }

    def admission_block(self, asset: str, *, shadow: bool = False) -> str | None:
        if not admission_configured(self.params):
            return None
        try:
            reset = self.repo.get_kv("entry_loss_guard_reset:" + self.params.run_mode) or {}
            reset_at = as_utc(datetime.fromisoformat(reset["at"])) if reset.get("at") else None
            # Only what the guards read (outcome columns of closed trades), not every trade's ~14 KB context: this
            # runs before each due entry slice and each new trade.
            # The operator's manual trades are not the strategy's results: they never trip its loss guards.
            closed = [SimpleNamespace(id=o["id"], asset=o["asset"], run_mode=o["run_mode"], state=o["state"],
                                      opened_at=o.get("opened_at"), closed_at=o["closed_at"],
                                      context={"shadow": o["shadow"]},
                                      pnl=None if o["total_realized_pnl"] is None
                                      else {"total_realized_pnl": o["total_realized_pnl"]})
                      for o in self.repo.closed_trade_outcomes(self.params.run_mode) if not o["manual"]]
            return entry_block_reason(closed, params=self.params, now=self.clock.now(),
                                      asset=asset, shadow=shadow, reset_at=reset_at)
        except (*DB_OUTAGE_ERRORS, ValueError, TypeError):
            # Admission fails closed. Exits and risk management never depend on this read succeeding.
            return "entry_loss_evidence_unavailable"

    def portfolio_room(self, pair: PairAnalytics, *, unfinished: list[Trade] | None = None) -> tuple[bool, str]:
        """Section 51 limits for the bot's own trades. Notional per venue counts one leg; per asset and total count
        both legs. The operator's manual trades do not take the bot's trade slots (the bot keeps trading beside them)
        but their money counts, so the bot never adds its own exposure beyond the notional limits."""
        p = self.params
        target = p.target_notional_per_leg_usd
        trades = self.repo.unfinished_trades() if unfinished is None else unfinished
        exposed = [t for t in trades if not (t.context or {}).get("shadow")]
        if sum(not (t.context or {}).get("manual") for t in exposed) >= p.max_concurrent_trades:
            return False, "max_concurrent_trades"
        gross = sum((t.target_notional_per_leg * 2 for t in exposed), D(0)) + target * 2
        if gross > p.max_total_gross_notional_usd:
            return False, "max_total_gross_notional_usd"
        asset_gross = sum((t.target_notional_per_leg * 2 for t in exposed if t.asset == pair.asset), D(0)) + target * 2
        if asset_gross > p.max_notional_per_asset_usd:
            return False, "max_notional_per_asset_usd"
        for name in {pair.long_leg.venue_name, pair.short_leg.venue_name}:
            used = sum((t.target_notional_per_leg for t in exposed if name in (t.long_venue, t.short_venue)), D(0))
            if used + target > p.max_notional_per_venue_usd:
                return False, "max_notional_per_venue_usd"
        return True, ""

    def conflicting_trade(self, asset: str, long_venue: str, short_venue: str, *, manual: bool,
                          unfinished: list[Trade] | None = None) -> Trade | None:
        """The unfinished trade that stops a new one, or None. The bot's own trades, its test trades and every live
        trade: one per coin (a live venue holds one position per coin, so two routes sharing a venue would merge their
        legs). Manual paper trades (user request 2026-11-21, project.md section 86): one per route, because every
        paper trade has its own simulated account on each venue, so other routes of the coin never share a position."""
        per_route = manual and self.supports_manual_paper
        trades = self.repo.unfinished_trades() if unfinished is None else unfinished
        return next((t for t in trades if t.asset == asset
                     and (not per_route or (t.long_venue, t.short_venue) == (long_venue, short_venue))), None)

    def _require_entries_allowed(self, still_eligible: Callable[[], bool] | None) -> None:
        if not self.kill.entries_allowed:
            raise RuntimeError("new entries are paused by the kill switch")
        if (reason := self.blocked()):
            raise RuntimeError(f"new trades are blocked: {reason}")
        if still_eligible is not None and not still_eligible():
            raise RuntimeError("entry candidate no longer has valid verification data")

    @property
    def supports_manual_paper(self) -> bool:
        return self.params.run_mode == "paper" and isinstance(self.provider, PaperVenueProvider)

    @property
    def supports_manual_live(self) -> bool:
        return self.params.run_mode == "live" and isinstance(self.provider, LiveVenueProvider)

    async def open_manual_live(self, pair: PairAnalytics, decision_context: dict[str, Any], *,
                               still_eligible: Callable[[], bool]) -> ActiveTrade:
        """The operator's real-money trade (project.md section 84): the normal paired entry in $100 slices with every
        slice due now, sent by the risk loop. The strategy's gates, loss guards and portfolio limits are skipped; the
        kill switch, one trade per coin, the venues' readiness and every safety check of an order are not."""
        if not self.supports_manual_live:
            raise RuntimeError("Manual live entry needs a bot running in live mode.")
        async with self._admission_lock:
            return await self._open_trade(pair, decision_context, shadow=False, still_eligible=still_eligible,
                                          manual_live=True)

    async def open_manual_paper(self, pair: PairAnalytics, decision_context: dict[str, Any],
                                entry: InstantPaperEntry, *, still_eligible: Callable[[], bool]) -> ActiveTrade:
        """A verified paper entry is attempted here and now. It never queues future increases in exposure."""
        if not self.supports_manual_paper:
            raise RuntimeError("Manual entry is available only in paper mode.")
        async with self._admission_lock:
            active = await self._open_trade(pair, decision_context, shadow=False, still_eligible=still_eligible,
                                            instant=entry)
        return active

    async def open_trade(self, pair: PairAnalytics, decision_context: dict[str, Any], *, shadow: bool = False,
                         still_eligible: Callable[[], bool] | None = None) -> ActiveTrade:
        """Create one trade for this coin after the deterministic verifier has approved its exact route."""
        async with self._admission_lock:
            return await self._open_trade(pair, decision_context, shadow=shadow, still_eligible=still_eligible)

    async def _open_trade(self, pair: PairAnalytics, decision_context: dict[str, Any], *, shadow: bool,
                          still_eligible: Callable[[], bool] | None,
                          instant: InstantPaperEntry | None = None, manual_live: bool = False) -> ActiveTrade:
        # A manual trade is the operator's decision (project.md section 84): the kill switch, the one-trade-per-coin
        # rule (one per route for manual paper, section 86) and every safety check still apply, but not the strategy's
        # loss guards or portfolio limits.
        manual = instant is not None or manual_live
        if instant is not None and manual_live:
            raise ValueError("a manual trade is either a paper batch or a live entry")
        self._require_entries_allowed(still_eligible)
        if shadow and self.params.run_mode != "paper":
            raise RuntimeError("shadow trades are paper-only")
        unfinished = self.repo.unfinished_trades()
        existing = self.conflicting_trade(pair.asset, pair.long_leg.venue_name, pair.short_leg.venue_name,
                                          manual=manual, unfinished=unfinished)
        if existing is not None:
            raise RuntimeError(f"{pair.asset} already has an unfinished trade {existing.id}")
        if not manual and (reason := self.admission_block(pair.asset, shadow=shadow)):
            raise RuntimeError(f"entry guard: {reason}")
        if shadow and sum(bool((t.context or {}).get("shadow")) for t in unfinished) >= self.params.selection_count:
            raise RuntimeError("shadow trial capacity reached; waiting for an existing trial to close")
        if not shadow and not manual:
            ok, why = self.portfolio_room(pair, unfinished=unfinished)
            if not ok:
                raise RuntimeError(f"portfolio limit: {why}")

        p, now = self.params, self.clock.now()
        trade_id = self.repo.next_trade_id()
        if p.target_leverage > p.max_allowed_leverage:
            raise RuntimeError("leverage above the locked 4x")
        if instant is None:
            long_leg, short_leg = await self.provider.build(pair, trade_id, p)
            # Plan in whole lots that BOTH venues accept, so the same quantity goes on each leg.
            lb, sb = await asyncio.gather(long_leg.venue.get_order_book(long_leg.meta.symbol),
                                           short_leg.venue.get_order_book(short_leg.meta.symbol))
            prices = [x for x in (lb.best_ask, sb.best_bid, lb.best_bid, sb.best_ask) if x]
            if not prices:
                raise ExchangeRequestError(f"{pair.asset}: both order books are empty; cannot size the entry")
            try:
                plan = make_lot_entry_plan(p.target_notional_per_leg_usd, p.twap_max_child_notional_usd,
                                           0 if manual_live else p.twap_entry_duration_minutes, now,
                                           lot=common_lot(long_leg.meta.qty_step, short_leg.meta.qty_step),
                                           price=max(prices))
            except ValueError as exc:
                raise RuntimeError(f"cannot size both legs equally: {exc}") from exc
        else:
            if not self.supports_manual_paper:
                raise RuntimeError("Manual entry is available only in paper mode.")
            long_leg, short_leg = self.provider.build_verified(pair, trade_id, p, instant.metas)
            if not all(isinstance(leg.venue, PaperVenue) for leg in (long_leg, short_leg)):
                raise RuntimeError("Manual entry requires two simulated exchange accounts.")
            plan = instant.plan
        for leg in (long_leg, short_leg):
            await leg.venue.set_leverage(leg.meta.symbol, p.target_leverage)
        long_eq = (await long_leg.venue.get_account_equity()).equity_usd  # baselines BEFORE entry (section 32)
        short_eq = (await short_leg.venue.get_account_equity()).equity_usd

        # Sizing and account reads can take time. Respect new entry blocks before recording or starting the trade.
        self._require_entries_allowed(still_eligible)
        if not manual and (reason := self.admission_block(pair.asset, shadow=shadow)):
            raise RuntimeError(f"entry guard: {reason}")
        if instant is not None and not self._instant_books_fresh(instant):
            raise RuntimeError("The exchange quotes expired before entry. Try again for fresh quotes.")
        plan_context = {"slices": plan.slices, "child": plan.child_notional, "interval_s": plan.interval.total_seconds(),
                        "slice_qty": [str(q) for q in plan.slice_qty or ()]}
        instant_context = {"manual": True, "manual_mode": p.run_mode} if manual else {}
        if instant is not None:
            instant_context["entry_plan"] = plan_context  # a live entry saves its plan below, like any other
        self.repo.create_trade(
            id=trade_id, asset=pair.asset, run_mode=p.run_mode, long_venue=pair.long_leg.venue_name,
            short_venue=pair.short_leg.venue_name, long_symbol=long_leg.meta.symbol,
            short_symbol=short_leg.meta.symbol, state=S.DISCOVERED.value, opened_at=now,
            target_notional_per_leg=p.target_notional_per_leg_usd, leverage=p.target_leverage,
            baseline_long_equity=long_eq, baseline_short_equity=short_eq,
            context={"zero_delta": pair.model_dump(mode="json"), "params": p.model_dump(mode="json"),
                     **decision_context, "shadow": shadow, **instant_context})
        for state in (S.VALIDATING_HISTORY, S.DIRECT_VERIFYING, S.ENTRY_READY, S.ENTERING):
            self.repo.set_state(trade_id, state, "entry approved by validator")
        for leg in (long_leg, short_leg):
            self.repo.upsert_leg(trade_id, leg.role, leg.venue.name, leg.meta.symbol)

        executor = self._executor(trade_id, long_leg, short_leg)
        active = ActiveTrade(trade_id, pair.asset, executor, now, plan, EdgeDecayMonitor(p), long_eq, short_eq,
                               asset_class=decision_context.get("asset_class"),
                               median_net_funding_per_hour_7d=pair.stats.median / 100 if pair.stats else None,
                               state=S.ENTERING, pair=pair, shadow=shadow, manual=manual, manual_live=manual_live)
        active.unresolved = executor.pending_orders
        self._restore_economics(active, decision_context)
        # Holding the new trade's step lock keeps the runner from racing the immediate attempt.
        async with active.step_lock:
            self.active[trade_id] = active
            self.repo.acquire_lease(trade_id, self.owner)
            if instant is None:
                self.repo.merge_context(trade_id, entry_plan=plan_context)
            mode = (" immediately (manual paper)" if instant is not None else " now, back to back (manual live)"
                    if manual_live else f" over {p.twap_entry_duration_minutes} min")
            await self.notifier.alert(
                "entry_started", f"{pair.asset} long {pair.long_leg.venue_name} / short {pair.short_leg.venue_name}: "
                f"{plan.slices} slices of {plan.qty_for(0)} (about ${plan.child_notional:.2f}) on EACH leg{mode}",
                trade_id=trade_id)
            self._persist_accounts(active)
            if instant is not None:
                await self._run_instant_entry(active, instant, still_eligible)
        return active

    def _instant_books_fresh(self, entry: InstantPaperEntry) -> bool:
        now = self.clock.now()
        return all(book.age_ms(now) <= self.params.max_market_data_age_ms for book in entry.books)

    async def _run_instant_entry(self, active: ActiveTrade, entry: InstantPaperEntry,
                                 still_eligible: Callable[[], bool]) -> None:
        """Consume each pre-allocated quote once. No scheduled entry or delayed top-ups on failure/recovery.

        The quotes' age was checked once, just before the trade was recorded. Every child is cut from that one snapshot,
        so it is not checked again between children: that cannot change a price, it only stopped the batch whenever
        saving the orders was slow (INIT arb0100 after 6/10 and arb0102 after 2/10 children, 2026-11-19/20)."""
        reason = None
        for leg, book, funding in zip(active.legs, entry.books, entry.funding, strict=True):
            leg.venue.set_mark(leg.meta.symbol, book_mid(book))
            if funding.next_funding_time is not None:
                active.pending_funding[leg.role] = funding.next_funding_time, funding.funding_rate
        if active.pending_funding:
            self.repo.merge_context(active.id, pending_funding=self._pending_funding_snapshot(active))
        try:
            for idx, (lb, sb) in enumerate(entry.child_books):
                if not self.kill.entries_allowed or not still_eligible():
                    reason = "Manual entry was blocked before all orders could be simulated."
                    break
                long, short = active.legs
                with long.venue.use_entry_quote(long.meta, lb), short.venue.use_entry_quote(short.meta, sb):
                    result = await active.executor.entry_slice(idx, entry.plan.child_notional,
                                                               quantity=entry.plan.qty_for(idx), exact_quantity=True,
                                                               enforce_slippage=False)
                active.entry_done += 1
                self._record_slice(active, "entry", result, entry.plan.child_notional)
                await self._sync_orders(active, positions=False)
                self._persist_accounts(active)
                if not result.fully_filled:
                    reason = "The simulator could not fill the entire paired entry."
                    break
        except (ExchangeError, SliceTooSmall) as exc:
            reason = self.notifier.scrub(str(exc)) or "The paired entry could not be simulated."

        if not active.unresolved and active.entry_done == entry.plan.slices and reason is None:
            # The persisted fills are the same quantities on both sides. Use the verified mids for the initial mark,
            # then let the normal runner fetch fresh quotes and manage the position.
            obs = Observation(observed_at=self.clock.now(), books=dict(zip(("long", "short"), entry.books, strict=True)))
            exposures = {}
            for leg, book in zip(active.legs, entry.books, strict=True):
                role, mark = leg.role, book_mid(book)
                qty = sum((fill.quantity for fill in active.ledger if fill.leg == role), D(0))
                fees = sum((fill.fee for fill in active.ledger if fill.leg == role), D(0))
                exposures[role] = qty * mark
                obs.marks[role] = mark
                active.last_marks[role] = (book.source_time or book.received_at, mark)
                self.repo.upsert_leg(active.id, role, leg.venue.name, leg.meta.symbol,
                                     filled_quantity=qty, filled_notional_usd=exposures[role], fees_usd=fees)
            obs.delta = DeltaState(exposures["long"], exposures["short"])
            obs.long_equity, obs.short_equity = (leg.venue.equity() for leg in active.legs)
            active.last_obs, active.last_books = obs, obs.books
            active.max_delta_usd = abs(obs.delta.net_usd)
            self.repo.update_trade(active.id, max_delta_imbalance_usd=active.max_delta_usd)
            self.repo.add_equity_snapshot(active.id, long_equity=obs.long_equity, short_equity=obs.short_equity,
                                          long_ratio=obs.long_equity / active.baseline_long,
                                          short_ratio=obs.short_equity / active.baseline_short,
                                          net_delta_usd=obs.delta.net_usd)
            self._set(active, S.HEDGED_OPEN, "manual paper entry complete and delta safe")
            await self.notifier.alert("entry_completed", f"manual paper entry hedged: long ${obs.delta.long_usd:.2f} "
                                       f"short ${obs.delta.short_usd:.2f}", trade_id=active.id)
        else:
            active.gate_wait = reason or "The simulator needs to reconcile its orders."
            self.repo.merge_context(active.id, manual_entry_failure=active.gate_wait)
            await self._stop_manual_entry(active)

    async def _stop_manual_entry(self, active: ActiveTrade) -> None:
        if active.unresolved:
            return  # the risk loop reconciles before it decides how much to close
        # Latch only; the risk loop can unwind without holding the new-trade admission lock on venue reads.
        await self._begin_exit(active, "emergency",
                               "manual_entry_incomplete" if active.ledger else "no_fills")

    def _executor(self, trade_id: str, long: Leg, short: Leg, *, heal_seq: int = 0) -> PairExecutor:
        for leg in (long, short):
            if isinstance(leg.venue, (PaperVenue, LiveVenue)):
                leg.venue.entry_permitted = lambda: self.kill.entries_allowed

        def event(kind, data):
            if kind in ("order_pending", "order_resolved"):
                # Persist order intent before submission, not merely the response afterwards.
                active = self.active[trade_id]
                self.repo.merge_context(trade_id, unresolved_orders=dict(active.unresolved),
                                        heal_sequence=active.executor._heal_seq)
            self.repo.audit(kind, data, trade_id)

        return PairExecutor(trade_id, long, short, self.clock, self.params, events=event,
                            heal_seq_start=heal_seq, entry_permitted=lambda: self.kill.entries_allowed)

    # ==== observation ============================================================================
    async def _observe_leg(self, active: ActiveTrade, leg: Leg, obs: Observation) -> tuple[Decimal | None, Decimal | None]:
        role = leg.role
        try:
            if isinstance(leg.venue, (PaperVenue, LiveVenue)):
                book, fund = await asyncio.gather(self._fresh_book(leg), leg.venue.get_funding_info(leg.meta.symbol))
                acct, pos = await leg.venue.get_account_snapshot(leg.meta.symbol, book)
            else:
                book = await self._fresh_book(leg)
                acct = await leg.venue.get_account_equity()
                pos = await leg.venue.get_position(leg.meta.symbol)
                fund = await leg.venue.get_funding_info(leg.meta.symbol)
        except ExchangeError as exc:
            obs.reachable[role] = False
            obs.errors[role] = f"{type(exc).__name__}: {exc}"[:200]
            return None, None
        mark = (book.best_bid + book.best_ask) / 2 if book.best_bid and book.best_ask else None
        if mark is not None:
            obs.marks[role] = mark
        obs.data_age_ms[role] = max(0.0, book.age_ms(self.clock.now()))
        obs.funding[role] = fund
        obs.books[role] = book
        equity = acct.equity_usd
        margin = None if acct.margin_utilization is None else acct.margin_utilization * 100
        liq_pct = None
        if pos and pos.liquidation_price and mark:
            dist = (mark - pos.liquidation_price) if pos.quantity > 0 else (pos.liquidation_price - mark)
            liq_pct = dist / mark * 100
        if role == "long":
            obs.long_equity, obs.long_liq_pct, obs.long_margin_pct = equity, liq_pct, margin
        else:
            obs.short_equity, obs.short_liq_pct, obs.short_margin_pct = equity, liq_pct, margin
        return (abs(pos.quantity) if pos else D(0)), mark

    async def _fresh_book(self, leg: Leg):
        """The leg's order book; a stale-looking one is fetched once more before it is judged stale."""
        book = await leg.venue.get_order_book(leg.meta.symbol)
        if book.age_ms(self.clock.now()) > self.params.max_market_data_age_ms:
            await self.clock.sleep(STALE_BOOK_RETRY_SECONDS)
            book = await leg.venue.get_order_book(leg.meta.symbol)
        return book

    async def observe(self, active: ActiveTrade) -> Observation:
        obs = Observation()
        (lq, lm), (sq, sm) = await asyncio.gather(self._observe_leg(active, active.legs[0], obs),
                                                  self._observe_leg(active, active.legs[1], obs))
        now = self.clock.now()
        obs.observed_at = now
        for role, mark in obs.marks.items():  # remembered so a brief venue outage does not erase the valuation
            book = obs.books[role]
            active.last_marks[role] = (book.source_time or book.received_at, mark)
        active.last_books.update(obs.books)
        if lq is not None and sq is not None and lm and sm:
            obs.delta = DeltaState(lq * lm, sq * sm)
            active.max_delta_usd = max(active.max_delta_usd, abs(obs.delta.net_usd))
        active.last_obs = obs
        return obs

    # ==== funding (paper) ========================================================================
    async def _accrue_funding(self, active: ActiveTrade, obs: Observation) -> None:
        """Settle paper funding at each venue's real settlement time, using the rate that applied.

        Each settlement is paid at most once per leg. The observation is read BEFORE this runs, so right after a
        settlement a venue can still report the settlement just paid as its "next" one (live 2026-09-30: Hyperliquid's
        13:00 funding was credited twice on AERO). A settlement at or before the last one paid is therefore ignored.
        """
        now = self.clock.now()
        before_keys = {r: t for r, (t, _) in active.pending_funding.items()}
        for leg in active.legs:
            if isinstance(leg.venue, LiveVenue):
                await self._collect_live_funding(active, leg)
                continue
            info = obs.funding[leg.role]
            if info is None or info.next_funding_time is None:
                continue
            last_paid = active.last_settled.get(leg.role)
            pending = active.pending_funding.get(leg.role)
            if pending is not None and last_paid is not None and pending[0] <= last_paid:
                active.pending_funding.pop(leg.role, None)  # already paid: never pay the same settlement twice
                pending = None
            if pending is not None and now >= pending[0] and isinstance(leg.venue, PaperVenue):
                settle_time, rate = pending
                pos = await leg.venue.get_position(leg.meta.symbol)
                mark = leg.venue.mark_price(leg.meta.symbol)
                expected = D(0)
                if pos and mark:
                    expected = -pos.quantity * mark * rate
                payment = leg.venue.apply_funding(leg.meta.symbol, rate, settle_time)
                if payment is not None:
                    active.funding_ledger.append(FundingRecord(leg.role, expected, payment.payment))
                    self.repo.add_funding_payment(active.id, leg.venue.name, leg.meta.symbol, settle_time, rate,
                                                  payment.notional, expected, payment.payment)
                    await self.notifier.alert(
                        "funding_payment", f"{leg.role} {leg.venue.name}: {payment.payment:+.6f} USD at rate {rate}",
                        trade_id=active.id)
                active.last_settled[leg.role] = settle_time
                active.pending_funding.pop(leg.role, None)
                pending = None
            last_paid = active.last_settled.get(leg.role)
            if (pending is None or info.next_funding_time == pending[0]) and \
                    (last_paid is None or info.next_funding_time > last_paid):
                active.pending_funding[leg.role] = (info.next_funding_time, info.funding_rate)
        after_keys = {r: t for r, (t, _) in active.pending_funding.items()}
        if after_keys != before_keys:
            self.repo.merge_context(active.id, pending_funding=self._pending_funding_snapshot(active))

    async def _collect_live_funding(self, active: ActiveTrade, leg: Leg, *, force: bool = False) -> bool:
        """Real funding, deduplicated by transaction id, including delayed/out-of-order settlements."""
        now = self.clock.now()
        last_poll = active.funding_polled.get(leg.role)
        if not force and last_poll is not None and now - last_poll < LIVE_FUNDING_POLL:
            return True
        try:
            new = await leg.venue.collect_funding()
        except ExchangeError as exc:
            log.warning("trade %s: could not read %s funding: %s", active.id, leg.role, exc)
            return False
        active.funding_polled[leg.role] = now
        for p in sorted(new, key=lambda p: p.time):
            refs = active.funding_refs.setdefault(leg.role, set())
            if p.ref in refs:
                continue
            refs.add(p.ref)
            legacy = next((saved for saved in active.legacy_funding.get(leg.role, [])
                           if saved[:2] == (p.time, p.amount)), None)
            if legacy is not None:
                self.repo.add_live_funding(active.id, leg.role, leg.venue.name, leg.meta.symbol, p.time,
                                           p.amount, p.ref, existing_payment_id=legacy[2])
                active.legacy_funding[leg.role].remove(legacy)
                continue
            last = active.last_settled.get(leg.role)
            active.last_settled[leg.role] = max(last, p.time) if last else p.time
            active.funding_ledger.append(FundingRecord(leg.role, p.amount, p.amount))
            self.repo.add_live_funding(active.id, leg.role, leg.venue.name, leg.meta.symbol, p.time, p.amount, p.ref)
            await self.notifier.alert("funding_payment", f"{leg.role} {leg.venue.name}: {p.amount:+.6f} USD (venue "
                                      "record)", trade_id=active.id)
        return True

    async def reconcile_closed_funding(self, *, force: bool = False) -> None:
        """Late-posted exchange cashflows remain auditable/restart-safe without reopening a position."""
        if not hasattr(self.provider, "closed_funding"):
            return
        now = self.clock.now()
        failures = []
        for row in self.repo.pending_funding_reconciliations(self.params.run_mode):
            ctx = dict(row.context["funding_reconciliation"])
            checked = as_utc(datetime.fromisoformat(ctx["last_checked"])) if ctx.get("last_checked") else None
            if not force and checked is not None and now - checked < LIVE_FUNDING_POLL:
                continue
            outcomes = await asyncio.gather(*(self.provider.closed_funding(row, role)
                                             for role in ("long", "short")), return_exceptions=True)
            errors = []
            for role, outcome in zip(("long", "short"), outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    errors.append(f"{role}: {type(outcome).__name__}")
                    continue
                venue, symbol, payments = outcome
                for payment in payments:
                    if payment.asset.upper() not in ("USDT", "USDC", "USD"):
                        errors.append(f"{role}: unsupported funding currency")
                        continue
                    self.repo.add_live_funding(row.id, role, venue, symbol, payment.time,
                                               payment.amount, payment.ref)
            ctx.update(last_checked=now.isoformat(), errors=errors)
            if not errors and now >= as_utc(datetime.fromisoformat(ctx["until"])) and self.repo.db_ok:
                ctx["status"] = "reconciled"
            self.repo.merge_context(row.id, funding_reconciliation=ctx)
            if errors:
                failures.append(f"{row.id}: {'; '.join(errors)}")
        if failures:
            raise ExchangeRequestError("late funding reconciliation unavailable: " + ", ".join(failures))

    # ==== persistence helpers ====================================================================
    def _persist_accounts(self, active: ActiveTrade) -> None:
        for leg in active.legs:
            if isinstance(leg.venue, (PaperVenue, LiveVenue)):
                self.repo.save_paper_account(leg.venue.paper_key, leg.venue.snapshot())  # type: ignore[attr-defined]

    async def _sync_orders(self, active: ActiveTrade, *, positions: bool = True) -> None:
        """Copy real order and fill state from the venues into the database (venues are the truth)."""
        exposures: dict[str, Decimal] = {}
        for leg in active.legs:
            try:
                fills = await leg.venue.get_fills(leg.meta.symbol)
            except ExchangeError:
                continue
            for f in fills:
                try:
                    order = await leg.venue.get_order(client_order_id=f.client_order_id)
                except ExchangeError:
                    continue  # the other leg's known executions must still be saved during an outage
                record = OrderRecord(leg.role, order.side.value, f.quantity, f.price, f.fee, f.reference_price)
                index = active.ledger_index.get(f.client_order_id)
                if index is None or active.ledger[index] != record:
                    if index is None:
                        active.ledger_index[f.client_order_id] = len(active.ledger)
                        active.ledger.append(record)
                    else:
                        active.ledger[index] = record
                    self.repo.upsert_fill_total(active.id, f.client_order_id, f.quantity, f.price, f.fee,
                                                f.reference_price, f.time)
                version = (order.status, f.quantity, f.price, f.fee, order.reduce_only)
                if active.order_versions.get(f.client_order_id) != version:
                    # A terminal-status change matters even when the last partial fill is unchanged.
                    saved = order.model_copy(update={"filled_quantity": f.quantity, "average_fill_price": f.price,
                                                      "fee_paid_usd": f.fee})
                    self.repo.upsert_order(active.id, leg.role, saved, order.reduce_only)
                    active.order_versions[f.client_order_id] = version
                active.synced.add(f.client_order_id)
            if not positions:
                continue
            try:
                held = await active.executor.held_quantity(leg)
                book = await leg.venue.get_order_book(leg.meta.symbol)
                mark = book_mid(book)
            except ExchangeError:
                continue
            exposures[leg.role] = held * mark
            fees = sum((o.fee for o in active.ledger if o.leg == leg.role), D(0))
            self.repo.upsert_leg(active.id, leg.role, leg.venue.name, leg.meta.symbol,
                                  filled_quantity=held, filled_notional_usd=held * mark, fees_usd=fees)
        # Sync runs immediately after fills, before repair can hide an entry or exit imbalance.
        if len(exposures) == 2:
            active.max_delta_usd = max(active.max_delta_usd, abs(exposures["long"] - exposures["short"]))
        active.max_delta_usd = max(active.max_delta_usd, active.executor.max_delta_usd)
        self.repo.update_trade(active.id, max_delta_imbalance_usd=active.max_delta_usd)

    def _record_slice(self, active: ActiveTrade, phase: str, res: SliceResult, planned: Decimal) -> None:
        status = "FILLED" if res.fully_filled else ("UNRESOLVED" if res.unresolved else "PARTIAL_OR_FAILED")
        self.repo.record_slice(
            active.id, phase, res.index, planned, status, long_submit_time=res.long.submitted_at,
            short_submit_time=res.short.submitted_at, submission_time_difference_ms=res.submit_diff_ms,
            detail={"long": {"cid": res.long.client_order_id, "status": res.long.status,
                             "filled": str(res.long.filled_quantity)},
                    "short": {"cid": res.short.client_order_id, "status": res.short.status,
                              "filled": str(res.short.filled_quantity)}})

    # ==== state helpers ==========================================================================
    def state_of(self, active: ActiveTrade) -> TradeState:
        return active.state

    def _set(self, active: ActiveTrade, new: TradeState, reason: str) -> None:
        """Validate in memory, persist best-effort (buffered during a database outage), then commit."""
        check_transition(active.state, new)
        self.repo.set_state(active.id, new, reason)
        active.state = new

    async def _risk_inputs(self, active: ActiveTrade, obs: Observation, normal_signal: bool) -> RiskInputs:
        return RiskInputs(
            now=self.clock.now(), baseline_long_equity=active.baseline_long, baseline_short_equity=active.baseline_short,
            long_equity=obs.long_equity, short_equity=obs.short_equity,
            long_liquidation_distance_pct=obs.long_liq_pct, short_liquidation_distance_pct=obs.short_liq_pct,
            long_margin_utilization_pct=obs.long_margin_pct, short_margin_utilization_pct=obs.short_margin_pct,
            delta=obs.delta, delta_dust_usd=active.executor.dust_usd, delta_unsafe_since=active.delta_unsafe_since,
            data_age_ms=obs.data_age_ms, venues_reachable=obs.reachable, unresolved_orders=bool(active.unresolved),
            normal_exit_signal=normal_signal)

    # ==== the cycle ==============================================================================
    async def step(self, active: ActiveTrade) -> RiskDecision | None:
        """One cycle. Never raises: unexpected errors put the trade in ERROR and raise an alert."""
        if active.step_lock.locked():
            return None
        if not self.repo.acquire_lease(active.id, self.owner):
            return None  # another worker owns this trade (section 52)
        await active.step_lock.acquire()
        try:
            result = await self._step(active)
            if active.state not in (S.ERROR, S.DEGRADED, S.RECONCILING):
                active.error_signature = None
            return result
        except Exception as exc:  # noqa: BLE001 - a crash here must degrade the trade, not the process
            log.exception("trade %s step failed", active.id)
            entered = False
            try:
                prev = self.state_of(active)
                if prev in EXPOSED and prev not in (S.ERROR, S.DEGRADED, S.RECONCILING, S.MANUAL_INTERVENTION_REQUIRED):
                    active.resume_state = prev
                    self.repo.merge_context(active.id, resume_state=prev.value)
                    self._set(active, S.ERROR, f"{type(exc).__name__}")
                    entered = True
            except Exception:  # noqa: BLE001
                pass
            signature = (type(exc).__name__, str(exc))
            if entered and active.error_signature != signature:  # one alert per incident, not one per retry
                await self.notifier.alert("critical_error", f"{type(exc).__name__} while managing the trade",
                                          severity="critical", trade_id=active.id)
            active.error_signature = signature
            return None
        finally:
            active.step_lock.release()

    @staticmethod
    def _pending_funding_snapshot(active: ActiveTrade) -> dict[str, list[str]]:
        return {role: [t.isoformat(), str(rate)] for role, (t, rate) in active.pending_funding.items()}

    async def _step(self, active: ActiveTrade) -> RiskDecision | None:
        now = self.clock.now()
        state = self.state_of(active)
        if state in TERMINAL:
            self.active.pop(active.id, None)
            return None
        if state is S.MANUAL_INTERVENTION_REQUIRED:
            return None  # a human must clear this; nothing automatic touches it

        obs = await self.observe(active)
        if any(isinstance(leg.venue, LiveVenue) for leg in active.legs):
            await self._sync_orders(active, positions=False)
        await self._accrue_funding(active, obs)

        # delta bookkeeping for the "severe unresolved imbalance" rule
        unsafe = obs.delta is not None and active.executor.unsafe(obs.delta)
        if unsafe and active.delta_unsafe_since is None:
            active.delta_unsafe_since = now
        elif not unsafe:
            active.delta_unsafe_since = None

        normal_signal = False
        # The edge-decay monitor also watches entries: a position whose edge has gone must stop growing. The same
        # monitor carries on once the entry ends, so the normal exit then follows from the same evidence.
        if state in (S.HEDGED_OPEN, S.ENTERING) and obs.net_funding_per_hour is not None:
            sig = active.monitor.update(
                now, active.opened_at, obs.net_funding_per_hour,
                next_positive_settlement_at=_next_positive_settlement(obs, now),
            )
            # The readings behind the average are saved every few minutes, so a restart keeps the window it had.
            if active.edge_saved_at is None or now - active.edge_saved_at >= EDGE_WINDOW_SAVE_EVERY:
                self.repo.merge_context(active.id, edge_window=active.monitor.snapshot(),
                                        pending_funding=self._pending_funding_snapshot(active))
                active.edge_saved_at = now
            if sig and state is S.HEDGED_OPEN:
                normal_signal, active.exit_reason = True, sig.reason
            elif sig:
                active.entry_stop = sig.reason

        decision = evaluate(await self._risk_inputs(active, obs, normal_signal), self.params)
        if self.kill.emergency_flatten and decision.action is not RiskAction.EMERGENCY_EXIT:
            decision = RiskDecision(RiskAction.EMERGENCY_EXIT, 1, ("kill_switch_emergency_flatten",),
                                    decision.long_equity_ratio, decision.short_equity_ratio)
        active.action_changed = decision.action is not active.last_action
        if decision.action is not active.last_action:
            if decision.action is not RiskAction.CONTINUE:
                self.repo.add_risk_event(active.id, decision.action.value, decision.priority, decision.reasons)
            active.last_action = decision.action
        self.repo.add_equity_snapshot(
            active.id, long_equity=obs.long_equity, short_equity=obs.short_equity,
            long_ratio=decision.long_equity_ratio, short_ratio=decision.short_equity_ratio,
            net_delta_usd=None if obs.delta is None else obs.delta.net_usd)

        await self._apply(active, state, decision, obs)
        self._persist_accounts(active)
        return decision

    async def _apply(self, active: ActiveTrade, state: TradeState, decision: RiskDecision, obs: Observation) -> None:
        a = decision.action
        if a is not RiskAction.PAUSE_SLICES:
            active.stale_since = None  # the stale episode (if any) is over

        # ---- most urgent first
        if a is RiskAction.EMERGENCY_EXIT or active.exit_mode == "emergency":
            if active.exit_mode != "emergency" or active.exit_plan is None:
                await self._begin_exit(active, "emergency", ",".join(decision.reasons))
            elif state is not S.EXITING:
                if state is S.ERROR:
                    self._set(active, S.EMERGENCY_EXIT, "resuming latched emergency exit after error")
                self._set(active, S.EXITING, "resuming latched emergency exit")
            await self._run_exit(active)
            return
        if a is RiskAction.DEGRADED:
            if state in (S.DEGRADED, S.RECONCILING, S.ERROR):
                if _observation_failed(decision):
                    # This cycle's own reads failed: settle unknown orders, but do not resume on a reconcile that
                    # happened to get through. Audit 2026-11-13 (H5): during Bybit's 403 throttling that made two
                    # trades flip DEGRADED -> resumed -> DEGRADED every 10-20 s for 4.5 minutes.
                    await self._settle_unknown_orders(active)
                else:
                    await self._resume_from_degraded(active, state)  # keep trying to reconcile every cycle
            else:
                await self._enter_degraded(active, state, decision)
            return
        if state in (S.DEGRADED, S.RECONCILING, S.ERROR):
            await self._resume_from_degraded(active, state)
            return
        if a is RiskAction.HEAL_DELTA:
            await self._heal(active, state, entry=(state is S.ENTERING))
            return
        if a is RiskAction.CONTROLLED_EXIT and state in (S.ENTERING, S.HEDGED_OPEN, S.EXIT_PENDING):
            await self._begin_exit(active, "controlled", ",".join(decision.reasons))
        elif a is RiskAction.NORMAL_EXIT and state is S.HEDGED_OPEN:
            await self._begin_exit(active, "normal", active.exit_reason or "normal_exit")
        elif a is RiskAction.PAUSE_SLICES:
            now = self.clock.now()
            if active.stale_since is None:
                active.stale_since, active.stale_alerted = now, False
            # once per episode, and only for an episode that outlasts a blip (slices are paused from the first cycle)
            if not active.stale_alerted and now - active.stale_since >= STALE_ALERT_AFTER:
                active.stale_alerted = True
                await self.notifier.alert("stale_direct_data",
                                          f"market data stale for {(now - active.stale_since).total_seconds():.0f} s: "
                                          "no new slices (" + ", ".join(decision.reasons) + ")",
                                          severity="warning", trade_id=active.id)
            if state is not S.EXITING:
                return

        state = self.state_of(active)
        if state is S.ENTERING:
            await self._entry_step(active, obs)
        elif state is S.EXITING:
            await self._run_exit(active)

    # ---- entry ------------------------------------------------------------------------------
    async def _slice_gates(self, active: ActiveTrade, obs: Observation, planned_usd: Decimal) -> str | None:
        """The task spec's opening rules, re-checked before EVERY entry slice. None = go, else why it waits.

        1. Spread rule: current funding must be positive; the 7-day median can cover up to 8 h of spread (LOCKED).
        2. Low-vol score on 1-minute candles of both legs <= 60 (LOCKED).
        3. Incremental after-cost settlement income (profit-gated trades only; no sunk costs).
        """
        p = self.params
        need = candles_needed(p)
        long_leg, short_leg = active.legs
        if self.earnings is not None:
            cls = asset_class([long_leg.meta.underlying_type, short_leg.meta.underlying_type])
            if cls == CRYPTO and active.asset_class:  # both legs unlabeled: use the sweep's classification
                cls = active.asset_class
            if await self.earnings.blackout(active.asset, cls):
                return "earnings_blackout"
        lc, sc = await asyncio.gather(long_leg.venue.get_closed_candles(long_leg.meta.symbol, "1m", need),
                                      short_leg.venue.get_closed_candles(short_leg.meta.symbol, "1m", need))
        vol = low_vol_score(lc, sc, rv_window=p.rv_window_minutes, basis_window=p.basis_vol_window_minutes,
                            min_observations=p.vol_min_observations, now=self.clock.now(),
                            max_missing=p.vol_max_missing_1m_candles)
        if not entry_allowed(vol, p.low_vol_max_percentile):
            return "low_vol_score" if vol.available else "volatility_score_unavailable"
        fees = await asyncio.gather(*(leg.venue.get_fee_schedule(leg.meta.symbol) for leg in active.legs))
        if p.run_mode == "live" and not all(fee.verified for fee in fees):
            return "fees_unverified"
        # Books/funding LAST: a slow candle fetch must not age the data used to approve an order.
        (lb, sb), lf, sf = await asyncio.gather(active.executor.books(),
            long_leg.venue.get_funding_info(long_leg.meta.symbol),
            short_leg.venue.get_funding_info(short_leg.meta.symbol))
        if max(lb.age_ms(self.clock.now()), sb.age_ms(self.clock.now())) > p.max_market_data_age_ms:
            await self.clock.sleep(STALE_BOOK_RETRY_SECONDS)  # one retry: a cached or quiet snapshot is common
            lb, sb = await active.executor.books()
            if max(lb.age_ms(self.clock.now()), sb.age_ms(self.clock.now())) > p.max_market_data_age_ms:
                return "stale_order_book"
        gap = leg_price_gap_pct(lb, sb)
        if gap is None or gap > p.max_leg_price_gap_pct:
            return "legs_price_gap"
        lv, sv = vwap_for_notional(lb, Side.BUY, planned_usd), vwap_for_notional(sb, Side.SELL, planned_usd)
        if lv.vwap is None or sv.vwap is None:
            return "book_too_thin"
        need_depth = planned_usd * p.min_required_book_depth_multiplier
        if depth_notional(lb, Side.BUY, 20) < need_depth or depth_notional(sb, Side.SELL, 20) < need_depth:
            return "book_depth_multiplier"
        if any(v.slippage_bps is not None and v.slippage_bps > p.max_allowed_slippage_bps for v in (lv, sv)):
            return "slippage_too_high"
        _, neg_cost = entry_spread(lv.vwap, sv.vwap)
        current_net = sf.rate_per_hour - lf.rate_per_hour
        median_net = active.median_net_funding_per_hour_7d
        if current_net <= 0:
            return "net_funding_positive_now"
        if median_net is None or median_net <= 0:
            return "median_funding_positive"
        ok, _ = spread_rule(neg_cost, current_net, median_net, D(p.funding_screening_horizon_minutes) / 60)
        if not ok:
            return "negative_spread_within_8h_median_funding"
        if active.pair is None or active.forecast_exit_start is None:
            return None if active.shadow else "profit_forecast_unavailable"
        active.fee_fractions = {role: fee.taker_fraction for role, fee in zip(("long", "short"), fees, strict=True)}
        quantity = active.entry_plan.qty_for(active.entry_done)
        if quantity is None:
            return "equal_quantity_plan_unavailable"
        now = self.clock.now()
        deadline = max(now, active.forecast_exit_start) if active.shadow else active.forecast_exit_start
        if deadline < now:
            return "expected_net_edge"
        forecast, metrics = entry_economics(active.pair,
            LegData(long_leg.meta, lf, lb, fees[0].taker_fraction, fees[0].verified, maker_fee=fees[0].maker_fraction),
            LegData(short_leg.meta, sf, sb, fees[1].taker_fraction, fees[1].verified, maker_fee=fees[1].maker_fraction), p,
            now=now, entries=((now, quantity),), exit_start=deadline)
        # A separate audit entry, not a mutation of the admission forecast or historical P&L.
        self.repo.merge_context(active.id, last_slice_economics={"slice": active.entry_done,
                                "at": self.clock.now().isoformat(), "metrics": metrics})
        if not forecast.available:
            return "profit_forecast_unavailable"
        surcharge = p.asymmetric_interval_edge_surcharge_bps if lf.interval_hours != sf.interval_hours else D(0)
        required_net_edge_bps = p.min_expected_net_edge_bps + surcharge
        if not active.shadow and (forecast.notional <= 0 or forecast.net <= 0
                                  or forecast.net_bps < required_net_edge_bps):
            return "expected_net_edge"
        return None

    def _entry_overdue(self, active: ActiveTrade, now: datetime) -> str | None:
        if active.manual_live:
            return "manual_entry_time_limit" if now - active.opened_at >= MANUAL_LIVE_ENTRY_LIMIT else None
        return "entry_time_limit" if now - active.opened_at >= timedelta(hours=self.params.max_entry_hours) else None

    async def _entry_step(self, active: ActiveTrade, obs: Observation | None = None) -> None:
        now = self.clock.now()
        if active.unresolved:
            return  # entry work is paused until every order's state is known; risk management continues
        if active.manual and not active.manual_live:
            # The sole simulated entry attempt belongs to the HTTP request. Recovery may only unwind it.
            await self._stop_manual_entry(active)
            await self._run_exit(active)
            return
        # Ending an entry sends no order, so it is allowed even while the kill switch pauses new entries.
        stop = active.entry_stop or self._entry_overdue(active, now)
        if stop is not None:
            await self._finish_entry(active, stopped=stop)
            return
        if not self.kill.entries_allowed:
            return  # entry work is paused, risk management continues
        plan = active.entry_plan
        idx = active.entry_done if active.entry_done < plan.slices else None
        scheduled = plan.due_time(idx) + active.entry_delay if idx is not None else None
        if idx is None or now < scheduled:
            if active.entry_done >= plan.slices:
                if now >= plan.end + active.entry_delay:
                    await self._finish_entry(active)
            return
        planned = plan.child_notional
        # A manual live entry (the operator's decision, section 84) skips the strategy's loss guards and slice gates.
        if not active.manual and (reason := self.admission_block(active.asset, shadow=active.shadow)):
            if active.gate_wait != reason:
                self.repo.audit("entry_slice_waiting", {"slice": active.entry_done, "reason": reason}, active.id)
                await self.notifier.alert("entry_paused", f"entry guard waits: {reason}", trade_id=active.id)
            active.gate_wait = reason
            return
        if not active.manual and active.gate_next_check is not None and now < active.gate_next_check:
            return  # waiting: re-check on the watch cadence, not every cycle
        prev_wait = active.gate_wait
        if self.params.entry_slice_gates and obs is not None and not active.manual:
            try:
                wait = await self._slice_gates(active, obs, planned)
            except (ExchangeError, ValueError) as exc:  # the slice waits; the trade never goes to ERROR over data
                wait = f"gate_data_unavailable: {type(exc).__name__}"  # short: a repeat must compare equal
                if prev_wait != wait:  # the detail once per wait, so the log shows which venue and why
                    log.info("trade %s slice %s: entry gate data unavailable: %s", active.id, idx, exc)
            if wait is not None:
                if prev_wait != wait:
                    self.repo.audit("entry_slice_waiting", {"slice": idx, "reason": wait}, active.id)
                    await self.notifier.alert("entry_paused", f"slice {idx} waits: {wait}", trade_id=active.id)
                active.gate_wait = wait
                active.gate_next_check = self.clock.now() + timedelta(seconds=self.params.watch_interval_seconds)
                return
        if not self.kill.entries_allowed:
            return  # a pause/flatten may have arrived while the gate was awaiting market data
        try:
            res = await active.executor.entry_slice(idx, planned, quantity=plan.qty_for(idx),
                                                    enforce_slippage=not active.manual)
        except SliceTooSmall:
            if prev_wait is not None:
                self.repo.audit("entry_slice_resumed", {"slice": idx, "after": prev_wait}, active.id)
                late = self.clock.now() - scheduled
                if late > timedelta(seconds=self.params.watch_interval_seconds):
                    active.entry_delay += late
                    self.repo.merge_context(active.id, entry_delay_s=active.entry_delay.total_seconds())
            active.gate_wait = active.gate_next_check = None
            self.repo.record_slice(active.id, "entry", idx, planned, "SKIPPED_TOO_SMALL")
            active.entry_done += 1
            return
        except SliceRefused as exc:  # pre-trade slippage refusal or passive maker timeout: wait and retry slice
            wait = ("passive_maker_timeout" if "passive_maker_timeout" in str(exc)
                    else "slippage_at_submission")
            if prev_wait != wait:
                self.repo.audit("entry_slice_waiting", {"slice": idx, "reason": wait, "detail": str(exc)}, active.id)
                await self.notifier.alert("entry_paused", f"slice {idx} waits: {exc}", trade_id=active.id)
            active.gate_wait = wait
            active.gate_next_check = self.clock.now() + timedelta(seconds=self.params.watch_interval_seconds)
            return
        except ExchangeError as exc:
            await self.notifier.alert("stale_direct_data", f"slice {idx} not sent: {exc}", severity="warning",
                                      trade_id=active.id)
            return  # not counted: it will be retried on the next cycle
        if res.long.status == res.short.status == "SKIPPED":
            return
        done_at = self.clock.now()
        if prev_wait is not None:
            self.repo.audit("entry_slice_resumed", {"slice": idx, "after": prev_wait}, active.id)
            late = done_at - scheduled
            if late > timedelta(seconds=self.params.watch_interval_seconds):
                active.entry_delay += late
                self.repo.merge_context(active.id, entry_delay_s=active.entry_delay.total_seconds())
        active.gate_wait = active.gate_next_check = None
        active.entry_done += 1
        self._record_slice(active, "entry", res, planned)
        await self._sync_orders(active)
        for sub in (res.long, res.short):
            if sub.status == "UNRESOLVED":
                active.unresolved[sub.client_order_id] = sub.leg
        if res.unresolved:
            await self.notifier.alert("entry_paused", f"slice {idx}: order state unknown, reconciling",
                                      severity="warning", trade_id=active.id)
            return
        if not res.fully_filled:
            kind = "one_leg_failure" if "REJECTED" in (res.long.status, res.short.status) or \
                "NOT_PLACED" in (res.long.status, res.short.status) else "partial_fill"
            await self.notifier.alert(
                kind, f"slice {idx}: long ${res.long.filled_usd:.2f} short ${res.short.filled_usd:.2f}",
                severity="warning", trade_id=active.id)
        delta = await active.executor.delta()
        if active.executor.unsafe(delta):
            await self.notifier.alert("delta_imbalance", f"net delta ${delta.net_usd:.2f}", severity="warning",
                                      trade_id=active.id)
            await self._heal(active, S.ENTERING, entry=True)
        if active.entry_done >= active.entry_plan.slices and done_at >= active.entry_plan.end + active.entry_delay:
            await self._finish_entry(active)

    async def _finish_entry(self, active: ActiveTrade, stopped: str | None = None) -> None:
        """End the entry. `stopped` = it ends before its plan did (time limit or decayed edge) and keeps what it holds;
        from HEDGED_OPEN the normal exit rules then decide whether that reduced position stays open."""
        delta = await active.executor.delta()
        if active.executor.flat(delta):
            await self._begin_exit(active, "normal", "no_fills")  # nothing was hedged: close the record
            await self._run_exit(active)
            return
        if active.executor.unsafe(delta):
            return  # stay in ENTERING; the risk engine keeps trying to repair delta
        note = ""
        if stopped is None:
            self._set(active, S.HEDGED_OPEN, "entry complete and delta safe")
        else:
            kept = f"{active.entry_done}/{active.entry_plan.slices}"
            self._set(active, S.HEDGED_OPEN, f"entry stopped early ({stopped}): kept {kept} slices")
            self.repo.merge_context(active.id, entry_stopped={"reason": stopped, "slices_done": active.entry_done,
                                                              "at": self.clock.now().isoformat()})
            note = f"; entry stopped early ({stopped}), kept {kept} slices"
        active.entry_stop = None
        await self.notifier.alert("entry_completed",
                                  f"hedged: long ${delta.long_usd:.2f} short ${delta.short_usd:.2f}{note}",
                                  trade_id=active.id)

    async def _heal(self, active: ActiveTrade, state: TradeState, *, entry: bool) -> None:
        deadline = self.clock.now() + timedelta(milliseconds=self.params.delta_hedge_timeout_ms)
        result = await active.executor.heal(
            "entry" if entry and not active.manual and self.kill.entries_allowed else "exit", deadline)
        await self._sync_orders(active)
        if result.healed:
            active.delta_unsafe_since = None
        if result.flattened:
            await self.notifier.alert("one_leg_failure" if not result.healed else "delta_imbalance",
                                      f"excess exposure flattened, net delta ${result.delta.net_usd:.2f}",
                                      severity="warning", trade_id=active.id)

    # ---- exit -------------------------------------------------------------------------------
    async def request_close(self, trade_id: str, *, actor: str) -> str:
        """The operator closes one trade now (project.md section 85), in paper or live mode and even while new entries
        are paused: the normal paired reduce-only exit, with every slice due at once. An entry still running stops.

        Returns "closing", or "already_closing" when an emergency or manual exit is already running. Raises
        ManualCloseRefused with a plain reason when the trade cannot be closed this way right now."""
        active = self.active.get(trade_id)
        if active is None:
            raise ManualCloseRefused(f"{trade_id} is not an open trade of this bot.")
        try:
            async with asyncio.timeout(MANUAL_CLOSE_LOCK_SECONDS):
                await active.step_lock.acquire()  # never interleave with a risk step or an entry in progress
        except TimeoutError:
            raise ManualCloseRefused(f"{trade_id} is busy with an order. Try /close again in a moment.") from None
        try:
            state = self.state_of(active)
            if state in TERMINAL:
                raise ManualCloseRefused(f"{trade_id} is already closed.")
            if state is S.MANUAL_INTERVENTION_REQUIRED:
                raise ManualCloseRefused(f"{trade_id} needs manual intervention on the server.")
            if state in (S.DEGRADED, S.RECONCILING, S.ERROR):
                raise ManualCloseRefused(f"{trade_id} is being repaired ({state.value}). Try /close again shortly, "
                                         "or use /flatten.")
            if state is S.EXITING and active.exit_mode in ("emergency", "manual"):
                return "already_closing"
            if state not in (S.ENTERING, S.HEDGED_OPEN, S.EXIT_PENDING, S.CONTROLLED_EXIT, S.EXITING):
                raise ManualCloseRefused(f"{trade_id} cannot be closed while it is {state.value}.")
            if active.unresolved:
                raise ManualCloseRefused(f"{trade_id} has orders still being confirmed. Try /close again in a few "
                                         "seconds.")
            await self._begin_exit(active, "manual", "manual_close")
            self.repo.audit("manual_close", {"actor": actor, "from_state": state.value}, trade_id)
            return "closing"
        finally:
            active.step_lock.release()

    async def _begin_exit(self, active: ActiveTrade, mode: str, reason: str) -> None:
        state = self.state_of(active)
        if mode == "emergency":
            # An explicit emergency never waits for BOTH venues to become readable just to plan.
            # Actual closing quantities are independently read on each leg before a reduce-only order.
            delta = active.last_obs.delta if active.last_obs else None
            notional = max(self.params.target_notional_per_leg_usd, active.executor.dust_usd,
                           delta.long_usd if delta else D(0), delta.short_usd if delta else D(0))
        else:
            delta = await active.executor.delta()
            notional = max(delta.long_usd, delta.short_usd, active.executor.dust_usd)
        p, now = self.params, self.clock.now()
        if mode == "emergency":
            plan = make_exit_plan(notional, p.twap_max_child_notional_usd, p.emergency_exit_target_seconds, now,
                                  allow_larger_children=True)
            waypoint = S.EMERGENCY_EXIT
        elif mode == "controlled":
            plan = make_exit_plan(notional, p.twap_max_child_notional_usd, p.controlled_exit_duration_minutes * 60, now)
            waypoint = S.CONTROLLED_EXIT
        elif mode == "manual":  # the operator's /close: $100 paired reduce-only slices, every one due now
            plan = make_exit_plan(notional, p.twap_max_child_notional_usd, 0, now)
            waypoint = S.EXIT_PENDING if state is S.HEDGED_OPEN else None
        else:
            plan = make_exit_plan(notional, p.twap_max_child_notional_usd, p.normal_exit_duration_minutes * 60, now)
            waypoint = S.EXIT_PENDING if state is S.HEDGED_OPEN else None
        if waypoint is not None and state is not waypoint:
            self._set(active, waypoint, reason)
        if self.state_of(active) is not S.EXITING:
            self._set(active, S.EXITING, reason)
        active.exit_plan, active.exit_mode, active.exit_done, active.cleanup_attempts = plan, mode, 0, 0
        active.exit_generation += 1
        active.cleanup_sequence = 0
        active.exit_reason = reason
        self.repo.merge_context(active.id, exit={"mode": mode, "reason": reason, "slices": plan.slices,
                                                 "child": plan.child_notional, "generation": active.exit_generation,
                                                 "start": plan.start.isoformat(), "interval_s": plan.interval.total_seconds(),
                                                 "end_at": plan.end.isoformat()},
                                exit_progress=0, exit_cleanup_sequence=0)
        kind = {"emergency": "emergency_exit_10pct", "controlled": "controlled_exit_30pct"}.get(mode)
        if kind:
            await self.notifier.alert(kind, f"{mode} exit started: {reason}", severity="critical", trade_id=active.id)

    async def _run_exit(self, active: ActiveTrade) -> None:
        if self.state_of(active) is not S.EXITING:
            return
        if active.exit_plan is None:
            raise ValueError("EXITING trade has no restored exit plan")
        if active.exit_mode == "emergency":
            await self._run_emergency_exit(active)
            return
        if active.unresolved:
            await active.executor.resolve_pending(cancel_open=True)
            return
        plan, now = active.exit_plan, self.clock.now()
        if active.exit_done < plan.slices:
            idx = plan.due_index(now, active.exit_done)
            if idx is None:
                return
            attempt_index, slices_left = idx, plan.slices - idx
        else:
            delta = await active.executor.delta()
            if active.executor.flat(delta):
                await self._close(active)
                return
            active.cleanup_attempts += 1
            if active.cleanup_attempts > MAX_CLEANUP_ATTEMPTS:
                self._set(active, S.MANUAL_INTERVENTION_REQUIRED, "exit could not reach a flat position")
                self.repo.set_kv("block_new_trades", {"reason": f"trade {active.id} needs manual intervention"})
                await self.notifier.alert("manual_intervention_required", "exit did not complete",
                                          severity="critical", trade_id=active.id)
                return
            attempt_index, slices_left = plan.slices + active.cleanup_attempts, 1
        try:
            res = await active.executor.exit_slice(
                attempt_index, slices_left, attempt=active.exit_generation,
                force_taker=active.exit_mode in ("controlled", "emergency", "manual"),
            )
        except SliceTooSmall:
            active.exit_done = max(active.exit_done + 1, plan.slices) if slices_left <= 1 else active.exit_done + 1
            delta = await active.executor.delta()
            if active.executor.flat(delta):
                await self._close(active)
            return
        except ExchangeError as exc:
            await self.notifier.alert("venue_disconnect", f"exit slice not sent: {exc}", severity="warning",
                                      trade_id=active.id)
            return
        if active.exit_done < plan.slices:
            active.exit_done += 1
        self.repo.merge_context(active.id, exit_progress=active.exit_done)
        self._record_slice(active, "exit", res, plan.child_notional)
        await self._sync_orders(active)
        if res.unresolved:
            for sub in (res.long, res.short):
                if sub.status == "UNRESOLVED":
                    active.unresolved[sub.client_order_id] = sub.leg
            return
        delta = await active.executor.delta()
        if active.executor.unsafe(delta) and not active.executor.flat(delta):
            await self._heal(active, S.EXITING, entry=False)
            delta = await active.executor.delta()
        if active.exit_done >= plan.slices and active.executor.flat(delta):
            await self._close(active)

    async def _run_emergency_exit(self, active: ActiveTrade) -> None:
        plan, now = active.exit_plan, self.clock.now()
        if active.exit_done < plan.slices:
            index = plan.due_index(now, active.exit_done)
            if index is None:
                return
            left = plan.slices - index
        else:
            active.cleanup_sequence += 1
            self.repo.merge_context(active.id, exit_cleanup_sequence=active.cleanup_sequence)
            index, left = plan.slices + active.cleanup_sequence, 1
        res = await active.executor.emergency_exit_slice(index, left, attempt=active.exit_generation)
        active.exit_wait = {sub.leg: sub.error or sub.status for sub in (res.long, res.short)
                            if sub.status in ("UNAVAILABLE", "UNRESOLVED")}
        self.repo.merge_context(active.id, exit_wait=active.exit_wait)
        self._record_slice(active, "exit", res, plan.child_notional)
        await self._sync_orders(active)
        if active.exit_done < plan.slices:
            active.exit_done += 1
            self.repo.merge_context(active.id, exit_progress=active.exit_done)
        if active.exit_wait:
            return  # remain latched and retry; an outage must not exhaust a five-attempt cleanup budget
        try:
            quantities = await asyncio.gather(*(active.executor.held_quantity(leg) for leg in active.legs))
            if not any(quantities) and not active.unresolved:
                await self._close(active)
                return
            delta = await active.executor.delta()
            if active.executor.unsafe(delta):
                await self._heal(active, S.EXITING, entry=False)
        except ExchangeError as exc:
            active.exit_wait = {"venue": str(exc)[:160]}
            return
        if active.exit_done >= plan.slices:
            active.cleanup_attempts += 1
            if active.cleanup_attempts > MAX_CLEANUP_ATTEMPTS:
                self._set(active, S.MANUAL_INTERVENTION_REQUIRED, "exit could not reach a flat position")
                self.recovery_issues[active.id] = "exit could not reach a flat position"
                self.repo.set_kv("block_new_trades", {"reason": f"trade {active.id} needs manual intervention"})
                await self.notifier.alert("manual_intervention_required", "exit did not complete",
                                          severity="critical", trade_id=active.id)

    async def _close(self, active: ActiveTrade) -> None:
        await self._sync_orders(active)
        if active.unresolved:
            return  # flat-looking positions cannot establish that accepted orders will not execute later
        live_legs = [leg for leg in active.legs if isinstance(leg.venue, LiveVenue)]
        for leg in live_legs:
            await self._collect_live_funding(active, leg, force=True)
        if not self.compute_trade_pnl(active).complete:
            raise ValueError("cannot finalize P&L with unaccounted residual executions")
        try:  # one last equity reading AFTER the final orders, so the profit curve ends at the true final value
            lq, sq = await asyncio.gather(*(leg.venue.get_account_equity() for leg in active.legs))
            self.repo.add_equity_snapshot(active.id, long_equity=lq.equity_usd, short_equity=sq.equity_usd,
                                          long_ratio=lq.equity_usd / active.baseline_long,
                                          short_ratio=sq.equity_usd / active.baseline_short, net_delta_usd=D(0))
        except ExchangeError:
            pass
        pnl = self.compute_trade_pnl(active)
        context_updates = {}
        if live_legs:
            context_updates["funding_reconciliation"] = {"status": "pending",
                "until": (self.clock.now() + LIVE_FUNDING_RECONCILE_WINDOW).isoformat(),
                "last_checked": None}
        check_transition(active.state, S.CLOSED)
        self.repo.close_trade(active.id, pnl.as_dict(), active.exit_reason, active.max_delta_usd, context_updates)
        active.state = S.CLOSED
        self.repo.release_lease(active.id, self.owner)
        self._persist_accounts(active)
        self.active.pop(active.id, None)
        await self.notifier.alert("trade_closed", f"closed: {active.exit_reason}", trade_id=active.id)
        await self.notifier.alert("final_pnl", f"total {pnl.total:+.4f} USD (funding {pnl.funding_net:+.4f}, "
                                  f"hedge {pnl.hedge_trading:+.4f}, fees {pnl.fees:.4f}, "
                                  f"slippage est. {pnl.slippage_estimate:.4f})", trade_id=active.id)

    def live_valuation(self, active: ActiveTrade):
        """(P&L if the open legs were valued now, before closing costs; how it was priced).

        Same ledger as the final P&L, so it converges to it: fees and funding already paid are included.
        How it was priced, "status":
          live               both legs were priced by the latest check, within CURRENT_PRICE_MAX_AGE
          last_known_prices  a leg's venue did not answer the latest check, or checks stopped: its last price seen
                             within LAST_KNOWN_PRICE_MAX_AGE is used, and its age is reported per leg
          unavailable        an open leg has no price recent enough. The total would leave that leg's whole
                             position out (a false loss or gain of its full notional), so callers must not show it.
        """
        now = self.clock.now()
        current = dict(active.last_obs.marks) if active.last_obs else {}
        marks, age = {}, {}
        for role, (seen, mark) in active.last_marks.items():
            elapsed = max(0.0, (now - seen).total_seconds())
            if now - seen <= LAST_KNOWN_PRICE_MAX_AGE:
                marks[role] = mark
                if role not in current or now - seen > CURRENT_PRICE_MAX_AGE:
                    age[role] = elapsed
        pnl = compute_pnl(list(active.ledger), list(active.funding_ledger), residual_marks=marks)
        stale = {role: secs for role, secs in age.items() if role in pnl.priced_legs}
        status = "unavailable" if not pnl.complete else ("last_known_prices" if stale else "live")
        return pnl, {"status": status, "stale_legs_seconds": stale, "unpriced_legs": list(pnl.unpriced_legs)}

    def live_pnl(self, active: ActiveTrade):
        return self.live_valuation(active)[0]

    def compute_trade_pnl(self, active: ActiveTrade):
        """P&L from the in-memory ledger of fills and funding, so it works while the database is down."""
        return compute_pnl(list(active.ledger), list(active.funding_ledger))

    # ---- degraded / reconciliation ------------------------------------------------------------
    async def _enter_degraded(self, active: ActiveTrade, state: TradeState, decision: RiskDecision) -> None:
        if state not in (S.DEGRADED, S.RECONCILING):
            active.resume_state = state
            self._set(active, S.DEGRADED, ",".join(decision.reasons))
            self.repo.merge_context(active.id, resume_state=state.value)
            errors = active.last_obs.errors if active.last_obs else {}
            detail = "; ".join(f"{role}: {error}" for role, error in errors.items())
            # One critical alert per episode: a repeat within DISCONNECT_REALERT is recorded as a warning (audit H5).
            now = self.clock.now()
            repeat = active.disconnect_alerted_at is not None and now - active.disconnect_alerted_at < DISCONNECT_REALERT
            active.disconnects = active.disconnects + 1 if repeat else 1
            if not repeat:
                active.disconnect_alerted_at = now
            await self.notifier.alert("venue_disconnect", f"degraded: {', '.join(decision.reasons)}"
                                      + (f" | {detail}" if detail else "")
                                      + (f" (again: {active.disconnects} times within "
                                         f"{DISCONNECT_REALERT.total_seconds() / 60:.0f} min)" if repeat else ""),
                                      severity="warning" if repeat else "critical", trade_id=active.id)

    async def _settle_unknown_orders(self, active: ActiveTrade) -> None:
        """While a venue cannot be read: resolve orders whose outcome is unknown, change nothing else."""
        try:
            await active.executor.resolve_pending(cancel_open=True)
        except ExchangeError:
            pass

    async def _resume_from_degraded(self, active: ActiveTrade, state: TradeState) -> None:
        if state in (S.DEGRADED, S.ERROR):
            self._set(active, S.RECONCILING, "reconciling before resuming")
        if not await self.reconcile(active):
            return
        target = active.resume_state or S.HEDGED_OPEN
        if target not in EXPOSED or target in (S.DEGRADED, S.RECONCILING):
            target = S.HEDGED_OPEN
        self._set(active, target, "reconciled: venues and database agree")
        await self.notifier.alert("entry_resumed", f"resumed in {target.value}", trade_id=active.id)

    async def reconcile(self, active: ActiveTrade) -> bool:
        """Query the venues, adopt their state as truth and resolve ambiguous orders (sections 53, 55)."""
        try:
            if not await active.executor.resolve_pending(cancel_open=True):
                return False
            for leg in active.legs:  # prove both venues are readable before trusting anything
                await leg.venue.get_account_equity()
                await leg.venue.get_position(leg.meta.symbol)
                await leg.venue.get_open_orders(leg.meta.symbol)
            await self._sync_orders(active)
        except ExchangeError:
            return False
        return True

    # ==== recovery (section 55) ==================================================================
    async def recover(self) -> list[str]:
        """Rebuild unfinished trades after a restart. Returns ids that need a human.

        A trade resumes only once the venues prove it consistent (section 55). A venue that merely cannot be read right
        now is not an inconsistency: the trade is rebuilt a little later, or runs DEGRADED and reconciles every cycle,
        like any outage in mid-run. A human is needed when a trade cannot be rebuilt at all (no adapter or credentials,
        an unexpected error), when it was already left in MANUAL_INTERVENTION_REQUIRED, or when it is a live trade and
        the bot is not running live, so nothing manages its real positions.
        """
        needs_human: list[str] = []
        blocking: list[str] = []
        for row in self.repo.unfinished_trades():
            outcome = await self._recover_trade(row)
            if outcome == _MANUAL:
                self.recovery_issues[row.id] = "manual intervention required"
                needs_human.append(row.id)
                blocking.append(row.id)
            elif outcome == _UNMANAGED:
                self.recovery_issues[row.id] = f"unmanaged {row.run_mode} trade"
                needs_human.append(row.id)
        if blocking:
            self.repo.set_kv("block_new_trades", {"reason": f"manual intervention needed for {', '.join(blocking)}"})
        return needs_human

    async def _recover_trade(self, row) -> str:
        state = TradeState(row.state)
        if state not in EXPOSED:
            self.repo.set_state(row.id, S.REJECTED, "process restarted before any order was sent")
            return _SKIPPED
        if row.run_mode != self.params.run_mode:
            return await self._other_mode_trade(row)
        if state is S.MANUAL_INTERVENTION_REQUIRED:
            return _MANUAL
        return await self._rebuild_trade(row, state)

    async def _other_mode_trade(self, row) -> str:
        """A trade opened in another run mode is never rebuilt with this mode's legs.

        A live trade rebuilt with simulated legs would "close" at $0 while its real positions stay open; a paper trial
        rebuilt as live would reach for real venues it never touched.
        """
        mode = self.params.run_mode
        if row.run_mode == "paper":  # it exists only in the simulation: untouched, it resumes in paper mode
            await self.notifier.alert(
                "recovery", f"paper trade {row.id} ({row.state}) left untouched: the bot runs in {mode} mode; it "
                            "resumes when the bot runs in paper mode", trade_id=row.id)
            return _SKIPPED
        await self.notifier.alert(
            "manual_intervention_required",
            f"{row.run_mode} trade {row.id} ({row.long_venue} / {row.short_venue}, {row.state}) may hold REAL "
            f"positions, but the bot runs in {mode} mode: nothing is managing or closing them. Start the bot in "
            f"{row.run_mode} mode, or close them by hand", severity="critical", trade_id=row.id)
        return _UNMANAGED

    async def _rebuild_trade(self, row, state: TradeState, *, startup: bool = True) -> str:
        self.recovering.add(row.id)
        try:
            legs = await self._rebuild_legs(row, retry=startup)
            active = self._restore_active(row, state, legs)
            self.active[row.id] = active
            self.recovery_pending.pop(row.id, None)
            # venue truth beats the database: adopt it, then require a consistent, safe position
            if await self.reconcile(active):
                await self.notifier.alert("recovery", f"trade {row.id} restored in {state.value}", trade_id=row.id)
            else:
                await self._recover_degraded(active, state)
            return _RECOVERED
        except UnsupportedVenue as exc:  # no adapter or no credentials: waiting will not help
            return await self._recovery_failed(row, exc)
        except ExchangeError as exc:  # a venue did not answer: not an inconsistency, try again soon
            if row.id not in self.recovery_pending:
                await self.notifier.alert(
                    "venue_disconnect", f"trade {row.id} could not be rebuilt after the restart "
                                        f"({type(exc).__name__}: {exc}); retrying every "
                                        f"{RECOVERY_RETRY_EVERY.total_seconds():.0f} s. It is not managed until then",
                    severity="critical", trade_id=row.id)
            self.recovery_pending[row.id] = f"{type(exc).__name__}: {exc}"[:200]
            return _PENDING
        except Exception as exc:  # noqa: BLE001 - an unexpected error is a bug: a human must look
            return await self._recovery_failed(row, exc)
        finally:
            self.recovering.discard(row.id)

    async def _rebuild_legs(self, row, *, retry: bool) -> tuple[Leg, Leg]:
        """provider.rebuild, tried a few times when a venue does not answer, so one dropped connection at the moment of
        a restart cannot strand a trade. A missing adapter or credential is permanent and raised at once."""
        for pause in ((*RECOVERY_RETRY_PAUSES, None) if retry else (None,)):
            try:
                return await self.provider.rebuild(row, self.params)
            except UnsupportedVenue:
                raise
            except ExchangeError:
                if pause is None:
                    raise
                await self.clock.sleep(pause)
        raise AssertionError("unreachable")

    async def _recovery_failed(self, row, exc: BaseException) -> str:
        log.error("trade %s: recovery failed", row.id, exc_info=exc)
        self.active.pop(row.id, None)
        self.recovery_pending.pop(row.id, None)
        self.recovery_issues[row.id] = f"recovery failed: {type(exc).__name__}"
        self._set_manual(row.id, f"recovery failed: {type(exc).__name__}: {exc}")
        await self.notifier.alert("manual_intervention_required",
                                  f"recovery could not establish state: {type(exc).__name__}: {exc}"[:300],
                                  severity="critical", trade_id=row.id)
        return _MANUAL

    async def _recover_degraded(self, active: ActiveTrade, state: TradeState) -> None:
        """Rebuilt, but a venue could not be read: run DEGRADED. That state sends no orders, reconciles every cycle and
        resumes only when the venues and the database agree (section 55's "resume only if consistent")."""
        if state not in (S.DEGRADED, S.RECONCILING, S.ERROR):
            active.resume_state = state
            self._set(active, S.DEGRADED, "restart: venue state could not be read yet")
            self.repo.merge_context(active.id, resume_state=state.value)
        await self.notifier.alert(
            "venue_disconnect", f"trade {active.id} restored in {state.value}, but a venue could not be read: no orders "
                                "until it reconciles (retried every cycle)", severity="critical", trade_id=active.id)

    async def _retry_pending_recovery(self) -> None:
        """Trades that could not be rebuilt at start-up are tried again every RECOVERY_RETRY_EVERY."""
        now = self.clock.now()
        if not self.recovery_pending or (self._recovery_retry_at is not None and now < self._recovery_retry_at):
            return
        self._recovery_retry_at = now + RECOVERY_RETRY_EVERY
        blocking: list[str] = []
        for trade_id in list(self.recovery_pending):
            try:
                row = self.repo.get_trade(trade_id)
                if await self._rebuild_trade(row, TradeState(row.state), startup=False) == _MANUAL:
                    blocking.append(trade_id)
            except Exception:  # noqa: BLE001 - a trade that is not rebuilt yet must never fail the engine cycle
                log.exception("retrying the recovery of trade %s failed", trade_id)
        if blocking:
            self.repo.set_kv("block_new_trades", {"reason": f"manual intervention needed for {', '.join(blocking)}"})

    def _restore_active(self, row, state: TradeState, legs: tuple[Leg, Leg]) -> ActiveTrade:
        """The in-memory trade, rebuilt from its database record (no venue is called here)."""
        plan_ctx = (row.context or {}).get("entry_plan", {})
        p = self.params
        pending = dict((row.context or {}).get("unresolved_orders") or {})
        orders = self.repo.orders_for(row.id)
        for order in orders:
            if order.status in (OrderStatus.NEW.value, OrderStatus.PARTIALLY_FILLED.value, OrderStatus.UNKNOWN.value):
                pending[order.client_order_id] = order.leg
        for saved in self.repo.all_slices(row.id):
            for role in ("long", "short"):
                detail = (saved.detail or {}).get(role, {})
                if detail.get("status") == "UNRESOLVED" and detail.get("cid"):
                    pending[detail["cid"]] = role
        used = [int(m.group(1)) for cid in [*(o.client_order_id for o in orders), *pending]
                if (m := re.search(r"-h(\d+)-", cid))]
        sequence = max([int((row.context or {}).get("heal_sequence", 0)), *used])
        executor = self._executor(row.id, legs[0], legs[1], heal_seq=sequence)
        executor.pending_orders.update(pending)
        child = D(str(plan_ctx.get("child", p.twap_max_child_notional_usd)))
        slices = int(plan_ctx.get("slices", 1))
        interval = timedelta(seconds=float(plan_ctx.get("interval_s", 60)))
        slice_qty = tuple(D(q) for q in plan_ctx.get("slice_qty") or ()) or None
        plan = TwapPlan(child * slices, child, slices, interval, as_utc(row.opened_at), slice_qty)
        zd_stats = ((row.context or {}).get("zero_delta") or {}).get("stats") or {}
        median_edge_pct = zd_stats.get("median")
        active = ActiveTrade(row.id, row.asset, executor, as_utc(row.opened_at), plan, EdgeDecayMonitor(p),
                             row.baseline_long_equity, row.baseline_short_equity, state=state,
                             median_net_funding_per_hour_7d=(D(str(median_edge_pct)) / 100
                                                             if median_edge_pct is not None else None),
                              max_delta_usd=row.max_delta_imbalance_usd)
        active.unresolved = executor.pending_orders
        active.entry_delay = timedelta(seconds=float((row.context or {}).get("entry_delay_s", 0)))
        active.asset_class = (row.context or {}).get("asset_class")
        active.shadow = bool((row.context or {}).get("shadow"))
        active.manual = bool((row.context or {}).get("manual"))
        # Trades saved before live manual entry existed are paper batches: their recovery only ever unwinds.
        active.manual_live = active.manual and (row.context or {}).get("manual_mode") == "live"
        pair_data = (row.context or {}).get("zero_delta")
        active.pair = PairAnalytics.model_validate(pair_data) if pair_data else None
        self._restore_economics(active, row.context or {})
        # Trades saved before 2026-11-16 carry only `edge_below_since`: their window starts afresh after the restart.
        active.monitor.restore((row.context or {}).get("edge_window"))
        for role, item in ((row.context or {}).get("pending_funding") or {}).items():
            if isinstance(item, (list, tuple)) and len(item) == 2:
                active.pending_funding[role] = (as_utc(datetime.fromisoformat(item[0])), D(str(item[1])))
        self._load_ledgers(active)
        # entry progress = slices whose orders exist; exit progress restarts safely (reduce-only)
        done = self.repo.slices(row.id, "entry")
        active.entry_done = len(done)
        active.synced = {o.client_order_id for o in orders}
        # What is already saved counts as synced: the first sync after a restart must not rewrite unchanged orders
        # (audit 2026-11-13, M1: every order of a restored trade showed the restart as its fill time).
        for o in orders:
            try:
                active.order_versions[o.client_order_id] = (OrderStatus(o.status), o.filled_quantity,
                                                            o.average_fill_price, o.fee_usd, bool(o.reduce_only))
            except ValueError:
                pass
        ctx_exit = (row.context or {}).get("exit")
        if ctx_exit:
            active.exit_mode, active.exit_reason = ctx_exit["mode"], ctx_exit["reason"]
            active.exit_generation = int(ctx_exit.get("generation", 1))
            now = datetime.fromisoformat(ctx_exit["start"]) if ctx_exit.get("start") else self.clock.now()
            n = int(ctx_exit["slices"])
            active.exit_plan = TwapPlan(D(str(ctx_exit["child"])) * n, D(str(ctx_exit["child"])), n,
                                        timedelta(seconds=float(ctx_exit.get("interval_s",
                                            2 if active.exit_mode == "emergency" else 60))), now,
                                        end_at=datetime.fromisoformat(ctx_exit["end_at"]) if ctx_exit.get("end_at") else None)
            active.exit_done = int((row.context or {}).get("exit_progress", len(self.repo.slices(row.id, "exit"))))
            active.cleanup_sequence = int((row.context or {}).get("exit_cleanup_sequence", 0))
            active.exit_wait = dict((row.context or {}).get("exit_wait") or {})
        if state in (S.DEGRADED, S.RECONCILING, S.ERROR):
            rs = (row.context or {}).get("resume_state")
            active.resume_state = TradeState(rs) if rs else S.HEDGED_OPEN
        exit_states = (S.CONTROLLED_EXIT, S.EMERGENCY_EXIT, S.EXITING, S.EXIT_PENDING)
        if (state in exit_states or active.resume_state in exit_states) and active.exit_plan is None:
            raise ValueError("persisted exit has no schedule; manual reconciliation required")
        return active

    def _restore_economics(self, active: ActiveTrade, context: dict) -> None:
        metrics = (context.get("decision") or {}).get("metrics") or {}
        for role in ("long", "short"):
            fee = metrics.get(role + "_taker_fee")
            if fee is not None:
                active.fee_fractions[role] = D(str(fee))
        if metrics.get("forecast_exit_start"):
            active.forecast_exit_start = as_utc(datetime.fromisoformat(metrics["forecast_exit_start"]))
        elif active.pair is not None:
            horizon = supported_horizon_hours(
                active.pair.stats, self.params.expected_hold_hours, self.params.max_hold_hours,
                estimator=self.params.horizon_estimator,
                bridge_max_gap_hours=self.params.horizon_bridge_max_gap_hours,
            )
            if horizon is not None:
                active.forecast_exit_start = active.opened_at + timedelta(seconds=float(horizon * 3600))

    def estimated_close_costs(self, active: ActiveTrade) -> dict:
        """Immediate executable close ESTIMATE, no network/order calls and no change to booked P&L.

        Display only. It uses the books of the latest check (last_books also keeps a venue's book from before a missed
        check), so it is shown exactly when live_valuation says "live" and the fees and depth are known."""
        fees, friction = D(0), D(0)
        current = active.last_obs.marks if active.last_obs else {}
        for role in ("long", "short"):
            signed = sum(((D(1) if o.side == "BUY" else D(-1)) * o.quantity
                          for o in active.ledger if o.leg == role), D(0))
            if signed == 0:
                continue
            book, rate = active.last_books.get(role), active.fee_fractions.get(role)
            if (book is None or role not in current or rate is None or not rate.is_finite() or rate < 0
                    or book.age_ms(self.clock.now()) > CURRENT_PRICE_MAX_AGE.total_seconds() * 1000):
                return {"status": "unavailable", "total": None, "fees": None, "friction": None}
            side = Side.SELL if signed > 0 else Side.BUY
            price = vwap_for_quantity(book, side, abs(signed))
            if price is None:
                return {"status": "unavailable", "total": None, "fees": None, "friction": None}
            mid = (book.best_bid + book.best_ask) / 2
            fees += abs(signed) * price * rate
            friction += abs(signed) * max(D(0), mid - price if signed > 0 else price - mid)
        return {"status": "estimate", "total": fees + friction, "fees": fees, "friction": friction}

    def _load_ledgers(self, active: ActiveTrade) -> None:
        from app.persistence.models import Fill
        with self.repo.session() as s:
            refs = {f.client_order_id: f.reference_price for f in s.query(Fill).filter(Fill.trade_id == active.id)}
        for o in self.repo.orders_for(active.id):
            if o.filled_quantity > 0 and o.average_fill_price:
                active.ledger_index[o.client_order_id] = len(active.ledger)
                active.ledger.append(OrderRecord(o.leg, o.side, o.filled_quantity, o.average_fill_price, o.fee_usd,
                                                 refs.get(o.client_order_id)))
        roles = {leg.venue.name: leg.role for leg in active.legs}
        payments = self.repo.funding_payments(active.id)
        active.funding_ledger = [FundingRecord(roles.get(f.venue, "long"), f.expected_payment, f.actual_payment)
                                  for f in payments]
        context = self.repo.get_trade(active.id).context or {}
        saved_refs = context.get("live_funding_refs", {})
        active.funding_refs = {role: set(refs) for role, refs in saved_refs.items()}
        linked = {payment_id for refs in context.get("live_funding_payment_ids", {}).values()
                  for payment_id in refs.values()}
        for payment in payments:
            role = roles.get(payment.venue)
            if role and payment.id not in linked and payment.actual_payment is not None:
                active.legacy_funding.setdefault(role, []).append(
                    (as_utc(payment.timestamp), payment.actual_payment, payment.id))
        for f in payments:  # a restart must not pay a settlement that was already paid before it
            role, at = roles.get(f.venue), as_utc(f.timestamp)
            if role and (role not in active.last_settled or at > active.last_settled[role]):
                active.last_settled[role] = at

    def _set_manual(self, trade_id: str, reason: str) -> None:
        try:
            self.repo.set_state(trade_id, S.MANUAL_INTERVENTION_REQUIRED, reason)
        except Exception:  # noqa: BLE001 - already terminal or invalid: leave the record as it is
            pass

    # ==== driving the engine =====================================================================
    async def run_once(self) -> dict[str, RiskDecision | None]:
        """Step every active trade at the same time.

        Live 2026-10-02: trades were stepped one after another, so each Binance timeout on one trade froze the risk
        checks of an unrelated Gate/MEXC trade for 36-49 s (normal cycle 7.6 s). Every trade has its own legs, paper
        accounts and executor, step() never raises, and the venue adapters underneath are httpx clients that are safe
        to share between concurrent requests.
        """
        # Deterministic one-shot driver for tools/tests. The service runner uses independent per-trade
        # loops, so one slow request cannot delay the next risk check on unrelated trades.
        await self._retry_pending_recovery()
        items = list(self.active.items())
        results = await asyncio.gather(*(self.step(t) for _, t in items))
        return {tid: result for (tid, _), result in zip(items, results, strict=True)}

    def recommended_delay(self) -> float:
        """Seconds until the next cycle: fast during an emergency exit, slower while just holding."""
        delay = 15.0
        for t in self.active.values():
            state = self.state_of(t)
            if t.exit_mode == "emergency" and state is S.EXITING:
                return 1.0
            if (t.exit_mode == "manual" and state is S.EXITING) or (t.manual_live and state is S.ENTERING):
                delay = min(delay, 2.0)  # the operator asked for it now
            elif state in (S.EXITING, S.ENTERING, S.DEGRADED, S.RECONCILING):
                delay = min(delay, 5.0)
        return delay

    def summary(self) -> list[dict[str, Any]]:
        out = []
        for t in list(self.active.values()):
            o = t.last_obs
            out.append({"id": t.id, "asset": t.asset, "state": self.state_of(t).value, "exit_mode": t.exit_mode,
                        "entry_slices": f"{t.entry_done}/{t.entry_plan.slices}",
                        "net_delta_usd": None if not o or not o.delta else _plain(o.delta.net_usd),
                        "long_equity": None if not o or o.long_equity is None else _plain(o.long_equity),
                        "short_equity": None if not o or o.short_equity is None else _plain(o.short_equity)})
        return out
