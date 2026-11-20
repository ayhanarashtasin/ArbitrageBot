# ArbitrageBot architecture

Implementation map, including the November execution-safety fixes. This describes the code, not a profitability guarantee or a claim
that live execution has been production-validated. `project.md` is the authoritative strategy specification.

## Scope and safety boundaries

- **Strategy:** cross-venue perpetual-futures funding arbitrage: long the lower-funding venue, short the
  higher-funding venue, using equal base-asset quantities. Venue basis, funding changes, execution costs,
  collateral, connectivity and liquidation still create risk; delta neutrality does not eliminate these risks.
- **Default:** `RUN_MODE=paper`, `LIVE_TRADING_ENABLED=false`. Real market data, simulated accounts/orders.
  Credentials alone never enable orders. `testnet` is not implemented and is refused at startup.
- **Live:** implemented signed clients exist for Binance, Bybit, MEXC, BloFin and Bitget, USDT-margined
  perpetuals in supported account modes. Live startup requires explicit settings, confirmation, credentials,
  and at least two ready venues. A passing unit test or paper profit is not live execution certification.
- **Research:** shadow trials are paper-only. They may waive the discretionary profitability/portfolio gate,
  but not market safety, earnings, sizing, paired-execution or protective risk requirements.
- No autonomous transfers, withdrawals, borrowing, martingale, or AI trading authority.

Locked requirements retained by the loss-remediation changes:

| Requirement | Implementation |
|---|---|
| More than $5M average 24-hour volume; at least seven complete days | Provider/history eligibility |
| Six-hour automatic paired entry; at most $100 per entry child per leg | `execution/twap.py`, `pair_executor.py` |
| At most 4x leverage | Settings guards and execution |
| Current and historical median funding positive | Direct verifier and entry-slice gates |
| Adverse entry spread covered by eight hours of positive seven-day median funding | Executable spread gate |
| Maximum of the two one-minute volatility percentiles at most 60 | `market_data/volatility.py` |
| Either account at or below 30% of baseline: three-hour controlled exit | Risk engine |
| Either account strictly below 10%: approximately one-minute emergency exit | Risk engine |

The emergency planner can use larger closing children when necessary to meet its target. Timing and a
successful hedge cannot be guaranteed when a venue is unreachable or refuses orders.

## Components and data flow

```mermaid
flowchart TD
    ZD[Zero Delta: Dash or read-only PostgreSQL] --> Provider[Normalized markets and hourly history]
    Provider --> Scanner[Discover, rank, freeze picks, research]
    Public[Direct public venue APIs] --> Verify[Verifier and settlement-aware forecast]
    Scanner --> Verify
    Verify --> Admission[Profit gate, entry guards, portfolio and kill switch]
    Admission --> Engine[Trade engine]
    Public --> Engine
    Engine --> Risk[Deterministic risk engine]
    Risk --> Engine
    Engine --> Pair[Paired executor and TWAP]
    Pair --> Paper[PaperVenue: simulated execution]
    Pair --> Live[LiveVenue and explicitly gated private clients]
    Engine --> Store[Local persistence and audit trail]
    Scanner --> Store
    Store --> API[Monitoring API and dashboard]
    Engine --> API
    Admin[Authenticated operator actions] --> Engine
    Admin --> Verify
```

| Responsibility | Main files |
|---|---|
| Entry point and dependency wiring | `app/main.py`, `app/bootstrap.py` |
| Configuration, clock, health, single-process lock | `app/core/` |
| Venue-independent market types and state transitions | `app/domain/market.py`, `trade.py` |
| Discovery transports, normalization, history validation | `app/providers/zerodelta/` |
| Public market data; signed account/order access | `app/exchanges/`, `app/exchanges/private/` |
| Pair analytics, selection, verification, forecasting and replay | `app/strategy/` |
| Volatility and earnings checks | `app/market_data/` |
| Execution, hedge repair, account simulation and restart recovery | `app/execution/` |
| Admission loss controls, protective decisions, exit policy, kill switch | `app/risk/` |
| Decimal cashflow accounting | `app/accounting/pnl.py` |
| SQLAlchemy models, short transactions and outage buffering | `app/persistence/` |
| Independent scanner, watch and execution loops | `app/workers/` |
| HTTP interface and self-contained monitoring UI | `app/api/` |
| Alerts and optional Telegram delivery | `app/notifications/notifier.py` |
| Read-only checks, observation, operator commands | `app/tools/` |

