"""Trading settings, paper-mode defaults and the live safety gate (project.md sections 0.5, 58, 71).

Three kinds of values:
  LOCKED               fixed by project.md. The environment cannot loosen them.
  REQUIRED_BEFORE_LIVE project.md leaves them blank. In paper/testnet mode the bot uses the clearly
                       labelled PAPER_DEFAULTS below so it can run end to end; live mode refuses to
                       start until every one of them is set explicitly in the environment.
  Other                ordinary operational settings.

PAPER_DEFAULTS are the implementer's suggestions for a small, cautious paper run. They are not
facts about any venue and not recommendations for live capital. Every resolved value records where
it came from (`explicit` or `paper_default`) so a report can never pass a default off as a decision.
"""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

D = Decimal

# ---- LOCKED (project.md sections 8, 9, 19, 22, 24, 25, 33, 34) ---------------------------------
LOCKED_MAX_LEVERAGE = D(4)
LOCKED_TWAP_ENTRY_MINUTES = 360
LOCKED_TWAP_MAX_CHILD_USD = D(100)
LOCKED_LOW_VOL_MAX_PERCENTILE = D(60)
LOCKED_SPREAD_HORIZON_MINUTES = 480
LOCKED_CONTROLLED_EXIT_RATIO = D("0.30")
LOCKED_CONTROLLED_EXIT_MINUTES = 180
LOCKED_EMERGENCY_EXIT_RATIO = D("0.10")
LOCKED_EMERGENCY_EXIT_SECONDS = 60

LIVE_CONFIRMATION_PHRASE = "I_UNDERSTAND_LIVE_ORDERS_USE_REAL_FUNDS"

REQUIRED_BEFORE_LIVE = (
    "target_notional_per_leg_usd", "target_leverage",
    "rv_window_minutes", "basis_vol_window_minutes", "vol_percentile_lookback_days", "vol_min_observations",
    "min_expected_net_edge_bps", "max_allowed_slippage_bps", "min_required_book_depth_multiplier",
    "max_market_data_age_ms",
    "max_delta_imbalance_usd", "max_delta_imbalance_ratio", "delta_hedge_timeout_ms",
    "min_liquidation_distance_pct", "max_margin_utilization_pct",
    "max_concurrent_trades", "max_total_gross_notional_usd", "max_notional_per_venue_usd",
    "max_notional_per_asset_usd",
    "normal_exit_policy",
    "max_daily_realized_loss_usd", "max_consecutive_losses", "loss_reentry_cooldown_minutes",
)

# Paper-only suggestions. Each has a one-line reason so a reviewer can challenge it.
PAPER_DEFAULTS: dict[str, tuple[object, str]] = {
    "target_notional_per_leg_usd": (D(1000), "10 child slices of $100 per leg over the 6 h TWAP"),
    "target_leverage": (D(4), "the task spec: leverage 4x (each side's account holds notional / 4, see paper_account_equity_multiple)"),
    "rv_window_minutes": (60, "one hour of 1-minute returns"),
    "basis_vol_window_minutes": (60, "matches the realised-volatility window"),
    "vol_percentile_lookback_days": (1, "1 day requested; one REST call returns at most 999 one-minute candles (Bybit's cap, applied to every venue), so the window is about 16.6 h"),
    "vol_min_observations": (500, "rolling-window samples needed before a percentile is trusted"),
    "min_expected_net_edge_bps": (D(10), "of one leg's notional, after fees, slippage and basis cost"),
    "max_allowed_slippage_bps": (D(5), "per child slice, per leg"),
    "min_required_book_depth_multiplier": (D(5), "visible depth on the consumed side must be 5x the child size"),
    "max_market_data_age_ms": (3000, "REST polling: reject books older than 3 s"),
    "max_delta_imbalance_usd": (D(50), "half of one child slice"),
    "max_delta_imbalance_ratio": (D("0.05"), "5 % of the larger leg"),
    "delta_hedge_timeout_ms": (10_000, "time allowed to complete a missing hedge before flattening"),
    # Both are BACKSTOPS behind the spec's equity exits. At 4x the 30 % equity exit fires near a 17.5 % adverse move,
    # the 10 % exit near 22.5 % and liquidation sits near 24.5 %, so anything tighter would pre-empt the spec's rules.
    "min_liquidation_distance_pct": (D(1), "backstop: mark within 1 % of the liquidation price (the 10 % exit normally fires first)"),
    "max_margin_utilization_pct": (D(80), "backstop: maintenance margin / equity (the venues' margin ratio; 100 % = liquidation)"),
    "max_concurrent_trades": (2, "small book while everything is unproven"),
    "max_total_gross_notional_usd": (D(10_000), "sum of both legs of all open trades"),
    "max_notional_per_venue_usd": (D(5_000), "any single venue"),
    "max_notional_per_asset_usd": (D(5_000), "any single underlying"),
    "normal_exit_policy": ("edge_decay", "exit when the net funding edge decays; see the exit fields"),
}

