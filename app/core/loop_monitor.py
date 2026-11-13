"""Event-loop watchdog: a loop that stops running cannot report itself, so a thread watches its heartbeat.

Audit 2026-11-13 (C1): synchronous database work froze the event loop for 2-4.6 minutes every hour. Every trade loop,
the API and the kill switch stopped, and health stayed green because the engine reported again within a second of
the freeze ending. This module makes such a freeze visible:

  heartbeat (in the loop)   ticks every `interval`; a late tick is a measured pause. A pause longer than `threshold`
                            turns the `event_loop` health component red for `red_for` seconds.
  watchdog (a thread)       while a pause is still going on, logs WHERE the loop is stuck (the innermost frames of
                            its thread), once per pause, so the cause can be fixed instead of guessed.
"""

import asyncio
import logging
import sys
import threading
import time
import traceback
from datetime import UTC, datetime

log = logging.getLogger(__name__)

DEFAULT_INTERVAL = 0.5
DEFAULT_THRESHOLD = 5.0  # a pause this long means risk checks were late
DEFAULT_RED_FOR = 600.0  # how long health stays red after a pause, so a freeze between two looks is still seen
HEALTH_EVERY = 5.0


class LoopMonitor:
    def __init__(self, health=None, *, interval: float = DEFAULT_INTERVAL, threshold: float = DEFAULT_THRESHOLD,
                 red_for: float = DEFAULT_RED_FOR, monotonic=time.monotonic):
        self.health, self.interval, self.threshold, self.red_for = health, interval, threshold, red_for
        self._now = monotonic
        self._beat = monotonic()
        self._loop_thread: int | None = None
        self._stop = threading.Event()
        self._reported: float | None = None  # beat time of the pause the watchdog already described
        self.max_pause = 0.0
        self.pauses = 0  # pauses longer than the threshold since start
        self.last_pause: dict | None = None
        self._last_pause_at: float | None = None

    def metrics(self) -> dict:
        return {"max_pause_ms": round(self.max_pause * 1000, 1), "pauses_over_threshold": self.pauses,
                "threshold_s": self.threshold, "last_pause": self.last_pause}

    async def heartbeat(self) -> None:
        self._loop_thread = threading.get_ident()
        self._beat = self._now()
        watchdog = threading.Thread(target=self._watch, name="event-loop-watchdog", daemon=True)
        watchdog.start()
        last_health = 0.0
        try:
            while not self._stop.is_set():
                await asyncio.sleep(self.interval)
                now = self._now()
                pause = now - self._beat - self.interval
                self._beat = now
                if pause > self.max_pause:
                    self.max_pause = pause
                if pause > self.threshold:
                    self.pauses += 1
                    self._last_pause_at = now
                    self.last_pause = {"seconds": round(pause, 1), "ended_at": datetime.now(UTC).isoformat()}
                    log.warning("event loop was blocked for %.1f s: trade management, the API and the kill switch "
                                "were all waiting", pause)
                    self._mark(False, f"blocked {pause:.0f} s, ended {self.last_pause['ended_at'][11:19]} UTC")
                    last_health = now
                elif now - last_health >= HEALTH_EVERY:
                    last_health = now
                    if self._last_pause_at is not None and now - self._last_pause_at < self.red_for:
                        self._mark(False, f"blocked {self.last_pause['seconds']:.0f} s, ended "
                                          f"{self.last_pause['ended_at'][11:19]} UTC")
                    else:
                        self._mark(True, f"responsive (longest pause {self.max_pause:.1f} s since start)")
        finally:
            self._stop.set()

    def stop(self) -> None:
        self._stop.set()

    def _mark(self, ok: bool, detail: str) -> None:
        if self.health is not None:
            self.health.mark("event_loop", ok, detail, stale_after=60)

    def _watch(self) -> None:
        while not self._stop.wait(1.0):
            beat = self._beat
            if self._now() - beat > self.threshold and self._reported != beat:
                self._reported = beat
                log.warning("event loop blocked for %.1f s so far; it is busy in:\n%s", self._now() - beat,
                            self._where())

    def _where(self) -> str:
        """The bot's own innermost frames (the cause) followed by the innermost library frames (what it waits on)."""
        frame = sys._current_frames().get(self._loop_thread) if self._loop_thread is not None else None
        if frame is None:
            return "  (stack unavailable)"
        stack = traceback.extract_stack(frame)
        own = [f for f in stack if "/app/" in f.filename and "site-packages" not in f.filename][-6:]
        inner = [f for f in stack[-3:] if f not in own]
        return "".join(traceback.format_list(own + inner)).rstrip()