`bootstrap.build_runtime()` is the composition root. Adapter objects are reused rather than rebuilt
per request. Scanner discovery is independent of active-trade management: losing Zero Delta access
blocks new discovery/admission, not direct-venue risk management or exit planning.

## Discovery and historical evidence

`ZERO_DELTA_ALLOWED_VENUES` scopes new discovery to exact Zero Delta venue labels (case/punctuation-insensitive,
not prefix-matched). The supplied configuration retains Binance, OKX, Bybit, Arcus, Gate, Deribit, Hyperliquid,
Trade.xyz, Lighter and Variational: 10 exchange families, represented by 12 labels because Binance and Bybit
keep both USDT and USDC markets. An unset/empty setting preserves the unrestricted source universe.

The provider filters PostgreSQL summary results and Dash request keys/responses. Pair generation and selection
enforce the scope independently, and the scanner's direct-data lookup cannot use unlisted venues as price fallbacks.
Explicit exact-market reads may retain out-of-scope frozen picks for historical assessment only; they cannot become
new candidates. No history is deleted, and the active-trade engine retains its independent, unfiltered venue lookup
for management and protective exits. This configuration does not add direct adapters or live-order support.

1. **Acquire:** Dash uses authorized session credentials; database mode reads
   `marts.fct_coin_exchange_summary` and bounded exact-market history from `public.perp_market_data`.
   The upstream database is separate from the bot's own persistence database.
2. **Normalize:** preserve exact venue/market identity, settlement currency, source timestamps, rate units,
   each observation's funding interval, and whether funding is predicted or settled. Zero Delta statistics
   use **percent/hour**; direct execution models use **fraction/interval**.
3. **Validate:** apply volume, common-cutoff, freshness, continuity, symbol and compatibility checks. The
   default permits no missing hourly intervals. Gaps are not forward-filled. Unknown facts fail closed.
4. **Select:** rank by the configured seven-day mean or median; no invented weighted score. By default
   highlight one pair per asset and require a positive current provider edge. Unsupported venues stay explicitly
   unavailable. Highlight limits affect display and replay, not entry eligibility.
5. **Freeze:** save selected direction, evidence and parameters. Retain 14 days for historical diagnostics
   and original-direction week-later assessment. Saved picks and overlapping windows are not independent returns.
6. **Verify:** check eligible pairs from the validated shortlist in rank order, including alternate venue
   pairs for the same asset. Skip any further pairs for an asset with an open or entering trade. Finish
   metadata, closed one-minute candles, fee/settlement-history reads and earnings clearance
   on both legs before fetching current funding and then both books. Quote freshness is checked after volatility
   calculation, with one bounded refresh; verification time counts toward provider-data age. Compare
   timestamp-compatible provider/direct funding evidence before admission. An unavailable profitability forecast
   waits for evidence; a computed nonpositive/insufficient forecast still rejects.
7. **Watch:** recheck waiting candidates on the configured watch cadence; a new sweep replaces the watch list.
   Verify one pair at a time, independent of the existing-trade risk loop. Startup restores only replay highlights
   and requests a fresh sweep to rebuild the entry list. The plan displays the scanner's actual entry routes
   separately from the ranked replay highlights.

The engine serializes new admissions, enforces one unfinished trade per coin, and checks entry permissions and
candidate freshness again after venue setup. Recovery, slices and exits use the stored trade's actual instruments
and never switch venues just because a new pair is ranked higher.