# Not in the REQUIRED_BEFORE_LIVE list of the spec but needed by the design (also paper suggestions).
DESIGN_DEFAULTS: dict[str, tuple[object, str]] = {
    "expected_hold_hours": (D(72), "horizon used to turn hourly funding into expected income"),
    "normal_exit_edge_floor_bps_per_hour": (D(0), "exit when net funding per hour is at or below this"),
    "normal_exit_confirm_minutes": (60, "the decay must persist this long before exiting"),
    "max_hold_hours": (168, "hard cap on holding time under edge_decay"),
    # Live 2026-10-02: the per-slice spread and volatility gates held AERO at 6 of 10 slices for 44 h after its funding
    # edge had gone to zero, and nothing ended the entry. After this long the entry keeps what it has and the normal
    # exit rules (edge decay, max hold) decide whether the reduced position stays open.
    "max_entry_hours": (12, "an entry still unfinished after this long (twice the locked 6 h TWAP) stops and keeps what it holds"),
    "normal_exit_duration_minutes": (120, "paired TWAP reduction time for a normal exit"),
    # One sweep cycle is about 7 min of sweeping plus the 15 min pause: a shorter limit would leave the one-minute watch
    # blocked on "Zero Delta data stale" for part of every cycle while the direct venue data is perfectly fresh.
    # Dash source only: the PostgreSQL source replaces this and scan_interval_seconds (bootstrap.py: hourly sweeps,
    # 60 + refresh minute + grace minutes of allowed age).
    "zero_delta_max_age_seconds": (1800, "Zero Delta data older than this blocks new entries (one sweep cycle + margin)"),
    "zero_delta_history_max_lag_hours": (D(3), "hourly chart data whose newest point is older than this is stale"),
    "selection_count": (3, "how many pairs are highlighted and replayed each scan; also the shadow trial capacity"),
    "selection_metric": ("mean", "pairs are ranked by their 7-day average funding edge; 'median' is the alternative"),
    "simulation_slippage_bps": (D(2), "assumed slippage per fill in the 7-day simulation (each leg, entry and exit)"),
    # Zero Delta groups markets by ticker, and a ticker can name two different assets (live 2026-09-30: "BB" is
    # BounceBit at $0.0096 on Binance and BlackBerry stock at $8.67 on Trade.xyz). Two legs whose prices differ by
    # more than this are not a hedge of one underlying; a real cross-venue basis is far below 1 %.
    "max_leg_price_gap_pct": (D(5), "both legs must price the same underlying: mid prices within 5 % of each other"),
    "scan_interval_seconds": (900, "dash source: pause between full sweeps of every coin (PostgreSQL source: hourly)"),
    "sweep_concurrency": (2, "coins fetched from Zero Delta at the same time: gentle on its servers"),
    "sweep_delay_seconds": (D("0.3"), "pause after each coin request, to stay well inside Zero Delta's rate limits"),
    "paper_account_equity_multiple": (D(1), "simulated equity per side = notional / leverage x this; 1 = a true 4x account"),
    "selection_one_per_asset": (True, "show one highlighted pair per coin; entry checks can consider alternatives"),
    "selection_require_live_edge": (True, "a candidate's provider funding snapshot must still have a positive edge"),
    "earnings_blackout_days": (3, "the task spec: no stock trade within 2-3 days of earnings; 3 is the cautious end"),
    "entry_slice_gates": (True, "the 8 h median-funding spread rule and low-vol score are re-checked before EVERY TWAP slice"),
    "watch_interval_seconds": (60, "waiting entry candidates are rechecked on this cadence"),
    "shadow_paper_enabled": (True, "eligible pairs also get rule-only forward paper trials when the net-edge or portfolio gate blocks"),
    "zero_delta_mismatch_tolerance_per_hour": (D("0.00002"), "fraction/h (0.002 %/h, about 17 % APR) before ZERO_DELTA_EXCHANGE_MISMATCH"),
    "paper_execution_mode": ("taker", "paper-only execution mode: taker (default), hybrid_maker, or maker (live stays taker)"),
    "paper_maker_timeout_seconds": (20, "passive maker order wait timeout in seconds before cancel/fallback"),
    "paper_maker_poll_seconds": (D("1"), "polling interval in seconds while waiting for a passive maker fill"),
    "paper_maker_adverse_selection_bps": (D("1.5"), "adverse-selection haircut in bps applied to passive maker fills"),
    "horizon_estimator": ("strict_median", "supported-horizon estimator: strict_median (default, live-locked) or gap_tolerant"),
    "horizon_bridge_max_gap_hours": (2, "max non-positive/missing gap hours bridged under gap_tolerant horizon estimation"),
    "require_same_funding_interval": (False, "reject pairs whose long and short funding settlement intervals differ"),
    "asymmetric_interval_edge_surcharge_bps": (D(0), "extra required net edge in bps when long and short funding intervals differ"),
    "entry_settlement_buffer_minutes": (0, "wait if either leg settles within this many minutes of entry (0 = disabled)"),
    "fast_exit_confirm_minutes": (15, "confirmation window in minutes for the optional fast edge-decay exit"),
    "exit_settlement_grace_minutes": (0, "defer normal edge-decay exit if a positive settlement is within this many minutes (0 = disabled)"),
    "vol_max_missing_1m_candles": (0, "paper-only tolerance for missing 1-minute candles per leg in low-vol scoring (live stays 0)"),
}

