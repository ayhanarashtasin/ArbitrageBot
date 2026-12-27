"""Scanner: the plan, end to end (identify -> select -> simulate -> verify and paper-trade -> watch).

IDENTIFY  every coin Zero Delta lists: all possible pairs with their 1-week funding (>= 7 complete days, > $5M volume).
          14 days of hourly history are kept: the trailing 7 rank the pairs, the 7 before them test the selection rule.
SELECT    highlight the best pairs for display and replay (one per coin by default), ranked by the configured 7-day
          mean or median edge, with the exchange of each leg.
SIMULATE  each pick is replayed through the bot's own rules (6 h TWAP, $100 slices, fees, 4x accounts, the 30 % and 10 %
          equity exits, the normal exit). The same selection is also run as it would have been a week ago and replayed
          on the following week (walk-forward): the honest test of whether picking this way makes money.
VERIFY    check eligible tradable candidates from the validated shortlist in rank order, including alternatives for
          the same coin. All direct-venue and admission checks still apply; at most one trade can open per coin.
WATCH     re-check waiting candidates on the watch cadence until a trade opens for their coin or a new sweep replaces
          them.

A Zero Delta failure stops NEW opportunity generation and raises an alert; it never touches open trades,
which the engine manages from the venues alone (sections 6, 38).
"""

import asyncio
import logging
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from app.core.clock import Clock
from app.core.config import ZeroDeltaSettings
from app.core.trading_config import ResolvedParams, paper_fee_fractions
from app.domain.market import FundingInfo, InstrumentMeta, OrderBook
from app.exchanges.base import ExchangeAdapter, ExchangeError
from app.exchanges.registry import binding_for, is_excluded
from app.execution.engine import STALE_BOOK_RETRY_SECONDS, ActiveTrade, TradeEngine
from app.execution.instant_entry import plan_instant_entry
from app.execution.venue_provider import UnsupportedVenue
from app.market_data.earnings import CRYPTO, EarningsCalendar, asset_class
from app.market_data.volatility import VolScore, candles_needed, low_vol_score
from app.notifications.notifier import Notifier
from app.persistence.evidence import compact as compact_evidence, sample_counts as evidence_sample_counts
from app.persistence.repository import DB_OUTAGE_ERRORS, Repository, selection_key
from app.providers.zerodelta import ZeroDeltaAuthError, ZeroDeltaError, ZeroDeltaProvider, ZeroDeltaRateLimitError
from app.providers.zerodelta.models import AssetAnalysis
from app.providers.zerodelta.provider import MAX_HOURLY_DAYS
from app.providers.zerodelta.venues import VenueAllowlist
from app.strategy.instruments import parse_market_identifier
from app.strategy.pairs import PairAnalytics, generate_pairs
from app.strategy.selection import Pick, rank, select, why_not_tradable, screen_summary
from app.providers.zerodelta.exceptions import ZeroDeltaAccessError
from app.strategy.simulation import Bar, SimRules, simulate_pair
from app.strategy.verification import Decision, LegData, Outcome, evaluate_entry

log = logging.getLogger(__name__)
D = Decimal
BPS = D(10_000)
WEEK = timedelta(days=7)
HISTORY_KEEP_DAYS = MAX_HOURLY_DAYS  # 14: the chart's whole hourly window
KEEP_TOP_PER_ASSET = 15  # candidate pairs kept per coin after a sweep: bounds memory across ~450 coins
KEEP_TRADABLE_PER_ASSET = 5  # plus the best tradable ones, which may rank lower than the top 15
MARKET_DISPLAY_LIMIT = 60  # top by 7-day average, independent of the entry ranking metric
# The only entry checks that stop a MANUAL trade (project.md section 84): without them the result would not be a
# working hedge of one coin (different underlyings, unequal or unfillable legs, below a venue's minimum) or would be
# priced from stale books. Every other failed check (profit, funding, spread, volatility, history, Zero Delta
# agreement, earnings, liquidity limits) is the operator's call: it is reported and saved, never enforced.
MANUAL_SAFETY_CHECKS = frozenset({
    "long_tradable", "short_tradable", "long_linear_perpetual", "short_linear_perpetual",
    "long_child_meets_min_notional", "short_child_meets_min_notional", "long_book_fresh", "short_book_fresh",
    "legs_track_same_underlying", "long_book_depth_sufficient", "short_book_depth_sufficient",
    "legs_can_be_sized_equally", "instant_entry_depth",
})
MAX_CONSECUTIVE_ERRORS = 5  # this many Zero Delta errors in a row abort the sweep as an outage
HOURLY_BARS = HISTORY_KEEP_DAYS * 24 + 4  # hourly candles fetched per picked coin for the simulation
# Zero Delta venues that list stocks and other TradFi contracts: a coin on one of them is checked for earnings
# unless a venue with a finer label (Binance underlyingType) says otherwise.
TRADFI_VENUE_HINTS = frozenset({"Trade.xyz", "Ondo Perps", "Ligher on RH"})
# Where hourly prices of a coin are read when neither leg of the pair has an adapter (the underlying is the same).
PRICE_SOURCES = ("Binance USDT", "Bybit USDT", "Hyperliquid", "OKX", "Gate", "MEXC USDT", "BloFin USDT", "Bitget")


# A pair that fails a check which cannot change within hours is set aside instead of being watched.
# Live 2026-10-02: ONE (Binance and OKX list two different coins under that ticker, prices 7 % apart) was the top
# tradable pick of every sweep for days and failed legs_track_same_underlying every time, wasting one of three slots.
PERMANENT_CHECKS = frozenset({"legs_track_same_underlying"})
PARK_FOR = timedelta(hours=24)
# A pick whose Zero Delta funding disagrees with its venues in this many sweeps IN A ROW is set aside as well.
# Audit 2026-11-13 (M7): BTW, IRYS and IOST were re-selected and re-verified for days (50-67 mismatch warnings each).
# Counted per sweep, not per one-minute watch check: Zero Delta's data only changes once a sweep.
MISMATCH_SWEEPS_TO_PARK = 3


def scan_stale_seconds(params: ResolvedParams) -> float:
    """A sweep reports once per cycle (several minutes of sweeping plus the pause): two cycles and a margin. Sweep
    health older than this is stale, and a venue-pair entry this old no longer describes a pair the bot uses."""
    return 2 * params.scan_interval_seconds + 1800.0


def _failure_text(exc: BaseException) -> str:
    """What failed, in words. A TaskGroup wraps the real error in an ExceptionGroup whose own text is only
    "unhandled errors in a TaskGroup (1 sub-exception)" (live 2026-10-03: the outage alert hid a database timeout).

    Provider errors are already scrubbed of connection strings and credentials; any other error gives its type only.
    """
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return str(exc) if isinstance(exc, ZeroDeltaError) else type(exc).__name__


async def _read_together(*reads):
    """One route at a time: cancel and join its companion read when a leg fails."""
    tasks = [asyncio.create_task(read) for read in reads]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


@dataclass
class ScanReport:
    asset: str
    zero_delta_ok: bool = True
    pairs_found: int = 0
    executable_pairs: int = 0
    verified: int = 0
    opened: list[str] = field(default_factory=list)
    shadow_opened: list[str] = field(default_factory=list)
    outcomes: dict[str, int] = field(default_factory=dict)
    note: str = ""
    scanned_at: str | None = None  # ISO time of this scan
    zero_delta_eligible_markets: int = 0
    total_markets: int = 0
    top_pairs: list[dict] = field(default_factory=list)  # best pairs by 7-day mean edge
    market_validation: list[dict] = field(default_factory=list)
    market_routes: dict[tuple, "_MarketRoute"] = field(default_factory=dict, repr=False)


@dataclass
class _Kept:
    """What a sweep remembers about one coin: only the histories of its candidate pairs' venues."""

    asset: str
    histories: dict
    newest: datetime | None = None  # last hourly point: the selection week is (newest - 7 d, newest]
    tradfi_hint: bool = False  # listed on a Zero Delta venue that carries stocks
    received_at: datetime | None = None
    source_time: datetime | None = None


@dataclass(frozen=True)
class _MarketRoute:
    pair: PairAnalytics
    provider_time: datetime
    histories: dict
    asset_class: str = CRYPTO


class ManualEntryRejected(RuntimeError):
    def __init__(self, message: str, *, checks: list[str] | None = None):
        super().__init__(message)
        self.checks = checks or []