PostgreSQL discovery runs at UTC `:05` by default, with bounded retries and a bounded research shortlist.
Some of the existing shortlist capacity is reserved for alternate executable routes on leading coins.
This is **not** an exhaustive historical search of every raw market. The upstream summary has no authoritative
refresh watermark; coverage of selected raw markets does not prove a completed global refresh.

Public adapters cover Binance, Bybit, OKX, Gate, MEXC, BloFin, Bitget, Hyperliquid and the explicitly mapped
`Trade.xyz` HIP-3 route. Public-data support does not imply live-order support. Unresolved HIP-3 display names
are not guessed into executable markets. Stocks require earnings clearance; crypto does not.

`exchanges/_common.py` provides bounded read retries, reusable HTTP connections, instrument caching and
coalesced closed-candle reads until the candle boundary. Executable books are not served from that candle cache.
Persistent stale books still pause entry. Timeouts, rate limits, and provider gaps remain external constraints;
the bot must not loosen safety limits merely to trade more often.

## Settlement-aware profitability

Implemented in `app/strategy/economics.py`, shared through `verification.entry_economics()`.

### Horizon and rates

- `EXPECTED_HOLD_HOURS` is a forecast ceiling, **not** a promise of full-size income.
- The ceiling is bounded by `MAX_HOLD_HOURS` and the median duration of historical positive-edge runs.
  A run of `n` adjacent positive hourly observations spans `n - 1` supported hours. A missing timestamp breaks
  the run. An isolated positive observation supports zero duration. The last run is an observed, potentially
  censored run—not proof of its remaining future life.
- The estimated edge is capped at the lower of current direct funding, seven-day mean and seven-day median.
  The cap increases the long-side cost/decreases its receipt rather than improving either venue's cashflow.
- Missing persistence evidence fails closed for additional profit-gated exposure. Wholly positive legacy
  windows can derive a lower-bound duration from their saved longest streak; mixed legacy windows cannot.

This persistence policy is a conservative admission estimate, not a new forced-exit rule, ranking weight,
optimized trading threshold, or statistical guarantee.

### Events, exposure and costs

1. Construct the same common-lot, equal-base entry plan used by execution.
2. Use **each venue's published next-settlement timestamp** and interval. Missing/past clocks wait for
   new evidence instead of assuming a convenient settlement offset.
3. Project settlements on only the quantity scheduled to be open then. Same-time funding is processed
   before same-time entry/reduction orders, matching the engine cycle ordering.
4. Include scheduled normal-exit reductions after the assumed exit trigger; do not accrue funding after
   the last reduction. Future settlement intervals and rates are repeated **estimates**, not confirmed payments.
5. Price long entry/exit and short entry/exit from all four executable book sides. Include both venues'
   entry/exit fees, their bid/ask/depth friction, and an adverse mid-basis buffer. Do not credit favorable
   basis convergence or charge entry VWAP impact a second time.
6. Admit a profit-gated trade only when the available forecast has positive net income and meets
   `MIN_EXPECTED_NET_EDGE_BPS` on its planned one-leg reference notional.

Example: a negative-funding short may pay at noon while the offsetting negative-funding long receives
at 16:00. If the projected position closes at 15:55, the forecast includes the debit but **not** the
16:00 receipt—even if the normalized hourly edge is positive.

`Decision.metrics` preserves the model version, clocks, intervals, planned entries, horizon, effective
exposure, estimated funding, costs and break-even diagnostics. `breakeven_hours` remains a **linear diagnostic**;
`settlement_breakeven_hours` is the first modeled settlement timestamp where combined funding covers modeled
round-trip costs, or `unreachable`. Neither guarantees that later funding remains favorable.

### Incremental entry checks

Each profit-gated child reruns the forecast on **that new slice**, with current funding, fees and books.
Past fees are sunk costs and do not justify increasing exposure. Waiting and restart do not renew the
original admission forecast deadline. Failed profitability pauses growth; existing hedge and risk/exit
management continue. Paper shadow research retains its explicit profitability override, but not a waiver
of funding-clock, book, volatility, earnings or execution-safety checks.