# Optional nullable entry/exit filters (None = disabled; not required before live).
OPTIONAL_FILTERS = (
    "min_positive_edge_ratio",
    "min_median_7d_apr_pct",
    "max_round_trip_crossing_spread_bps",
    "min_entry_mid_basis_bps",
    "entry_max_hours_to_first_settlement",
    "fast_exit_edge_floor_bps_per_hour",
)

# Taker/maker fees are NOT public API data. These are unverified paper assumptions
# (standard public tier, section 20 forbids treating them as verified).
PAPER_FEES_BPS: dict[str, tuple[D, D]] = {
    "binance_usdt_m": (D(5), D(2)),
    "bybit_linear": (D("5.5"), D(2)),
    "hyperliquid": (D("4.5"), D("1.5")),
    "hyperliquid:xyz": (D("4.5"), D("1.5")),  # Trade.xyz HIP-3 dex on Hyperliquid
    "okx_swap": (D(5), D(2)),  # Lv1 USDT swaps, okx.com/help/how-to-calculate-the-contract-transaction-fee
    "blofin_swap": (D(6), D(2)),  # lowest tier, blofin.com/fees (checked 2026-09-30)
    # MEXC's API schedule (effective 2026-06-01) overrides its web/app rates: the bot trades through the API.
    "mexc_contract": (D(8), D(6)),
    # Gate: its public contract rows carry taker 0.075 %; the VIP0 page was not confirmed, so the higher figure is used.
    "gate_usdt": (D("7.5"), D(2)),
    "bitget_usdt": (D(6), D(2)),  # standard USDT-M futures tier; not confirmed from an account
}
DEFAULT_PAPER_FEE_BPS = (D(6), D(2))  # for any venue not listed above


def paper_fee_bps(venue_name: str | None) -> tuple[Decimal, Decimal]:
    """Return unverified paper-mode (taker_bps, maker_bps) assumptions for a venue adapter name."""
    if not venue_name:
        return DEFAULT_PAPER_FEE_BPS
    return PAPER_FEES_BPS.get(venue_name, DEFAULT_PAPER_FEE_BPS)


