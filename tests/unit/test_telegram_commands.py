"""Telegram's transport is faked; commands still drive the real paper scanner and engine."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.core.clock import ManualClock
from app.core.health import Health
from app.exchanges.private.credentials import LiveCredentials
from app.notifications.notifier import Notifier
from app.notifications.telegram_commands import TelegramCommands
from app.persistence.repository import Repository
from tests.execution.test_scanner import Rig, calm_closes, wild_closes
from tests.unit.helpers import T0
from tests.unit.test_runtime import live_kw, runtime

USER_ID = 123456789
BOT_ID = 937
BOT_TOKEN = f"{BOT_ID}:test-token-never-used"


def message(clock, text="/open init", *, update_id=100, sent_at=None, sender=None, chat=None, **fields):
    return {"update_id": update_id, "message": {
        "date": int(clock.now().timestamp()) if sent_at is None else sent_at,
        "from": sender or {"id": USER_ID, "is_bot": False},
        "chat": chat or {"id": USER_ID, "type": "private"},
        "text": text, **fields,
    }}


class FakeTelegram:
    def __init__(self, batches):
        self.batches = list(batches)
        self.calls, self.replies, self.verify_calls = [], [], 0
        self.stop = asyncio.Event()

    def request(self, request):
        assert request.url.host == "api.telegram.org"
        data = json.loads(request.content)
        action = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((action, data))
        if action == "getUpdates":
            if self.batches:
                result = self.batches.pop(0)
            else:
                self.stop.set()
                result = []
        elif action == "getMe":
            self.verify_calls += 1
            result = {"id": BOT_ID, "username": "Test_Paper_Bot"}
        else:
            assert action == "sendMessage" and data["chat_id"] == USER_ID
            self.replies.append(data["text"])
            result = {}
        return httpx.Response(200, json={"ok": True, "result": result})


def telegram(rig, fake):
    return TelegramCommands(token=BOT_TOKEN, allowed_user_id=str(USER_ID), scanner=rig.scanner, clock=rig.clock,
                            repo=rig.repo, health=Health(rig.clock), transport=httpx.MockTransport(fake.request))


def init_market():
    rig = Rig(closes=wild_closes())
    for source in rig.src.values():
        source._meta = source._meta.model_copy(update={"symbol": "INITUSDT", "base": "INIT"})
    for row in rig.zd.payload["response"]["store-latest-hourly"]["data"]:
        row["Symbol"] = "INIT/USDT:USDT"
    assert rig.scan("INIT").opened == []
    assert rig.scanner.last_top_pairs[0]["asset"] == "INIT"
    for source in rig.src.values():
        source.candle_closes = calm_closes()
    return rig


def test_open_command_places_a_real_paper_hedge_before_reply_and_does_not_rescan():
    rig = init_market()
    fake = FakeTelegram([[message(rig.clock, "/open iNiT")]])
    now = rig.clock.now()
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.replies == ["Opened INIT paper trade arb0001.\nLong: L\nShort: S"]
    assert fake.calls[-1] == ("getUpdates", {"allowed_updates": ["message"], "timeout": 20, "limit": 25, "offset": 101})
    assert rig.clock.now() == now and rig.zd.calls == 1  # no scan, confirmation or scheduled slice wait
    trade, = rig.repo.all_trades()
    assert trade.state == "HEDGED_OPEN" and trade.run_mode == "paper"
    assert trade.context["manual_request"] == {"source": "telegram", "user_id": USER_ID, "update_id": 100}
    assert trade.context["decision"]["metrics"]["manual_source"] == "telegram"
    assert any(a.kind == "manual_paper_entry" and a.data["source"] == "telegram" for a in rig.repo.audit_for(trade.id))
    orders = rig.repo.orders_for(trade.id)
    assert len(orders) > 2 and all(o.status == "FILLED" and not o.reduce_only for o in orders)
    assert sum(o.filled_quantity for o in orders if o.leg == "long") == sum(o.filled_quantity for o in orders if o.leg == "short")


def test_wrong_sender_group_forward_edit_stale_and_other_bot_are_ignored(monkeypatch):
    rig = Rig()
    now = int(rig.clock.now().timestamp())
    fake = FakeTelegram([[
        message(rig.clock, update_id=1, sender={"id": 42, "is_bot": False, "first_name": "Operator"}),
        message(rig.clock, update_id=2, chat={"id": USER_ID, "type": "group"}),
        message(rig.clock, update_id=3, chat={"id": 42, "type": "private"}),
        message(rig.clock, update_id=4, sender={"id": USER_ID, "is_bot": True}),
        message(rig.clock, update_id=5, forward_origin={"type": "user"}),
        message(rig.clock, update_id=6, via_bot={"id": 42}),
        message(rig.clock, update_id=7, sent_at=now - 61),
        message(rig.clock, update_id=8, sent_at=now + 90),
        {"update_id": 9, "edited_message": message(rig.clock)["message"]},
        message(rig.clock, "/open@DifferentBot INIT", update_id=10),
        message(rig.clock, "/open /bad-argument", update_id=11),
        message(rig.clock, update_id=12, sent_at=now - 10),  # from before this listener started
    ]])

    async def unexpected(*args, **kwargs):
        pytest.fail("this update must never be sent to the trade engine")

    monkeypatch.setattr(rig.scanner, "open_coin_paper", unexpected)
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.verify_calls == 1 and len(fake.replies) == 1 and "Send /open INIT" in fake.replies[0]
    assert rig.repo.get_kv(f"telegram_open:{BOT_ID}") is None


def test_duplicate_update_is_never_executed_twice_even_after_listener_restart(monkeypatch):
    rig = init_market()
    update = message(rig.clock, "/open@Test_Paper_Bot INIT")
    fake = FakeTelegram([[update, update]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.verify_calls == 1 and len(fake.replies) == 1

    async def unexpected(*args, **kwargs):
        pytest.fail("replayed command must not reach the scanner")

    monkeypatch.setattr(rig.scanner, "open_coin_paper", unexpected)
    replay = FakeTelegram([[update]])
    asyncio.run(telegram(rig, replay).run(replay.stop))
    assert replay.replies == []
    assert len(rig.repo.all_trades()) == 1


@pytest.mark.parametrize(("case", "reason"), [
    ("paused", "paused by the kill switch"),
    ("stale_market", "No fresh tradable Market pair for INIT"),
    ("no_pair", "No fresh tradable Market pair for UNLISTED"),
    ("volatile", "Market too volatile"),
    ("database", "command could not be recorded"),
])
def test_command_fails_closed_and_explains_why(case, reason, monkeypatch):
    rig = init_market()
    coin = "INIT"
    if case == "paused":
        rig.kill.pause("operator", "test")
    elif case == "stale_market":
        rig.clock.advance(seconds=rig.params.zero_delta_max_age_seconds + 1)
    elif case == "no_pair":
        coin = "UNLISTED"
    elif case == "volatile":
        rig.src["L"].candle_closes = wild_closes()
    else:
        def unavailable(*args):
            raise OperationalError("no database", None, RuntimeError("network down"))
        monkeypatch.setattr(rig.repo, "claim_telegram_open", unavailable)
    fake = FakeTelegram([[message(rig.clock, f"/open {coin}")]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert len(fake.replies) == 1 and reason in fake.replies[0]
    assert rig.repo.all_trades() == []


def test_durable_claim_rejects_old_commands_even_after_a_database_reopen(tmp_path):
    clock = ManualClock(T0)
    url = f"sqlite:///{tmp_path / 'bot.db'}"
    repo = Repository(url, clock)
    assert repo.claim_telegram_open(BOT_ID, 20, 500)
    repo.engine.dispose()
    repo = Repository(url, clock)
    assert not repo.claim_telegram_open(BOT_ID, 20, 500)
    assert not repo.claim_telegram_open(BOT_ID, 200, 499)
    assert repo.claim_telegram_open(BOT_ID, 21, 500)
    assert repo.claim_telegram_open(BOT_ID, 1, 600)  # Telegram can reset the sequence after a week


def test_long_poll_releases_on_shutdown_and_reports_optional_health():
    async def run():
        clock = ManualClock(T0)
        repo, health = Repository("sqlite://", clock), Health(clock)
        stop, second_poll = asyncio.Event(), asyncio.Event()

        async def request(r):
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(200, json={"ok": True, "result": []})
            second_poll.set()
            await asyncio.Future()

        calls = 0
        commands = TelegramCommands(token=BOT_TOKEN, allowed_user_id=str(USER_ID), clock=clock, repo=repo, health=health,
            scanner=SimpleNamespace(notifier=Notifier(repo)), transport=httpx.MockTransport(request))
        task = asyncio.create_task(commands.run(stop))
        await asyncio.wait_for(second_poll.wait(), 1)
        assert health.snapshot()["telegram_commands"]["ok"]
        assert not health.snapshot()["telegram_commands"]["critical"]
        stop.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(run())


def test_bootstrap_enables_only_configured_paper_commands_without_exposing_token():
    assert runtime(telegram_bot_token=BOT_TOKEN, telegram_allowed_user_id=str(USER_ID)).runner.telegram_commands is None
    settings = {"telegram_commands_enabled": True, "telegram_bot_token": BOT_TOKEN}
    invalid = runtime(**settings, telegram_allowed_user_id="-100123")
    assert invalid.runner.telegram_commands is None and not invalid.health.snapshot()["telegram_commands"]["ok"]
    paper = runtime(**settings, telegram_allowed_user_id=str(USER_ID))
    assert paper.runner.telegram_commands is not None
    assert BOT_TOKEN not in repr(paper.settings) and BOT_TOKEN not in str(paper.health.snapshot())
    creds = LiveCredentials(_env_file=None, binance_api_key="b", binance_api_secret="x",
                            bybit_api_key="y", bybit_api_secret="z")
    live = runtime(**live_kw(), **settings, telegram_allowed_user_id=str(USER_ID), credentials=creds)
    assert live.runner.telegram_commands is None and "only in paper mode" in live.health.snapshot()["telegram_commands"]["detail"]
    asyncio.run(live.aclose())