## Paired execution and state machine

The primary normal lifecycle is:

```text
DISCOVERED → VALIDATING_HISTORY → DIRECT_VERIFYING → ENTRY_READY
    → ENTERING → HEDGED_OPEN → EXIT_PENDING → EXITING → CLOSED
```

The scanner records many rejections/waits as decisions **before** creating any trade. Persisted admission
transitions describe an already-verified hedge. Normal states can also pass through `WAITING_FOR_LOW_VOL`;
controlled/emergency exits route to `EXITING`. Exposed trades can enter `DEGRADED`, `RECONCILING`, `ERROR`
or `MANUAL_INTERVENTION_REQUIRED`. `app/domain/trade.py` validates allowed transitions.

`PairExecutor` persists every order intent before submission, submits both legs concurrently, records the
submission gap, and retains uncertain/nonterminal orders (including repair orders) through restart.
Only a final accounted order or explicit absence resolves uncertainty; authentication/lookup failures do not.
Client order IDs encode trade, phase, slice, leg and attempt. Later executions update one cumulative ledger
aggregate per order. Restored exits retain their plan/progress even through degraded/reconciling/error states.
A failed/partial hedge blocks the next unsafe slice; repair completes the missing hedge or flattens the excess.

Entry gates recheck spread, funding, volatility, freshness, depth, slippage and earnings on the minute watch
cadence. Entry delays are persisted. An unfinished entry ends at `MAX_ENTRY_HOURS`, retaining its safe partial
hedge, or earlier after confirmed edge decay. A never-filled entry closes as `no_fills`.

Paper execution walks current order books, rounds valid quantities, charges labelled assumed fees and applies
simulated funding. Each trade/leg has a dedicated paper account so baseline equity is clean. Live execution uses
the corresponding signed client, account records and reconciliation; paper accounts do not prove live fillability.

## Admission controls and risk management

### Entry-only controls

`app/risk/admission.py` reads closed-trade ledger evidence, not a volatile in-memory loss counter:

| Setting | Meaning |
|---|---|
| `MAX_DAILY_REALIZED_LOSS_USD` | Block at/beyond this UTC-day realized **net** loss; positive realized results offset losses |
| `MAX_CONSECUTIVE_LOSSES` | Block after this many consecutive losing closes; flat records do not reset the streak |
| `LOSS_REENTRY_COOLDOWN_MINUTES` | Wait after a losing close before entering the same asset again, even on a different venue pair |

Limits are checked inside engine admission and before additional entry slices. They are isolated by runtime
mode and shadow/profit-gated group. None is silently assigned a risk budget: unset is **unconfigured in paper**
and prevents live startup. Cooldown may explicitly be zero; the other configured limits must be positive.
Configured guards fail closed if accounting evidence cannot be read or validated.

Daily realized loss is **not** an unrealized drawdown or a maximum possible loss guarantee. The daily window
rolls at UTC midnight. A consecutive-loss guard can remain blocked pending operator acknowledgement.

`POST /admin/reset-loss-guards` requires the admin token, actor and reason. It atomically audits and resets
the current mode's observation baseline, including its daily-loss baseline. It does not erase history,
change limits, release a kill-switch pause, enable live trading or send orders. Do not acknowledge losses
automatically. A failed database transaction is not buffered into a delayed reset.

### Protective controls

`app/risk/engine.py` selects one highest-priority action:

1. Liquidation/margin danger.
2. Either side strictly below the 10% baseline-equity threshold.
3. Severe unresolved delta imbalance.
4. Venue/order-state failure or stale market data.
5. Controlled-equity exit, or moderate delta repair subordinate to that exit.
6. Normal exit signal.
7. Continue holding.