class Scanner:
    def __init__(self, *, params: ResolvedParams, zd_settings: ZeroDeltaSettings, zd: ZeroDeltaProvider | None,
                 source_for_venue: Callable[[str], ExchangeAdapter | None], repo: Repository, engine: TradeEngine,
                 notifier: Notifier, clock: Clock, health=None, earnings: EarningsCalendar | None = None,
                 execution_venue: Callable[[str], bool] | None = None,
                 excluded_venues: frozenset[str] = frozenset()):
        self.params, self.zd_settings, self.zd = params, zd_settings, zd
        # Market data: allowlisted venues with a public adapter, except EXCLUDE_VENUES. Others are never selected,
        # verified or read for prices; trades already open on it stay with the engine, which has its own lookup.
        self.excluded_venues = excluded_venues
        self._venue_allowed = VenueAllowlist(zd_settings.allowed_venues)
        self._source_for = lambda venue: (
            source_for_venue(venue) if self._venue_allowed(venue) and not is_excluded(venue, excluded_venues) else None)
        # Live mode: only venues with credentials that passed their readiness check can be TRADED. None = paper mode,
        # where every venue with an adapter can be traded on paper.
        self.execution_venue = execution_venue
        self.repo, self.engine, self.notifier, self.clock = repo, engine, notifier, clock
        self.health = health
        self.earnings = earnings
        self._zd_alerted: str | None = None  # avoid repeating the same outage alert every scan
        self.last_report: dict[str, ScanReport] = {}
        self.last_selection: dict = {}
        self.last_top_pairs: list[dict] = []  # best pairs across every coin, for display
        self.last_market_at: str | None = None
        self.last_market_partial = False
        self._market_routes: dict[str, _MarketRoute] = {}  # exact routes from the published Market table only
        self._manual_entry_lock = asyncio.Lock()  # don't pile manual venue checks on top of each other
        self.sweep: dict = {}  # totals of the latest sweep
        self.progress: dict = {"running": False, "done": 0, "total": 0}
        self._known_assets: list[str] = []
        self.watch: list[Pick] = []  # tradable candidates still waiting to enter
        self._watch_seen: dict[tuple, tuple] = {}  # pair key -> (outcome, reasons) last recorded
        self._entry_status: dict[tuple, dict] = {}  # includes alternatives that may become dashboard picks
        self._entry_routes: dict[tuple, dict] = {}  # compact rows for the current sweep, not replay data
        self._entry_checks: dict[tuple, dict] = {}  # latest check even when its audit outcome is unchanged
        self._entry_at: str | None = None
        self._found: dict = {}
        self._earnings_block: dict[str, str] = {}
        self._asset_class: dict[str, str] = {}
        self._bars: dict[str, dict[datetime, Bar]] = {}
        self._selected_keys: set[tuple] = set()
        self._parked: dict[tuple, tuple[datetime, str]] = {}  # pair key -> (set aside until, failed checks)
        self._mismatch_sweeps: dict[tuple, int] = {}  # pair key -> sweeps in a row whose verification was a mismatch
        self._recorded_this_sweep: set[tuple] = set()  # (kind, asset, long, short) already saved by this sweep
        self._evidence_saved_this_sweep: set[tuple] = set()  # (asset, long, short) whose evidence is saved
        self._enter_lock = asyncio.Lock()  # publish a shortlist and admit trades without racing the watch
        self.discovery: dict = {}
        self._db_markets: dict[str, set[str]] = {}
        self._db_symbols: dict[str, dict[str, str]] = {}
        self._db_candidate_markets: dict[str, set[str]] = {}  # excludes markets loaded only for frozen-pick assessment
        self._excluded_assets: set[str] = set()
        self._funding_estimates: dict[tuple[str, str], deque] = {}
        # Set when the bot is shutting down. A sweep then fetches no more coins and opens no trade: a sweep takes
        # minutes, and shutdown must not wait for one that nobody will read.
        self.stopping = False

    @property
    def database_source(self) -> bool:
        return self.zd_settings.source == "postgres"

    # ---- Zero Delta ---------------------------------------------------------------------------
    async def _analysis(self, asset: str) -> tuple[AssetAnalysis | None, str | None, str]:
        """(analysis, failure reason, detail). Reasons: no_zd, auth, rate_limit, error, stale."""
        if self.zd is None:
            return None, "no_zd", "Zero Delta is not configured"
        try:
            kwargs = {"exchanges": sorted(self._db_markets.get(asset, set())),
                      "symbols": self._db_symbols.get(asset)} if self.database_source else {}
            if not self.database_source and self.zd_settings.allowed_venues:
                extra = sorted({venue for saved in getattr(self, "_due_selections", []) if saved.asset == asset
                                for venue in (saved.long_venue, saved.short_venue) if not self._venue_allowed(venue)})
                if extra:
                    kwargs = {"exchanges": extra}  # audit old picks without widening new-candidate selection
            analysis = await self.zd.fetch_asset(asset, keep_days=HISTORY_KEEP_DAYS, **kwargs)
        except ZeroDeltaAccessError as exc:
            return None, "access", str(exc)
        except ZeroDeltaAuthError as exc:
            return None, "auth", str(exc)
        except ZeroDeltaRateLimitError as exc:
            return None, "rate_limit", str(exc)
        except ZeroDeltaError as exc:
            return None, "error", f"{asset}: {type(exc).__name__}: {exc}"
        lag_limit = timedelta(hours=float(self.params.zero_delta_history_max_lag_hours))
        newest = self._newest(analysis)
        if self.database_source:
            # Each market and pair already requires coverage through analysis_end. Retain their precise reasons,
            # including missing tails and query timeouts, rather than throwing away the whole asset analysis.
            return analysis, None, ""
        if newest is None or self.clock.now() - newest > lag_limit:
            return None, "stale", f"{asset}: newest history point is {newest}"
        return analysis, None, ""

    @staticmethod
    def _newest(analysis: AssetAnalysis) -> datetime | None:
        return max((m.coverage.last_timestamp for m in analysis.markets if m.coverage and m.coverage.last_timestamp),
                   default=None)

    async def _zd_failure(self, kind: str, message: str) -> None:
        self.watch = []
        self._clear_entry_candidates()
        self._market_routes.clear()
        self.repo.add_provider_event(kind.upper(), message)
        if self.health:
            self.health.mark("zero_delta", False, kind, stale_after=scan_stale_seconds(self.params))
        if self._zd_alerted != kind:  # one alert per distinct failure until it recovers
            self._zd_alerted = kind
            await self.notifier.alert(kind, message + " | new opportunities stopped; open trades keep running",
                                      severity="critical")

    def _persist_discovery(self, analysis: AssetAnalysis, pairs: list[PairAnalytics]) -> None:
        now = self.clock.now()
        from app.persistence import models as m
        rows: list[tuple[type, dict]] = []
        for mk in analysis.markets:
            s = mk.snapshot
            rows.append((m.ZeroDeltaMarket, {
                "asset": analysis.asset, "venue_name": s.venue_name, "venue_type": s.venue_type.value,
                "market_identifier": s.market_identifier, "funding_rate_raw": s.funding_rate_raw,
                "funding_interval_hours": s.funding_interval_hours,
                "normalized_funding_rate_per_hour": s.normalized_funding_rate_per_hour,
                "avg_24h_volume_usd": s.avg_24h_volume_usd, "eligible": mk.eligible, "reasons": list(mk.reasons),
                "received_at": analysis.received_at}))
            if mk.coverage is not None:
                rows.append((m.ZeroDeltaHistory, {
                    "asset": analysis.asset, "venue_name": s.venue_name,
                    "coverage": mk.coverage.model_dump(mode="json"), "status": mk.coverage.status,
                    "recorded_at": now}))
        self.repo.record_many(rows)  # one transaction per coin, not one per row

    # ---- direct verification ------------------------------------------------------------------
    def _leg_fee(self, adapter: ExchangeAdapter) -> tuple[Decimal, Decimal, bool]:
        taker, maker = paper_fee_fractions(adapter.name)
        return taker, maker, False  # an assumption: the account's own fee tier needs a signed call (live mode)

    async def _prepare(self, adapter: ExchangeAdapter, leg) -> tuple[InstrumentMeta, list]:
        """Symbol and the slow, retry-prone 1-minute candles."""
        inst = parse_market_identifier(leg.market_identifier)
        if inst is None:
            raise UnsupportedVenue(f"unrecognised market identifier {leg.market_identifier!r}")
        meta: InstrumentMeta = await adapter.resolve_symbol(inst.base, inst.quote, inst.settle)
        return meta, await adapter.get_closed_candles(meta.symbol, "1m", candles_needed(self.params))

    async def _reference_data(self, adapter: ExchangeAdapter, meta: InstrumentMeta
                              ) -> tuple[Decimal, Decimal | None, bool, tuple[tuple[datetime, Decimal], ...]]:
        """Fees and settlement history may be slow. Finish them on BOTH legs before capturing execution data."""
        fee, maker_fee, verified = self._leg_fee(adapter)
        try:
            schedule = await adapter.get_fee_schedule(meta.symbol)
            fee, maker_fee, verified = schedule.taker_fraction, schedule.maker_fraction, schedule.verified
        except ExchangeError:
            pass  # public data only: keep the labelled assumption
        live_fees = getattr(self.engine.provider, "fee_schedule", None)
        if live_fees is not None:  # live mode: the account's real tier, read through its signed client
            schedule = await live_fees(adapter.name, meta)
            if schedule is not None and schedule.verified:
                fee, maker_fee, verified = schedule.taker_fraction, schedule.maker_fraction, True
        history = []
        try:  # the venue's last SETTLED rate: what Zero Delta shows, for the cross-check
            history = await adapter.get_funding_history(meta.symbol, 3)
        except (ExchangeError, ValueError) as exc:
            log.info("no settled funding for %s on %s: %s", meta.symbol, adapter.name, exc)
        return fee, maker_fee, verified, tuple(history)

    def _snapshot(self, adapter: ExchangeAdapter, meta: InstrumentMeta, funding: FundingInfo, book: OrderBook,
                  reference: tuple[Decimal, Decimal | None, bool, tuple[tuple[datetime, Decimal], ...]]) -> LegData:
        fee, maker_fee, verified, history = reference
        key = (adapter.name, meta.symbol)
        estimates = self._funding_estimates.setdefault(key, deque(maxlen=512))
        estimates.append(funding)
        while len(self._funding_estimates) > 64:
            self._funding_estimates.pop(next(iter(self._funding_estimates)))
        settled = history[-1][1] / funding.interval_hours if history and funding.interval_hours else None
        return LegData(meta=meta, funding=funding, book=book, taker_fee=fee, maker_fee=maker_fee,
                       fee_verified=verified, settled_rate_per_hour=settled, settled_history=history,
                       predicted_history=tuple(estimates))

    async def _verification_data(self, pair: PairAnalytics, *, fallback_class: str | None = None
                                 ) -> tuple[LegData, LegData, VolScore, str | None] | None:
        long_src, short_src = self._source_for(pair.long_leg.venue_name), self._source_for(pair.short_leg.venue_name)
        if long_src is None or short_src is None:
            return None
        try:
            # Slow data must finish globally, not just on one leg, before funding and execution quotes are captured.
            (long_meta, long_c), (short_meta, short_c) = await _read_together(
                self._prepare(long_src, pair.long_leg), self._prepare(short_src, pair.short_leg))
            long_ref, short_ref = await _read_together(self._reference_data(long_src, long_meta),
                                                       self._reference_data(short_src, short_meta))
            block = self._earnings_block.get(pair.asset)
            if self.earnings is not None:
                cls = asset_class([long_meta.underlying_type, short_meta.underlying_type])
                if cls == CRYPTO:
                    cls = fallback_class or self._asset_class.get(pair.asset, cls)
                block = await self.earnings.blackout(pair.asset, cls)
            lf, sf = await _read_together(long_src.get_funding_info(long_meta.symbol),
                                         short_src.get_funding_info(short_meta.symbol))
            lb, sb = await _read_together(long_src.get_order_book(long_meta.symbol),
                                         short_src.get_order_book(short_meta.symbol))
            vol: VolScore = low_vol_score(long_c, short_c, rv_window=self.params.rv_window_minutes,
                                          basis_window=self.params.basis_vol_window_minutes,
                                          min_observations=self.params.vol_min_observations, now=self.clock.now(),
                                          max_missing=self.params.vol_max_missing_1m_candles)
            limit = self.params.max_market_data_age_ms
            if max(lb.age_ms(self.clock.now()), sb.age_ms(self.clock.now())) > limit:
                # one retry of both books: a cached or quiet snapshot often looks old while the next reply is fresh
                await self.clock.sleep(STALE_BOOK_RETRY_SECONDS)
                lb, sb = await _read_together(long_src.get_order_book(long_meta.symbol),
                                             short_src.get_order_book(short_meta.symbol))
            long_data = self._snapshot(long_src, long_meta, lf, lb, long_ref)
            short_data = self._snapshot(short_src, short_meta, sf, sb, short_ref)
        except (ExchangeError, UnsupportedVenue, ValueError) as exc:  # ValueError: an adapter refused an argument;
            # one pair must never abort the verification of the others (a Bybit candle cap once did exactly that)
            log.warning("verification of %s/%s failed: %s", pair.long_leg.venue_name, pair.short_leg.venue_name, exc)
            if self.health:
                self.health.mark(f"venue:{pair.long_leg.venue_name}/{pair.short_leg.venue_name}", False, str(exc),
                                 expire_after=scan_stale_seconds(self.params), critical=False)
            return None
        if self.health:
            self.health.mark(f"venue:{pair.long_leg.venue_name}/{pair.short_leg.venue_name}", True,
                             "direct venue data fetched successfully", expire_after=scan_stale_seconds(self.params),
                             critical=False)
        return long_data, short_data, vol, block

    async def verify_pair(self, pair: PairAnalytics, zd_age_seconds: float | None = 0.0) -> Decision | None:
        started_at = self.clock.now()
        evidence = await self._verification_data(pair)
        if evidence is None:
            return None
        long_data, short_data, vol, block = evidence
        if zd_age_seconds is not None:
            zd_age_seconds += max(0.0, (self.clock.now() - started_at).total_seconds())
        return evaluate_entry(pair, long_data, short_data, vol, self.params, now=self.clock.now(),
                               zero_delta_age_seconds=zd_age_seconds, earnings_block=block)

    def _require_manual(self, *, paper_only: bool = False) -> None:
        """Manual trades exist in the bot's own mode only: simulated in paper mode, real orders in live mode."""
        live = self.params.run_mode == "live" and self.engine.supports_manual_live
        if not (self.params.run_mode == "paper" and self.engine.supports_manual_paper) and (paper_only or not live):
            raise ManualEntryRejected("Manual entry is available only in paper mode." if paper_only else
                                      "Manual entry needs a paper or live trade engine.")
        if self.stopping:
            raise ManualEntryRejected("The bot is shutting down. Nothing was opened.")

    def _manual_route_current(self, opportunity_id: str, route: _MarketRoute) -> bool:
        """A manual route only has to be still published and tradable in this mode. Its age and the provider's health
        are the strategy's concern; the trade itself uses exchange data read immediately before it."""
        return (not self.stopping and self._market_routes.get(opportunity_id) is route
                and self._tradable(route.pair))

    async def open_route(self, asset: str, long: str, short: str, *, request: dict) -> ActiveTrade:
        """Open exactly the route the operator chose (coin, long venue, short venue) as published in the current
        Market, in the bot's own mode. The Market is republished every sweep, so the route is found again by its
        venues, never by rank."""
        self._require_manual()
        for opportunity_id, route in self._market_routes.items():
            pair = route.pair
            if (pair.asset, pair.long_leg.venue_name, pair.short_leg.venue_name) == (asset, long, short):
                return await self._open_manual_once(opportunity_id, request)
        raise ManualEntryRejected(f"Long {long} / Short {short} is no longer in the current Market. Nothing was opened.")

    async def open_market_paper(self, opportunity_id: str, *, request: dict | None = None) -> ActiveTrade:
        """Market's Open Trade button: revalidate the exact published pair and attempt it now, in paper mode only."""
        self._require_manual(paper_only=True)
        return await self._open_manual_once(opportunity_id, request or {"source": "dashboard"})

    async def _open_manual_once(self, opportunity_id: str, request: dict) -> ActiveTrade:
        if self._manual_entry_lock.locked():
            raise ManualEntryRejected("Another manual entry is being checked. Try again when it finishes.")
        async with self._manual_entry_lock:
            return await self._open_manual(opportunity_id, request)

    async def _open_manual(self, opportunity_id: str, request: dict) -> ActiveTrade:
        """The operator's trade on one published route (project.md section 84). Fresh exchange data is read first;
        only MANUAL_SAFETY_CHECKS can stop it. Paper fills both legs here and now from the quoted books; live sends
        the normal paired $100 slices back to back through the risk loop."""
        route = self._market_routes.get(opportunity_id)
        if route is None:
            raise ManualEntryRejected("This opportunity is no longer in the current Market snapshot. Refresh Market.")
        pair = route.pair
        live = self.params.run_mode == "live"
        nothing = "No orders were sent." if live else "No paper orders were sent."

        def age() -> float:
            return (self.clock.now() - route.provider_time).total_seconds()

        def eligible() -> bool:
            return self._manual_route_current(opportunity_id, route)

        if not eligible():
            raise ManualEntryRejected("One of this route's exchanges is no longer available. Refresh Market.")
        if not self.engine.kill.entries_allowed:
            raise ManualEntryRejected("New entries are paused by the kill switch.")
        if blocked := self.engine.blocked():
            raise ManualEntryRejected(f"New trades are blocked: {blocked}.")
        held = self.engine.conflicting_trade(pair.asset, pair.long_leg.venue_name, pair.short_leg.venue_name,
                                             manual=True)
        if held is not None:  # paper: only this exact route; live: any route of the coin (project.md section 86)
            same = (held.long_venue, held.short_venue) == (pair.long_leg.venue_name, pair.short_leg.venue_name)
            raise ManualEntryRejected(f"{pair.asset} Long {held.long_venue} / Short {held.short_venue} is already open "
                                      f"({held.id}). " + ("" if same else "One live trade per coin. ") + nothing)
        # The operator's own trade: the loss guards and portfolio limits are the automatic strategy's (section 84).

        try:
            async with asyncio.timeout(20):
                evidence = await self._verification_data(pair, fallback_class=route.asset_class)
        except TimeoutError:
            raise ManualEntryRejected(f"Exchange checks timed out. {nothing}") from None
        if evidence is None:
            raise ManualEntryRejected(f"Fresh exchange data is unavailable. {nothing}")
        if not eligible():
            raise ManualEntryRejected("The Market changed during the entry check. Nothing was opened.")
        long, short, vol, block = evidence
        now = self.clock.now()
        entry = None
        if not live:
            try:
                entry = plan_instant_entry(self.params, now, books=(long.book, short.book),
                                           metas=(long.meta, short.meta), funding=(long.funding, short.funding))
            except ValueError as exc:
                raise ManualEntryRejected(str(exc)) from exc
        decision = evaluate_entry(pair, long, short, vol, self.params, now=now, zero_delta_age_seconds=age(),
                                  earnings_block=block, instant_plan=None if entry is None else entry.plan)
        source = "manual_live" if live else "manual_paper"
        decision.metrics["entry_source"] = source
        decision.metrics["manual_source"] = request["source"]
        failed = [c.name for c in decision.checks if not c.passed and c.blocking != "info"]
        unsafe = [name for name in failed if name in MANUAL_SAFETY_CHECKS]
        if unsafe:
            self._record(pair, decision, None)
            raise ManualEntryRejected(f"Safety checks did not pass. {nothing}", checks=unsafe)
        ignored = [name for name in failed if name not in MANUAL_SAFETY_CHECKS]

        context = {"asset_class": route.asset_class, "manual_opportunity_id": opportunity_id, "manual_request": request,
                   "decision": {"outcome": decision.outcome.value, "admitted_as": source, "rules_ignored": ignored,
                                "metrics": decision.metrics, "checks": [c.__dict__ for c in decision.checks]}}
        if live:
            active = await self.engine.open_manual_live(pair, context, still_eligible=eligible)
        else:
            active = await self.engine.open_manual_paper(pair, context, entry, still_eligible=eligible)
        active.rules_ignored = tuple(ignored)
        from app.persistence.models import ZeroDeltaObservation
        await self.repo.offload(self.repo.record_many, [
            (ZeroDeltaObservation, dict(trade_id=active.id, venue_name=venue, timestamp=obs.timestamp,
                funding_apr=obs.funding_apr, normalized_funding_rate_per_hour=obs.normalized_funding_rate_per_hour))
            for venue, observations in route.histories.items() for obs in observations
        ])
        self.repo.audit(f"{source}_entry", {**request, "opportunity_id": opportunity_id, "state": active.state.value},
                        active.id)
        return active

    # ---- step 1: identify ----------------------------------------------------------------------
    def _tradable(self, pair: PairAnalytics) -> bool:
        return why_not_tradable(pair, self._exec_source) is None

    def _exec_source(self, venue: str) -> ExchangeAdapter | None:
        src = self._source_for(venue)
        if src is None or (self.execution_venue is not None and not self.execution_venue(venue)):
            return None
        return src

    async def resolve_assets(self, configured: list[str], excluded: list[str] | None = None) -> list[str]:
        """The coins to scan. "ALL" means every coin Zero Delta lists, most liquid first."""
        excl = {a.upper() for a in (excluded or [])}
        wanted = [a.upper() for a in configured]
        self._excluded_assets = excl
        if self.database_source:
            return [a for a in wanted if a not in excl]  # scan_all reads ONE summary, including for ALL
        if "ALL" not in wanted:
            return [a for a in wanted if a not in excl]
        names: list[str] = []
        if self.zd is not None:
            try:
                names = [a.coin for a in await self.zd.list_assets()]
                self._known_assets = names
            except ZeroDeltaAuthError as exc:
                await self._zd_failure("zero_delta_auth_failure", str(exc))
                names = self._known_assets
            except ZeroDeltaError as exc:
                await self._zd_failure("zero_delta_outage", f"coin list: {type(exc).__name__}: {exc}")
                names = self._known_assets
        extras = [a for a in wanted if a != "ALL" and a not in names]
        return [a for a in names + extras if a not in excl]

    def _keep(self, pairs: list[PairAnalytics]) -> list[PairAnalytics]:
        """One candidate per venue pair; Dash retains a bounded shortlist per coin."""
        keep, seen = [], set()
        candidates = pairs  # PostgreSQL already bounds the pool. Coverage is valid even when funding is not.
        if not self.database_source:
            # Filter before truncation: obsolete edges must not crowd a viable lower-ranked pair out of memory.
            viable = [p for p in rank(pairs, self.params.selection_metric)
                      if not self.params.selection_require_live_edge or p.current_funding_edge > 0]
            candidates = viable[:KEEP_TOP_PER_ASSET] + [p for p in viable if self._tradable(p)][:KEEP_TRADABLE_PER_ASSET]
        for p in candidates:
            key = (p.long_leg.venue_name, p.short_leg.venue_name)
            if key not in seen:
                seen.add(key)
                keep.append(p)
        return keep

    def _candidate_pairs(self, analysis: AssetAnalysis, newest: datetime | None
                         ) -> tuple[list[PairAnalytics], list[PairAnalytics]]:
        """(pairs now, the same coin's pairs one week earlier). Reads only its arguments: safe in a worker thread."""
        orient = self.params.selection_metric
        pairs = [p for p in generate_pairs(analysis, self.zd_settings, orient_by=orient)
                 if p.status == "OK" and p.stats]
        earlier = [p for p in generate_pairs(analysis, self.zd_settings, as_of=newest - WEEK, orient_by=orient)
                   if p.status == "OK" and p.stats] if newest and analysis.source != "postgres" else []
        return pairs, earlier

    async def _discover(self, asset: str):
        """Every possible pair for one coin with its 7-day funding analytics, straight from Zero Delta.

        Returns (report, kept histories, candidate pairs, the same coin's candidates one week earlier, failure).
        Dash retains a shortlist per coin so a sweep over ~450 coins stays small in memory. PostgreSQL already
        bounds research before fetching history, and assessment-only markets do not enter that shortlist.
        """
        report = ScanReport(asset, scanned_at=self.clock.now().isoformat())
        analysis, reason, detail = await self._analysis(asset)
        if analysis is None:
            report.zero_delta_ok, report.note = False, detail or "Zero Delta unavailable"
            return report, None, [], [], (reason, detail)
        newest = self._newest(analysis)
        candidate_analysis = analysis
        if analysis.source == "postgres":
            markets = self._db_candidate_markets.get(asset, set())
            candidate_analysis = analysis.model_copy(update={"markets": tuple(
                m for m in analysis.markets if m.snapshot.exchange_key in markets)})
        # Pure computation, 0.3-0.4 s per run for BTC or ETH (measured live): in a worker thread, so the event loop
        # that also runs the trades and the API is not held for it (two big coins at once paused it ~2 s per sweep).
        pairs, earlier = await asyncio.to_thread(self._candidate_pairs, candidate_analysis, newest)
        await self.repo.offload(self._persist_discovery, analysis, pairs)
        report.market_validation = [{"venue": m.snapshot.venue_name, "exchange": m.snapshot.exchange_key,
            "symbol": m.snapshot.market_identifier, "eligible": m.eligible, "reasons": list(m.reasons),
            "source_time": m.snapshot.timestamp.isoformat() if m.snapshot.timestamp else None,
            "coverage": m.coverage.model_dump(mode="json") if m.coverage else None} for m in analysis.markets]
        report.market_validation += [{"venue": i.venue, "eligible": False, "reasons": [i.code],
                                      "detail": i.message} for i in analysis.issues]
        report.zero_delta_ok = not any(i.code == "QUERY_TIMEOUT" for i in analysis.issues)
        if analysis.source == "postgres":
            for market in report.market_validation:
                if not market["eligible"]:
                    log.info("history excluded %s / %s: %s%s", asset, market["venue"], ", ".join(market["reasons"]),
                             f" ({market['detail']})" if market.get("detail") else "")
        report.pairs_found = len(pairs)
        report.total_markets = len(analysis.markets)
        if analysis.source == "postgres" and analysis.issues:
            report.note = "; ".join(f"{i.venue}: {i.message}" for i in analysis.issues)[:500]
        report.zero_delta_eligible_markets = sum(1 for m in analysis.markets if m.eligible)
        report.executable_pairs = sum(1 for p in pairs if self._tradable(p))
        keep, keep_earlier = self._keep(pairs), self._keep(earlier)
        venues = {v for p in keep + keep_earlier for v in (p.long_leg.venue_name, p.short_leg.venue_name)}
        for saved in getattr(self, "_due_selections", []):
            if saved.asset == asset:
                venues.update((saved.long_venue, saved.short_venue))
        kept = _Kept(asset, {v: analysis.histories[v] for v in venues if v in analysis.histories}, newest,
                     any(m.snapshot.venue_name in TRADFI_VENUE_HINTS for m in candidate_analysis.markets), analysis.received_at)
        kept.source_time = min((m.snapshot.timestamp for m in candidate_analysis.markets if m.eligible
                                and m.snapshot.timestamp is not None), default=None)
        for pair in rank(pairs, "mean")[:MARKET_DISPLAY_LIMIT]:
            tradable = self._tradable(pair)
            report.top_pairs.append(dict(self._pair_row(pair), asset=asset, executable=tradable))
            if not tradable:  # live mode: only venues with ready live clients are tradable (execution_venue)
                continue
            legs = pair.long_leg, pair.short_leg
            at = analysis.received_at
            if self.database_source:
                times = [leg.funding_as_of for leg in legs]
                if any(ts is None for ts in times):
                    continue
                at = min(times)
            report.market_routes[self._key(pair)] = _MarketRoute(
                pair, at, {leg.venue_name: analysis.histories.get(leg.venue_name, ()) for leg in legs})
        return report, kept, keep, keep_earlier, None

    # ---- stocks: asset class and the earnings blackout -------------------------------------------
    async def _venue_labels(self) -> dict[str, list[str]]:
        """base -> underlying type, from Binance's instrument list (the one venue that labels every contract)."""
        labels = {}
        seen = set()
        for name in PRICE_SOURCES:
            src = self._source_for(name)
            if src is None or id(src) in seen:
                continue
            seen.add(id(src))
            try:
                for i in await src.list_instruments():
                    if i.underlying_type:
                        labels.setdefault(i.base.upper(), []).append(i.underlying_type)
            except ExchangeError as exc:
                log.warning("could not read %s contract labels: %s", name, exc)
        return labels

    async def _classify_and_check_earnings(self, found: dict) -> None:
        labels = await self._venue_labels()
        self._asset_class, self._earnings_block = {}, {}
        for asset, (kept, _, _) in found.items():
            # A venue's own contract label wins. The Zero Delta venue hint only decides when no venue labels the coin:
            # "Ligher on RH" and "Ondo Perps" list BTC, ETH, SOL... next to stocks, so the hint alone once made them
            # "tradfi", and a Nasdaq outage (or Emeren's SOL ticker) would have blocked crypto, which has no condition.
            hints = labels.get(asset.upper()) or (["TRADFI"] if kept.tradfi_hint else [])
            self._asset_class[asset] = asset_class(hints)
        if self.earnings is None:
            return
        for asset, cls in self._asset_class.items():
            if cls != CRYPTO:
                reason = await self.earnings.blackout(asset, cls)
                if reason:
                    self._earnings_block[asset] = reason

    # ---- step 3: simulate ----------------------------------------------------------------------
    def _fee(self, adapter: ExchangeAdapter | None) -> Decimal:
        taker, _ = paper_fee_fractions(adapter.name if adapter else None)
        return taker

    async def _load_bars(self, assets: set[str], pairs: dict[str, PairAnalytics]) -> None:
        """Hourly prices of each picked coin, so the simulation can apply the 30 % / 10 % equity exits."""
        async def one(asset: str) -> None:
            pair = pairs[asset]
            names = [pair.long_leg.venue_name, pair.short_leg.venue_name, *PRICE_SOURCES]
            inst = parse_market_identifier(pair.long_leg.market_identifier)
            for name in dict.fromkeys(names):
                src, binding = self._source_for(name), binding_for(name)
                if src is None or binding is None or inst is None:
                    continue
                try:
                    meta = await src.resolve_symbol(inst.base, binding.quote, binding.settle)
                    candles = await src.get_candles(meta.symbol, "1h", HOURLY_BARS)
                except (ExchangeError, ValueError) as exc:
                    log.info("no hourly prices for %s on %s: %s", asset, name, exc)
                    continue
                if candles:
                    self._bars[asset] = {c.open_time: Bar(c.high, c.low, c.close) for c in candles}
                    return
            self._bars[asset] = {}

        await asyncio.gather(*(one(a) for a in assets if a not in self._bars))

    def _simulate(self, pair: PairAnalytics, kept: _Kept, start: datetime | None = None,
                  end: datetime | None = None, params: ResolvedParams | None = None) -> dict | None:
        """Run the pair through the bot's rules between start and end (default: its own selection week)."""
        long_h = kept.histories.get(pair.long_leg.venue_name)
        short_h = kept.histories.get(pair.short_leg.venue_name)
        if not long_h or not short_h:
            return None
        end = end or pair.window_end or kept.newest
        start = start or (end - WEEK if end else None)
        p = params or self.params
        try:
            sim = simulate_pair(
                {o.timestamp: o.normalized_funding_rate_per_hour for o in long_h},
                {o.timestamp: o.normalized_funding_rate_per_hour for o in short_h},
                notional_usd=p.target_notional_per_leg_usd,
                child_cap_usd=p.twap_max_child_notional_usd,
                entry_minutes=p.twap_entry_duration_minutes,
                long_fee=self._fee(self._source_for(pair.long_leg.venue_name)),
                short_fee=self._fee(self._source_for(pair.short_leg.venue_name)),
                slippage_bps=p.simulation_slippage_bps,
                rules=SimRules.from_params(p), prices=self._bars.get(pair.asset),
                start=start, end=end)
        except ValueError:
            return None
        out = sim.as_dict()
        out["fees_assumed"] = True  # standard public fee tiers, not this account's real ones
        out["limitations"] = ["Hourly funding approximation, not actual settlement cashflows",
                              "No historical spread or 1-minute volatility entry gates", "Venue basis ignored"]
        if not sim.price_checked:
            out["limitations"].append("Complete hourly prices unavailable: equity exits were not tested")
        return out

    # ---- step 2: select -------------------------------------------------------------------------
    def _pick_row(self, pick: Pick, simulation: dict | None) -> dict:
        p = pick.pair
        row = {
            "rank": pick.rank, "asset": p.asset, "long": p.long_leg.venue_name, "short": p.short_leg.venue_name,
            "long_type": p.long_leg.venue_type.value, "short_type": p.short_leg.venue_type.value,
            "types_verified": p.long_leg.venue_type_verified and p.short_leg.venue_type_verified,
            "score_apr": float(pick.score_apr), "now_apr": float(p.current_funding_edge * 8760),
            "steady": float(p.stats.positive_edge_ratio), "flips": p.stats.sign_flip_count,
            "min_volume_usd": float(min(p.long_leg.avg_24h_volume_usd, p.short_leg.avg_24h_volume_usd)),
            "asset_class": self._asset_class.get(p.asset, CRYPTO),
            "tradable": pick.tradable, "why_not": pick.why_not, "simulation": simulation,
            "replay_kind": "in_sample_diagnostic",
            "pair": p.model_dump(mode="json"), "params": self.params.model_dump(mode="json"),
            "forward": {"status": "pending" if pick.tradable else "unavailable", "reason": pick.why_not},
            "source": "postgres" if self.database_source else "dash",
            "batch_id": self.discovery.get("batch_id"),
            "spike_diagnostics": {
                "largest_positive_contribution": None if p.stats.largest_positive_contribution is None else float(p.stats.largest_positive_contribution),
                "top_three_positive_contribution": None if p.stats.top_three_positive_contribution is None else float(p.stats.top_three_positive_contribution),
                "mean_without_largest_apr": None if p.stats.mean_without_largest is None else float(p.stats.mean_without_largest * 8760)},
        }
        if self.database_source and p.asset in self._found:
            kept = self._found[p.asset][0]
            evidence = {v: [o.model_dump(mode="json") for o in kept.histories.get(v, ())]
                        for v in (p.long_leg.venue_name, p.short_leg.venue_name)}
            row.update(compact_evidence(evidence) or {"funding_evidence": evidence})  # lossless, about 5x smaller
            row["evidence_samples"] = evidence_sample_counts(row)
        return row

    @staticmethod
    def _without_evidence(selection: dict) -> dict:
        """The selection as the dashboard and a restart need it: evidence stays in the saved selection rows only."""
        out = dict(selection)
        for kind in ("overall", "tradable"):
            out[kind] = [{k: v for k, v in row.items() if k not in ("funding_evidence", "funding_evidence_format")}
                         for row in selection.get(kind, [])]
        return out

    def _select(self, pairs: list[PairAnalytics], *, with_earnings: bool = True) -> tuple[list[Pick], list[Pick]]:
        """with_earnings=False is the walk-forward replay of an earlier week: today's earnings blackout and today's
        set-aside pairs did not exist then, so neither applies."""
        pairs = [p for p in pairs if self._venue_allowed(p.long_leg.venue_name)
                 and self._venue_allowed(p.short_leg.venue_name)]
        return select(pairs, self.params.selection_count, self.params.selection_metric, self._exec_source,
                      one_per_asset=self.params.selection_one_per_asset,
                      require_live_edge=self.params.selection_require_live_edge,
                       blocked=self._candidate_block if with_earnings else None,
                      missing_label=("not enabled for live trading:" if self.execution_venue else
                                     "excluded (EXCLUDE_VENUES) or no adapter yet for" if self.excluded_venues else
                                      "no adapter yet for"))

    def _candidate_block(self, pair: PairAnalytics) -> str | None:
        return self._earnings_block.get(pair.asset) or self._parked_reason(pair)

    def _entry_candidates(self, found: dict) -> list[Pick]:
        """Publish the routes and apply the very same prefilters to the executable queue."""
        pairs = [p for _, candidates, _ in found.values() for p in candidates]
        _, tradable = select(pairs, len(pairs), self.params.selection_metric, self._exec_source)
        candidates, rows = [], {}
        for pick in tradable:
            p = pick.pair
            blocked = self._candidate_block(p)
            if not blocked and self.params.selection_require_live_edge and p.current_funding_edge <= 0:
                blocked = "Provider funding snapshot has no positive edge"
            rows[self._key(p)] = {
                "rank": pick.rank, "asset": p.asset, "long": p.long_leg.venue_name, "short": p.short_leg.venue_name,
                "score_apr": float(pick.score_apr), "now_apr": float(p.current_funding_edge * 8760),
                "excluded_reason": blocked,
            }
            if blocked is None:
                candidates.append(pick)
        self._entry_at, self._entry_routes = self.clock.now().isoformat(), rows
        return candidates

    def entry_candidates_view(self) -> dict:
        """Read on the event loop: a compact snapshot of what is actually queued, not the replay highlights."""
        watched = {self._key(pick.pair) for pick in self.watch}
        rows = [{**row, "forward": self._entry_status.get(key), "check": self._entry_checks.get(key),
                 "watching": key in watched} for key, row in self._entry_routes.items()]
        return {
            "at": self._entry_at, "metric": self.params.selection_metric,
            "source": "postgres" if self.database_source else "dash", "provider_block": self._zd_alerted,
            "rows": rows,
            "top": [r for r in rows if not r["excluded_reason"]
                    and (r["forward"] or {}).get("status") != "set_aside"][:3],
        }

    def _clear_entry_candidates(self) -> None:
        self._entry_at, self._entry_routes = None, {}
        self._entry_checks.clear()
        self._entry_status.clear()
        self._watch_seen.clear()

    def _parked_reason(self, pair: PairAnalytics) -> str | None:
        entry = self._parked.get(self._key(pair))
        if entry is None:
            return None
        until, failed = entry
        if self.clock.now() >= until:
            self._parked.pop(self._key(pair), None)
            return None
        return f"set aside until {until:%Y-%m-%d %H:%M} UTC: failed {failed}"

    def _count_mismatch(self, pair: PairAnalytics, decision: Decision) -> None:
        """Called once per sweep verification: how many sweeps in a row this pick was a Zero Delta mismatch."""
        key = self._key(pair)
        if decision.outcome is Outcome.MISMATCH:
            self._mismatch_sweeps[key] = self._mismatch_sweeps.get(key, 0) + 1
        else:
            self._mismatch_sweeps.pop(key, None)

    def _park_if_permanent(self, pair: PairAnalytics, decision: Decision) -> bool:
        """A long-lived failure removes this pair from entry consideration, not its coin's alternatives."""
        failed = sorted(c.name for c in decision.checks if not c.passed and c.name in PERMANENT_CHECKS)
        sweeps = self._mismatch_sweeps.get(self._key(pair), 0)
        if not failed and decision.outcome is Outcome.MISMATCH and sweeps >= MISMATCH_SWEEPS_TO_PARK:
            failed = [f"zero_delta_exchange_mismatch in {sweeps} sweeps in a row"]
        if not failed:
            return False
        self._mismatch_sweeps.pop(self._key(pair), None)
        self._parked[self._key(pair)] = (self.clock.now() + PARK_FOR, ", ".join(failed))
        self._forward_status(pair, "set_aside", f"set aside for {PARK_FOR.total_seconds() / 3600:.0f} h: "
                             + ", ".join(failed))
        log.info("set aside %s long %s / short %s: %s", pair.asset, pair.long_leg.venue_name,
                 pair.short_leg.venue_name, ", ".join(failed))
        return True

    def _walk_forward(self, found: dict) -> dict:
        """Run the SAME selection a week ago and replay the week that followed: did picking this way make money?

        "predicted" is the replay of the week the pair was picked on (what an in-sample replay promises);
        "realised" is the following week, which the selection could not see.
        """
        if self.database_source:
            return {"status": "prospective_only", "limitations": [
                "Today's shortlist is not a historical market-wide universe; retrospective selection is not reported.",
                "Original hourly summary batches and picks are frozen for week-later assessment."]}
        earlier = [p for _, _, prev in found.values() for p in prev]
        if not earlier:
            return {}
        overall, tradable = self._select(earlier, with_earnings=False)

        def rows(picks: list[Pick]) -> list[dict]:
            out = []
            for k in picks:
                kept = found[k.pair.asset][0]
                as_of = k.pair.window_end
                row = self._pick_row(k, None)
                row["picked_at"] = as_of.isoformat() if as_of else None
                row["predicted"] = self._simulate(k.pair, kept, as_of - WEEK, as_of) if as_of else None
                row["realised"] = self._simulate(k.pair, kept, as_of, kept.newest) if as_of else None
                row.pop("simulation", None)
                out.append(row)
            return out

        check = {"overall": rows(overall), "tradable": rows(tradable)}
        check["limitations"] = ["Today's volume and venue universe are used; historical volume is unavailable",
                                "Hourly funding/underlying-price approximation; no historical books or 1m entry gates",
                                "Historical earnings blackout is not reconstructed"]
        for kind in ("overall", "tradable"):
            done = [r for r in check[kind] if r["predicted"] and r["realised"]]
            check[f"{kind}_summary"] = {
                "picks": len(done),
                "predicted_net": sum(r["predicted"]["net"] for r in done),
                "realised_net": sum(r["realised"]["net"] for r in done),
                "profitable": sum(1 for r in done if r["realised"]["net"] > 0),
            }
        check["as_of"] = next((r["picked_at"] for r in check["overall"] + check["tradable"] if r["picked_at"]), None)
        return check

    async def _select_and_simulate(self, found: dict, total_pairs: int) -> tuple[list[Pick], list[Pick]]:
        """Choose the best pairs across every asset scanned, note their exchanges, and simulate each one."""
        await self._classify_and_check_earnings(found)
        all_pairs = [p for _, pairs, _ in found.values() for p in pairs]
        overall, tradable = self._select(all_pairs)
        earlier = [p for _, _, prev in found.values() for p in prev]
        wf_overall, wf_tradable = self._select(earlier, with_earnings=False) if earlier else ([], [])
        firsts: dict[str, PairAnalytics] = {}
        for k in overall + tradable + wf_overall + wf_tradable:
            firsts.setdefault(k.pair.asset, k.pair)
        # Hourly prices are cleared once per sweep (scan_all / _scan_postgres), not per selection: re-selecting after a
        # set-aside pick used to fetch every pick's candles again (audit 2026-11-13, L7).
        await self._load_bars(set(firsts), firsts)

        def rows(picks: list[Pick]) -> list[dict]:
            out = []
            for k in picks:
                row = self._pick_row(k, self._simulate(k.pair, found[k.pair.asset][0]))
                if k.tradable:
                    row["forward"] = self._entry_status.get(self._key(k.pair), row["forward"])
                out.append(row)
            return out

        rule_check = self._walk_forward(found)
        live_edge_dropped = sum(1 for p in rank(all_pairs, self.params.selection_metric) if p.current_funding_edge <= 0)
        selection = {"at": self.clock.now().isoformat(), "count": self.params.selection_count,
                      "source": "postgres" if self.database_source else "dash",
                      "discovery": dict(self.discovery),
                     "metric": self.params.selection_metric, "assets": list(found), "pairs_considered": total_pairs,
                     "one_per_asset": self.params.selection_one_per_asset,
                     "require_live_edge": self.params.selection_require_live_edge,
                     "dropped_edge_gone": live_edge_dropped,
                     "earnings_blocked": dict(self._earnings_block),
                     "notional_usd": float(self.params.target_notional_per_leg_usd),
                     "leverage": float(self.params.target_leverage),
                     "overall": rows(overall), "tradable": rows(tradable), "rule_check": rule_check}
        self.last_selection = selection
        # Off the event loop: these rows carry the frozen evidence (audit 2026-11-13, C1/H4).
        await self.repo.offload(self.repo.set_kv, "last_selection", self._without_evidence(selection))
        from app.persistence import models as m
        now = self.clock.now()
        rows = []
        for kind in ("overall", "tradable"):
            for row in selection[kind]:
                key = (kind, row["asset"], row["long"], row["short"])
                if key in self._recorded_this_sweep:
                    continue  # re-selected after a set-aside pick: each pick is saved once per sweep (audit L7)
                self._recorded_this_sweep.add(key)
                detail, pick = row, (row["asset"], row["long"], row["short"])
                if "funding_evidence" in row and pick in self._evidence_saved_this_sweep:
                    # The same pick in both lists has the same evidence: keep one copy per sweep (audit H4).
                    detail = {k: v for k, v in row.items() if k not in ("funding_evidence", "funding_evidence_format")}
                    detail["funding_evidence_in"] = "the first row of this pick in the same sweep"
                elif "funding_evidence" in row:
                    self._evidence_saved_this_sweep.add(pick)
                rows.append((m.Selection, dict(
                    run_at=now, kind=kind, rank=row["rank"], asset=row["asset"], long_venue=row["long"],
                    short_venue=row["short"], score_apr=D(str(row["score_apr"])), tradable=row["tradable"],
                    why_not=(row["why_not"] or "")[:200] or None, detail=detail)))
        await self.repo.offload(self.repo.record_many, rows)
        self.repo.set_kv("rule_check", {**rule_check, "at": now.isoformat()})
        keys = {(k.pair.asset, k.pair.long_leg.venue_name, k.pair.short_leg.venue_name) for k in tradable}
        if keys and keys != self._selected_keys:
            text = "; ".join(f"#{k.rank} {k.pair.asset} long {k.pair.long_leg.venue_name} / short "
                             f"{k.pair.short_leg.venue_name} {float(k.score_apr):.1f}% APR" for k in tradable)
            await self.notifier.alert("pairs_selected", f"selected to simulate: {text}")
        self._selected_keys = keys
        return overall, tradable

    # ---- step 4: verify eligible candidates and admit at most one trade per coin ----------------
    def _record(self, pair: PairAnalytics, decision: Decision, report: ScanReport | None) -> None:
        if report is not None:
            report.verified += 1
            report.outcomes[decision.outcome.value] = report.outcomes.get(decision.outcome.value, 0) + 1
        self.repo.add_decision(asset=pair.asset, long_venue=pair.long_leg.venue_name,
                               short_venue=pair.short_leg.venue_name, outcome=decision.outcome.value,
                               checks=[c.__dict__ for c in decision.checks], metrics=decision.metrics)

    @staticmethod
    def _key(pair: PairAnalytics) -> tuple:
        return pair.asset, pair.long_leg.venue_name, pair.short_leg.venue_name

    async def _process_candidates(self, found: dict, reports: dict[str, ScanReport], total_pairs: int,
                                  *, verify: bool) -> None:
        async with self._enter_lock:
            if self.stopping:
                return
            # An older watch must never use a new sweep's timestamp to validate its old pair.
            self._found, self.watch = found, []
            self._clear_entry_candidates()
            await self._select_and_simulate(found, total_pairs)
            if verify and not self.stopping and not self._zd_alerted:
                _, parked = await self._verify_and_enter(self._entry_candidates(found), reports)
                if self.database_source and parked and not self.stopping:
                    # Promote the next eligible dashboard picks without verifying any pair twice in this sweep.
                    await self._select_and_simulate(found, total_pairs)
            if not self.stopping:
                await self._score_saved_picks(found)

    async def _verify_and_enter(self, candidates: list[Pick], reports: dict[str, ScanReport],
                                *, recheck: bool = False) -> tuple[int, bool]:
        """One ranked pass, with the entry lock held by the caller and at most one verification in flight."""
        busy = {t.asset for t in self.repo.unfinished_trades()}
        waiting: list[Pick] = []
        opened = 0
        parked = False
        for pick in candidates:
            if self.stopping or self._zd_alerted:
                break
            pair = pick.pair
            if pair.asset in busy:
                self._forward_status(pair, "active", "an existing trade already covers this coin")
                continue
            if recheck and not self._tradable(pair):
                self._forward_status(pair, "waiting", "one or both venues are unavailable for trading")
                waiting.append(pick)
                continue
            kept = self._found[pair.asset][0]
            at = self._provider_time(kept)
            age = (self.clock.now() - at).total_seconds() if at else None
            decision = await self.verify_pair(pair, zd_age_seconds=age)
            if self.stopping or self._zd_alerted:
                break
            key = self._key(pair)
            self._entry_checks[key] = {
                "at": self.clock.now().isoformat(), "outcome": decision.outcome.value if decision else None,
                "failed": [c.name for c in decision.checks if not c.passed and c.blocking != "info"] if decision else [],
                "expected_net_edge_bps": decision.metrics.get("expected_net_edge_bps") if decision else None,
                "low_vol_score": decision.metrics.get("low_vol_score") if decision else None,
                "net_funding_per_hour": decision.metrics.get("net_funding_per_hour") if decision else None,
            }
            if decision is None:
                self._forward_status(pair, "waiting", "direct venue data unavailable")
                waiting.append(pick)
                continue
            report = reports.get(pair.asset) or ScanReport(pair.asset)
            seen = decision.outcome, tuple(decision.reasons)
            if not recheck or self._watch_seen.get(key) != seen:
                self._record(pair, decision, None if recheck else report)
                self._watch_seen[key] = seen
                await self._announce(pair, decision)
            if not recheck:
                self._count_mismatch(pair, decision)
            if self._park_if_permanent(pair, decision):
                parked = True
                continue
            if await self._admit(pair, decision, report, kept):
                busy.add(pair.asset)
                opened += 1
            else:
                waiting.append(pick)
        self.watch = []
        if not self.stopping and not self._zd_alerted:
            for pick in waiting:
                if pick.pair.asset in busy:
                    self._forward_status(pick.pair, "active", "another pair for this coin opened a trade")
                else:
                    self.watch.append(pick)
        return opened, parked

    async def recheck_watch(self) -> int:
        """Re-verify waiting candidates on fresh direct-venue data.

        Returns how many trades were opened. A decision is stored only when its outcome or reasons change, so the
        audit trail shows every transition without a row per minute.
        """
        watch = self.watch
        if not watch or not self.engine.kill.entries_allowed or self.engine.blocked():
            return 0
        async with self._enter_lock:
            if self.watch is not watch or not self.engine.kill.entries_allowed or self.engine.blocked():
                return 0
            opened, _ = await self._verify_and_enter(watch, self.last_report, recheck=True)
            return opened

    async def scan_all(self, assets: list[str]) -> list[ScanReport]:
        """The whole plan over `assets`: identify every pair, select the best, simulate them, verify and enter.

        Coins are fetched a couple at a time with a pause after each request. An auth or rate-limit answer aborts the
        sweep at once (nothing is retried or worked around); an isolated bad coin is skipped, and many errors in a row
        abort it as an outage.
        """
        if self.database_source:
            return await self._scan_postgres(assets)
        started = self.clock.now()
        self._bars, self._recorded_this_sweep, self._evidence_saved_this_sweep = {}, set(), set()
        self._due_selections = await self.repo.offload(self.repo.due_selections)
        self.progress = {"running": True, "done": 0, "total": len(assets), "started_at": started.isoformat(),
                         "finished_at": None}
        sem = asyncio.Semaphore(max(1, self.params.sweep_concurrency))
        delay = float(self.params.sweep_delay_seconds)
        found: dict[str, tuple[_Kept, list[PairAnalytics], list[PairAnalytics]]] = {}
        reports: dict[str, ScanReport] = {}
        problems: Counter = Counter()
        first_detail: dict[str, str] = {}
        state = {"abort": None, "in_a_row": 0}

        async def one(asset: str) -> None:
            async with sem:
                if state["abort"] or self.stopping:
                    return
                report, kept, pairs, earlier, failure = await self._discover(asset)
                await self.clock.sleep(delay)
            reports[asset] = report
            self.progress["done"] += 1
            if failure is None:
                found[asset] = (kept, pairs, earlier)
                state["in_a_row"] = 0
                return
            reason, detail = failure
            problems[reason] += 1
            first_detail.setdefault(reason, detail)
            state["in_a_row"] = state["in_a_row"] + 1 if reason == "error" else state["in_a_row"]
            if reason in ("auth", "rate_limit") or state["in_a_row"] >= MAX_CONSECUTIVE_ERRORS:
                state["abort"] = reason if reason in ("auth", "rate_limit") else "outage"

        await asyncio.gather(*(one(a) for a in assets))
        if self.stopping:  # a half-fetched sweep is neither an outage nor a basis for trades
            self.progress = {**self.progress, "running": False, "finished_at": self.clock.now().isoformat()}
            return [reports[a] for a in assets if a in reports]

        attempted, ok = len(reports), len(found)
        if state["abort"] == "auth":
            await self._zd_failure("zero_delta_auth_failure", first_detail["auth"])
        elif state["abort"] == "rate_limit":
            await self._zd_failure("zero_delta_outage", "rate limited by Zero Delta: " + first_detail["rate_limit"])
        elif state["abort"] == "outage":
            await self._zd_failure("zero_delta_outage", first_detail.get("error", "repeated errors"))
        elif attempted and ok == 0:
            kind = "zero_delta_stale_data" if problems.get("stale") == attempted else "zero_delta_outage"
            await self._zd_failure(kind, first_detail.get("stale") or first_detail.get("error") or "no data")
        elif ok:
            self._zd_alerted = None
            self.repo.add_provider_event("OK", f"sweep: {ok} of {attempted} coins scanned")
            if self.health:
                self.health.mark("zero_delta", True, f"last sweep ok ({ok} coins)",
                                 stale_after=scan_stale_seconds(self.params))

        total_pairs = sum(r.pairs_found for r in reports.values())
        if found:
            await self._process_candidates(found, reports, total_pairs, verify=state["abort"] is None)
        else:
            async with self._enter_lock:
                self._found, self.watch = {}, []  # stale picks must not survive a provider outage
                self._clear_entry_candidates()

        for r in reports.values():
            self.last_report[r.asset] = r
        finished = self.clock.now()
        self._set_market_snapshot(reports, finished, partial=bool(attempted - ok))
        check = (self.last_selection or {}).get("rule_check") or {}
        self.sweep = {
            "assets_total": len(assets), "assets_scanned": ok, "assets_failed": attempted - ok,
            "assets_skipped": len(assets) - attempted, "aborted": state["abort"], "partial": bool(attempted - ok and ok),
            "assets_with_pairs": sum(1 for r in reports.values() if r.pairs_found),
            "pairs_total": total_pairs, "tradable_pairs": sum(r.executable_pairs for r in reports.values()),
            "verified": sum(r.verified for r in reports.values()),
            "passed": sum(r.outcomes.get("ENTER", 0) for r in reports.values()),
            "opened": sum(len(r.opened) for r in reports.values()),
            "shadow_opened": sum(len(r.shadow_opened) for r in reports.values()),
            "watching": len(self.watch),
            "rule_check": {k: check.get(k) for k in ("overall_summary", "tradable_summary", "as_of")},
            "started_at": started.isoformat(), "finished_at": finished.isoformat(),
            "duration_seconds": (finished - started).total_seconds(),
        }
        self.progress = {**self.progress, "running": False, "finished_at": finished.isoformat()}
        if self.health and ok:
            self.health.mark("scanner", True, f"{ok} coins, {total_pairs} pairs, {self.sweep['opened']} opened",
                             stale_after=scan_stale_seconds(self.params))
        try:
            await self.repo.offload(self.repo.prune_discovery)  # housekeeping: off the event loop
        except Exception:  # noqa: BLE001 - housekeeping must never break a scan
            log.exception("could not prune old discovery rows")
        return [reports[a] for a in assets if a in reports]

    def _provider_time(self, kept: _Kept) -> datetime | None:
        return (kept.source_time or kept.received_at) if self.database_source else kept.received_at

    async def _scan_postgres(self, assets: list[str]) -> list[ScanReport]:
        """Summary-first discovery; only shortlist markets and due frozen picks reach the raw table."""
        started = self.clock.now()
        self._bars, self._recorded_this_sweep, self._evidence_saved_this_sweep = {}, set(), set()
        # Off the event loop. Audit 2026-11-13 (C1): this lookup, run inline, froze every trade for 2-4.6 minutes.
        self._due_selections = await self.repo.offload(self.repo.due_selections)
        self.progress = {"running": True, "done": 0, "total": 0, "started_at": started.isoformat()}
        found, reports = {}, {}
        try:
            if self.zd is None:
                raise ZeroDeltaError("Zero Delta database is not configured")
            batch = await self.zd.refresh_summary()
            await self.repo.offload(lambda: self.repo.save_summary_batch(batch.model_dump(mode="json")))  # ~2.3 MB
            now = self.clock.now()
            busy = {t.asset for t in self.repo.unfinished_trades()}
            skip_assets = busy | set(self._earnings_block)
            skip_pairs = {k for k, (until, _) in self._parked.items() if now < until}
            prefer_executable = self.params.run_mode == "paper" and self.zd_settings.prefer_executable
            pool = screen_summary(batch, None if "ALL" in assets else set(assets), self._excluded_assets,
                self.zd_settings.min_avg_24h_volume_usd, self.zd_settings.research_pair_limit, self._exec_source,
                prefer_executable=prefer_executable, skip_assets=skip_assets, skip_pairs=skip_pairs)
            self._db_candidate_markets = {}
            for p in pool:
                self._db_candidate_markets.setdefault(p["asset"], set()).update(
                    (p["long_exchange"], p["short_exchange"]))
            self._db_markets = {asset: markets.copy() for asset, markets in self._db_candidate_markets.items()}
            self._db_symbols = {}
            for saved in self._due_selections:
                for role in ("long", "short"):
                    leg = (saved.detail.get("pair") or {}).get(role + "_leg") or {}
                    exchange = leg.get("exchange_key")
                    if exchange is None:
                        matches = [m.exchange for m in batch.markets if m.coin == saved.asset
                                   and m.venue_name == getattr(saved, role + "_venue")]
                        exchange = matches[0] if len(matches) == 1 else None
                    if exchange and leg.get("market_identifier"):
                        self._db_markets.setdefault(saved.asset, set()).add(exchange)
                        self._db_symbols.setdefault(saved.asset, {})[exchange] = leg["market_identifier"]
            self.discovery = {"source": "postgres", "batch_id": batch.id, "as_of": batch.as_of.isoformat(),
                "fetched_at": batch.fetched_at.isoformat(), "summary_rows": len(batch.markets),
                "allowed_venues": list(self.zd_settings.allowed_venues),
                "summary_refresh_verified": batch.refresh_verified,
                "scope": "best among history-validated shortlist; summary ranks are provisional",
                "research_pair_limit": self.zd_settings.research_pair_limit, "screening": pool,
                "prefer_executable": prefer_executable,
                "summary_issues": [i.model_dump(mode="json") for i in batch.issues]}
            self.progress["total"] = len(self._db_markets)
            sem = asyncio.Semaphore(self.zd_settings.db_concurrency)

            async def one(asset):
                async with sem:
                    if self.stopping:
                        return
                    report, kept, pairs, earlier, failure = await self._discover(asset)
                reports[asset] = report
                self.progress["done"] += 1
                if failure is None:
                    found[asset] = (kept, pairs, earlier)
                elif failure[0] in ("error", "access", "auth"):
                    raise ZeroDeltaError(failure[1])

            # All requests finish/cancel before this batch is published or rejected.
            async with asyncio.TaskGroup() as tasks:
                for asset in self._db_markets:
                    tasks.create_task(one(asset))
            if self.stopping:
                return list(reports.values())
            validated = [p for _, pairs, _ in found.values() for p in pairs]
            self.discovery["validated_pairs"] = len(validated)
            timeouts = sum("QUERY_TIMEOUT" in m["reasons"] for r in reports.values() for m in r.market_validation)
            attempted = sum(len(r.market_validation) for r in reports.values())
            self.discovery["market_query_timeouts"] = timeouts
            for screened in pool:
                matches = [p for p in validated if p.asset == screened["asset"] and
                    {p.long_leg.venue_name, p.short_leg.venue_name} == {screened["long"], screened["short"]}]
                screened["history_status"] = "validated" if matches else "insufficient_or_invalid"
                report = reports.get(screened["asset"])
                screened["validation"] = [m for m in report.market_validation
                    if m["venue"] in {screened["long"], screened["short"]}] if report else []
            viable = bool(validated)
            if timeouts and (not viable or (timeouts >= MAX_CONSECUTIVE_ERRORS and timeouts * 2 >= attempted)):
                await self._zd_failure("zero_delta_outage", f"{timeouts}/{attempted} selected market history queries timed out")
            elif pool and not viable:
                await self._zd_failure("zero_delta_stale_data", "No screened pair has complete current hourly coverage")
            else:
                self._zd_alerted = None
                if self.health:
                    detail = (f"partial batch: {timeouts} market query timeout(s); validated markets remain usable" if timeouts
                              else "summary read; selected raw-market coverage checked; upstream summary refresh marker unavailable")
                    self.health.mark("zero_delta", not timeouts, detail, stale_after=scan_stale_seconds(self.params))
            total = sum(r.pairs_found for r in reports.values())
            await self._process_candidates(found, reports, total, verify=self._zd_alerted is None)
            self.last_report = reports
            self._set_market_snapshot(reports, self.clock.now(), partial=bool(timeouts))
            self.sweep = {"source": "postgres", "assets_total": len({m.coin for m in batch.markets}),
                "assets_scanned": len(found), "assets_failed": sum(not r.zero_delta_ok for r in reports.values()),
                "assets_skipped": len({m.coin for m in batch.markets}) - len(reports),
                "pairs_total": total, "tradable_pairs": sum(r.executable_pairs for r in reports.values()),
                "assets_with_pairs": sum(bool(r.pairs_found) for r in reports.values()),
                "passed": sum(r.outcomes.get("ENTER", 0) for r in reports.values()),
                "verified": sum(r.verified for r in reports.values()),
                "opened": sum(len(r.opened) for r in reports.values()),
                "shadow_opened": sum(len(r.shadow_opened) for r in reports.values()),
                "watching": len(self.watch), "aborted": self._zd_alerted, "market_query_timeouts": timeouts,
                "partial": bool(timeouts), "discovery": dict(self.discovery),
                "started_at": started.isoformat(), "finished_at": self.clock.now().isoformat(),
                "duration_seconds": (self.clock.now() - started).total_seconds()}
            if self.health:
                self.health.mark("scanner", self._zd_alerted is None and not timeouts,
                    f"{len(pool)} screened; {len(validated)} shortlisted pairs validated"
                    + (f"; partial: {timeouts} market query timeout(s)" if timeouts else ""),
                    stale_after=scan_stale_seconds(self.params))
            try:
                await self.repo.offload(self.repo.prune_discovery)  # housekeeping: off the event loop
            except Exception:  # housekeeping must never interrupt the independent trade engine
                log.exception("could not prune old database discovery rows")
        except (ZeroDeltaError, ExceptionGroup) as exc:
            # ExceptionGroup comes from TaskGroup. Provider exceptions are already scrubbed by the transport.
            self._found, self.watch = {}, []
            self.discovery["provider_status"] = "unavailable"
            await self._zd_failure("zero_delta_outage", _failure_text(exc)[:200])
            self.sweep = {"source": "postgres", "aborted": "outage", "opened": 0,
                          "started_at": started.isoformat(), "finished_at": self.clock.now().isoformat()}
            if self.health:
                self.health.mark("scanner", False, "database discovery failed", stale_after=scan_stale_seconds(self.params))
        finally:
            self.progress.update(running=False, finished_at=self.clock.now().isoformat())
        return list(reports.values())

    async def scan_asset(self, asset: str) -> ScanReport:
        reports = await self.scan_all([asset])
        return reports[0] if reports else ScanReport(asset, zero_delta_ok=False, note="not scanned")

    def _set_market_snapshot(self, reports: dict[str, ScanReport], at: datetime, *, partial: bool) -> None:
        rows = sorted((r for report in reports.values() for r in report.top_pairs),
                      key=lambda r: (-r["mean_apr"], r["asset"], r["long"], r["short"]))[:MARKET_DISPLAY_LIMIT]
        if self._zd_alerted is None and not self.stopping:
            routes, published = {}, []
            for row in rows:
                asset = row["asset"]
                route = reports[asset].market_routes.get((asset, row["long"], row["short"]))
                if route is not None:
                    entry_id = uuid4().hex
                    routes[entry_id] = replace(route, asset_class=self._asset_class.get(asset, CRYPTO))
                    expires = route.provider_time + timedelta(seconds=self.params.zero_delta_max_age_seconds)
                    row = {**row, "entry_id": entry_id, "entry_expires_at": expires.isoformat()}
                published.append(row)
            self._market_routes, self.last_top_pairs = routes, published
            self.last_market_at, self.last_market_partial = at.isoformat(), partial
        # Keep entry histories only for the bounded published snapshot, not in last_report across all coins.
        for report in reports.values():
            report.market_routes.clear()

    @staticmethod
    def _pair_row(p: PairAnalytics) -> dict:
        """Plain numbers for the dashboard. Edges are shown as APR % (per-hour percent x 8760)."""
        apr = D(8760)
        st = p.stats
        return {"long": p.long_leg.venue_name, "short": p.short_leg.venue_name, "type": p.pair_type,
                "mean_apr": float(st.mean * apr), "median_apr": float(st.median * apr),
                "now_apr": float(p.current_funding_edge * apr), "stddev_apr": float(st.stddev * apr),
                 "positive_ratio": float(st.positive_edge_ratio), "sign_flips": st.sign_flip_count,
                 "largest_positive_contribution": None if st.largest_positive_contribution is None else float(st.largest_positive_contribution),
                 "top_three_positive_contribution": None if st.top_three_positive_contribution is None else float(st.top_three_positive_contribution),
                 "mean_without_largest_apr": None if st.mean_without_largest is None else float(st.mean_without_largest * apr),
                "hours": p.coverage.coverage_hours, "executable": False,
                "min_volume_usd": float(min(p.long_leg.avg_24h_volume_usd, p.short_leg.avg_24h_volume_usd))}

    async def _announce(self, pair: PairAnalytics, decision: Decision) -> None:
        label = f"{pair.asset} long {pair.long_leg.venue_name} / short {pair.short_leg.venue_name}"
        if decision.outcome is Outcome.ENTER:
            await self.notifier.alert("candidate_found", f"{label}: all gates passed, "
                                      f"net edge {decision.metrics.get('expected_net_edge_bps')} bps")
        elif decision.outcome is Outcome.MISMATCH:
            await self.notifier.alert("direct_venue_mismatch",
                                      f"ZERO_DELTA_EXCHANGE_MISMATCH {label}: {', '.join(decision.reasons)}",
                                      severity="warning")
        elif decision.outcome is Outcome.WAIT and "low_vol_score" in decision.reasons:
            await self.notifier.alert("waiting_for_low_volatility", f"{label}: volatility above the limit")
        elif decision.outcome is Outcome.REJECT:
            log.info("candidate rejected %s: %s", label, ", ".join(decision.reasons))

    async def _try_open(self, pair: PairAnalytics, decision: Decision, report: ScanReport,
                         analysis, *, shadow: bool = False, original: Decision | None = None) -> tuple[bool, str]:
        if self.stopping or self._zd_alerted:
            return False, ""
        if not self.engine.kill.entries_allowed:
            return False, "New entries are paused"
        if (reason := self.engine.blocked()):
            return False, f"New entries are blocked: {self.notifier.scrub(reason)}"
        if (reason := self.engine.admission_block(pair.asset, shadow=shadow)):
            return False, f"entry guard: {reason}"
        ok, why = (True, "") if shadow else self.engine.portfolio_room(pair)
        if not ok:
            return False, f"limit reached: {why}"
        at, routes = self._provider_time(analysis), self._entry_routes

        def still_eligible() -> bool:
            return (not self.stopping and not self._zd_alerted and self._entry_routes is routes
                    and self._tradable(pair) and at is not None
                    and (self.clock.now() - at).total_seconds() <= self.params.zero_delta_max_age_seconds)

        try:
            # asset_class travels with the trade: OKX, BloFin and MEXC do not label stock contracts, so the engine's
            # per-slice earnings check needs the sweep's classification (from the venues that do label them).
            # A research trial keeps the outcome the validator actually reached (audit 2026-11-13, M10: every trial was
            # stored as "ENTER" although its forecast had rejected it).
            trade = await self.engine.open_trade(pair, {"decision": {
                "outcome": (original or decision).outcome.value,
                "admitted_as": "shadow_research" if shadow else "profit_gated", "metrics": decision.metrics,
                "checks": [c.__dict__ for c in decision.checks]},
                "asset_class": self._asset_class.get(pair.asset, CRYPTO)}, shadow=shadow, still_eligible=still_eligible)
        except (RuntimeError, ExchangeError, UnsupportedVenue, ValueError, *DB_OUTAGE_ERRORS) as exc:
            # ValueError: a malformed book or plan must cost one pick, never the rest of the sweep (audit L5).
            # a trade that cannot be recorded is not opened (DB_OUTAGE_ERRORS: the database is locked or down)
            # A plain RuntimeError is the engine's deliberate refusal (trial capacity, a portfolio limit, the kill
            # switch): routine and repeated every scan, so INFO. Anything else is a failure worth a warning.
            detail = self.notifier.scrub(str(exc))
            log.log(logging.INFO if type(exc) is RuntimeError else logging.WARNING, "could not open trade: %s", detail)
            return False, f"not opened: {type(exc).__name__}: {detail}"[:300]
        (report.shadow_opened if shadow else report.opened).append(trade.id)
        self._forward_status(pair, "shadow" if shadow else self.params.run_mode, trade_id=trade.id)
        from app.persistence import models as m  # audit trail: what Zero Delta reported for this trade (section 43)
        for venue in (pair.long_leg.venue_name, pair.short_leg.venue_name):
            for obs in analysis.histories.get(venue, ()):
                self.repo.record(m.ZeroDeltaObservation, trade_id=trade.id, venue_name=venue, timestamp=obs.timestamp,
                              funding_apr=obs.funding_apr,
                              normalized_funding_rate_per_hour=obs.normalized_funding_rate_per_hour)
        self.repo.add_decision(asset=pair.asset, long_venue=pair.long_leg.venue_name,
                                short_venue=pair.short_leg.venue_name, outcome="SHADOW_ENTERED" if shadow else "ENTERED",
                               checks=[], metrics=decision.metrics, trade_id=trade.id)
        return True, ""

    def _forward_status(self, pair, status, reason=None, trade_id=None) -> None:
        """Note a pick's forward-trial status. Only a change is saved, and only the small status record: rewriting
        the whole selection once a minute per waiting pick wrote ~2.5 GB a day (audit 2026-11-13, M3)."""
        key = self._key(pair)
        value = {"status": status, "reason": reason, "trade_id": trade_id}
        self._entry_status[key] = value
        changed = False
        for kind in ("overall", "tradable"):
            for row in self.last_selection.get(kind, []):
                if (row["asset"], row["long"], row["short"]) == key and row.get("forward") != value:
                    row["forward"] = value
                    changed = True
        if changed:
            self.repo.set_selection_forward(self.last_selection.get("at"), {
                selection_key(row): row["forward"] for kind in ("overall", "tradable")
                for row in self.last_selection.get(kind, []) if row.get("forward")})

    async def _admit(self, pair, decision, report, kept) -> bool:
        note = ""
        if decision.outcome is Outcome.ENTER:
            opened, note = await self._try_open(pair, decision, report, kept)
            if opened:
                return True
        # The research trial drops ONLY the discretionary net-edge/portfolio gates. Market safety and Alex's
        # spread, volatility, earnings, sizing and paired-execution rules still apply through the same engine.
        failed = [c for c in decision.checks if not c.passed and c.blocking != "info" and c.name != "expected_net_edge"]
        if self.params.shadow_paper_enabled and self.params.run_mode == "paper" and not failed:
            trial = Decision(Outcome.ENTER,
                             [replace(c, blocking="info") if c.name == "expected_net_edge" else c for c in decision.checks],
                             decision.metrics)
            opened, shadow_note = await self._try_open(pair, trial, report, kept, shadow=True, original=decision)
            if opened:
                return True
            note = shadow_note or note
        if note:
            report.note = note
        # A note about a different hedge of this coin must not leak into this pair's decision.
        self._forward_status(pair, "waiting", ", ".join(filter(None, [", ".join(decision.reasons), note])))
        return False

    async def _score_saved_picks(self, found: dict) -> None:
        """Freeze a week-later result against the ORIGINAL direction and rules, never reselect retrospectively."""
        firsts = {}
        for row in self._due_selections:
            if row.asset in found and row.detail.get("pair"):
                firsts.setdefault(row.asset, PairAnalytics.model_validate(row.detail["pair"]))
        await self._load_bars(set(firsts), firsts)
        from app.persistence.models import as_utc
        for row in self._due_selections:
            start = as_utc(row.run_at).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            end = start + WEEK
            if row.asset not in found or not row.detail.get("pair"):
                if self.clock.now() - start > timedelta(days=HISTORY_KEEP_DAYS):
                    self.repo.score_selection(row.id, {"status": "unavailable", "reason": "asset/history no longer available"})
                continue
            kept = found[row.asset][0]
            if kept.newest is None or kept.newest < end:
                continue
            pair = PairAnalytics.model_validate(row.detail["pair"])
            result = self._simulate(pair, kept, start, end, ResolvedParams.model_validate(row.detail["params"]))
            if result is not None:
                self.repo.score_selection(row.id, {"status": "scored", "scored_at": self.clock.now().isoformat(),
                                                   "result": result, "kind": "out_of_sample_hourly_estimate"})
            elif self.clock.now() - start > timedelta(days=HISTORY_KEEP_DAYS):
                self.repo.score_selection(row.id, {"status": "unavailable", "reason": "history window expired or incomplete"})

    def restore_highlights(self) -> None:
        """Historical highlights survive startup; entry queues require fresh validated provider evidence."""
        self.watch = []
        self._found = {}
        self._market_routes.clear()
        self._clear_entry_candidates()
        self.last_selection = self.repo.latest_selection()