def paper_fee_fractions(venue_name: str | None) -> tuple[Decimal, Decimal]:
    """Return unverified paper-mode (taker_fraction, maker_fraction) rates for a venue adapter name."""
    taker_bps, maker_bps = paper_fee_bps(venue_name)
    return taker_bps / D(10_000), maker_bps / D(10_000)


class ResolvedParams(BaseModel):
    """Every parameter the engine reads, with no missing values."""

    model_config = ConfigDict(frozen=True)

    run_mode: Literal["paper", "testnet", "live"]
    # locked
    max_allowed_leverage: Decimal
    twap_entry_duration_minutes: int
    twap_max_child_notional_usd: Decimal
    low_vol_max_percentile: Decimal
    funding_screening_horizon_minutes: int
    controlled_exit_equity_ratio: Decimal
    controlled_exit_duration_minutes: int
    emergency_exit_equity_ratio: Decimal
    emergency_exit_target_seconds: int
    # required before live
    target_notional_per_leg_usd: Decimal
    target_leverage: Decimal
    rv_window_minutes: int
    basis_vol_window_minutes: int
    vol_percentile_lookback_days: int
    vol_min_observations: int
    min_expected_net_edge_bps: Decimal
    max_allowed_slippage_bps: Decimal
    min_required_book_depth_multiplier: Decimal
    max_market_data_age_ms: int
    max_delta_imbalance_usd: Decimal
    max_delta_imbalance_ratio: Decimal
    delta_hedge_timeout_ms: int
    min_liquidation_distance_pct: Decimal
    max_margin_utilization_pct: Decimal
    max_concurrent_trades: int
    max_total_gross_notional_usd: Decimal
    max_notional_per_venue_usd: Decimal
    max_notional_per_asset_usd: Decimal
    normal_exit_policy: str
    # design parameters
    expected_hold_hours: Decimal
    normal_exit_edge_floor_bps_per_hour: Decimal
    normal_exit_confirm_minutes: int
    max_hold_hours: int
    max_entry_hours: int
    normal_exit_duration_minutes: int
    zero_delta_max_age_seconds: int
    zero_delta_mismatch_tolerance_per_hour: Decimal
    zero_delta_history_max_lag_hours: Decimal
    selection_count: int
    selection_metric: str
    simulation_slippage_bps: Decimal
    max_leg_price_gap_pct: Decimal
    scan_interval_seconds: int
    sweep_concurrency: int
    sweep_delay_seconds: Decimal
    paper_account_equity_multiple: Decimal
    selection_one_per_asset: bool
    selection_require_live_edge: bool
    earnings_blackout_days: int
    entry_slice_gates: bool
    watch_interval_seconds: int
    shadow_paper_enabled: bool
    paper_execution_mode: Literal["taker", "hybrid_maker", "maker"] = "taker"
    paper_maker_timeout_seconds: int = 20
    paper_maker_poll_seconds: Decimal = D("1")
    paper_maker_adverse_selection_bps: Decimal = D("1.5")
    horizon_estimator: Literal["strict_median", "gap_tolerant"] = "strict_median"
    horizon_bridge_max_gap_hours: int = 2
    require_same_funding_interval: bool = False
    asymmetric_interval_edge_surcharge_bps: Decimal = D(0)
    entry_settlement_buffer_minutes: int = 0
    fast_exit_confirm_minutes: int = 15
    exit_settlement_grace_minutes: int = 0
    vol_max_missing_1m_candles: int = 0
    # Optional nullable entry/exit filters (None = disabled; provenance "unconfigured" when unset)
    min_positive_edge_ratio: Decimal | None = None
    min_median_7d_apr_pct: Decimal | None = None
    max_round_trip_crossing_spread_bps: Decimal | None = None
    min_entry_mid_basis_bps: Decimal | None = None
    entry_max_hours_to_first_settlement: Decimal | None = None
    fast_exit_edge_floor_bps_per_hour: Decimal | None = None
    # None means unconfigured in paper mode, never a guessed risk budget. Explicit values required for live.
    max_daily_realized_loss_usd: Decimal | None = None
    max_consecutive_losses: int | None = None
    loss_reentry_cooldown_minutes: int | None = None
    # provenance: field name -> "explicit" | "paper_default" | "provider_default" | "locked" | "unconfigured"
    provenance: dict[str, str] = Field(default_factory=dict)


class TradingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    run_mode: Literal["paper", "testnet", "live"] = "paper"
    live_trading_enabled: bool = False
    live_trading_confirmation: str = ""
    # "ALL" = every coin Zero Delta lists (the default); or a comma separated list such as BTC,ETH,SOL
    scan_assets: Annotated[list[str], NoDecode] = ["ALL"]
    # coins never scanned, e.g. equity or commodity tickers that project.md section 2 puts out of scope
    exclude_assets: Annotated[list[str], NoDecode] = []
    # exchanges never used for a new trade (selection, verification, price lookups), e.g. one that refuses this
    # machine's region: a Zero Delta venue name ("BloFin USDT") or a whole exchange ("BloFin" = USDT and USDC)
    exclude_venues: Annotated[list[str], NoDecode] = []
    database_url: str = "sqlite:///data/arbitrage.db"
    admin_api_token: str | None = None
    telegram_enabled: bool = False
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None
    telegram_commands_enabled: bool = False
    telegram_allowed_user_id: str | None = None  # private-chat sender; not inferred from the alert destination
    # Real-money /open live from Telegram needs this too, on top of RUN_MODE=live and the live gate (section 0.5).
    telegram_live_commands_enabled: bool = False
    # Lowest severity sent to Telegram (every alert is still stored and logged): info | warning | critical
    telegram_min_severity: Literal["info", "warning", "critical"] = "info"
    bybit_stream_candles: bool = False  # opt-in public 1m feed for paper mode

    # locked (cannot be loosened)
    max_allowed_leverage: Decimal = LOCKED_MAX_LEVERAGE
    twap_entry_duration_minutes: int = LOCKED_TWAP_ENTRY_MINUTES
    twap_max_child_notional_usd: Decimal = LOCKED_TWAP_MAX_CHILD_USD
    low_vol_max_percentile: Decimal = LOCKED_LOW_VOL_MAX_PERCENTILE
    funding_screening_horizon_minutes: int = LOCKED_SPREAD_HORIZON_MINUTES
    controlled_exit_equity_ratio: Decimal = LOCKED_CONTROLLED_EXIT_RATIO
    controlled_exit_duration_minutes: int = LOCKED_CONTROLLED_EXIT_MINUTES
    emergency_exit_equity_ratio: Decimal = LOCKED_EMERGENCY_EXIT_RATIO
    emergency_exit_target_seconds: int = LOCKED_EMERGENCY_EXIT_SECONDS

    # required before live (None = not set by the user)
    target_notional_per_leg_usd: Decimal | None = None
    target_leverage: Decimal | None = None
    rv_window_minutes: int | None = None
    basis_vol_window_minutes: int | None = None
    vol_percentile_lookback_days: int | None = None
    vol_min_observations: int | None = None
    min_expected_net_edge_bps: Decimal | None = None
    max_allowed_slippage_bps: Decimal | None = None
    min_required_book_depth_multiplier: Decimal | None = None
    max_market_data_age_ms: int | None = None
    max_delta_imbalance_usd: Decimal | None = None
    max_delta_imbalance_ratio: Decimal | None = None
    delta_hedge_timeout_ms: int | None = None
    min_liquidation_distance_pct: Decimal | None = None
    max_margin_utilization_pct: Decimal | None = None
    max_concurrent_trades: int | None = None
    max_total_gross_notional_usd: Decimal | None = None
    max_notional_per_venue_usd: Decimal | None = None
    max_notional_per_asset_usd: Decimal | None = None
    normal_exit_policy: str | None = None

    # design parameters (defaults come from DESIGN_DEFAULTS)
    expected_hold_hours: Decimal | None = None
    normal_exit_edge_floor_bps_per_hour: Decimal | None = None
    normal_exit_confirm_minutes: int | None = None
    max_hold_hours: int | None = None
    max_entry_hours: int | None = None
    normal_exit_duration_minutes: int | None = None
    zero_delta_max_age_seconds: int | None = None
    zero_delta_mismatch_tolerance_per_hour: Decimal | None = None
    zero_delta_history_max_lag_hours: Decimal | None = None
    selection_count: int | None = None
    selection_metric: str | None = None
    simulation_slippage_bps: Decimal | None = None
    max_leg_price_gap_pct: Decimal | None = None
    scan_interval_seconds: int | None = None
    sweep_concurrency: int | None = None
    sweep_delay_seconds: Decimal | None = None
    paper_account_equity_multiple: Decimal | None = None
    selection_one_per_asset: bool | None = None
    selection_require_live_edge: bool | None = None
    earnings_blackout_days: int | None = None
    entry_slice_gates: bool | None = None
    watch_interval_seconds: int | None = None
    shadow_paper_enabled: bool | None = None
    paper_execution_mode: Literal["taker", "hybrid_maker", "maker"] | None = None
    paper_maker_timeout_seconds: int | None = Field(default=None, ge=1, le=120)
    paper_maker_poll_seconds: Decimal | None = Field(default=None, ge=D("0.1"), le=D("10"), allow_inf_nan=False)
    paper_maker_adverse_selection_bps: Decimal | None = Field(default=None, ge=D(0), le=D(50), allow_inf_nan=False)
    horizon_estimator: Literal["strict_median", "gap_tolerant"] | None = None
    horizon_bridge_max_gap_hours: int | None = Field(default=None, ge=0, le=12)
    require_same_funding_interval: bool | None = None
    asymmetric_interval_edge_surcharge_bps: Decimal | None = Field(default=None, ge=D(0), allow_inf_nan=False)
    entry_settlement_buffer_minutes: int | None = Field(default=None, ge=0, le=30)
    fast_exit_confirm_minutes: int | None = Field(default=None, ge=1, le=1440)
    exit_settlement_grace_minutes: int | None = Field(default=None, ge=0, le=30)
    vol_max_missing_1m_candles: int | None = Field(default=None, ge=0, le=60)
    # optional nullable entry/exit filters (None = disabled; not required before live)
    min_positive_edge_ratio: Decimal | None = Field(default=None, ge=D(0), le=D(1), allow_inf_nan=False)
    min_median_7d_apr_pct: Decimal | None = Field(default=None, ge=D(0), allow_inf_nan=False)
    max_round_trip_crossing_spread_bps: Decimal | None = Field(default=None, gt=D(0), allow_inf_nan=False)
    min_entry_mid_basis_bps: Decimal | None = Field(default=None, allow_inf_nan=False)
    entry_max_hours_to_first_settlement: Decimal | None = Field(default=None, gt=D(0), allow_inf_nan=False)
    fast_exit_edge_floor_bps_per_hour: Decimal | None = Field(default=None, allow_inf_nan=False)
    max_daily_realized_loss_usd: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_consecutive_losses: int | None = Field(default=None, ge=1)
    loss_reentry_cooldown_minutes: int | None = Field(default=None, ge=0)

    # Stock earnings calendar: automatic (Nasdaq's public calendar) plus an optional CSV of symbol,date rows that
    # adds dates the automatic source cannot know (for example Korean or Hong Kong listed stocks).
    earnings_auto_fetch: bool = True
    earnings_calendar_file: str | None = None

    # ---- locked-value guards -------------------------------------------------------------------
    @field_validator("max_allowed_leverage")
    @classmethod
    def _lev(cls, v: Decimal) -> Decimal:
        if v > LOCKED_MAX_LEVERAGE:
            raise ValueError("MAX_ALLOWED_LEVERAGE is locked at 4")
        return v

    @field_validator("twap_max_child_notional_usd")
    @classmethod
    def _child(cls, v: Decimal) -> Decimal:
        if v > LOCKED_TWAP_MAX_CHILD_USD or v <= 0:
            raise ValueError("TWAP_MAX_CHILD_NOTIONAL_USD is locked at a maximum of 100")
        return v

    @field_validator("low_vol_max_percentile")
    @classmethod
    def _vol(cls, v: Decimal) -> Decimal:
        if v > LOCKED_LOW_VOL_MAX_PERCENTILE:
            raise ValueError("LOW_VOL_MAX_PERCENTILE is locked at 60 (it may only be lowered)")
        return v

    @field_validator("scan_assets", "exclude_assets", mode="before")
    @classmethod
    def _assets(cls, v):
        if isinstance(v, str):
            v = v.split(",")
        return [a.strip().upper() for a in v if a.strip()]

    @field_validator("exclude_venues", mode="before")
    @classmethod
    def _venues(cls, v):
        from app.exchanges.registry import excluded_venues  # lazy: the adapters are not needed to read settings
        if isinstance(v, str):
            v = v.split(",")
        names = [a.strip() for a in v if a.strip()]
        excluded_venues(names)  # an unknown name is refused here, at start-up
        return names

    @field_validator("selection_metric")
    @classmethod
    def _metric(cls, v):
        if v is not None and v not in ("mean", "median"):
            raise ValueError("SELECTION_METRIC must be 'mean' or 'median'")
        return v

    @field_validator("selection_count")
    @classmethod
    def _count(cls, v):
        if v is not None and not 1 <= v <= 10:
            raise ValueError("SELECTION_COUNT must be between 1 and 10")
        return v

    def model_post_init(self, __context) -> None:
        exact = {
            "funding_screening_horizon_minutes": LOCKED_SPREAD_HORIZON_MINUTES,
            "controlled_exit_equity_ratio": LOCKED_CONTROLLED_EXIT_RATIO,
            "controlled_exit_duration_minutes": LOCKED_CONTROLLED_EXIT_MINUTES,
            "emergency_exit_equity_ratio": LOCKED_EMERGENCY_EXIT_RATIO,
            "emergency_exit_target_seconds": LOCKED_EMERGENCY_EXIT_SECONDS,
        }
        for name, locked in exact.items():
            if getattr(self, name) != locked:
                raise ValueError(f"{name.upper()} is a LOCKED REQUIREMENT ({locked}) and cannot be changed")
        if self.run_mode == "live":
            if self.twap_entry_duration_minutes != LOCKED_TWAP_ENTRY_MINUTES:
                raise ValueError(
                    f"TWAP_ENTRY_DURATION_MINUTES is a LOCKED REQUIREMENT ({LOCKED_TWAP_ENTRY_MINUTES}) in live mode "
                    "and cannot be changed"
                )
        elif not 1 <= self.twap_entry_duration_minutes <= LOCKED_TWAP_ENTRY_MINUTES:
            raise ValueError(
                f"TWAP_ENTRY_DURATION_MINUTES must be between 1 and {LOCKED_TWAP_ENTRY_MINUTES} in {self.run_mode} mode"
            )

    # ---- resolution ----------------------------------------------------------------------------
    def missing_required(self) -> list[str]:
        return [n.upper() for n in REQUIRED_BEFORE_LIVE if getattr(self, n) is None]

    def resolve(self) -> ResolvedParams:
        """Fill blanks from paper defaults. Live mode never fills: it raises if anything is missing."""
        if self.run_mode == "live":
            missing = self.missing_required()
            if missing:
                raise LiveGateError("live mode needs explicit values for: " + ", ".join(missing))
        data: dict[str, object] = {"run_mode": self.run_mode}
        provenance: dict[str, str] = {}
        unconfigured_when_none = (
            "max_daily_realized_loss_usd",
            "max_consecutive_losses",
            "loss_reentry_cooldown_minutes",
            *OPTIONAL_FILTERS,
        )
        for name in ResolvedParams.model_fields:
            if name in ("run_mode", "provenance"):
                continue
            value = getattr(self, name)
            if name in unconfigured_when_none:
                provenance[name] = "explicit" if value is not None else "unconfigured"
            elif name == "twap_entry_duration_minutes":
                provenance[name] = (
                    "explicit"
                    if self.run_mode != "live" and value < LOCKED_TWAP_ENTRY_MINUTES
                    else "locked"
                )
            elif name in PAPER_DEFAULTS or name in DESIGN_DEFAULTS:
                if value is None:
                    value = (PAPER_DEFAULTS.get(name) or DESIGN_DEFAULTS[name])[0]
                    provenance[name] = "paper_default"
                else:
                    provenance[name] = "explicit"
            else:
                provenance[name] = "locked"
            data[name] = value
        params = ResolvedParams(**data, provenance=provenance)
        for name, value in params.model_dump().items():
            if isinstance(value, Decimal) and not value.is_finite():
                raise ValueError(f"{name.upper()} must be finite")
        if (params.expected_hold_hours <= 0 or params.normal_exit_duration_minutes < 0
                or params.normal_exit_confirm_minutes < 0):
            raise ValueError("EXPECTED_HOLD_HOURS must be positive; normal exit durations must be nonnegative")
        if params.min_expected_net_edge_bps < 0:
            raise ValueError("MIN_EXPECTED_NET_EDGE_BPS cannot be negative; use labelled shadow research instead")
        if params.run_mode == "live":
            if not params.entry_slice_gates:
                raise LiveGateError("ENTRY_SLICE_GATES must remain enabled in live mode")
            if params.paper_execution_mode != "taker":
                raise LiveGateError("PAPER_EXECUTION_MODE must remain 'taker' in live mode")
            if params.horizon_estimator != "strict_median":
                raise LiveGateError("HORIZON_ESTIMATOR must remain 'strict_median' in live mode")
            if params.vol_max_missing_1m_candles > 0:
                raise LiveGateError("VOL_MAX_MISSING_1M_CANDLES must remain 0 in live mode")
        for name in ("target_notional_per_leg_usd", "target_leverage", "paper_account_equity_multiple",
                     "watch_interval_seconds", "scan_interval_seconds", "max_hold_hours", "max_entry_hours"):
            if getattr(params, name) <= 0:
                raise ValueError(f"{name.upper()} must be positive")
        if params.max_entry_hours * 60 < params.twap_entry_duration_minutes:
            raise ValueError(
                f"MAX_ENTRY_HOURS ({params.max_entry_hours} h) cannot be shorter than "
                f"TWAP_ENTRY_DURATION_MINUTES ({params.twap_entry_duration_minutes} m)"
            )
        if params.fast_exit_edge_floor_bps_per_hour is not None:
            if params.fast_exit_edge_floor_bps_per_hour > params.normal_exit_edge_floor_bps_per_hour:
                raise ValueError(
                    "FAST_EXIT_EDGE_FLOOR_BPS_PER_HOUR cannot exceed NORMAL_EXIT_EDGE_FLOOR_BPS_PER_HOUR"
                )
            if (params.normal_exit_confirm_minutes > 0
                    and params.fast_exit_confirm_minutes > params.normal_exit_confirm_minutes):
                raise ValueError(
                    "FAST_EXIT_CONFIRM_MINUTES cannot exceed NORMAL_EXIT_CONFIRM_MINUTES when fast exit is enabled"
                )
        if not 2 <= params.earnings_blackout_days <= 3:
            raise ValueError("EARNINGS_BLACKOUT_DAYS must be 2 or 3")
        if params.target_leverage / params.paper_account_equity_multiple > params.max_allowed_leverage:
            raise ValueError("paper account effective leverage cannot exceed MAX_ALLOWED_LEVERAGE (4)")
        if params.target_leverage > params.max_allowed_leverage:
            raise ValueError("TARGET_LEVERAGE cannot exceed MAX_ALLOWED_LEVERAGE (4)")
        return params


