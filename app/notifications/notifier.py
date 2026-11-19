"""Alerts (project.md section 48). Every alert is stored first; Telegram delivery is optional and best effort.

Alerts never contain secrets: message text is scrubbed of any configured secret value before storage or
sending, and delivery failures are recorded without the request URL (which contains the bot token).

Delivery (audit 2026-11-13, H2/H5):
- it runs in a background task, so a slow Telegram never holds up a trade step (it used to wait up to 10 s inline);
- the same alert kind for the same trade is sent at most once per REPEAT_WINDOW_SECONDS (a venue that flapped
  between DEGRADED and resumed produced 20 critical alerts in 4.5 minutes). One-off milestones are always sent;
- at most MAX_PER_MINUTE messages a minute; whatever is held back is counted and the next message says so;
- TELEGRAM_MIN_SEVERITY can keep routine info alerts off the phone. Every alert is still stored and logged.
"""

import asyncio
import logging
import time
from collections import deque

import httpx

from app.persistence.repository import Repository

log = logging.getLogger(__name__)

SEVERITIES = ("info", "warning", "critical")

# Kinds required by section 48. The engine may only raise kinds from this list.
ALERT_KINDS = frozenset({
    "zero_delta_auth_failure", "zero_delta_stale_data", "zero_delta_outage", "candidate_found",
    "candidate_rejected", "direct_venue_mismatch", "waiting_for_low_volatility", "entry_started", "entry_paused",
    "entry_resumed", "entry_completed", "partial_fill", "one_leg_failure", "delta_imbalance", "venue_disconnect",
    "stale_direct_data", "margin_warning", "liquidation_warning", "controlled_exit_30pct", "emergency_exit_10pct",
    "trade_closed", "funding_payment", "final_pnl", "critical_error", "manual_intervention_required",
    "kill_switch", "startup", "recovery", "pairs_selected",
})
# Events that happen once per occurrence and must never be folded into an earlier message.
ALWAYS_SEND = frozenset({
    "startup", "recovery", "entry_started", "entry_completed", "trade_closed", "final_pnl", "funding_payment",
    "pairs_selected", "kill_switch", "manual_intervention_required", "emergency_exit_10pct", "controlled_exit_30pct",
})
REPEAT_WINDOW_SECONDS = 600.0
MAX_PER_MINUTE = 20
MAX_QUEUED = 200
SEND_TIMEOUT_SECONDS = 10.0


