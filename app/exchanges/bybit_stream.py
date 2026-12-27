"""One public Bybit linear connection shared by the paper scanner and active positions."""

import asyncio
import json
import logging
import time
from collections import Counter

from websockets.asyncio.client import connect

from app.domain.market import Candle
from ._common import dec, ms_to_dt

log = logging.getLogger(__name__)
MAX_GAP = 10
_TOPIC = "kline.1."
_URL = "wss://stream.bybit.com/v5/public/linear"


class ClosedMinuteFeed:
    """Store only confirmed closes. The adapter owns history, freshness and REST reconciliation."""

    def __init__(self):
        self._wanted: dict[str, float] = {}
        self._recent: dict[str, dict[int, Candle]] = {}
        self._task: asyncio.Task | None = None
        self._connected = False
        self.stats = Counter()

    def watch(self, symbol: str) -> None:
        self._wanted[symbol] = time.monotonic()
        if len(self._wanted) > 64:
            self._forget(min(self._wanted, key=self._wanted.get))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="bybit-public-1m")

    def _forget(self, symbol: str) -> None:
        self._wanted.pop(symbol, None)
        self._recent.pop(symbol, None)

    def window(self, symbol: str, start: int, stop: int) -> list[Candle] | None:
        rows = self._recent.get(symbol, {})
        try:
            return [rows[i] for i in range(start, stop)]
        except KeyError:
            return None

    def _accept(self, msg: dict) -> None:
        topic = msg.get("topic", "")
        if not topic.startswith(_TOPIC):
            return
        symbol = topic[len(_TOPIC):]
        if symbol not in self._wanted:
            return
        for row in msg["data"]:
            if row.get("confirm") is not True or str(row["interval"]) != "1":
                continue
            start = int(row["start"])
            if start % 60000 or int(row["end"]) != start + 59999 or int(msg["ts"]) < start + 59999:
                continue
            o, h, l, c, v = (dec(row[k]) for k in ("open", "high", "low", "close", "volume"))
            if min(o, c) < l or max(o, c) > h or l <= 0 or v < 0:
                continue
            recent = self._recent.setdefault(symbol, {})
            recent[start // 60000] = Candle(venue="bybit_linear", symbol=symbol, open_time=ms_to_dt(start),
                                           open=o, high=h, low=l, close=c, volume=v)
            while len(recent) > MAX_GAP:
                recent.pop(min(recent))
            self.stats["confirmed"] += 1

    async def _listen(self, ws) -> None:
        subscribed = set()
        last_ping = time.monotonic()
        while True:
            now = time.monotonic()
            for symbol, seen in list(self._wanted.items()):
                if now - seen > 900:
                    self._forget(symbol)
            if not self._wanted:
                return
            wanted = set(self._wanted)
            for op, symbols in (("unsubscribe", subscribed - wanted), ("subscribe", wanted - subscribed)):
                if symbols:
                    await ws.send(json.dumps({"op": op, "args": [_TOPIC + s for s in sorted(symbols)]}))
            subscribed = wanted
            if now - last_ping >= 20:
                await ws.send('{"op":"ping"}')
                last_ping = now
            try:
                async with asyncio.timeout(1):
                    raw = await ws.recv()
            except TimeoutError:
                continue
            msg = json.loads(raw)
            if msg.get("success") is False:
                raise ValueError("Bybit rejected public subscription")
            self._accept(msg)

    async def _run(self) -> None:
        delay = 2
        while self._wanted:
            started = time.monotonic()
            try:
                async with connect(_URL, open_timeout=6, close_timeout=2, ping_interval=20, ping_timeout=15) as ws:
                    self._connected = True
                    self.stats["connections"] += 1
                    log.info("Bybit public 1m candle stream connected")
                    await self._listen(ws)
            except Exception as exc:  # REST remains available while this optional background feed reconnects.
                self.stats["disconnects"] += 1
                log.warning("Bybit candle stream unavailable (%s), using REST", type(exc).__name__)
            finally:
                self._connected = False
            if self._wanted:
                if time.monotonic() - started >= 60:
                    delay = 2
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    def diagnostics(self) -> dict:
        return {"connected": self._connected, "symbols": len(self._wanted), **self.stats}

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._wanted.clear()
        self._recent.clear()