class LiveGateError(RuntimeError):
    """Live mode is not allowed to start."""


def check_live_gate(settings: TradingSettings) -> None:
    """Raise LiveGateError unless live orders are explicitly and completely enabled.

    Paper and testnet always pass. Presence of API keys never enables live (section 0.5).
    """
    if settings.run_mode != "live":
        return
    problems = []
    if not settings.live_trading_enabled:
        problems.append("LIVE_TRADING_ENABLED is not true")
    if settings.live_trading_confirmation != LIVE_CONFIRMATION_PHRASE:
        problems.append("LIVE_TRADING_CONFIRMATION does not match the required phrase")
    missing = settings.missing_required()
    if missing:
        problems.append("missing REQUIRED_BEFORE_LIVE values: " + ", ".join(missing))
    if settings.paper_execution_mode not in (None, "taker"):
        problems.append("PAPER_EXECUTION_MODE must remain 'taker' in live mode")
    if settings.horizon_estimator not in (None, "strict_median"):
        problems.append("HORIZON_ESTIMATOR must remain 'strict_median' in live mode")
    if settings.vol_max_missing_1m_candles is not None and settings.vol_max_missing_1m_candles > 0:
        problems.append("VOL_MAX_MISSING_1M_CANDLES must remain 0 in live mode")
    if problems:
        raise LiveGateError("; ".join(problems))
