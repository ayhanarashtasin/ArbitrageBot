"""Offline verification of Bybit's optional paper candle refresh path."""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from app.bootstrap import default_source_lookup
from app.exchanges import bybit_stream
from app.exchanges.base import ExchangeRequestError
from app.exchanges.bybit import BybitLinearAdapter
from tests.exchanges.helpers import NOW, ms


SYMBOL = "BTCUSDT"


def msg(start, confirmed=True):
    return {"topic": "kline.1." + SYMBOL, "ts": ms(start) + 60020, "data": [{
        "interval": "1", "start": ms(start), "end": ms(start) + 59999, "confirm": confirmed,
        "open": "5", "high": "6", "low": "4", "close": "5.1", "volume": "25.001",
    }]}


class Stream:
    def __init__(self):
        self.sent = []
        self.messages = asyncio.Queue()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    async def recv(self):
        return await self.messages.get()


def scenario(monkeypatch, action):
    async def run():
        stream = Stream()
        monkeypatch.setattr(bybit_stream, "connect", lambda *a, **kw: stream)
        now = [NOW]
        calls = []

        def response(request):
            n = int(request.url.params["limit"])
            calls.append(n)
            rows = [[ms(now[0] - timedelta(minutes=i)), "5", "6", "4", "5.1", "25.001", "100"]
                    for i in range(n)]
            return httpx.Response(200, json={"retCode": 0, "time": ms(now[0]), "result": {"list": rows}})

        async with BybitLinearAdapter(stream_candles=True, now=lambda: now[0],
                                      transport=httpx.MockTransport(response)) as adapter:
            fetch = lambda: adapter.get_closed_candles(SYMBOL, "1m", 5)
            assert len(await fetch()) == 5
            assert calls == [6]
            await asyncio.sleep(0)
            assert stream.sent == [{"op": "subscribe", "args": ["kline.1.BTCUSDT"]}]
            await action(adapter, stream, fetch, calls, now)
        assert adapter._feed._task.done()
        assert not adapter.candle_diagnostics()["connected"]
    asyncio.run(run())


def test_confirmed_closes_are_shared_and_match_rest(monkeypatch):
    async def action(a, ws, fetch, calls, now):
        for offset in (1, 0, 1):
            await ws.messages.put(json.dumps(msg(NOW + timedelta(minutes=offset))))
        for _ in range(10):
            if a.candle_diagnostics().get("confirmed") == 3:
                break
            await asyncio.sleep(0)
        now[0] += timedelta(minutes=2)
        first, second = await asyncio.gather(fetch(), fetch())
        assert first == second and first is not second
        assert calls == [6] and a.candle_diagnostics()["stream_refreshes"] == 1
        assert first == await a.get_candles(SYMBOL, "1m", 5)
    scenario(monkeypatch, action)


def test_open_malformed_and_wrong_symbol_candles_trigger_rest_repair(monkeypatch):
    async def action(a, ws, fetch, calls, now):
        feed = a._feed
        feed._accept(msg(NOW, False))
        feed._accept({**msg(NOW), "topic": "kline.1.ETHUSDT"})
        feed._accept(msg(NOW + timedelta(seconds=1)))
        feed._accept({**msg(NOW), "ts": ms(NOW)})
        bad = msg(NOW)
        bad["data"][0]["close"] = "-2"
        feed._accept(bad)
        assert not feed.stats["confirmed"]
        now[0] += timedelta(minutes=1)
        bars = await fetch()
        assert calls == [6, 3]
        assert bars[-1].open_time == NOW
        assert a.candle_diagnostics()["rest_repairs"] == 1
    scenario(monkeypatch, action)


def test_overlap_conflict_reloads_and_stale_data_cannot_pass(monkeypatch):
    async def action(a, ws, fetch, calls, now):
        before = await fetch()
        now[0] += timedelta(minutes=1)
        loads = []

        async def changed(symbol, count):
            loads.append(count)
            latest = before[-1].model_copy(update={"open_time": NOW})
            if count == 2:
                return [before[-1].model_copy(update={"close": Decimal(5)}), latest]
            return before[1:] + [latest]
        monkeypatch.setattr(a, "_paced_minutes", changed)
        assert (await fetch())[-1].open_time == NOW
        assert loads == [2, 5]
        now[0] += timedelta(minutes=1)
        with pytest.raises(ExchangeRequestError, match="latest closed"):
            await fetch()
        assert loads == [2, 5, 2, 5]
    scenario(monkeypatch, action)


def test_lookup_is_opt_in_and_shares_a_single_bybit_stream():
    async def check():
        cache = {}
        lookup = default_source_lookup(cache, bybit_stream_candles=True)
        a = lookup("Bybit USDT")
        assert a is lookup("Bybit USDC")
        assert a._feed is not None and a._feed._task is None
        await a.close()
        async with default_source_lookup({})("Bybit USDT") as default:
            assert default._feed is None
    asyncio.run(check())