class Notifier:
    def __init__(self, repo: Repository, *, telegram_enabled: bool = False, bot_token: str | None = None,
                 chat_id: str | None = None, secrets: list[str] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, min_severity: str = "info",
                 repeat_window: float = REPEAT_WINDOW_SECONDS, max_per_minute: int = MAX_PER_MINUTE,
                 monotonic=time.monotonic, mode: str | None = None):
        if min_severity not in SEVERITIES:
            raise ValueError(f"unknown severity {min_severity!r}")
        self._repo = repo
        self._enabled = telegram_enabled and bool(bot_token and chat_id)
        self._token, self._chat = bot_token, chat_id
        self._secrets = [s for s in (secrets or []) if s]
        if bot_token:
            self._secrets.append(bot_token)
        self._transport = transport
        # Telegram messages say which money they are about; the stored alert text stays as it was.
        self._tag = f"[{mode.upper()}] " if mode else ""
        self._min_level = SEVERITIES.index(min_severity)
        self._repeat_window, self._max_per_minute, self._now = repeat_window, max_per_minute, monotonic
        self._last_sent: dict[tuple[str, str | None], float] = {}
        self._sent_at: deque[float] = deque()
        self._held_back = 0  # suppressed since the last delivered message
        self.suppressed = 0  # suppressed since start
        self._queue: asyncio.Queue | None = None
        self._sender: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: httpx.AsyncClient | None = None

    def scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    async def alert(self, kind: str, message: str, *, severity: str = "info", trade_id: str | None = None) -> None:
        if kind not in ALERT_KINDS:
            raise ValueError(f"unknown alert kind {kind!r}")
        if severity not in SEVERITIES:
            raise ValueError(f"unknown severity {severity!r}")
        text = self.scrub(message)
        alert_id = self._repo.add_alert(kind, severity, text, trade_id)
        log.log({"info": logging.INFO, "warning": logging.WARNING, "critical": logging.ERROR}[severity],
                 "[%s] %s%s", kind, f"({trade_id}) " if trade_id else "", text,
                 extra={"alert_kind": kind})  # the console shows milestone kinds only
        if not self._enabled or SEVERITIES.index(severity) < self._min_level:
            return
        if not self._admit(kind, trade_id):
            self._held_back += 1
            self.suppressed += 1
            return
        prefix = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}[severity]
        body = f"{self._tag}{prefix} {kind}" + (f" ({trade_id})" if trade_id else "") + f"\n{text}"
        if self._held_back:
            body += f"\n(+{self._held_back} repeated or rate-limited alert(s) not sent; see the dashboard)"
            self._held_back = 0
        queue = self._ensure_sender()
        if queue.qsize() >= MAX_QUEUED:
            self._held_back += 1
            self.suppressed += 1
            return
        queue.put_nowait((alert_id, body))

    def _admit(self, kind: str, trade_id: str | None) -> bool:
        """Repeat suppression and the per-minute cap. Decided when the alert is raised, so the order is kept."""
        now = self._now()
        while self._sent_at and now - self._sent_at[0] > 60:
            self._sent_at.popleft()
        if len(self._sent_at) >= self._max_per_minute:
            return False
        key = (kind, trade_id)
        if kind not in ALWAYS_SEND:
            last = self._last_sent.get(key)
            if last is not None and now - last < self._repeat_window:
                return False
            self._last_sent[key] = now
            if len(self._last_sent) > 2000:  # bounded: forget the oldest keys
                for old in list(self._last_sent)[:500]:
                    self._last_sent.pop(old, None)
        self._sent_at.append(now)
        return True

    def _ensure_sender(self) -> asyncio.Queue:
        loop = asyncio.get_running_loop()
        if self._queue is None or self._loop is not loop or self._sender is None or self._sender.done():
            if self._loop is not loop:
                self._client = None  # a client belongs to the loop that created it
            self._loop, self._queue = loop, asyncio.Queue()
            self._sender = loop.create_task(self._send_loop(self._queue), name="telegram-sender")
        return self._queue

    async def _send_loop(self, queue: asyncio.Queue) -> None:
        while True:
            alert_id, body = await queue.get()
            try:
                await self._deliver(alert_id, body)
            finally:
                queue.task_done()

    async def _deliver(self, alert_id: int, body: str) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self._transport, timeout=SEND_TIMEOUT_SECONDS)
        try:
            resp = await self._client.post(f"https://api.telegram.org/bot{self._token}/sendMessage",
                                           json={"chat_id": self._chat, "text": body})
            if resp.status_code == 200:
                self._repo.mark_alert_delivered(alert_id)
            else:
                log.warning("Telegram delivery failed (HTTP %s)", resp.status_code)
        except httpx.HTTPError as exc:
            log.warning("Telegram delivery failed (%s)", type(exc).__name__)  # never log the URL or token
        except Exception as exc:  # noqa: BLE001 - a delivery bug must never end the sender or expose its request
            log.warning("Telegram delivery failed (%s)", type(exc).__name__)

    async def flush(self, wait_seconds: float = SEND_TIMEOUT_SECONDS + 5) -> None:
        """Wait (bounded) until every queued message has been sent or has failed."""
        if self._queue is not None and self._loop is asyncio.get_running_loop():
            try:
                await asyncio.wait_for(self._queue.join(), wait_seconds)
            except TimeoutError:
                log.warning("Telegram: %d alert(s) still unsent at flush", self._queue.qsize())

    async def aclose(self) -> None:
        await self.flush(wait_seconds=5)
        if self._sender is not None and self._loop is asyncio.get_running_loop():
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)
        self._sender = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None
