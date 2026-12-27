"""Private Telegram commands (project.md section 85): manual paper/live trades, the kill switch and status.

Only the allowlisted user's private chat counts, and only messages that are fresh, not forwarded and not edited. A
command that would trade never acts by itself: it answers with buttons, and the tap is the instruction. A button
works once, for MENU_TTL_SECONDS, and names an exact route (coin, long venue, short venue) that is looked up again in
the current Market when it is tapped. Every reply starts with the bot's mode, [PAPER] or [LIVE].
"""

import asyncio
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import httpx

from app.core.clock import Clock
from app.core.health import Health
from app.domain.trade import TradeState
from app.exchanges.base import ExchangeError
from app.execution.engine import ManualCloseRefused
from app.notifications.entry_messages import ENTRY_CHECK_MESSAGES
from app.persistence.repository import DB_OUTAGE_ERRORS, Repository
from app.workers.scanner import ManualEntryRejected, Scanner

log = logging.getLogger(__name__)
POLL_SECONDS = 20
COMMAND_MAX_AGE_SECONDS = 60
MENU_TTL_SECONDS = 120  # a button older than this is refused; the operator sends the command again
MAX_MENUS = 20
MAX_CHOICES = 10
TOP_PAIRS = 10
SETTLE_SECONDS = 180  # how long a reply waits for a started close (or live entry) to finish before saying "still"
RESET_OFFSET_AFTER_SECONDS = 86400  # Telegram may use a new update-ID sequence after a week of inactivity
TOKEN_PATTERN = re.compile(r"([1-9][0-9]{0,19}):[A-Za-z0-9_-]{1,128}")
USER_ID_PATTERN = re.compile(r"[1-9][0-9]{0,15}")
COMMAND = re.compile(r"/([a-z]{1,16})(?:@([a-z0-9_]{1,64}))?", re.ASCII | re.IGNORECASE)
COIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
TRADE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
CALLBACK = re.compile(r"([0-9a-f]{12})\.(x|[0-9]{1,2})", re.ASCII)
MODES = ("paper", "live")
# The "/" menu Telegram shows in the operator's chat (setMyCommands, scoped to that one chat).
MENU_COMMANDS = (
    ("open", "open paper|live COIN: choose a route, tap to open"),
    ("close", "close one trade now"),
    ("trades", "open trades"),
    ("pairs", "best routes, or /pairs COIN"),
    ("status", "mode, new-trade switch, open trades, health"),
    ("pause", "stop all new trades"),
    ("resume", "allow new trades again"),
    ("flatten", "emergency: close ALL trades"),
    ("help", "every command"),
)
OPEN_USAGE = "Use /open paper COIN or /open live COIN, for example /open paper INIT. Nothing was opened."


class _TelegramFailure(RuntimeError):
    def __init__(self, message: str, retry_after: int = 5):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class _Menu:
    kind: str  # open | close | resume | flatten
    options: list  # what each button means, by index
    created_at: float  # monotonic seconds
    message_id: int | None = None


def _apr(value) -> str:
    return "n/a" if value is None else f"{value:.0f}%"


def _utc(iso: str | None) -> str:
    if not iso:
        return "unknown time"
    try:
        return f"{datetime.fromisoformat(iso):%H:%M} UTC"
    except ValueError:
        return "unknown time"


def _money(value: Decimal) -> str:
    return f"${value:,.0f}"


