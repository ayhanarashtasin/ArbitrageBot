"""Private Telegram `/open COIN`: an immediate, authenticated paper-only operator request."""

import asyncio
import logging
import re

import httpx

from app.core.clock import Clock
from app.core.health import Health
from app.domain.trade import TradeState
from app.exchanges.base import ExchangeError
from app.notifications.entry_messages import ENTRY_CHECK_MESSAGES
from app.persistence.repository import DB_OUTAGE_ERRORS, Repository
from app.workers.scanner import ManualEntryRejected, Scanner

log = logging.getLogger(__name__)
POLL_SECONDS = 20
COMMAND_MAX_AGE_SECONDS = 60
RESET_OFFSET_AFTER_SECONDS = 86400  # Telegram may use a new update-ID sequence after a week of inactivity
TOKEN_PATTERN = re.compile(r"([1-9][0-9]{0,19}):[A-Za-z0-9_-]{1,128}")
USER_ID_PATTERN = re.compile(r"[1-9][0-9]{0,15}")
COMMAND = re.compile(r"/(open|start|help)(?:@([a-z0-9_]{1,64}))?", re.ASCII | re.IGNORECASE)
COIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
USAGE = "Send /open INIT (replace INIT with the coin symbol). Paper only; no confirmation and no live orders."


class _TelegramFailure(RuntimeError):
    def __init__(self, message: str, retry_after: int = 5):
        super().__init__(message)
        self.retry_after = retry_after


class TelegramCommands:
    def __init__(self, *, token: str, allowed_user_id: str, scanner: Scanner, repo: Repository,
                 clock: Clock, health: Health, transport: httpx.AsyncBaseTransport | None = None):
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
        query = {"allowed_updates": ["message"], "timeout": POLL_SECONDS, "limit": 25}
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

    def _authorized(self, message: dict) -> bool:
        sender, chat = message.get("from"), message.get("chat")
        return (isinstance(sender, dict) and isinstance(chat, dict)
                and type(sender.get("id")) is int and sender["id"] == self._user_id and sender.get("is_bot") is False
                and type(chat.get("id")) is int
                and chat.get("type") == "private" and chat.get("id") == self._user_id
                and not any(k in message for k in ("sender_chat", "via_bot", "forward_origin",
                    "forward_from", "forward_from_chat", "forward_sender_name", "forward_date", "is_automatic_forward")))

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

    async def _reply(self, client: httpx.AsyncClient, text: str) -> None:
        try:
            await self._request(client, "sendMessage", {"chat_id": self._user_id,
                "text": self._scanner.notifier.scrub(text.replace(self._token, "***"))[:3000]}, timeout=5)
        except _TelegramFailure as exc:
            log.warning("Telegram command reply not delivered: %s", exc)

    async def _handle(self, client: httpx.AsyncClient, update: dict) -> None:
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
        if command[1].lower() in ("start", "help") or len(words) != 2 or not COIN.fullmatch(words[1]):
            await self._reply(client, USAGE)
            return
        # `getMe` or a busy database can take time; don't turn a delayed message into a future entry.
        if not self._fresh(sent_at):
            return
        update_id, coin = update["update_id"], words[1].upper()
        try:
            claimed = await self._repo.offload(self._repo.claim_telegram_open, self._bot_id, update_id, sent_at)
        except DB_OUTAGE_ERRORS:
            await self._reply(client, "No paper trade opened: command could not be recorded. Send a new command later.")
            return
        if not claimed or not self._fresh(sent_at):
            return

        try:
            trade = await self._scanner.open_coin_paper(coin, user_id=self._user_id, update_id=update_id)
        except ManualEntryRejected as exc:
            checks = list(dict.fromkeys(ENTRY_CHECK_MESSAGES.get(c, c.replace("_", " ")) for c in exc.checks))
            details = "\n" + "\n".join(f"• {check}" for check in checks[:5]) if checks else ""
            await self._reply(client, f"{coin} paper trade not opened: {exc}{details}")
        except (ExchangeError, *DB_OUTAGE_ERRORS):
            await self._reply(client, f"{coin}: exchange data or the database is unavailable. Check Trades before retrying.")
        except RuntimeError as exc:
            await self._reply(client, f"{coin} paper entry stopped: {exc}. Check Trades before retrying.")
        else:
            if trade.state is TradeState.HEDGED_OPEN:
                pair = trade.pair
                await self._reply(client, f"Opened {coin} paper trade {trade.id}.\n"
                    f"Long: {pair.long_leg.venue_name}\nShort: {pair.short_leg.venue_name}")
            else:
                await self._reply(client, f"{coin} paper entry did not complete ({trade.id}). "
                    f"{trade.gate_wait or 'Check the trade state in the dashboard.'}")

    async def run(self, stop: asyncio.Event) -> None:
        """Telegram waits for updates independently of scanning, alerts and position management."""
        self._started_at = int(self._clock.now().timestamp())
        last_error = None
        async with httpx.AsyncClient(transport=self._transport, trust_env=False) as client:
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
                self._health.mark("telegram_commands", True, "Listening for private paper commands",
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
                            await self._reply(client, "Command did not finish. Check Trades before retrying.")
                    self._offset = update["update_id"] + 1
                    self._last_update_at = self._clock.now().timestamp()
