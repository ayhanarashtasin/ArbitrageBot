"""Telegram's transport is faked; commands still drive the real paper scanner and engine."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.core.clock import ManualClock
from app.core.health import Health
from app.domain.trade import TradeState
from app.exchanges.private.credentials import LiveCredentials
from app.notifications.notifier import Notifier
from app.notifications.telegram_commands import MENU_TTL_SECONDS, TelegramCommands
from app.persistence.repository import Repository
from tests.execution.test_scanner import Rig, calm_closes, wild_closes
from tests.unit.helpers import T0, book
from tests.unit.test_runtime import live_kw, runtime

USER_ID = 123456789
BOT_ID = 937
BOT_TOKEN = f"{BOT_ID}:test-token-never-used"
PAPER = "[PAPER] "


def message(clock, text="/open paper init", *, update_id=100, sent_at=None, sender=None, chat=None, **fields):
    return {"update_id": update_id, "message": {
        "date": int(clock.now().timestamp()) if sent_at is None else sent_at,
        "from": sender or {"id": USER_ID, "is_bot": False},
        "chat": chat or {"id": USER_ID, "type": "private"},
        "text": text, **fields,
    }}


def tap(label="1)", *, update_id=200, user=USER_ID, menu=-1, author=BOT_ID, chat=None, data=None):
    """A button press on the menu the fake bot sent last (or `menu`), built when Telegram is polled."""
    def build(fake):
        sent = fake.menus[menu]
        payload = data or next(b["callback_data"] for b in sent["buttons"] if b["text"].startswith(label))
        return [{"update_id": update_id, "callback_query": {
            "id": f"q{update_id}", "from": {"id": user, "is_bot": False}, "chat_instance": "c", "data": payload,
            "message": {"message_id": sent["message_id"], "date": 0, "text": sent["text"],
                        "chat": chat or {"id": USER_ID, "type": "private"}, "from": {"id": author, "is_bot": True}}}}]
    return build


class FakeTelegram:
    def __init__(self, batches):
        self.batches = list(batches)
        self.calls, self.replies, self.menus, self.answers, self.cleared = [], [], [], [], []
        self.fail_menu = False
        self.hold = None  # keep polling (no stop) while this returns True: a started close/entry can then finish
        self.verify_calls, self.next_message_id = 0, 1
        self.stop = asyncio.Event()

    def request(self, request):
        assert request.url.host == "api.telegram.org"
        data = json.loads(request.content)
        action = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((action, data))
        if action == "getUpdates":
            if self.batches:
                batch = self.batches.pop(0)
                result = batch(self) if callable(batch) else batch
            else:
                if self.hold is None or not self.hold():
                    self.stop.set()
                result = []
        elif action == "getMe":
            self.verify_calls += 1
            result = {"id": BOT_ID, "username": "Test_Paper_Bot"}
        elif action == "sendMessage":
            assert data["chat_id"] == USER_ID
            result = {"message_id": self.next_message_id, "chat": {"id": USER_ID, "type": "private"},
                      "from": {"id": BOT_ID, "is_bot": True}}
            self.replies.append(data["text"])
            if "reply_markup" in data:
                self.menus.append({"message_id": self.next_message_id, "text": data["text"],
                                   "buttons": [row[0] for row in data["reply_markup"]["inline_keyboard"]]})
            self.next_message_id += 1
        elif action == "answerCallbackQuery":
            self.answers.append(data["text"])
            result = True
        elif action == "setMyCommands":
            if self.fail_menu:
                return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request"})
            result = True
        else:
            assert action == "editMessageReplyMarkup" and data["reply_markup"] == {"inline_keyboard": []}
            self.cleared.append(data["message_id"])
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})


class Monotonic:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def telegram(rig, fake, **kw):
    return TelegramCommands(token=BOT_TOKEN, allowed_user_id=str(USER_ID), scanner=rig.scanner, clock=rig.clock,
                            repo=rig.repo, health=Health(rig.clock), transport=httpx.MockTransport(fake.request), **kw)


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


def three_routes(monkeypatch):
    """Today's real Market shape: one coin, three venue routes. The scanner's open is recorded, not executed."""
    rig = Rig()
    rig.scanner.last_market_at = rig.clock.now().isoformat()
    rig.scanner.last_top_pairs = [
        {"asset": "INIT", "long": "Bybit USDT", "short": "OKX", "mean_apr": 704.47, "now_apr": 445.03, "entry_id": "a"},
        {"asset": "SOPH", "long": "Gate", "short": "OKX", "mean_apr": 650.0, "now_apr": 12.0, "entry_id": "s"},
        {"asset": "INIT", "long": "Binance USDT", "short": "OKX", "mean_apr": 514.39, "now_apr": 868.51,
         "entry_id": "b"},
        {"asset": "INIT", "long": "Bybit USDT", "short": "Binance USDT", "mean_apr": 190.09, "now_apr": -423.48,
         "entry_id": "c"},
        {"asset": "INIT", "long": "Hyperliquid", "short": "OKX", "mean_apr": 150.0, "now_apr": 1.0},
    ]
    opened = []

    async def record(asset, long, short, *, request):
        opened.append((asset, long, short, request))
        return SimpleNamespace(state=TradeState.HEDGED_OPEN, id="arb0042", gate_wait=None)

    monkeypatch.setattr(rig.scanner, "open_route", record)
    return rig, opened


def hold(rig, trade_id, long, short, *, asset="INIT", run_mode="paper"):
    """An unfinished trade on one route, as the repository returns it."""
    rig.repo.create_trade(id=trade_id, asset=asset, run_mode=run_mode, long_venue=long, short_venue=short,
                          long_symbol=f"{asset}USDT", short_symbol=f"{asset}-USDT-SWAP", state="HEDGED_OPEN",
                          opened_at=rig.clock.now(), target_notional_per_leg=500, leverage=4, context={})


def test_open_paper_offers_the_routes_not_open_yet_beside_an_open_trade_of_the_coin(monkeypatch):
    """Paper keeps one trade per route, not per coin (project.md section 86): holding INIT Long Bybit / Short Binance,
    the operator can still open INIT Long Binance / Short OKX."""
    rig, opened = three_routes(monkeypatch)
    hold(rig, "arb0107", "Bybit USDT", "Binance USDT")
    fake = FakeTelegram([[message(rig.clock, "/open paper init")], tap("2)")])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    menu, = fake.menus
    assert [b["text"] for b in menu["buttons"]] == [
        "1) PAPER: Long Bybit USDT / Short OKX", "2) PAPER: Long Binance USDT / Short OKX", "Cancel"]
    assert ("Not tradable in this mode: Hyperliquid/OKX\n"
            "Already open: arb0107 Long Bybit USDT / Short Binance USDT") in menu["text"]
    assert opened == [("INIT", "Binance USDT", "OKX", {"source": "telegram", "user_id": USER_ID, "update_id": 200})]


def test_open_lists_every_route_of_the_coin_and_a_tap_opens_exactly_that_route(monkeypatch):
    rig, opened = three_routes(monkeypatch)
    fake = FakeTelegram([[message(rig.clock, "/open paper init")], tap("2)")])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    menu, = fake.menus
    assert menu["text"].startswith(PAPER + "INIT: choose a route")
    assert "$500 per leg" in menu["text"] and "simulated money" in menu["text"]
    assert ("1) Long Bybit USDT / Short OKX · 7d avg 704% · now 445% APR\n"
            "2) Long Binance USDT / Short OKX · 7d avg 514% · now 869% APR\n"
            "3) Long Bybit USDT / Short Binance USDT · 7d avg 190% · now -423% APR\n"
            "Not tradable in this mode: Hyperliquid/OKX") in menu["text"]
    assert [b["text"] for b in menu["buttons"]] == [
        "1) PAPER: Long Bybit USDT / Short OKX", "2) PAPER: Long Binance USDT / Short OKX",
        "3) PAPER: Long Bybit USDT / Short Binance USDT", "Cancel"]
    assert all(len(b["callback_data"].encode()) <= 64 for b in menu["buttons"])
    assert opened == [("INIT", "Binance USDT", "OKX", {"source": "telegram", "user_id": USER_ID, "update_id": 200})]
    assert fake.answers == ["Opening…"] and fake.cleared == [menu["message_id"]]
    assert fake.replies[-1] == PAPER + "Opened INIT paper trade arb0042.\nLong: Binance USDT\nShort: OKX"
    assert ("getUpdates", {"allowed_updates": ["message", "callback_query"], "timeout": 20, "limit": 25,
                           "offset": 101}) in fake.calls


def test_open_paper_then_tap_places_a_real_paper_hedge_before_reply_and_does_not_rescan():
    rig = init_market()
    fake = FakeTelegram([[message(rig.clock, "/open paper iNiT")], tap("1)")])
    now = rig.clock.now()
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert [b["text"] for b in fake.menus[0]["buttons"]] == ["1) PAPER: Long L / Short S", "Cancel"]
    assert fake.replies[-1] == PAPER + "Opened INIT paper trade arb0001.\nLong: L\nShort: S"
    assert rig.clock.now() == now and rig.zd.calls == 1  # no scan, confirmation or scheduled slice wait
    trade, = rig.repo.all_trades()
    assert trade.state == "HEDGED_OPEN" and trade.run_mode == "paper"
    assert trade.context["manual_request"] == {"source": "telegram", "user_id": USER_ID, "update_id": 200}
    assert trade.context["decision"]["metrics"]["manual_source"] == "telegram"
    assert any(a.kind == "manual_paper_entry" and a.data["source"] == "telegram" for a in rig.repo.audit_for(trade.id))
    orders = rig.repo.orders_for(trade.id)
    assert len(orders) > 2 and all(o.status == "FILLED" and not o.reduce_only for o in orders)
    assert sum(o.filled_quantity for o in orders if o.leg == "long") == sum(o.filled_quantity for o in orders if o.leg == "short")


@pytest.mark.parametrize(("text", "reply"), [
    ("/open live INIT", "Refused: this bot runs in PAPER mode, so it cannot place real orders. Nothing was sent."),
    ("/open INIT", "Use /open paper COIN or /open live COIN"),
    ("/open paper", "Use /open paper COIN or /open live COIN"),
    ("/open paper INIT extra", "Use /open paper COIN or /open live COIN"),
    ("/open demo INIT", "Use /open paper COIN or /open live COIN"),
])
def test_wrong_mode_and_incomplete_open_commands_offer_no_buttons(text, reply, monkeypatch):
    rig, opened = three_routes(monkeypatch)
    fake = FakeTelegram([[message(rig.clock, text)]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert len(fake.replies) == 1 and fake.replies[0].startswith(PAPER) and reply in fake.replies[0]
    assert fake.menus == [] and opened == []


def test_wrong_sender_group_forward_edit_stale_and_other_bot_are_ignored(monkeypatch):
    rig, opened = three_routes(monkeypatch)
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
        message(rig.clock, "/open@DifferentBot paper INIT", update_id=10),
        message(rig.clock, "/open paper /bad-argument", update_id=11),
        message(rig.clock, update_id=12, sent_at=now - 10),  # from before this listener started
        message(rig.clock, "/pause", update_id=13, forward_origin={"type": "user"}),
    ]])
    commands = telegram(rig, fake)
    asyncio.run(commands.run(fake.stop))
    assert fake.verify_calls == 1 and len(fake.replies) == 1 and "Use /open paper COIN" in fake.replies[0]
    assert fake.menus == [] and opened == [] and rig.kill.entries_allowed
    assert rig.repo.get_kv(f"telegram_open:{BOT_ID}") is None


def test_buttons_work_once_expire_and_only_for_the_operator_in_the_private_chat(monkeypatch):
    rig, opened = three_routes(monkeypatch)
    clock = Monotonic()

    def later(fake):
        clock.now += MENU_TTL_SECONDS + 1
        return tap("2)", update_id=208, menu=1)(fake)

    fake = FakeTelegram([
        [message(rig.clock, update_id=100)],
        tap("1)", update_id=201, user=42),  # another user: ignored, not even answered
        tap("1)", update_id=202, author=42),  # not this bot's message
        tap("1)", update_id=203, chat={"id": 42, "type": "private"}),
        tap("1)", update_id=204, data="not-a-token.1"),
        tap("3)", update_id=205),  # the operator: this one opens
        tap("1)", update_id=206),  # the same menu again: already used
        [message(rig.clock, update_id=207)],
        later,  # a second menu, tapped after it expired
        [message(rig.clock, update_id=209)],
        tap("Cancel", update_id=210, menu=2),
    ])
    asyncio.run(telegram(rig, fake, monotonic=clock).run(fake.stop))
    assert opened == [("INIT", "Bybit USDT", "Binance USDT", {"source": "telegram", "user_id": USER_ID,
                                                                "update_id": 205})]
    expired = "These buttons have expired. Send the command again."
    assert fake.answers == [expired, expired, expired, "Opening…", expired, expired, "Cancelled"]
    assert PAPER + "Cancelled. Nothing was done." in fake.replies


def test_a_tap_after_a_restart_cannot_trade(monkeypatch):
    rig, opened = three_routes(monkeypatch)
    first = FakeTelegram([[message(rig.clock)]])
    asyncio.run(telegram(rig, first).run(first.stop))
    replay = FakeTelegram([])
    replay.menus = first.menus
    replay.batches = [tap("1)"), [message(rig.clock, update_id=300)]]
    replay.next_message_id = 5
    asyncio.run(telegram(rig, replay).run(replay.stop))
    assert opened == [] and replay.answers == ["These buttons have expired. Send the command again."]
    assert replay.menus[-1]["message_id"] == 5  # a fresh command still works after the restart


@pytest.mark.parametrize(("case", "reason"), [
    ("paused", "New trades are paused (bot and manual). Send /resume to allow them. Nothing was opened."),
    ("every_route_open", "INIT has no route you can open now"),
    ("no_pair", "UNLISTED has no route you can open now"),
    ("no_market", "No Market data yet"),
])
def test_open_explains_upfront_why_nothing_can_be_opened(case, reason, monkeypatch):
    rig, opened = three_routes(monkeypatch)
    coin = "INIT"
    if case == "paused":
        rig.kill.pause("operator", "test")
    elif case == "every_route_open":  # paper: one trade per route, and each tradable INIT route already has one
        for n, (long, short) in enumerate([("Bybit USDT", "OKX"), ("Binance USDT", "OKX"),
                                           ("Bybit USDT", "Binance USDT")], 1):
            hold(rig, f"arb000{n}", long, short)
        reason = (f"INIT has no route you can open now (Market {rig.clock.now():%H:%M} UTC). Nothing was opened.\n"
                  "• Long Bybit USDT / Short OKX: already open (arb0001)\n"
                  "• Long Binance USDT / Short OKX: already open (arb0002)\n"
                  "• Long Bybit USDT / Short Binance USDT: already open (arb0003)\n"
                  "• Long Hyperliquid / Short OKX: not tradable in this mode")
    elif case == "no_pair":
        coin = "UNLISTED"
    else:
        rig.scanner.last_market_at = None
    fake = FakeTelegram([[message(rig.clock, f"/open paper {coin}")]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert len(fake.replies) == 1 and reason in fake.replies[0] and fake.menus == [] and opened == []


@pytest.mark.parametrize(("case", "reason"), [
    ("stale_book", "Safety checks did not pass. No paper orders were sent.\n• Long venue order book too old"),
    ("gone", "is no longer in the current Market"),
])
def test_a_refused_entry_explains_why(case, reason):
    rig = init_market()
    if case == "stale_book":
        rig.src["L"].book_override = book([(99.99, 100)], [(100.01, 100)], venue="L", age_ms=10_000,
                                           now=rig.clock.now())

    def maybe_gone(fake):
        if case == "gone":
            rig.scanner._market_routes.clear()
        return tap("1)")(fake)

    fake = FakeTelegram([[message(rig.clock, "/open paper INIT")], maybe_gone])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.replies[-1].startswith(PAPER + "INIT (Long L / Short S) not opened") and reason in fake.replies[-1]
    assert rig.repo.all_trades() == []


def test_a_manual_trade_opens_against_the_strategy_rules_and_lists_them():
    rig = init_market()
    rig.src["L"].candle_closes = wild_closes()  # the bot itself would wait for calm
    fake = FakeTelegram([[message(rig.clock, "/open paper INIT")], tap("1)")])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.replies[-1].startswith(PAPER + "Opened INIT paper trade arb0001.\nLong: L\nShort: S\n"
                                       "Rules not enforced (manual trade):\n")
    assert "• Market too volatile right now (waiting for calm)" in fake.replies[-1]
    assert "Funding is against this trade" not in fake.replies[-1]
    trade, = rig.repo.all_trades()
    assert trade.state == "HEDGED_OPEN" and "low_vol_score" in trade.context["decision"]["rules_ignored"]
    commands = telegram(rig, fake)
    note = commands._ignored_note(("net_funding_positive_now", "expected_net_edge"))
    assert note == ("\nRules not enforced (manual trade):\n• Current funding difference is not positive\n"
                    "• Funding gap too small after fees and slippage\nFunding is against this trade right now. If it "
                    "stays that way, the normal exit will close it after about 60 minutes.")


def test_pause_resume_and_flatten_from_telegram():
    rig = Rig()
    fake = FakeTelegram([
        [message(rig.clock, "/pause", update_id=1)],
        [message(rig.clock, "/pause", update_id=2)],
        [message(rig.clock, "/resume", update_id=3)],
        tap("Allow new trades", update_id=4),
        [message(rig.clock, "/flatten", update_id=5)],
        tap("EMERGENCY", update_id=6),
        [message(rig.clock, "/resume", update_id=7)],
        tap("Clear the flatten", update_id=8),
    ])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    actions = [(h["action"], h["actor"]) for h in rig.kill.history]
    actor = f"telegram:{USER_ID}"
    assert actions == [("PAUSE_NEW_ENTRIES", actor), ("RESUME_ENTRIES", actor), ("EMERGENCY_FLATTEN", actor),
                       ("CLEAR_EMERGENCY_FLATTEN", actor), ("RESUME_ENTRIES", actor)]
    assert rig.kill.entries_allowed and not rig.kill.emergency_flatten
    assert fake.replies[0] == PAPER + ("New trades paused (bot and manual). Open trades are still managed and still "
                                       "close normally. Send /resume to allow new trades.")
    assert "already" not in fake.replies[1] and "paused" in fake.replies[1]
    assert [b["text"] for b in fake.menus[1]["buttons"]] == ["EMERGENCY: close all 0 trade(s) now", "Cancel"]
    assert fake.replies[-1] == PAPER + "New trades are allowed again."


def test_pause_fails_closed_when_the_command_cannot_be_recorded(monkeypatch):
    rig = Rig()

    def unavailable(*args):
        raise OperationalError("no database", None, RuntimeError("network down"))

    monkeypatch.setattr(rig.repo, "claim_telegram_open", unavailable)
    fake = FakeTelegram([[message(rig.clock, "/pause")]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert rig.kill.entries_allowed and "could not be recorded" in fake.replies[0]


def test_duplicate_pause_update_is_never_executed_twice_even_after_listener_restart():
    rig = Rig()
    update = message(rig.clock, "/pause@Test_Paper_Bot")
    fake = FakeTelegram([[update, update]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    assert fake.verify_calls == 1 and len(fake.replies) == 1
    rig.kill.resume("operator", "test")
    replay = FakeTelegram([[update]])
    asyncio.run(telegram(rig, replay).run(replay.stop))
    assert replay.replies == [] and rig.kill.entries_allowed


def test_help_status_pairs_and_trades_report_mode_and_data(monkeypatch):
    rig, _ = three_routes(monkeypatch)
    rig.repo.create_trade(id="arb0007", asset="SOPH", run_mode="paper", long_venue="Gate", short_venue="OKX",
                          long_symbol="SOPHUSDT", short_symbol="SOPH-USDT-SWAP", state="HEDGED_OPEN",
                          opened_at=rig.clock.now(), target_notional_per_leg=500, leverage=4,
                          context={"manual": True})
    fake = FakeTelegram([[message(rig.clock, text, update_id=i) for i, text in enumerate(
        ["/help", "/status", "/pairs", "/pairs init", "/trades", "/nonsense"], 1)]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    help_text, status, top, coin, trades, unknown = fake.replies
    assert help_text.startswith(PAPER + "PAPER mode: simulated money") and "/open paper COIN" in help_text
    assert unknown == help_text
    assert "New trades are allowed." in status and "Open trades: 1 (bot 0 of max 2, manual 1)" in status
    assert "Market: 5 routes at" in status
    assert top.splitlines()[1] == "1) INIT Long Bybit USDT / Short OKX · 7d avg 704% · now 445% APR"
    assert "INIT: 4 route(s)" in coin and "4) Long Hyperliquid / Short OKX · 7d avg 150% · now 1% APR · not tradable" in coin
    assert coin.endswith("To open one: /open paper INIT")
    assert trades == PAPER + "Open trades (1)\narb0007 SOPH · Long Gate / Short OKX · HEDGED_OPEN · manual"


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
            if not r.url.path.endswith("/getUpdates"):
                return httpx.Response(200, json={"ok": True, "result": True})
            calls += 1
            if calls == 1:
                return httpx.Response(200, json={"ok": True, "result": []})
            second_poll.set()
            await asyncio.Future()

        calls = 0
        scanner = SimpleNamespace(notifier=Notifier(repo), params=SimpleNamespace(run_mode="paper"))
        commands = TelegramCommands(token=BOT_TOKEN, allowed_user_id=str(USER_ID), clock=clock, repo=repo, health=health,
            scanner=scanner, transport=httpx.MockTransport(request))
        task = asyncio.create_task(commands.run(stop))
        await asyncio.wait_for(second_poll.wait(), 1)
        assert health.snapshot()["telegram_commands"]["ok"]
        assert not health.snapshot()["telegram_commands"]["critical"]
        stop.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(run())


def test_bootstrap_enables_configured_commands_and_live_trading_only_with_its_own_switch():
    assert runtime(telegram_bot_token=BOT_TOKEN, telegram_allowed_user_id=str(USER_ID)).runner.telegram_commands is None
    settings = {"telegram_commands_enabled": True, "telegram_bot_token": BOT_TOKEN}
    invalid = runtime(**settings, telegram_allowed_user_id="-100123")
    assert invalid.runner.telegram_commands is None and not invalid.health.snapshot()["telegram_commands"]["ok"]
    paper = runtime(**settings, telegram_allowed_user_id=str(USER_ID), telegram_live_commands_enabled=True)
    assert paper.runner.telegram_commands is not None and not paper.runner.telegram_commands._live_trading
    assert BOT_TOKEN not in repr(paper.settings) and BOT_TOKEN not in str(paper.health.snapshot())
    creds = LiveCredentials(_env_file=None, binance_api_key="b", binance_api_secret="x",
                            bybit_api_key="y", bybit_api_secret="z")
    live = runtime(**live_kw(), **settings, telegram_allowed_user_id=str(USER_ID), credentials=creds)
    assert live.runner.telegram_commands is not None and not live.runner.telegram_commands._live_trading
    asyncio.run(live.aclose())
    switched = runtime(**live_kw(), **settings, telegram_allowed_user_id=str(USER_ID), credentials=creds,
                       telegram_live_commands_enabled=True)
    assert switched.runner.telegram_commands._live_trading
    asyncio.run(switched.aclose())


def test_the_command_menu_is_set_for_the_operator_chat_only_and_its_failure_is_harmless(monkeypatch):
    rig, opened = three_routes(monkeypatch)
    fake = FakeTelegram([[message(rig.clock, "/help")]])
    asyncio.run(telegram(rig, fake).run(fake.stop))
    (action, data), *_ = fake.calls
    assert action == "setMyCommands" and data["scope"] == {"type": "chat", "chat_id": USER_ID}
    assert [c["command"] for c in data["commands"]] == ["open", "close", "trades", "pairs", "status", "pause",
                                                       "resume", "flatten", "help"]
    broken = FakeTelegram([[message(rig.clock, "/help")]])
    broken.fail_menu = True
    asyncio.run(telegram(rig, broken).run(broken.stop))
    assert len(broken.replies) == 1 and broken.replies[0].startswith(PAPER)


def test_shutdown_does_not_wait_for_a_close_that_the_stopped_trade_loops_cannot_finish():
    async def run():
        rig = Rig()
        stop = asyncio.Event()
        fake = FakeTelegram([])
        commands = telegram(rig, fake, settle_seconds=60, poll_seconds=0.01)
        commands._stop = stop
        rig.engine.active["arb0001"] = SimpleNamespace(state=TradeState.EXITING)
        waiting = asyncio.create_task(commands._settle("arb0001", lambda a: a is None))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        stop.set()
        assert await asyncio.wait_for(waiting, 1) is False

    asyncio.run(run())


def test_route_line_displays_median_apr_when_available(monkeypatch):
    rig, _ = three_routes(monkeypatch)
    commands = telegram(rig, FakeTelegram([]))
    line = commands._route_line(1, {
        "asset": "INIT", "long": "Bybit USDT", "short": "OKX",
        "mean_apr": 704.0, "median_apr": 120.0, "now_apr": 445.0,
    }, coin=True)
    assert line == "1) INIT Long Bybit USDT / Short OKX · 7d avg 704% · 7d med 120% · now 445% APR"


def test_status_reflects_block_new_trades_and_clears_after_clear_block(monkeypatch):
    rig, _ = three_routes(monkeypatch)
    rig.repo.set_kv("block_new_trades", {"reason": "trade arb0009 needs manual intervention"})
    fake1 = FakeTelegram([[message(rig.clock, "/status", update_id=1)]])
    asyncio.run(telegram(rig, fake1).run(fake1.stop))
    assert "Blocked: trade arb0009 needs manual intervention" in fake1.replies[0]
    rig.engine.clear_block_new_trades("operator", "verified flat")
    fake2 = FakeTelegram([[message(rig.clock, "/status", update_id=2)]])
    asyncio.run(telegram(rig, fake2).run(fake2.stop))
    assert "Blocked:" not in fake2.replies[0]