The normal `edge_decay` policy confirms an edge at/below its configured floor for the configured duration,
or triggers at maximum hold. It watches entry as well as holding. Its confirmation timer is persisted so
a restart cannot silently restart the countdown. Profit forecasts do not delay a protective exit to recover fees.

The authenticated kill switch separately supports pause-new-entries and emergency-flatten. Flatten is latched;
clearing the latch does not resume entry. Entry loss guards never prevent a reduce-only protective exit.

Entry permission is checked again after asynchronous gates/sizing and before submission. Live equity uses
the same fresh book as the observation, not a previous cached mark. One-minute volatility inputs must be
ordered, unique, continuous, closed, positive and recent (latest close at most two minutes old).

Emergency exits independently reduce readable legs without requiring the other venue's book. Unknown
orders block further closes on their own leg until resolved/cancelled; missing venues remain pending and
are retried rather than silently treated as flat. This may leave temporary one-sided exposure. Per-trade
service loops are independent; recovery and late-funding work run separately. Slow steps, outstanding
manual/unmanaged recovery, and exit outages remain unhealthy. Exchange delays cannot be bounded by code.

## Accounting and reporting

`app/accounting/pnl.py` computes with `Decimal`:

```text
net P&L = long trading P&L + short trading P&L
        + funding received − funding paid − trading fees − other explicit costs
```

Trading P&L is sell cashflows minus buy cashflows, plus marks for residual positions. Slippage is an
informational estimate already embedded in fill prices; it is **not deducted twice**.

- Closed trades retain their saved final ledger P&L; remediation does not rewrite past losses.
- Newly closed live trades retain a 24-hour read-only late-funding reconciliation window. Transaction IDs
  deduplicate late postings and corrections are atomic/audited; only settlements during that trade's
  lifetime are admitted. `funding_pending` is shown until a successful read after the window. Failed reads
  remain pending/unhealthy. Closing state, P&L and this pending work are saved in one transaction.
- Open `money.net` is mark-to-market before future closing costs. Missing recent marks produce an
  unavailable valuation, not a fabricated position-sized loss or a falsely complete portfolio total.
- `money.net_after_estimated_exit_costs` separately estimates an immediate close using the full-position
  depth of the latest price check and the available fee assumptions. Display values count a check as current
  for `CURRENT_PRICE_MAX_AGE` (60 s; a hedged trade is re-priced every 15 s); orders keep the 3 s data limit.
  A venue that missed the latest check, missing depth/fees or stopped checks return unavailable. A planned TWAP
  close can execute differently; this estimate is not realized profit or a guaranteed fill.
- Paper funding records are **simulated cashflows**, based on observed estimates. A field named
  `actual_payment` in the simulator is not an exchange-confirmed account transaction. Live funding reads
  actual account transactions. Public rates/fees and paper cashflow agreement do not validate live income.
- `losses` counts negative P&L only. True executed breakevens and no-fill cancellations are distinct;
  no-fill records are excluded from executed-trade win-rate denominators.

Performance API scopes:

| API field | Scope |
|---|---|
| `mode_summary` | Every trade of the current run mode; the Overview's labelled overall result |
| `strategy_summary`, `strategy_cumulative` | Profit-gated trades; the Overview's "Normal trades" row and the profit curve |
| `manual_summary` | Manual trades; the Overview's "Your manual trades" row |
| `research_summary`, `research_cumulative` | Shadow research; the Overview's "Test trades" row |
| `summary`, `cumulative` | Combined legacy scope, explicitly labelled `summary_scope=all_groups` |
| `groups` | Rich summaries under `profit_gated`, `shadow_research` and `manual_paper`, across every run mode |
| `known_net_pnl`, `valuation_complete` | Distinguish priced portions from complete totals |

`app/tools/observe.py --audit` independently rebuilds ledger totals through GET endpoints. It reports
observation-window changes separately from lifetime P&L. It never starts a second trading runtime.

## Persistence and restart recovery

