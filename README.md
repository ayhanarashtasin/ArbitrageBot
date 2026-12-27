# Funding-Rate Arbitrage Bot

Delta-neutral, cross-venue perpetual-futures funding arbitrage. The bot holds a long on the venue where funding is
cheap and a short on the venue where it is high, so price moves cancel and the funding difference is the profit.

> **Status: paper trading by default; live trading is built but off.** Live order placement (Binance, Bybit, MEXC,
> BloFin, Bitget) only starts behind the explicit gate in [Going live](#going-live) and has not yet been exercised with
> real API keys. Testnet is not implemented, and the bot refuses to start in that mode. `project.md` is the
> authoritative specification; if this file and `project.md` disagree, `project.md` wins.

See [architecture.md](architecture.md) for component boundaries, the profitability model, state transitions,
restart behavior, configuration requirements, and remaining live-readiness limitations.

## Aggressive paper profile

[profiles/aggressive-paper.env](profiles/aggressive-paper.env) contains a public set of overrides for an existing
paper installation. Merge only these settings into the private `.env` and retain the venue, account and risk
configuration. Install dependencies from `requirements.txt` with `constraints.txt` and restart the paper service.
The default profile is unchanged. Never use this preset to switch an existing live service into paper mode.

- The PostgreSQL scanner gives available, supported routes priority for all 30 history slots, retaining
  alternatives and filling spare slots with other research candidates. The usual verification checks still apply.
- The entry schedule is 30 minutes with a $50 child cap per leg. At a $1,000 target this usually means 20 paired
  slices spaced 90 seconds apart. Lot sizes and wait checks can change that. The cap also sizes normal reductions.
  Emergency timing, volatility, slippage, price-gap and portfolio limits remain in force.
- The forecast must cover costs plus 3 bp, or 7 bp for unequal settlement intervals. A thinner margin can lead
  to more losses. Measure filled position count and net results after fees together.
- The optional Bybit public feed uses confirmed one-minute candles only. A REST history seeds each window.
  A missing update triggers an overlapping REST repair or a full reload. The feed never provides order prices.
  Inspect `/api/overview` under `runtime_metrics.candle_feeds` and `/state` under `discovery.prefer_executable`.
  Restore your previous paper settings and restart to roll back. Live mode still requires 360-minute entries.

## The plan the bot follows

1. **Identify.** Sweep every coin Zero Delta lists (about 430, most liquid first, a couple at a time with a pause after each request) and read every possible pair with its last 7 days of funding. With the PostgreSQL source (`ZERO_DELTA_SOURCE=postgres`) one sweep runs every hour, `ZERO_DELTA_REFRESH_MINUTE` past the hour, over a history-validated shortlist of `ZERO_DELTA_RESEARCH_PAIR_LIMIT` pairs; with the dash source a sweep reads every listed coin and repeats `SCAN_INTERVAL_SECONDS` (15 minutes) after the last one ends. `SCAN_ASSETS` limits it to chosen coins and `EXCLUDE_ASSETS` skips some. `EXCLUDE_VENUES` keeps whole exchanges out (for example `BloFin`, which refuses some regions).
2. **Select.** Rank all pairs by their 7-day average funding edge and take the best `SELECTION_COUNT` (default 3), naming the
   exchange of each leg. Two lists are kept: the best pairs in the whole market (tradable or not, so it is always clear what
   the best opportunities are) and the best pairs the bot can actually trade (both venues have an adapter, different exchanges).
3. **Simulate honestly.** Keep the full 14 days. Select on week 1 and test the original direction on unseen week 2.
   The selection-week replay is labelled **in-sample diagnostic**, not forward performance. Saved picks freeze their
   direction and parameters, then receive a week-later assessment. Hourly replays include TWAP, fees, slippage, normal
   exits and equity exits when complete prices exist; missing prices explicitly mark equity exits as untested.
4. **Verify and trade.** Check eligible tradable pairs from the validated shortlist in rank order, not just the
    dashboard's top picks. If one pair fails or waits, check the next, including alternatives for the same coin.
    Keep at most one open trade per coin (manual paper trades: one per route, project.md §86). Entry still requires
    executable prices, the spread rule, fees, volatility
    and the Zero Delta cross-check. With `SHADOW_PAPER_ENABLED=true` (default),
    a net-edge or portfolio rejection can instead become a clearly tagged **shadow research** trial in dedicated paper
    accounts. It keeps market safety and Alex's spread/volatility/earnings rules. The original rejection remains recorded.
5. **Watch.** Waiting candidates are rechecked on the watch cadence; every entry slice rechecks volatility, funding and executable
   spread. A new sweep replaces the watch list. After a restart, replay highlights are restored for display; only a
   fresh sweep can supply entry candidates. Existing positions keep their original venues and direction until closed.

The ranking uses one plain metric on purpose: `project.md` forbids inventing a weighted score. Steadiness, sign flips and volume
are shown next to each pick. Each shortlist defaults to one pair per coin and excludes nonpositive current edges.
Fees in the simulation are labelled assumptions, not your account's real ones. Historical tests still use today's volume
and venue universe; they do not reconstruct historical books, venue basis or the 1-minute entry filter. Forward paper
trials use actual current venue data and the same execution/risk engine as gated paper trades.

## What runs today

### Funding-data venue scope

The supplied configuration restricts new discovery and selections to **10 exchange families**: Binance, OKX, Bybit,
Arcus, Gate, Deribit, Hyperliquid, Trade.xyz, Lighter and Variational. Binance and Bybit retain **both USDT and
USDC** markets, making **12 exact Zero Delta venue labels**:

```dotenv
ZERO_DELTA_ALLOWED_VENUES=Binance USDT,Binance USDC,OKX,Bybit USDT,Bybit USDC,Arcus,Gate,Deribit,Hyperliquid,Trade.xyz,Lighter,Variational
```

The allowlist applies to PostgreSQL summary screening and Dash requests/responses, before new pair generation and
selection. Names match exactly (ignoring case/punctuation), not by prefix: `OKX xPerps`, `Ligher on RH`, BloFin,
MEXC, Bitget and all other unlisted venues are outside the new discovery universe. Unset/empty means unrestricted discovery.
`EXCLUDE_VENUES` can still disable direct checks for an otherwise allowed venue. Restart the bot after changing `.env`.

Historical records are not deleted. Original frozen picks may still fetch their exact old markets for week-later
assessment, but these audit-only markets cannot generate new candidates. Existing positions continue to be managed by
the independent, unfiltered direct-venue engine.

This is **data coverage, not new trading support**: Arcus, Deribit, Lighter and Variational have no direct adapters, and
Trade.xyz's market mapping still needs confirmation. All existing verification/live gates remain in force.

### Database-first Zero Delta discovery

Verification finishes slow reference/calendar calls before fetching funding and both execution books. Freshness is
checked after volatility calculation, and elapsed verification time is included in Zero Delta's age. A missing
profitability forecast waits for complete evidence; a computed unprofitable forecast still rejects. These timing
fixes do not relax spread, volatility, profitability or risk limits, or enable shadow/live trading.

`ZERO_DELTA_SOURCE=postgres` uses the owner-provided `marts.fct_coin_exchange_summary` and
`public.perp_market_data`. The existing Dash source remains available with `ZERO_DELTA_SOURCE=dash`.

- Summary rows are **per coin/venue**: screening ranks their **difference**, not the highest individual APR.
- Discovery runs at **:05 UTC each hour** (configurable minute), with at most two bounded retry cycles for failures.
  Waiting candidates keep their watch; existing trades use the independent direct-venue engine.
- The research ceiling defaults to 30 pairs, with capacity reserved for executable routes and their alternates.
  Only their markets and markets required by due frozen selections receive raw-history queries. Entry checks use validated pairs from
  the screened markets only. Final rankings are labelled **best among the validated shortlist**, not an exhaustive
  raw-history ranking of the market. Dash retains its bounded candidate shortlist per coin.
- Every raw query includes the indexed base-coin expression, exact exchange/symbol and time bounds. The default
  server statement budget is 12 s, below the owner's 15 s limit; truncated history is rejected. Cached data re-fetches
  its last hour to incorporate corrections. Different raw symbols are never silently combined.
- Hourly observations use the latest real snapshot in each UTC hour, retaining its original source time. Missing hours
  and conflicting source timestamps remain invalid. Rates use each observation's own interval. Funding kind is retained:
  a historical estimate is not represented as a settled payment, and replay cashflows remain approximations.
- Picks show the largest-hour/top-three contribution to positive edge and the mean without the largest observation.
  These are diagnostics, not a new weighted score or an automatic spike-rejection policy.
- Summary batches and selected evidence are frozen in the **local** database. Today's shortlist is not retrospectively
  used as last week's universe; frozen picks receive their original-direction week-later assessment, including coins
  dropped from current summaries. Batch/pick audit history is retained; monitor local database storage growth.
- The supplied schema has no refresh watermark. The console explicitly labels summary refresh as **unverified** and
  validates the common cutoff of selected raw markets separately; it does not infer global refresh completion from one coin.

**Setup:**

```bash
pip install -e ".[postgres,dev]"
python -m app.tools.zerodelta_db_check --asset BTC --exchange binance_usdt --days 14
python -m app.tools.migrate_zerodelta
```

The check uses `ZERO_DELTA_DATABASE_URL` from the environment; `--prompt-url` accepts it privately in an interactive
terminal. It does not instantiate the trading runtime, write application tables, or access the website. It reports
schema, indexes, bounded raw samples, missing semantics, and (when configured) normalized coverage, query latency and
`EXPLAIN` output. Sampling alone does not establish units: confirm the database definitions with the owner.

Set `ZERO_DELTA_DATABASE_URL` and the six `ZERO_DELTA_DB_*` contract fields listed in `.env.example`: volume unit,
funding unit, interval unit, epoch unit, funding kind and UTC interpretation. Leave unknown facts unset: discovery reports
the missing configuration and admits no new trades. Then set `ZERO_DELTA_SOURCE=postgres` and restart in paper mode.
Browser cookie expiry has no bearing on PostgreSQL credentials or grants. Keep the bot's `DATABASE_URL` separate.

Migration 001 adds only `zerodelta_summary_batches`, using the same SQLAlchemy metadata on SQLite and PostgreSQL;
it is idempotent, and normal startup also creates the additive table. No upstream schema changes are made.

**Live preflight, 2026-10-02:** the supplied access worked and returned 7,118 summary rows. Targeted BTC reads on
Binance USDT, Bybit USDT and Hyperliquid confirmed millisecond epochs matching UTC datetimes, hour-based intervals,
and fraction-valued raw funding (different from the website's percent presentation). Direct venue checks identified
running estimates; `nextfundingtime` was null, so verification uses actual venue funding clocks/settlement history.
Observations arrived near **HH:59**: the common analysis boundary at the following :05 is the preceding completed
hour, while entry freshness uses the original source timestamp. Binance and Hyperliquid retained 337 hourly points;
Bybit had one missing hour and was correctly ineligible under the strict default. Sample history reads took about
2.3–4.4 s including connections; `EXPLAIN` confirmed the base/exchange/datetime index after materializing the bounded
market window. These are representative observations, not a guarantee for every market or future query latency.

| Layer | What it does | Where |
|---|---|---|
| Discover | Zero Delta Premium: per-venue hourly funding history (7 complete days), volume > $5M, pair analytics | `app/providers/zerodelta`, `app/strategy/pairs.py` |
| Verify | Direct venue APIs: funding, order book VWAP, spread rule, fees, slippage, depth, volatility filter, Zero Delta cross-check | `app/exchanges`, `app/strategy/verification.py` |
| Execute | Paired 6 h TWAP, at most $100 per leg per slice, both legs concurrent, hedge repair, idempotent order ids | `app/execution` |
| Protect | Equity, margin, liquidation, delta, connectivity; 30 % controlled exit, 10 % emergency exit, kill switch | `app/risk` |
| Account | Funding, fees, slippage estimate and P&L reported separately; full audit trail | `app/accounting`, `app/persistence` |
| Operate | Health, state, authenticated kill switch, Telegram alerts and paper/live commands, restart recovery | `app/api`, `app/workers`, `app/notifications` |
| Trade live | Signed order and account clients for Binance, Bybit, MEXC, BloFin and Bitget (USDT-margined perps, one-way mode, market orders), read-only readiness check | `app/exchanges/private`, `app/execution/live.py`, `app/tools/live_check.py` |

Paper mode uses **real market data** and a **simulated account** (fills walk the real order book, with fees,
partial fills and funding cash flows). No order ever reaches an exchange. Live mode runs the same engine against real
accounts: see [Going live](#going-live).

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt -c constraints.txt  # the exact versions production runs
pip install -e ".[dev]"
cp .env.example .env                                         # then edit .env (never commit it)
python -m pytest                                             # the full suite needs no network or credentials
python -m app.tools.paper_demo                               # watch a whole simulated trade in seconds
python -m app.tools.paper_demo --scenario crash              # ...or a margin shock, or --scenario partial
python -m app.tools.paper_demo --scenario stoploss           # true 4x account, 30% rule, full 3-hour exit
python -m app.tools.public_check Bitget OKX Gate "MEXC USDT" "BloFin USDT"  # public read-only connector check
python -m app.tools.zerodelta_check BTC --offline            # sanity check from saved fixtures
python -m app.tools.zerodelta_opportunities BTC --offline
python -m app.tools.settle_paper_trade arb0004 --reason venue_excluded  # bot stopped: close a stranded paper trade at
                                                 # its last joint prices (dry run; add --apply to write it)
uvicorn app.main:app --host 127.0.0.1 --port 8000            # paper bot + API
```

Only one bot runs per project folder: a second `uvicorn` start (on any port) is refused at once with the process id of
the first, before it reads the database or calls a venue, because two bots would both manage the same trades. The lock
is `data/bot.lock`; the system frees it when the first bot stops, however it stops, so it never needs deleting.

Docker (bot + PostgreSQL, API bound to localhost):

```bash
cp .env.example .env    # set POSTGRES_PASSWORD, ADMIN_API_TOKEN, ZERO_DELTA_SESSION_COOKIE, ZERO_DELTA_USER_ID
docker compose up -d --build
curl http://127.0.0.1:8000/health
```

### Getting the Zero Delta credentials

Log in at zero-delta.xyz in your browser. Open DevTools, then Application, Cookies, and copy the value of the
`session` cookie into `ZERO_DELTA_SESSION_COOKIE`. Your numeric `user_id` appears in the response of the request
that outputs `store-auth-session` (Network tab, search `user_id`). The cookie expires: when the
`zero_delta_auth_failure` alert fires, log in again and update it. While it is invalid the bot finds no new trades
but keeps managing existing ones.

## What to expect

Funding arbitrage is a fee game. With taker fees on both legs at entry and exit, the funding spread has to be large and
persistent before a trade pays. At the time of the first live check the best executable pairs earned about 9 % APR before
costs, so the bot correctly found **no trade**, and all three assets were in the top decile of recent volatility. Expect the
bot to sit idle most of the time. That is the intended behaviour, not a fault.

Public-data adapters cover Binance, Bybit, Hyperliquid (plus Trade.xyz), OKX, Gate, Bitget, MEXC and BloFin. All execution
is simulated. Unsupported venues are shown with an availability reason; they cannot fabricate a forward fill.

Paper accounts default to $1,000 per side and $250 equity per side (target leverage 4x), with the same base quantity
on both legs rounded to a common lot. The $100 limit is per entry slice, not the total position. These remain configurable
paper assumptions. Research capacity is bounded to `SELECTION_COUNT` simultaneous shadow trials; further picks wait.
The independent margin/liquidation guards use maintenance-margin risk and normally sit behind the
30% controlled / below-10% emergency equity exits. Shadow trials do not consume the gated portfolio's allocation.

Stocks are classified using venue metadata and checked within **±3 calendar days** of earnings. Nasdaq's public
calendar covers US listings; `EARNINGS_CALENDAR_FILE` accepts `SYMBOL,YYYY-MM-DD` rows for other listings. Missing
calendar data blocks stock entry. Crypto has no earnings condition.

Saved-pick windows overlap between sweeps; their estimates are repeated observations, not independent portfolio returns.

## Safety model

- `RUN_MODE=paper`, `LIVE_TRADING_ENABLED=false` by default. API keys never enable live trading.
- Live mode needs the flag, the confirmation phrase, every `REQUIRED_BEFORE_LIVE` value set explicitly **and** API
  credentials for at least two venues. Each venue must also pass its read-only readiness check before it can open a
  trade; with fewer than two ready venues new trades are blocked (open trades are always managed and exited).
- **Live orders are never sent twice.** A timed-out order is looked up by its client order id before anything else;
  after a restart every order is looked up on the venue before it is sent, so an order that reached the venue just
  before a crash is adopted, not repeated.
- **The venue is the truth.** A live leg's equity comes from its own fills, fees and funding (the 30 % / 10 % rules mean
  exactly what they mean in paper mode), and is cross-checked against the venue's position after every cycle: if the two
  ever disagree, the trade goes to DEGRADED until they agree again.
- **One trade per venue symbol**, and none on a symbol the account already holds or has open orders on.
- Locked values (4x leverage, 6 h TWAP, $100 child, 60th percentile, 8 h of 7-day median funding for spread, 30 %/10 % exits, $5M, 7 days) cannot be loosened
  from the environment.
- **Same underlying.** Zero Delta groups markets by ticker, and one ticker can name two assets (live: "BB" is BounceBit
  on Binance and BlackBerry stock on Trade.xyz). Both legs' prices must agree within `MAX_LEG_PRICE_GAP_PCT` (5 %) at
  verification and before every slice, so an "equal quantity" hedge is always one asset against itself.
- **Zero Delta cross-check.** Zero Delta shows the last settled funding rate while venues publish a running estimate
  for the next settlement; a rate agrees when it matches either one. A wrong symbol, interval or sign matches neither.
- **Open-trade profit is never a false number.** If a leg's venue misses a cycle, the trade is valued with that leg's
  last price (up to 5 minutes old, labelled with its age); after that the dashboard shows "price unavailable" instead
  of a total that would leave the leg's whole position out.
- **A locked database cannot stop a sweep.** File SQLite runs in WAL mode (another program reading the file never
  blocks the bot), waits up to 30 s for another writer, and every scanner write is buffered during an outage. Use
  PostgreSQL (docker-compose) for a long-running deployment.
- **Health means healthy.** The engine is green only when its loop completed and no trade is DEGRADED, RECONCILING,
  in ERROR or waiting for a human; health details and alerts show the first line of the error.
- **Stale data.** A book older than `MAX_MARKET_DATA_AGE_MS` is fetched once more before it counts as stale (MEXC
  sometimes serves a cached snapshot); data that stays old still pauses slices at once, with one alert per episode that lasts 30 s or more
  (MEXC's single-cycle blips no longer each raise a warning). Keep the
  PC clock synchronised: a clock that runs ahead makes every venue's data look older than it is.
- **An entry always ends.** The per-slice gates can postpone slices for hours, so an entry still unfinished after
  `MAX_ENTRY_HOURS` (12 h, twice the locked TWAP) stops and keeps what it holds, and an entry whose funding edge has
  decayed (the normal-exit edge rule) stops at once. From there the normal exit rules decide whether the reduced
  position stays open; an entry that never filled is simply closed. (Live: AERO once sat 44 h at 6 of 10 slices with
  zero edge, holding a research slot.)
- **One slow venue cannot freeze the others.** Open trades are stepped together, venue connections stay open for 60 s
  (the default 5 s made every cycle reconnect) and a connect that has not completed in 3 s is retried.
- **Crypto is never held to the earnings calendar.** A venue's own contract label (Binance, Gate, Bitget) decides the
  asset class; venues that list crypto next to stocks (Ondo Perps, Lighter on Robinhood) only decide for unlabelled coins.
- In paper mode, blank `REQUIRED_BEFORE_LIVE` values use **labelled paper defaults** (`app/core/trading_config.py`).
  The startup alert and `/state` list exactly which parameters are defaults, so a default is never mistaken for a decision.
- Zero Delta never triggers an order by itself, and a Zero Delta outage never stops risk management or an exit.
- When information is missing, stale or ambiguous the bot chooses **no trade**.
- The engine keeps trade state in memory and buffers database writes during an outage, so an exit can complete with the
  database down; buffered writes replay in order when it returns.
- Secrets are read from the environment only, never logged, and scrubbed from alerts.

## Dashboard

With the bot running, open **http://127.0.0.1:8000/dashboard**. It refreshes every 5 seconds (**Pause updates**
stops that) and has one focused view per job. Every view has its own address, so links and the Back button work:

| View | Address | What it shows |
|---|---|---|
| Overview | `#/overview` | status, current-mode performance, open trade records, the top three entry routes, and alerts |
| Trades | `#/trades` | trade records by runtime mode (All / Open / Closed / Not opened) and where each trade's profit comes from |
| One trade | `#/trades/<id>` | profit breakdown and entry progress, then tabs: **Summary** (timing, prices, funding payments), **Charts** (profit, funding, each account against the 30 % / 10 % exits, long vs short exposure), **Why it opened** (entry checks, 14-day funding), **Activity** (state changes, grouped risk events, orders) |
| The plan | `#/plan` | **Top tradable plans**: the same top three entry routes as Overview, then all shortlisted routes and their latest checks; separate replay highlights and research track record |
| Scanner | `#/scanner` | last completed scan, current progress, recorded entry blockers, alerts, and all reported coins with pairs (searchable) |
| Market | `#/market` | capped 7-day **average** APR ranking and **Entry → Open Trade** for eligible paper routes |
| Decisions | `#/decisions` | recent exchange checks for all entry candidates, including alternatives (filter passed / waiting / turned down) |
| Settings | `#/settings` | the rules from the specification, the paper-mode choices, the health of each part |

Open trades show profit "so far" (valued at current prices, before closing costs). An open trade is re-priced every
15 s; its page says when the prices were checked and estimates the cost of closing now. If an exchange misses an update,
or the checks stop for a minute, the value uses its last price (labelled with its age) and then shows "price
unavailable" instead of a wrong number.
Rankings show their publication time in UTC. Exchange check times are separate from provider snapshots. A failed
dashboard request is labelled and does not stop other panels from updating.
The monitoring panels are read-only. The dashboard has a dark and a light theme, works from 390 px phones upwards,
and loads no external files. The same data is available as JSON under `/api/*`. Design rules for adding to the page are in
`design-system/arbitrage-bot-console/MASTER.md`.

**Manual paper entry:** On the direct `/dashboard#/market`, choose **Open Trade**, confirm the exchanges and
configured per-leg target, and enter the operator token (`ADMIN_API_TOKEN`). The server checks the exact current
opportunity with fresh venue data, including the usual profitability, volatility, spread and risk rules. If the
checks pass, it simulates both legs immediately in a batch of paired orders, using each side's visible depth only
once. The $100 per-child cap still applies; there is no six-hour wait or delayed retry for manual entry. The usual
automatic entry schedule is unchanged. Unfinished trades on that coin, a pause, or insufficient/stale data can block
the request. The quotes' age is checked once, before the trade is recorded; the batch then fills from those quotes
even if saving its orders takes several seconds. For an incomplete batch the bot reconciles and unwinds any simulated fills instead of adding exposure
later. Trades are marked **Manual** and use the normal risk and exit engine. This cannot place live orders.
The BotHub embed remains monitor-only; use the direct dashboard through a trusted TLS connection or SSH tunnel.

## Operating it

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /dashboard` | none | the live dashboard page |
| `GET /api/performance`, `/api/overview`, `/api/decisions`, `/api/opportunities`, `/api/alerts`, `/api/trades`, `/api/trades/{id}` | none | read-only JSON behind the dashboard |
| `GET /api/selection`, `/api/selection/track-record` | none | current picks, walk-forward estimates, forward trial status and week-later scores |
| `GET /api/entry-candidates` | none | actual shortlisted routes and alternatives, latest exchange checks and watch/entry status |
| `GET /health` | none | component health (database, Zero Delta, scanner, engine) |
| `GET /state` | none | kill-switch state, active trades, last scan results, which parameters use paper defaults |
| `POST /admin/manual-paper-entry` | `X-Admin-Token` | attempt the immediate paper hedge for the published `{"opportunity_id": "…"}` |
| `POST /admin/pause-new-entries` | `X-Admin-Token` | stop new positions, keep managing open ones |
| `POST /admin/resume-entries` | `X-Admin-Token` | resume (refused while a flatten is latched) |
| `POST /admin/emergency-flatten` | `X-Admin-Token` | cancel entry work and close every trade with the emergency exit |
| `POST /admin/clear-emergency-flatten` | `X-Admin-Token` | release the latch (entries stay paused until resumed) |

Kill-switch action bodies are `{"actor": "...", "reason": "..."}`. The admin API is disabled unless `ADMIN_API_TOKEN` is set. Put a TLS
reverse proxy in front of the API, or use an SSH tunnel; do not expose it directly.

Configure and operate the local controls without copying a token into a command or printing it:

```bash
python -m app.tools.admin setup   # generate a private token in the existing ignored .env; preserves an existing token
# Restart the bot once to load the token.
python -m app.tools.admin check   # authenticates with an invalid body, so no trading action is executed
python -m app.tools.admin pause --reason "maintenance"
python -m app.tools.admin resume --reason "maintenance complete"
# Explicit emergency action only when wanted:
python -m app.tools.admin flatten --reason "operator emergency exit"
python -m app.tools.admin clear-flatten --reason "incident resolved"
```

The CLI uses the localhost API. Clearing a flatten leaves entries paused; resume is a separate action.

### Trade from Telegram (paper or live)

Use a dedicated bot from [BotFather](https://t.me/BotFather). If its token has been pasted into chat or committed,
revoke it in BotFather and use the replacement. In the bot's private `.env`, set:

```dotenv
TELEGRAM_COMMANDS_ENABLED=true
TELEGRAM_ALLOWED_USER_ID=<your numeric Telegram user ID>
TELEGRAM_BOT_TOKEN=<replacement token from BotFather>
# Live bots only: real-money /open live and /resume also need
TELEGRAM_LIVE_COMMANDS_ENABLED=true
```

Restart, open the bot's private chat and send `/help`. Every reply starts with `[PAPER]` or `[LIVE]`: the bot's own
mode (`RUN_MODE`). One bot process runs one mode; Telegram never switches it.

| Command | What it does |
|---|---|
| `/open paper INIT` | Lists every INIT route in the Market as buttons (for example Long Bybit USDT / Short OKX, Long Binance USDT / Short OKX). Tap one to open a paper trade on exactly that route, filled at once. Works only on a paper bot. |
| `/open live INIT` | The same with real money, on a live bot with `TELEGRAM_LIVE_COMMANDS_ENABLED=true`: $100 paired orders sent back to back, usually finished within a minute. |
| `/close` or `/close arb0123` | Lists open trades as buttons; the tap closes that trade now with paired reduce-only orders. |
| `/trades` | Open trades with venues, state and entry progress. |
| `/pairs` or `/pairs INIT` | The best routes now, or every route of one coin. |
| `/status` | Mode, the new-trade switch, open trades against the bot's limit, Market time, health. |
| `/pause` | Stops all new trades (automatic and manual). Open trades keep being managed and can still close. |
| `/resume` | Allows new trades again (confirm tap; also clears an emergency flatten). |
| `/flatten` | Emergency: closes every trade as fast as possible (confirm tap). |

A manual trade is your decision, so it skips the bot's strategy rules and limits: profit, funding, spread,
volatility, history, loss guards, trade count, slippage. Only safety checks can stop it: fresh prices, the same coin on
both exchanges, books that can fill both legs equally, the exchanges' minimum sizes, the kill switch and one trade per
coin. The reply lists the rules it ignored. Manual trades don't use the bot's trade slots, so the automatic bot keeps
trading beside them, but their money counts toward the notional limits. They exit like the bot's trades (edge decay,
maximum hold, risk exits) or when you `/close` them. Market's **Open Trade** button follows the same policy, paper only.

Buttons work once and expire after two minutes; a tapped route is looked up again in the current Market, and nothing
opens if it is gone. Expired, replayed, forwarded, edited, group and other users' messages cannot act. Commands use
outbound HTTPS polling; no public webhook is needed. Do not run another poller or webhook on the same bot token (a paper
bot and a live bot running at the same time need two BotFather bots). Check `telegram_commands` under Settings or
`/health` if the bot isn't responding. For trade alerts as well, set `TELEGRAM_ENABLED=true` and `TELEGRAM_CHAT_ID`
(your numeric user ID for a private chat); they carry the same `[PAPER]`/`[LIVE]` tag.

### Logs

The console shows only what needs attention: warnings, errors, and a few milestone alerts (startup, recovery, trades
opened and closed, pair selections). Everything else is written to rotating files in `logs/`:

| File | Contents |
|---|---|
| `logs/bot.log` | everything the bot decides at `LOG_LEVEL` (default INFO): candidates rejected, alerts, warnings, full tracebacks |
| `logs/http.log` | every HTTP request the bot makes and every call to its own API. Signatures, API keys and the Telegram token are masked |

Each file rotates at `LOG_MAX_MB` (default 20) and keeps `LOG_BACKUP_COUNT` older files (default 10; `http.log` keeps 3,
it grows by roughly 60 MB a day with open trades). Set `CONSOLE_LOG_LEVEL=INFO` to see the rest of `bot.log` on the
console; the HTTP lines never go to the console. `LOG_DIR` moves the folder (a relative path is relative to the project).
Follow the log live with `Get-Content logs\bot.log -Wait -Tail 30` in PowerShell. The database keeps a durable copy of
every alert, risk event and decision (`/api/alerts`).

### Reliability diagnostics and paper observation

`/api/overview.runtime_metrics` reports per-venue request/attempt/retry/recovery counts, HTTP statuses, timeout types,
and loop durations. PostgreSQL queries log their operation, market, elapsed time and scrubbed outcome; the existing
12-second statement budget remains in force. An individual market timeout produces a partial scan, excludes that
market, and leaves validated candidates usable. Health stays red for the partial scan and discovery makes at most two
one-minute retry cycles. Connection/access failures and widespread history timeouts stop new discovery.

`/state.last_scans` and `/api/overview.discovery.screening[].validation` expose missing-hour counts, stale boundaries,
ambiguous symbols and query failures. PostgreSQL funding checks include both rates and source/reference times. Direct
estimates captured within one minute of the upstream observation can verify its original prediction; a changed later
estimate waits, and a final settled rate never substitutes for a historical prediction. The bounded direct-estimate
buffer is in memory, so it warms up again after a restart. Missing upstream history and the absent summary refresh
watermark still require evidence from the data provider.

For an exact, credential-free gap report suitable for the data provider:

```bash
python -m app.tools.zerodelta_db_check --asset BTC --exchange bybit_usdt --days 14 --output logs/bybit-history-check.json
```

The report lists absent UTC hours in both the seven-day selection and retained-history windows. Incremental history
reads restart at the earliest cached gap, so an actual upstream backfill becomes visible without restarting the bot;
an absent observation still fails continuity. Queries remain exact-market, bounded and read-only.

New entry decisions use **settlement-aware TWAP forecasts**, not 72 hours of full-size income. `EXPECTED_HOLD_HOURS`
is only a ceiling: the seven-day median positive-edge run duration further caps the earning horizon. Both venues'
published next-settlement timestamps, equal-base entry slices and normal-exit reductions determine estimated
cashflows. Fees and executable bid/ask/depth costs on all four sides are included once; basis convergence is not
credited. The lower of the current, historical mean and median edge limits projected income. Predictions can still
change: neither historical persistence nor a passing gate guarantees profit.

Profit-gated entry slices rerun this incremental calculation before adding exposure, retaining the original
forecast deadline through waits and restarts. Old mixed-history records without persistence evidence cannot grow
profit-gated exposure until suitable evidence is available; existing positions remain managed. The edge-decay
confirmation timer also survives restarts. Hourly research replays now stop decayed partial entries rather than
waiting for full entry; they remain approximate, not book/settlement-level backtests.

The Overview leads with the **overall result for the current mode**: every trade of that mode, labelled as normal,
manual and test trades together, and never paper and live money added together. It splits that total into funding,
price moves and fees, and into normal (profit-gated), manual and test (shadow research) trades, which add up to it.
The normal-trade result keeps its own row, and the profit curve shows **profit-gated trades only**. `/api/performance.summary` and `.cumulative` retain the combined scope for existing API consumers;
`.strategy_summary`, `.research_summary`, `.manual_summary`, `.strategy_cumulative`, and `.research_cumulative` are explicit scopes.
Zero-profit records are not losses, and no-fill cancellations do not dilute executed-trade win rates. Incomplete
open valuations return a null total, not a misleading partial profit. Open trades additionally show an estimated
immediate-close result when fresh executable depth and fees are available; booked mark-to-market P&L is unchanged.

### Entry loss controls

Choose `MAX_DAILY_REALIZED_LOSS_USD`, `MAX_CONSECUTIVE_LOSSES`, and `LOSS_REENTRY_COOLDOWN_MINUTES` explicitly before
live use. They are **unconfigured**, not invented, in paper mode. The daily budget uses net realized results by UTC
close date; consecutive losses ignore flat records; cooldown applies to the same asset after a loss. Runtime mode
and shadow/non-shadow groups are isolated; manual paper trades use the same non-shadow limits as automatic paper trades.
Configured limits are checked in engine admission and before further
entry slices, never in the exit path. A missing/corrupt ledger blocks new exposure when limits are configured.

After reviewing an incident, an authenticated operator can reset the loss-control observation baseline:

```bash
python -m app.tools.admin reset-loss-guards --reason "reviewed incident and approved a new observation baseline"
```

This acknowledgement is atomic and audited, scoped to the current runtime mode; it does **not** clear a kill-switch
pause, enable live mode, change limits, or erase any trades. It also resets the current day's observed loss baseline,
so use it only as an explicit risk decision. New log entries use UTC timestamps with `Z` and include trade IDs.

Audit saved fills, funding, fees and P&L independently, or collect a day of read-only observation:

```bash
python -m app.tools.observe --audit
python -m app.tools.observe --hours 24 --interval-seconds 60 --output logs/paper-observation.jsonl --audit
```

The observer calls only GET endpoints, appends one JSON record per sample, and never creates a second trading runtime.
With `--audit`, it audits at startup, hourly (configurable with `--audit-interval-seconds`) and at completion, including
trades opened during observation. It records market-validation failures alongside each sample and reports the P&L,
funding and fee change during the observation window separately from lifetime totals. It reports unhealthy samples,
API failures and ledger discrepancies in its final record and exit status. Compare the
request counts, retry rate, cycle times, partial scans and trade states across the observation period. An incomplete
open-trade valuation is labelled `partial`, rather than presented as an audited profit. Paper P&L uses simulated cashflows
and labelled fee assumptions; ledger reconciliation does not establish that historical predictions were settled income.

## Layout

```
app/core         settings, live gate, clock, health
app/domain       market data models, trade state machine
app/providers    Zero Delta provider (discovery)
app/exchanges    direct venue adapters (public market data)
app/strategy     pair analytics, executable price math, verification and entry decision
app/market_data  volatility filter
app/execution    paper venue, TWAP, delta manager, pair executor, trade engine
app/risk         risk engine, exit policy, kill switch
app/accounting   P&L
app/persistence  SQLAlchemy models and repository
app/workers      scanner and run loops
app/api          FastAPI app
tests/           unit, provider, exchange, execution, risk, chaos
```

## November execution-safety fixes

The November audit regressions cover uncertain repair orders, later partial fills, restarts during
degraded exits, live equity freshness, operator pauses during entry checks, and stale/gapped candles.
Order intents (including repairs) are persisted before submission; unknown/nonterminal orders block
additional exposure until queried/cancelled and resolved. Authentication errors never prove order absence.
Pauses are rechecked after asynchronous entry work; a request already in flight cannot be unsent.
Saved cumulative fills are updated rather than counted twice. A paper account snapshot inconsistent
with the saved execution ledger requires manual reconciliation rather than silently resuming.

The service now runs independent monitoring loops per trade. Slow risk steps are marked unhealthy;
this removes the cross-trade polling barrier, not exchange/network latency or the limits of synchronous
database access. No one-minute completion guarantee is possible during an outage.

An **emergency** independently sends reduce-only closes on each readable leg. It never assumes the
unreachable leg is flat, and keeps retrying that leg after the planned deadline. This can leave temporary
one-sided exposure during an outage. Normal/controlled exits retain paired execution. An uncertain order
must resolve/cancel on its own leg before another close is submitted there.

Live closes force a final funding read and retain restart-safe, read-only settlement reconciliation for
24 hours after closing. Late transactions within the trade's actual lifetime update P&L once and are
audited; subsequent trades' settlements are excluded. Closed P&L is labelled `funding_pending` during
that window. Successful reconciliation after the window marks it reconciled; failed reads remain pending
and unhealthy. This operational window is not a holding rule or proof of complete exchange records.

Management scripts never delete `data/bot.lock`. Container health checks inspect `/health.ok`, not just
HTTP 200. The tunnel script refuses unprotected quick tunnels: use SSH, or configure a named tunnel with
Cloudflare Access, `PUBLIC_DASHBOARD_URL` and `CLOUDFLARE_ACCESS_PROTECTED=true` only after verifying its
policy. This is an operator acknowledgement, not automatic verification of Cloudflare's access policy.

**Deployment is separate:** code changes do not restart the running bot. Review explicit loss budgets,
back up storage, approve a clean restart, then verify recovery/health and the ledger before live use.
None of these fixes establishes strategy profitability or enables live trading.

## 13 November audit fixes

**The hourly freeze is gone.** Every sweep used to look for picks due for their week-later assessment by
parsing every saved selection's JSON on the event loop: all trade management, the API and the kill switch
stopped for 2-4.6 minutes every hour. Assessments now live in the small `selection_scores` table (an indexed
join finds due picks), slow sweep database work runs in a worker thread, and an **event-loop watchdog**
(`event_loop` in `/health`) logs where the loop is stuck if it ever stops for more than 5 s and stays red for
10 minutes afterwards. Older saved picks were converted once, in the background, at the first start.

- **Saved picks are smaller.** Frozen funding evidence is stored losslessly in a compact column form
  (`app/persistence/evidence.py`; `expand()` restores the original observations) and once per sweep.
  Summary batches are kept 8 days.
- **Venue cool-down.** After HTTP 429/418 (honouring `Retry-After`), 403/451 or a venue's own rate-limit code,
  every request to that venue waits out a pause instead of being sent seconds later; refusals double the pause
  up to 10 minutes. A trade never leaves DEGRADED on a cycle whose own reads failed, and a repeat disconnect
  within 10 minutes is a warning, not another critical alert.
- **Telegram** delivery runs in the background (never inside a trade step), sends a repeated alert of one
  trade at most once per 10 minutes and at most 20 messages a minute; `TELEGRAM_MIN_SEVERITY` filters routine
  alerts. Every alert is still stored and logged.
- **Entry slices** are checked against `MAX_ALLOWED_SLIPPAGE_BPS` on the very books they are sent against,
  both legs before either order (a refusal waits like any slice gate).
- **Dashboard:** each view fetches only its own data, refreshes never overlap, order times are fill times,
  returns are on the filled (not target) size, and the tradable track record shows assessed picks.
- `/health` and the startup alert name the running git commit and whether the tree had uncommitted changes.
  Venue-pair checks are informational and no longer make the whole bot unhealthy.

## 16 November: why the paper trades lost, and three changes

Of 98 closed paper trades (6 Oct to 16 Nov), 13 made money and the total was -$86.53: $20.46 of funding
against $99.52 of fees. 87 of them were research trials whose own forecast had rejected them (-$79.11).
Trades closed within a day earned $4.96 of funding and paid $67.50 of fees; trades held longer roughly broke
even. The largest single loss (arb0058, IOST, -$19.55) paid net funding at every settlement for six days.

- **Edge-decay exit uses the average over the window** (`app/risk/exit_policy.py`). It used to need every
  reading at or below the floor for the whole `NORMAL_EXIT_CONFIRM_MINUTES`. A venue's running funding
  estimate flickers around zero, so one positive reading restarted the hour and arb0058 was never exited.
  The new rule fires whenever the old one did and also when the readings only flicker. The readings are
  saved with the trade every 5 minutes (`edge_window`), so a restart does not reset the window. The
  walk-forward replay (`app/strategy/simulation.py`) uses the same rule. Picks scored before 16 Nov were
  replayed with the old rule, so the track record mixes the two until those age out. On 110 saved picks
  replayed over their own week, the new rule changed 20 results (17 better, 3 worse, +$8.48 in all) but also
  ended one 134-hour winner after 6 hours: it limits losses and will cut some trades sooner.
  The paper funding rates were checked against Bybit's and Binance's published settlements (IOST, JCT): they match.
- **`SHADOW_PAPER_ENABLED=false`** (in `.env`). No new research trial opens on a pick its own forecast rejected.
  Expect the bot to sit idle most of the time: the profit gate has admitted nothing since 14 Oct.
- **`SELECTION_METRIC=median`** (in `.env`). Ranked by the 7-day average, the top picks were often coins whose
  edge came from one spike (SOPH: average 127 % APR, median -5 %), and `median_funding_positive` refuses those
  at every check, so they held a selection slot all hour without any chance of trading. Pairs with a median
  at or below zero are no longer ranked.

The entry check `net_funding_positive_now` still reads the current funding at that moment: project.md section 19
locks "current venue funding is positive" as an entry condition.

## What is not done

- **Live orders on OKX, Gate and Hyperliquid**: paper only (no signed client). Live trading covers Binance, Bybit, MEXC,
  BloFin and Bitget, USDT-margined perpetuals only.
- **WebSockets** (section 41): market data is polled over REST.
- **Redis**: not used; single-process locking uses database leases.
- **Alembic migrations**: tables are created with `create_all`. Add migrations before changing the schema in production.
- **HIP-3 execution**: Zero Delta gives no builder or market identifier, so HIP-3 markets are classified but the exact
  market must be resolved from Hyperliquid before any order.
- **Unverified assumptions** carried from Zero Delta: the "24hr Volume (M)" column is treated as average 24h volume,
  chart timestamps as UTC, and a positive APR as "longs pay shorts".

## Going live

Live mode sends **real orders with real money**. Passing paper entry checks has not established profitability;
the October paper audit found fee-churn losses even among profit-gated entries. Live mode only opens trades that
pass every check, including explicit entry-loss controls, and may wait a long time before its first trade.
Do not enable it merely because tests pass or because a forecast shows a positive edge.

**1. Prepare each exchange account** (only the ones you will use; each trade needs two):

| Exchange | Account settings | API key |
|---|---|---|
| Binance | USDⓈ-M futures: One-way mode, Single-Asset mode | Enable Futures, no withdrawals, restrict to your IP |
| Bybit | Unified Trading Account; margin mode Isolated or Cross (not Portfolio) | Contract / Derivatives trade, read-write, no withdrawals, your IP |
| MEXC | KYC done; futures in one-way mode | "Order Placing" + view permissions, your IP |
| BloFin | Futures: one-way (net) mode, isolated margin | TRADE permission, a passphrase, your IP |
| Bitget | A **Classic** account (or a Classic-mode sub-account; Unified accounts cannot use this API); USDT-M one-way mode | Futures read-write, a passphrase, your IP |

Fund each futures account with USDT: every leg needs its margin (`TARGET_NOTIONAL_PER_LEG_USD / TARGET_LEVERAGE`) plus
20 % headroom, so at $100 per side and 4x at least $30 free per venue (more is better). Do not trade the bot's symbols by
hand while it holds them, and switch fee payment with the exchange token off where you can (such fees are valued at the
token's price, which is less exact).

**2. Put the keys in `.env`** (`BINANCE_API_KEY`, `BINANCE_API_SECRET`, ... see `.env.example`).

**3. Check, without trading:** `python -m app.tools.live_check`. It reports every venue as READY or what to fix, and what
the live gate still needs. Repeat until it says `RESULT: ready`.

**4. Set the live configuration in `.env`.** A cautious first run at $100 per side, one trade at a time:

```
RUN_MODE=live
LIVE_TRADING_ENABLED=true
LIVE_TRADING_CONFIRMATION=I_UNDERSTAND_LIVE_ORDERS_USE_REAL_FUNDS
TARGET_NOTIONAL_PER_LEG_USD=100
TARGET_LEVERAGE=4
MAX_CONCURRENT_TRADES=1
MAX_TOTAL_GROSS_NOTIONAL_USD=200
MAX_NOTIONAL_PER_VENUE_USD=100
MAX_NOTIONAL_PER_ASSET_USD=200
RV_WINDOW_MINUTES=60
BASIS_VOL_WINDOW_MINUTES=60
VOL_PERCENTILE_LOOKBACK_DAYS=1
VOL_MIN_OBSERVATIONS=500
MIN_EXPECTED_NET_EDGE_BPS=10
MAX_ALLOWED_SLIPPAGE_BPS=5
MIN_REQUIRED_BOOK_DEPTH_MULTIPLIER=5
MAX_MARKET_DATA_AGE_MS=3000
MAX_DELTA_IMBALANCE_USD=50
MAX_DELTA_IMBALANCE_RATIO=0.05
DELTA_HEDGE_TIMEOUT_MS=10000
MIN_LIQUIDATION_DISTANCE_PCT=1
MAX_MARGIN_UTILIZATION_PCT=80
NORMAL_EXIT_POLICY=edge_decay
MAX_DAILY_REALIZED_LOSS_USD=<choose your risk budget>
MAX_CONSECUTIVE_LOSSES=<choose your loss limit>
LOSS_REENTRY_COOLDOWN_MINUTES=<choose your cooldown; 0 explicitly disables it>
ADMIN_API_TOKEN=<a long random string, for the kill switch>
```

These are the paper defaults made explicit, with the size cut to $100 per side. At $100 a side some coins cannot be
traded (BTC's minimum order on several venues is worth more than one $100 slice); the bot then simply skips them.

**5. Start the bot** as usual. The startup alert and `/health` (`live:<venue>` entries) show which venues are ready; the
dashboard header turns red if one is not. The kill switch (`/admin/pause-new-entries`, `/admin/emergency-flatten` with
the `X-Admin-Token` header) works the same as in paper mode.

**How the clients were verified.** Each signed client follows the venue's official documentation; Binance's signing
matches its published test vector, and the signing and order formats of all five were cross-checked against the ccxt
library, which trades these APIs live (it also settles the details MEXC and BloFin leave undocumented: MEXC market orders
carry no price and use side codes 1/3 to open and 2/4 to close; BloFin positions are in contracts). A signature can only be
proven with a real key: the first `live_check` run does that without trading. The live leg also compares the venue's
position with its own fills after every order, so any surprise stops the trade (DEGRADED) instead of trading on wrong
numbers. Funding is read from the venue every 10 minutes. Research ("shadow") trials stay paper-only.