class TelegramCommands:
    def __init__(self, *, token: str, allowed_user_id: str, scanner: Scanner, repo: Repository,
                 clock: Clock, health: Health, transport: httpx.AsyncBaseTransport | None = None,
                 live_trading: bool = False, monotonic: Callable[[], float] = time.monotonic,
                 settle_seconds: float = SETTLE_SECONDS, poll_seconds: float = 1.0):
        match = TOKEN_PATTERN.fullmatch(token)
        if match is None:
            raise ValueError("Set a valid TELEGRAM_BOT_TOKEN.")
        if not USER_ID_PATTERN.fullmatch(allowed_user_id):
            raise ValueError("Set TELEGRAM_ALLOWED_USER_ID to your numeric Telegram user ID.")
        self._bot_id = int(match[1])
        self._url = f"https://api.telegram.org/bot{token}"
        self._token, self._user_id = token, int(allowed_user_id)
        self._username: str | None = None
        self._offset: int | None = None
        self._started_at = 0
        self._last_update_at = 0.0
        self._scanner, self._repo, self._clock, self._health = scanner, repo, clock, health
        self._transport = transport
        self._live_trading = live_trading  # TELEGRAM_LIVE_COMMANDS_ENABLED: real-money opens need their own switch
        self._monotonic = monotonic
        self._settle_seconds, self._poll_seconds = settle_seconds, poll_seconds
        self._menus: dict[str, _Menu] = {}
        self._tasks: set[asyncio.Task] = set()
        self._stop: asyncio.Event | None = None
        self._commands = {"start": self._help, "help": self._help, "status": self._status, "pairs": self._pairs,
                          "trades": self._trades, "open": self._open, "close": self._close, "pause": self._pause,
                          "resume": self._resume, "flatten": self._flatten}

    # ---- mode -----------------------------------------------------------------------------------
    @property
    def _mode(self) -> str:
        return self._scanner.params.run_mode

    @property
    def _tag(self) -> str:
        return "[LIVE]" if self._mode == "live" else "[PAPER]"

    # ---- Telegram API ---------------------------------------------------------------------------
    async def _request(self, client: httpx.AsyncClient, method: str, params: dict, *, timeout: float):
        try:
            response = await client.post(f"{self._url}/{method}", json=params, timeout=timeout)
        except httpx.HTTPError as exc:
            # An exception's request or URL contains the bot credential. Only use a fixed message/type.
            raise _TelegramFailure(f"Cannot reach Telegram ({type(exc).__name__}).") from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if response.is_success and data.get("ok") is True and "result" in data:
            return data["result"]
        code = data.get("error_code", response.status_code)
        if code == 409:
            raise _TelegramFailure("Telegram polling is in use by a webhook or another process.", 30)
        if code == 401 or code == 404:
            raise _TelegramFailure("Telegram rejected the bot token. Check BotFather setup.", 60)
        if code == 429:
            params = data.get("parameters")
            delay = params.get("retry_after") if isinstance(params, dict) else None
            raise _TelegramFailure("Telegram rate limited the bot.", min(300, max(1, delay)) if type(delay) is int else 30)
        raise _TelegramFailure(f"Telegram returned an invalid response (HTTP {response.status_code}).")

    async def _updates(self, client: httpx.AsyncClient) -> list[dict]:
        if self._clock.now().timestamp() - self._last_update_at > RESET_OFFSET_AFTER_SECONDS:
            self._offset = None
        query = {"allowed_updates": ["message", "callback_query"], "timeout": POLL_SECONDS, "limit": 25}
        if self._offset is not None:
            query["offset"] = self._offset
        result = await self._request(client, "getUpdates", query, timeout=POLL_SECONDS + 5)
        if not isinstance(result, list) or any(
            not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < 0
            for update in result
        ):
            raise _TelegramFailure("Telegram returned invalid updates.")
        return sorted(result, key=lambda update: update["update_id"])

    async def _poll(self, client: httpx.AsyncClient, stop: asyncio.Event) -> list[dict] | None:
        poll, done = asyncio.create_task(self._updates(client)), asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((poll, done), return_when=asyncio.FIRST_COMPLETED)
            return None if stop.is_set() else await poll
        finally:
            for task in (poll, done):
                if not task.done():
                    task.cancel()
            await asyncio.gather(poll, done, return_exceptions=True)

    def _clean(self, text: str) -> str:
        return self._scanner.notifier.scrub(text.replace(self._token, "***"))[:3000]

    async def _reply(self, client: httpx.AsyncClient, text: str, *,
                     buttons: list[tuple[str, str]] | None = None) -> dict | None:
        params: dict = {"chat_id": self._user_id, "text": self._clean(f"{self._tag} {text}")}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [[{"text": label[:60], "callback_data": data}]
                                                          for label, data in buttons]}
        try:
            result = await self._request(client, "sendMessage", params, timeout=5)
        except _TelegramFailure as exc:
            log.warning("Telegram command reply not delivered: %s", exc)
            return None
        return result if isinstance(result, dict) else None

    async def _answer(self, client: httpx.AsyncClient, query_id: str, text: str) -> None:
        try:
            await self._request(client, "answerCallbackQuery", {"callback_query_id": query_id, "text": text[:180]},
                                timeout=5)
        except _TelegramFailure as exc:
            log.warning("Telegram button answer not delivered: %s", exc)

    async def _clear_buttons(self, client: httpx.AsyncClient, message_id: int) -> None:
        try:
            await self._request(client, "editMessageReplyMarkup", {"chat_id": self._user_id, "message_id": message_id,
                                "reply_markup": {"inline_keyboard": []}}, timeout=5)
        except _TelegramFailure as exc:  # the tap itself is already handled; old buttons simply stay visible
            log.info("Telegram buttons not removed: %s", exc)

    # ---- who may command ------------------------------------------------------------------------
    def _sender_ok(self, sender) -> bool:
        return (isinstance(sender, dict) and type(sender.get("id")) is int and sender["id"] == self._user_id
                and sender.get("is_bot") is False)

    def _authorized(self, message: dict) -> bool:
        chat = message.get("chat")
        return (self._sender_ok(message.get("from")) and isinstance(chat, dict)
                and type(chat.get("id")) is int
                and chat.get("type") == "private" and chat.get("id") == self._user_id
                and not any(k in message for k in ("sender_chat", "via_bot", "forward_origin",
                    "forward_from", "forward_from_chat", "forward_sender_name", "forward_date", "is_automatic_forward")))

    def _bot_message(self, message) -> bool:
        """A button press must come from a message this bot sent into the operator's private chat."""
        if not isinstance(message, dict):
            return False
        chat, author = message.get("chat"), message.get("from")
        return (isinstance(chat, dict) and chat.get("type") == "private" and type(chat.get("id")) is int
                and chat["id"] == self._user_id and isinstance(author, dict) and author.get("id") == self._bot_id
                and type(message.get("message_id")) is int)

    def _fresh(self, sent_at: int) -> bool:
        return (type(sent_at) is int and sent_at >= self._started_at
                and -5 <= self._clock.now().timestamp() - sent_at <= COMMAND_MAX_AGE_SECONDS)

    async def _bot_addressed(self, client: httpx.AsyncClient, username: str) -> bool:
        if self._username is None:
            bot = await self._request(client, "getMe", {}, timeout=5)
            if not isinstance(bot, dict) or bot.get("id") != self._bot_id or not isinstance(bot.get("username"), str):
                raise _TelegramFailure("Telegram bot identity could not be verified.")
            self._username = bot["username"].casefold()
        return username.casefold() == self._username

    # ---- menus (buttons) ------------------------------------------------------------------------
    def _expired(self, menu: _Menu) -> bool:
        return self._monotonic() - menu.created_at > MENU_TTL_SECONDS

    async def _menu(self, client: httpx.AsyncClient, kind: str, text: str, choices: list[tuple[str, object]]) -> None:
        """Send `text` with one button per choice and a Cancel button. Taps are matched by a random single-use token."""
        for token, menu in list(self._menus.items()):
            if self._expired(menu):
                self._menus.pop(token)
        while len(self._menus) >= MAX_MENUS:
            self._menus.pop(next(iter(self._menus)))
        token = secrets.token_hex(6)
        menu = _Menu(kind, [option for _, option in choices], self._monotonic())
        buttons = [(label, f"{token}.{i}") for i, (label, _) in enumerate(choices)] + [("Cancel", f"{token}.x")]
        sent = await self._reply(client, text, buttons=buttons)
        if sent is not None and type(sent.get("message_id")) is int:
            menu.message_id = sent["message_id"]
            self._menus[token] = menu

    async def _handle_tap(self, client: httpx.AsyncClient, update: dict) -> None:
        query = update.get("callback_query")
        if not isinstance(query, dict) or not self._sender_ok(query.get("from")) or not isinstance(query.get("id"), str):
            return
        message, data = query.get("message"), query.get("data")
        match = CALLBACK.fullmatch(data) if isinstance(data, str) else None
        menu = self._menus.get(match[1]) if match and self._bot_message(message) else None
        if menu is not None and (menu.message_id != message["message_id"] or self._expired(menu)
                                 or (match[2] != "x" and int(match[2]) >= len(menu.options))):
            menu = None
        if menu is None:
            await self._answer(client, query["id"], "These buttons have expired. Send the command again.")
            if self._bot_message(message):
                await self._clear_buttons(client, message["message_id"])
            return
        self._menus.pop(match[1], None)  # single use: one tap retires every button of this menu
        await self._clear_buttons(client, message["message_id"])
        if match[2] == "x":
            await self._answer(client, query["id"], "Cancelled")
            await self._reply(client, "Cancelled. Nothing was done.")
            return
        option = menu.options[int(match[2])]
        if menu.kind == "open":
            await self._answer(client, query["id"], "Opening…")
            self._spawn(self._open_route(client, option, update["update_id"]))
        elif menu.kind == "close":
            await self._answer(client, query["id"], "Closing…")
            self._spawn(self._close_trade(client, option))
        elif menu.kind == "resume":
            await self._answer(client, query["id"], "Resuming…")
            await self._do_resume(client, clear_flatten=option == "clear_flatten")
        elif menu.kind == "flatten":
            await self._answer(client, query["id"], "Emergency flatten…")
            await self._do_flatten(client)

    def _spawn(self, coro) -> None:
        """Slow work (exchange checks, order placement) runs beside the poll loop, so /flatten is never stuck behind it."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- commands -------------------------------------------------------------------------------
    async def _handle(self, client: httpx.AsyncClient, update: dict) -> None:
        if "callback_query" in update:
            await self._handle_tap(client, update)
            return
        message = update.get("message")
        if not isinstance(message, dict) or not self._authorized(message):
            return
        sent_at, text = message.get("date"), message.get("text")
        if not self._fresh(sent_at) or not isinstance(text, str) or not 0 < len(text) <= 160:
            return
        words = text.split()
        if not words or not (command := COMMAND.fullmatch(words[0])):
            return
        if command[2] is not None and not await self._bot_addressed(client, command[2]):
            return
        # `getMe` can take time; don't turn a delayed message into a future action.
        if not self._fresh(sent_at):
            return
        handler = self._commands.get(command[1].lower(), self._help)
        await handler(client, words[1:], update["update_id"], sent_at)

    def _help_text(self) -> str:
        live = self._mode == "live"
        mode = ("LIVE mode: real money. " + ("Telegram live trading is on." if self._live_trading else
                "Telegram live trading is off (TELEGRAM_LIVE_COMMANDS_ENABLED).")
                if live else "PAPER mode: simulated money, no real orders.")
        return (f"{mode}\n\n"
                "/open paper COIN – choose a route for COIN, then tap it to open a paper trade\n"
                "/open live COIN – the same with real money (only on a bot running in live mode)\n"
                "/pairs – the best routes now · /pairs COIN – every route for one coin\n"
                "/trades – open trades\n"
                "/close – close one trade now (tap to choose) · /close TRADE_ID\n"
                "/status – mode, new-trade switch, open trades, health\n"
                "/pause – stop all new trades (open trades are still managed)\n"
                "/resume – allow new trades again\n"
                "/flatten – emergency: close ALL trades now\n\n"
                "Buttons work once and expire after 2 minutes.")

    async def _help(self, client, args, update_id, sent_at) -> None:
        await self._reply(client, self._help_text())

    def _switch_text(self) -> str:
        kill = self._scanner.engine.kill
        if kill.emergency_flatten:
            return "EMERGENCY FLATTEN is on: trades are being closed and new trades are blocked."
        if kill.pause_new_entries:
            return "New trades are paused (bot and manual). Send /resume to allow them."
        return "New trades are allowed."

    async def _open_trades(self) -> list:
        rows = await self._repo.offload(self._repo.unfinished_trades)
        return [t for t in rows if t.run_mode == self._mode]

    async def _status(self, client, args, update_id, sent_at) -> None:
        engine, scanner = self._scanner.engine, self._scanner
        trades = await self._open_trades()
        manual = sum(bool((t.context or {}).get("manual")) for t in trades)
        shadow = sum(bool((t.context or {}).get("shadow")) for t in trades)
        lines = [("LIVE mode: real money." + (" Telegram live trading is on." if self._live_trading else
                  " Telegram live trading is off.")) if self._mode == "live" else "PAPER mode: simulated money.",
                 self._switch_text()]
        if blocked := engine.blocked():
            lines.append(f"Blocked: {blocked}")
        lines.append(f"Open trades: {len(trades)} (bot {len(trades) - manual - shadow} of max "
                     f"{scanner.params.max_concurrent_trades}, manual {manual}"
                     + (f", shadow {shadow})" if shadow else ")"))
        lines.append(f"Market: {len(scanner.last_top_pairs)} routes at {_utc(scanner.last_market_at)}"
                     if scanner.last_market_at else "Market: no data yet (waiting for the first scan)")
        problems = [name for name, item in self._health.snapshot().items() if item.get("critical") and not item.get("ok")]
        lines.append("Health: OK" if not problems else "Health problems: " + ", ".join(sorted(problems)[:6]))
        await self._reply(client, "Status\n" + "\n".join(lines))

    def _route_line(self, n: int, row: dict, *, coin: bool = False) -> str:
        name = f"{row['asset']} " if coin else ""
        med = f" · 7d med {_apr(row['median_apr'])}" if row.get("median_apr") is not None else ""
        return (f"{n}) {name}Long {row['long']} / Short {row['short']} · 7d avg {_apr(row.get('mean_apr'))}{med} · "
                f"now {_apr(row.get('now_apr'))} APR")

    async def _pairs(self, client, args, update_id, sent_at) -> None:
        scanner = self._scanner
        if not scanner.last_market_at:
            await self._reply(client, "No Market data yet. Wait for the first scan to finish.")
            return
        if len(args) > 1 or (args and not COIN.fullmatch(args[0])):
            await self._reply(client, "Use /pairs or /pairs COIN, for example /pairs INIT.")
            return
        if args:
            coin = args[0].upper()
            rows = [r for r in scanner.last_top_pairs if r["asset"] == coin]
            if not rows:
                await self._reply(client, f"{coin} has no route in the Market ({_utc(scanner.last_market_at)}).")
                return
            lines = [self._route_line(i, r) + ("" if r.get("entry_id") else " · not tradable in this mode")
                     for i, r in enumerate(rows, 1)]
            await self._reply(client, f"{coin}: {len(rows)} route(s), Market {_utc(scanner.last_market_at)}\n"
                              + "\n".join(lines) + f"\n\nTo open one: /open {self._mode} {coin}")
            return
        rows = scanner.last_top_pairs[:TOP_PAIRS]
        lines = [self._route_line(i, r, coin=True) for i, r in enumerate(rows, 1)]
        await self._reply(client, f"Best routes by 7-day average, Market {_utc(scanner.last_market_at)}\n"
                          + "\n".join(lines) + f"\n\nOne coin: /pairs COIN · open: /open {self._mode} COIN")

    async def _trades(self, client, args, update_id, sent_at) -> None:
        trades = await self._open_trades()
        if not trades:
            await self._reply(client, "No open trades.")
            return
        progress = {s["id"]: s for s in self._scanner.engine.summary()}
        lines = []
        for t in sorted(trades, key=lambda t: t.id):
            ctx = t.context or {}
            kind = "manual" if ctx.get("manual") else "shadow" if ctx.get("shadow") else "bot"
            state = t.state + (f" {progress[t.id]['entry_slices']}" if t.state == TradeState.ENTERING.value
                               and t.id in progress else "")
            lines.append(f"{t.id} {t.asset} · Long {t.long_venue} / Short {t.short_venue} · {state} · {kind}")
        await self._reply(client, f"Open trades ({len(trades)})\n" + "\n".join(lines))

    async def _open(self, client, args, update_id, sent_at) -> None:
        if len(args) != 2 or args[0].lower() not in MODES or not COIN.fullmatch(args[1]):
            await self._reply(client, OPEN_USAGE)
            return
        mode, coin = args[0].lower(), args[1].upper()
        if mode != self._mode:
            await self._reply(client, "Refused: this bot runs in PAPER mode, so it cannot place real orders. Nothing "
                              "was sent." if self._mode == "paper" else "Refused: this bot runs in LIVE mode and has "
                              "no paper account. Use /open live COIN for a real-money trade. Nothing was opened.")
            return
        if mode == "live" and not self._live_trading:
            await self._reply(client, "Live trading from Telegram is off. Set TELEGRAM_LIVE_COMMANDS_ENABLED=true on "
                              "the server and restart to use /open live. Nothing was sent.")
            return
        kill = self._scanner.engine.kill
        if not kill.entries_allowed:
            await self._reply(client, f"{self._switch_text()} Nothing was opened.")
            return
        scanner = self._scanner
        if not scanner.last_market_at:
            await self._reply(client, "No Market data yet. Wait for the first scan to finish. Nothing was opened.")
            return
        held = [t for t in await self._open_trades() if t.asset == coin]
        if held and mode == "live":  # paper allows one trade per route instead (project.md section 86)
            await self._reply(client, f"{coin} already has an open trade {held[0].id} (Long {held[0].long_venue} / "
                              f"Short {held[0].short_venue}). One live trade per coin. Nothing was opened.")
            return
        taken = {(t.long_venue, t.short_venue) for t in held}
        rows = [r for r in scanner.last_top_pairs if r["asset"] == coin]
        routes = [r for r in rows if r.get("entry_id") and (r["long"], r["short"]) not in taken]
        skipped = [r for r in rows if not r.get("entry_id")]
        if not routes:
            mine = "".join(f"\n• Long {t.long_venue} / Short {t.short_venue}: already open ({t.id})" for t in held)
            other = "".join(f"\n• Long {r['long']} / Short {r['short']}: not tradable in this mode" for r in skipped)
            await self._reply(client, f"{coin} has no route you can open now (Market "
                              f"{_utc(scanner.last_market_at)}). Nothing was opened.{mine}{other}")
            return
        word = "LIVE" if mode == "live" else "PAPER"
        money = "real money" if mode == "live" else "simulated money"
        lines = [self._route_line(i, r) for i, r in enumerate(routes, 1)]
        if skipped:
            lines.append("Not tradable in this mode: " + ", ".join(f"{r['long']}/{r['short']}" for r in skipped))
        if held:
            lines.append("Already open: " + ", ".join(f"{t.id} Long {t.long_venue} / Short {t.short_venue}"
                                                      for t in held))
        size = _money(scanner.params.target_notional_per_leg_usd)
        text = (f"{coin}: choose a route (Market {_utc(scanner.last_market_at)}). Tapping one opens a {word} trade of "
                f"{size} per leg right away, with {money}.\n" + "\n".join(lines))
        await self._menu(client, "open", text, [
            (f"{i}) {word}: Long {r['long']} / Short {r['short']}", (mode, coin, r["long"], r["short"]))
            for i, r in enumerate(routes, 1)])

    async def _open_route(self, client: httpx.AsyncClient, option: tuple, update_id: int) -> None:
        mode, coin, long, short = option
        label = f"{coin} (Long {long} / Short {short})"
        request = {"source": "telegram", "user_id": self._user_id, "update_id": update_id}
        try:
            trade = await self._scanner.open_route(coin, long, short, request=request)
        except ManualEntryRejected as exc:
            checks = list(dict.fromkeys(ENTRY_CHECK_MESSAGES.get(c, c.replace("_", " ")) for c in exc.checks))
            details = "\n" + "\n".join(f"• {check}" for check in checks[:5]) if checks else ""
            await self._reply(client, f"{label} not opened: {exc}{details}")
        except ExchangeError as exc:  # e.g. a venue's pre-trade check: margin, an open position or order on the symbol
            await self._reply(client, f"{label} not opened: {exc}. Check /trades before retrying.")
        except DB_OUTAGE_ERRORS:
            await self._reply(client, f"{label}: the database is unavailable. Check /trades before retrying.")
        except RuntimeError as exc:
            await self._reply(client, f"{label} entry stopped: {exc}. Check /trades before retrying.")
        except Exception as exc:  # noqa: BLE001 - report every outcome; never retry an entry automatically
            log.warning("Telegram open of %s could not finish (%s)", label, type(exc).__name__)
            await self._reply(client, f"{label}: the entry did not finish. Check /trades before retrying.")
        else:
            await self._report_open(client, trade, mode, coin, long, short)

    async def _report_open(self, client: httpx.AsyncClient, trade, mode: str, coin: str, long: str, short: str):
        """Paper fills before the reply. A live entry sends its slices from the risk loop: say it started, wait for
        it (bounded), then report what was really filled."""
        live = mode == "live"
        if live and trade.state is TradeState.ENTERING:
            plan = trade.entry_plan
            await self._reply(client, f"{coin} live entry {trade.id} started: {plan.slices} paired orders of up to "
                              f"${plan.child_notional:,.0f} per leg, sent back to back now.\nLong: {long}\nShort: {short}")
            if not await self._settle(trade.id, lambda a: a is None or a.state is not TradeState.ENTERING):
                await self._reply(client, f"{coin} live entry {trade.id} is still running. Check /trades.")
                return
        ignored = self._ignored_note(getattr(trade, "rules_ignored", ()))
        if trade.state is TradeState.HEDGED_OPEN:
            filled = ""
            if live:
                done, planned = trade.entry_done, trade.entry_plan.slices
                filled = f"\n{done} of {planned} paired orders filled" + (
                    "." if done >= planned else "; the entry stopped early and keeps what it holds.")
            await self._reply(client, f"Opened {coin} {mode} trade {trade.id}.\nLong: {long}\nShort: {short}"
                              + filled + ignored)
        elif trade.state is TradeState.CLOSED:
            await self._reply(client, f"{coin} {mode} entry {trade.id} did not fill, so nothing is held. "
                              f"{trade.gate_wait or ''}".rstrip())
        else:
            await self._reply(client, f"{coin} {mode} entry did not complete ({trade.id}, {trade.state.value}). "
                              f"{trade.gate_wait or 'Check /trades or the dashboard.'}")

    async def _close(self, client, args, update_id, sent_at) -> None:
        if len(args) > 1 or (args and not TRADE_ID.fullmatch(args[0])):
            await self._reply(client, "Use /close to choose a trade, or /close TRADE_ID, for example /close arb0123.")
            return
        trades = sorted(await self._open_trades(), key=lambda t: t.id)
        if args:
            trades = [t for t in trades if t.id.casefold() == args[0].casefold()]
            if not trades:
                await self._reply(client, f"No open trade {args[0]}. See /trades.")
                return
        if not trades:
            await self._reply(client, "No open trades to close.")
            return
        more = f"\n(Showing {MAX_CHOICES} of {len(trades)}; use /close TRADE_ID for the others.)" \
            if len(trades) > MAX_CHOICES else ""
        await self._menu(client, "close", "Choose the trade to close. It closes now with paired reduce-only orders in "
                         "$100 slices, usually within a minute; an entry still running stops." + more,
                         [(f"Close {t.id} {t.asset} (Long {t.long_venue} / Short {t.short_venue})", t.id)
                          for t in trades[:MAX_CHOICES]])

    async def _settle(self, trade_id: str, done: Callable) -> bool:
        """Wait (bounded) for the risk loop to finish what the operator started. False if it is still running."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settle_seconds
        while not done(self._scanner.engine.active.get(trade_id)):
            # On shutdown the trade loops stop, so nothing more can finish here: report "still running" at once.
            if loop.time() >= deadline or (self._stop is not None and self._stop.is_set()):
                return False
            await asyncio.sleep(self._poll_seconds)
        return True

    async def _close_trade(self, client: httpx.AsyncClient, trade_id: str) -> None:
        try:
            started = await self._scanner.engine.request_close(trade_id, actor=self._actor())
        except ManualCloseRefused as exc:
            await self._reply(client, f"{trade_id} not closed: {exc}")
            return
        except (ExchangeError, *DB_OUTAGE_ERRORS):
            await self._reply(client, f"{trade_id} not closed: exchange data or the database is unavailable. Nothing "
                              "was sent. Try /close again, or /flatten in an emergency.")
            return
        except Exception as exc:  # noqa: BLE001 - always report; the trade keeps being managed either way
            log.warning("Telegram close of %s could not start (%s)", trade_id, type(exc).__name__)
            await self._reply(client, f"{trade_id}: the close did not start. Check /trades.")
            return
        await self._reply(client, f"{trade_id} is already closing." if started == "already_closing" else
                          f"Closing {trade_id} now with paired reduce-only orders.")
        if not await self._settle(trade_id, lambda a: a is None or a.state is TradeState.CLOSED):
            await self._reply(client, f"{trade_id} is still closing. Check /trades.")
            return
        row = await self._repo.offload(self._repo.get_trade, trade_id)
        pnl = (row.pnl or {}) if row is not None else {}
        try:
            result = (f" Result: {Decimal(pnl['total_realized_pnl']):+.2f} USD (funding "
                      f"{Decimal(pnl['funding_pnl']):+.2f}, fees {Decimal(pnl['fees']):.2f}).")
        except (KeyError, TypeError, ArithmeticError):
            result = ""
        await self._reply(client, f"Closed {trade_id}{f' ({row.asset})' if row is not None else ''}.{result}")

    def _ignored_note(self, ignored) -> str:
        """Manual trades skip the strategy rules; say which ones this trade broke, and what the exits will do."""
        if not ignored:
            return ""
        labels = list(dict.fromkeys(ENTRY_CHECK_MESSAGES.get(c, c.replace("_", " ")) for c in ignored))
        note = "\nRules not enforced (manual trade):\n" + "\n".join(f"• {label}" for label in labels[:6])
        if "net_funding_positive_now" in ignored:
            note += ("\nFunding is against this trade right now. If it stays that way, the normal exit will close it "
                     f"after about {self._scanner.params.normal_exit_confirm_minutes} minutes.")
        return note

    async def _claim(self, client, update_id: int, sent_at: int) -> bool:
        """Durable at-most-once claim of a state-changing message, then a last freshness check."""
        try:
            claimed = await self._repo.offload(self._repo.claim_telegram_open, self._bot_id, update_id, sent_at)
        except DB_OUTAGE_ERRORS:
            await self._reply(client, "The command could not be recorded (database unavailable). Nothing was done. "
                              "Send it again later.")
            return False
        return claimed and self._fresh(sent_at)

    def _actor(self) -> str:
        return f"telegram:{self._user_id}"

    async def _pause(self, client, args, update_id, sent_at) -> None:
        kill = self._scanner.engine.kill
        if kill.pause_new_entries:
            await self._reply(client, self._switch_text())
            return
        if not await self._claim(client, update_id, sent_at):
            return
        kill.pause(self._actor(), "Telegram /pause")
        await self._reply(client, "New trades paused (bot and manual). Open trades are still managed and still close "
                          "normally. Send /resume to allow new trades.")

    async def _resume(self, client, args, update_id, sent_at) -> None:
        kill = self._scanner.engine.kill
        if self._mode == "live" and not self._live_trading:
            await self._reply(client, "Live trading from Telegram is off, so /resume is not available here. Use the "
                              "dashboard or `python -m app.tools.admin resume` on the server.")
            return
        if kill.entries_allowed:
            await self._reply(client, "New trades are not paused.")
            return
        if kill.emergency_flatten:
            await self._menu(client, "resume", "EMERGENCY FLATTEN is on. Clearing it lets the bot and you open new "
                             "trades again. Trades already closing keep closing.",
                             [("Clear the flatten and allow new trades", "clear_flatten")])
            return
        await self._menu(client, "resume", "New trades are paused. Allow the bot and manual commands to open new "
                         "trades again?", [("Allow new trades", "resume")])

    async def _do_resume(self, client, *, clear_flatten: bool) -> None:
        kill = self._scanner.engine.kill
        if clear_flatten and kill.emergency_flatten:
            kill.clear_flatten(self._actor(), "Telegram /resume")
        try:
            kill.resume(self._actor(), "Telegram /resume")
        except RuntimeError as exc:
            await self._reply(client, f"Not resumed: {exc}")
            return
        await self._reply(client, "New trades are allowed again.")

    async def _flatten(self, client, args, update_id, sent_at) -> None:
        trades = await self._open_trades()
        await self._menu(client, "flatten", f"EMERGENCY FLATTEN closes ALL {len(trades)} open trade(s) as fast as "
                         "possible and blocks new trades until /resume. Use it only in an emergency.",
                         [(f"EMERGENCY: close all {len(trades)} trade(s) now", "flatten")])

    async def _do_flatten(self, client) -> None:
        self._scanner.engine.kill.flatten(self._actor(), "Telegram /flatten")
        await self._reply(client, "Emergency flatten started: every open trade is closing now and new trades are "
                          "blocked. Check /trades. Send /resume when it is safe to trade again.")

    # ---- loop -----------------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        """Telegram waits for updates independently of scanning, alerts and position management."""
        self._started_at = int(self._clock.now().timestamp())
        self._stop = stop
        last_error = None
        async with httpx.AsyncClient(transport=self._transport, trust_env=False) as client:
            await self._set_menu(client)
            try:
                await self._listen(client, stop, last_error)
            finally:
                # A started entry finishes and reports (each is bounded); only then is the HTTP client closed.
                if self._tasks:
                    _, pending = await asyncio.wait(set(self._tasks), timeout=60)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)

    async def _set_menu(self, client: httpx.AsyncClient) -> None:
        """Best effort: the commands work without the menu, so a failure is logged (never the URL) and ignored."""
        try:
            await self._request(client, "setMyCommands", {
                "commands": [{"command": name, "description": text} for name, text in MENU_COMMANDS],
                "scope": {"type": "chat", "chat_id": self._user_id}}, timeout=5)
        except _TelegramFailure as exc:
            log.info("Telegram command menu not set: %s", exc)

    async def _listen(self, client: httpx.AsyncClient, stop: asyncio.Event, last_error: str | None) -> None:
        while not stop.is_set():
            try:
                updates = await self._poll(client, stop)
            except Exception as exc:  # keep an optional Telegram outage from stopping the bot
                message, delay = ((str(exc), exc.retry_after) if isinstance(exc, _TelegramFailure)
                                  else (f"Telegram polling failed ({type(exc).__name__}).", 5))
                if message != last_error:
                    log.warning("Telegram commands: %s", message)
                last_error = message
                self._health.mark("telegram_commands", False, message, critical=False, stale_after=120)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
                continue
            if updates is None:
                return
            last_error = None
            self._health.mark("telegram_commands", True, f"Listening for private {self._mode} commands",
                              critical=False, stale_after=120)
            for update in updates:
                if stop.is_set():
                    return
                if self._offset is not None and update["update_id"] < self._offset:
                    continue
                try:
                    await self._handle(client, update)
                except Exception as exc:  # consume malformed/failed commands; never retry an entry automatically
                    log.warning("Telegram command could not finish (%s)", type(exc).__name__)
                    if isinstance(update.get("message"), dict) and self._authorized(update["message"]):
                        await self._reply(client, "Command did not finish. Check /trades before retrying.")
                self._offset = update["update_id"] + 1
                self._last_update_at = self._clock.now().timestamp()