`DATABASE_URL` selects local SQLite or PostgreSQL. SQLite uses WAL and a writer busy timeout; PostgreSQL
is preferred for durable long-running deployment. SQLAlchemy uses short transactions; there is no Redis
dependency or multi-worker production architecture. Run **one bot process per database/account deployment**.

Main entity groups in `app/persistence/models.py`:

- Discovery: summary batches, market snapshots, history coverage, candidates, observations, selections, decisions.
- Trading: trades, legs, TWAP slices, orders, fills, funding payments, positions and equity snapshots.
- Operations: risk events, alerts, audit logs, account snapshots and KV control state.

The current schema is created additively with SQLAlchemy `create_all` and checked indexes, not Alembic.
This remediation uses existing JSON context/audit/KV fields and requires **no schema migration**.
New nullable settings/statistics allow older saved evidence to load without fabricating missing values.

Key trade-context evidence includes `zero_delta`, `params`, `decision`, `shadow`, `entry_plan`,
`entry_delay_s`, `entry_stopped`, `exit`, `exit_progress`, `edge_below_since`, and `last_slice_economics`.
Entry parameters/evidence are frozen for audit; do not assume changing current runtime risk settings changes
that historical snapshot. Saved entry/exit schedules and the original forecast deadline are restored explicitly.

Startup acquires the OS lock in `data/bot.lock`, loads unfinished trades, rebuilds venue legs, reloads
orders/fills/funding and account state, reconciles positions and orders, then resumes only safe states.
Transient rebuild failures are retried; unresolved dangerous state blocks new trades and may need a human.
Do not remove a lock file to run another instance against the same accounts.

During a database outage the engine retains state and buffers bounded writes in memory so protective
management can continue. That buffer is **not durable across process death**. Recovery still needs valid
venue/account evidence, and missing paper history cannot be reconstructed by inventing fills or funding.

## Configuration and operations

- `.env.example` documents settings; keep real `.env` and credentials private. File changes do not deploy
  automatically: the existing process needs an approved restart. Never enable live mode as a deployment side effect.
- Choose the three entry-loss controls before deployment approval. No production dollar budget or cooldown
  recommendation is implied by test-fixture values.
- The default API listens on `127.0.0.1:8000`. Public dashboard/GET routes are not authenticated: use an SSH
  tunnel or an authenticated TLS reverse proxy. Do not expose account/trade data directly to the Internet.
- `scripts/run-tunnel.sh` refuses quick/unacknowledged public tunnels. A named tunnel additionally needs
  a verified Access policy and the explicit operator acknowledgement `CLOUDFLARE_ACCESS_PROTECTED=true`.
- `/health` reports operational component health, **not profitability**. `/state` shows mode, kill switch,
  entry guard blocks, active trades and unconfigured controls. `/api/overview` includes guard settings,
  runtime request/loop diagnostics, discovery evidence and stale/unavailable markers.
- Dashboard HTML is self-contained. Its only write is the authenticated, paper-only Market entry (manual policy, §84); polling is read-only.
- Admin POST routes require `X-Admin-Token`; kill controls also take actor/reason. Token absence disables them. The CLI reads
  the token privately rather than placing it in shell arguments.
- Optional Telegram commands (`app/notifications/telegram_commands.py`, project.md §85). The runner long-polls
  outbound in its own task and accepts only fresh, original private messages and button taps from the configured
  numeric user. `/open paper|live COIN` answers with one button per Market route; a tap (single use, two minutes,
  matched again by venues) calls `Scanner.open_route`, the same manual entry as Market's Open Trade (§84: only
  `MANUAL_SAFETY_CHECKS` block). Paper fills inside the request; live goes through `TradeEngine.open_manual_live`, a
  zero-duration $100-slice plan run by the risk loop. `/close` calls `TradeEngine.request_close` (exit mode
  `manual`). Slow work runs in background tasks so `/flatten` is never queued behind it. State-changing messages
  (`/pause`) are claimed durably; menus live in memory, so a restart expires every button. Polling outages are
  advisory, and outbound alert delivery is a separate setting.
- New `logs/bot.log` and `logs/http.log` timestamps are UTC with `Z`; older unzoned log lines retain their
  original server-local clock. Bot alerts identify their trade. Files rotate and secret query values are masked.
- Docker Compose supplies PostgreSQL, binds the API to localhost and explicitly forces paper/live-disabled mode.

Useful commands, only when appropriate for the environment:

```bash
# Tests use fakes/temporary databases, not production accounts.
python -m pytest

# Read-only monitoring of an ALREADY running process.
python -m app.tools.observe --audit
python -m app.tools.admin check

# Explicit operator actions: they change controls, not code deployment.
python -m app.tools.admin pause --reason "review deployment"
python -m app.tools.admin reset-loss-guards --reason "reviewed incident and approved baseline reset"

# Start only after stopping the old process and approving configuration/deployment.
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Before an approved rollout: back up the database correctly (including active SQLite WAL state), pause
new entries if desired, stop the single existing process cleanly, review settings, deploy, then verify
recovery and ledger audit before explicitly resuming. Starting/restarting is a separate operational decision.

### BotHub deployment

The installed BotHub in `/root/BotHub` embeds this dashboard at `/#/bot/arbitrage` and proxies its
read-only resources under `/bots/arbitrage/`. Its ArbitrageBot connection uses `http://127.0.0.1:8000`
with `/dashboard` as the entry page and `/health` as the availability probe. It does not depend on the
bot's temporary public tunnel address; admin routes and `/state` remain unavailable through the hub.
Detailed trading/data health is shown inside the dashboard, not inferred from the hub's reachable badge.

The installed `arbitrage-bot-cloudflare.service` has `PartOf=arbitrage-bot.service`, so restarting the
bot also restarts its own tunnel and can change that direct public URL. BotHub's separate service/tunnel
need not restart. Static dashboard wording changes are served on reload without a trading-engine restart.

## Testing and known limitations

Tests are under `tests/unit`, `tests/providers`, `tests/strategy`, `tests/exchanges`, `tests/execution`,
`tests/risk`, and `tests/chaos`. Injected clocks and scripted/fake venues make boundary cases reproducible.

Loss-remediation regressions cover:

- Positive hourly edge but a paid settlement before an offsetting receipt.
- Partial TWAP earning exposure and same-timestamp funding/order ordering.
- Four-sided spread/depth costs, missing exit liquidity and unavailable funding clocks.
- Historical run-duration caps and missing-hour run breaks.
- Positive-but-fee-insufficient incremental entries; explicit shadow overrides.
- Fixed forecast deadlines and edge-decay timers across restart.
- Daily/streak/cooldown guards, invalid evidence, group/mode isolation and protected exits.
- Authenticated audited baseline resets, no-fill counting, separate P&L scopes, unavailable marks and closing estimates.
- Existing leverage, equity, spread, volatility, partial-fill, idempotency and recovery safety requirements.

Remaining limits that code alone cannot remove:

1. Historical funding and current rates do not guarantee future funding or profitable live execution.
2. Forecasts repeat current intervals/rates and use present books; future spread, depth, basis and fee tier can change.
3. Historical hourly replays still lack historical venue books, one-minute gates and exact settlement cashflows;
   they remain labelled approximations with current-universe/volume bias, not execution-quality backtests.
4. Paper funding is not independently verified exchange-account income, especially across observation outages.
5. Dedicated paper accounts do not model a single shared, finite-capital exchange portfolio perfectly.
6. REST polling is implemented, not WebSocket/private-stream recovery. Exchange/network outages and upstream
   data gaps must be surfaced and handled conservatively, not hidden by retries or looser safety limits.
7. Live clients and permissions require real account-specific readiness checks and a separately approved rollout.
   Unit tests cannot certify fee tiers, API availability, actual fills or production profitability.
