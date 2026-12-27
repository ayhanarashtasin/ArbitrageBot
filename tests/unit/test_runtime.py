import asyncio
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.bootstrap import build_runtime
from app.core.clock import ManualClock
from app.core.config import ZeroDeltaSettings
from app.core.trading_config import LIVE_CONFIRMATION_PHRASE, LiveGateError, TradingSettings
from app.notifications.notifier import Notifier
from app.persistence.repository import Repository
from tests.unit.helpers import T0
from tests.unit.test_trading_config import full_live_values

TOKEN = "s3cret-admin-token"


def runtime(tmp_path=None, credentials=None, **kw):
    url = "sqlite://" if tmp_path is None else f"sqlite:///{tmp_path}/bot.db"
    settings = TradingSettings(_env_file=None, database_url=url, **kw)
    from app.exchanges.private.credentials import LiveCredentials
    return build_runtime(settings, ZeroDeltaSettings(_env_file=None), source_for_venue=lambda name: None,
                         credentials=credentials or LiveCredentials(_env_file=None))


def live_kw():
    return dict(run_mode="live", live_trading_enabled=True, live_trading_confirmation=LIVE_CONFIRMATION_PHRASE,
                **full_live_values())


# ---- bootstrap and the live gate -------------------------------------------------------------

def test_paper_runtime_builds():
    rt = runtime()
    assert rt.params.run_mode == "paper" and rt.zd is None and rt.engine.active == {}


def test_live_mode_is_refused_without_the_gate():
    with pytest.raises(LiveGateError, match="LIVE_TRADING_ENABLED"):
        runtime(run_mode="live")


def test_live_mode_with_every_value_still_needs_credentials_for_two_venues():
    from app.exchanges.private.credentials import LiveCredentials
    with pytest.raises(LiveGateError, match="at least two venues"):
        runtime(**live_kw())
    one = LiveCredentials(_env_file=None, binance_api_key="k", binance_api_secret="s")
    with pytest.raises(LiveGateError, match="at least two venues"):
        runtime(credentials=one, **live_kw())


def test_live_runtime_builds_with_two_venues_and_scrubs_their_secrets_from_alerts():
    from app.exchanges.private.credentials import LiveCredentials
    from app.execution.venue_provider import LiveVenueProvider
    creds = LiveCredentials(_env_file=None, binance_api_key="bkey", binance_api_secret="bsecret-123",
                            bybit_api_key="ykey", bybit_api_secret="ysecret-456")
    rt = runtime(credentials=creds, **live_kw())
    assert isinstance(rt.engine.provider, LiveVenueProvider)
    assert set(rt.private_clients) == {"binance_usdt_m", "bybit_linear"}
    assert rt.engine.provider.ready == set()  # nothing may trade before the readiness check has passed
    assert rt.scanner.execution_venue("Binance USDT") is False
    assert rt.notifier.scrub("leak bsecret-123 and ysecret-456") == "leak *** and ***"
    asyncio.run(rt.aclose())


def test_testnet_is_refused():
    with pytest.raises(LiveGateError, match="not implemented"):
        runtime(run_mode="testnet")


def test_kill_switch_survives_a_restart(tmp_path):
    rt = runtime(tmp_path)
    rt.kill.pause("op", "maintenance")
    rt.kill.flatten("op", "incident")
    rt2 = runtime(tmp_path)  # a new process, same database
    assert rt2.kill.pause_new_entries and rt2.kill.emergency_flatten and not rt2.kill.entries_allowed


def test_startup_alert_reports_paper_defaults_honestly():
    rt = runtime()
    asyncio.run(rt.runner.startup())
    msg = rt.repo.alerts("startup")[0].message
    assert "live disabled" in msg and "paper defaults" in msg


# ---- notifications never leak secrets --------------------------------------------------------

def test_alert_text_is_scrubbed_of_secrets():
    repo = Repository("sqlite://", ManualClock(T0))
    n = Notifier(repo, secrets=["abc123secret"])
    asyncio.run(n.alert("critical_error", "failed with cookie abc123secret in it", severity="critical"))
    assert "abc123secret" not in repo.alerts()[0].message and "***" in repo.alerts()[0].message


def test_telegram_delivery_and_failure_never_expose_the_token(caplog):
    repo = Repository("sqlite://", ManualClock(T0))
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    async def raise_and_send(notifier, *args, **kwargs):
        await notifier.alert(*args, **kwargs)
        await notifier.aclose()  # delivery runs in the background; closing sends what is queued

    n = Notifier(repo, telegram_enabled=True, bot_token="123:TOKEN", chat_id="42", transport=httpx.MockTransport(handler))
    asyncio.run(raise_and_send(n, "trade_closed", "done", trade_id=None))
    assert repo.alerts()[0].delivered and "123:TOKEN" in sent[0]  # the token is only ever in the request itself

    bodies = []

    def keep(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    tagged = Notifier(repo, telegram_enabled=True, bot_token="123:TOKEN", chat_id="42", mode="live",
                      transport=httpx.MockTransport(keep))
    asyncio.run(raise_and_send(tagged, "trade_closed", "done", trade_id="arb0007"))
    assert bodies == ["[LIVE] ℹ️ trade_closed (arb0007)\ndone"]  # Telegram says which money; the stored text doesn't
    assert repo.alerts()[-1].message == "done"

    def failing(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    n2 = Notifier(repo, telegram_enabled=True, bot_token="123:TOKEN", chat_id="42", transport=httpx.MockTransport(failing))
    with caplog.at_level(logging.DEBUG):
        asyncio.run(raise_and_send(n2, "critical_error", "boom", severity="critical"))
    assert "123:TOKEN" not in caplog.text and not repo.alerts()[-1].delivered


def test_telegram_delivery_never_blocks_the_caller_and_folds_repeats():
    """Audit 2026-11-13 (H2/H5): delivery used to run inline in the trade step (up to 10 s), and a flapping venue sent
    20 critical alerts in 4.5 minutes. Every alert is still stored; Telegram gets one per episode."""
    repo = Repository("sqlite://", ManualClock(T0))
    sent, release = [], asyncio.Event()
    clock = {"now": 0.0}

    async def slow(request: httpx.Request) -> httpx.Response:
        await release.wait()
        sent.append(request.read().decode())
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        n = Notifier(repo, telegram_enabled=True, bot_token="1:T", chat_id="42", transport=httpx.MockTransport(slow),
                     monotonic=lambda: clock["now"])
        await asyncio.wait_for(n.alert("venue_disconnect", "down", severity="critical", trade_id="arb1"), 1)
        for _ in range(5):  # the same trade flapping: stored, but not sent again within the repeat window
            clock["now"] += 15
            await n.alert("venue_disconnect", "down again", severity="critical", trade_id="arb1")
        await n.alert("venue_disconnect", "down", severity="critical", trade_id="arb2")  # another trade: sent
        await n.alert("funding_payment", "+0.01", trade_id="arb1")  # milestones are never folded
        await n.alert("funding_payment", "+0.02", trade_id="arb1")
        clock["now"] += 700
        await n.alert("venue_disconnect", "down", severity="critical", trade_id="arb1")  # a new episode
        release.set()
        await n.aclose()
        return n

    n = asyncio.run(scenario())
    assert len(repo.alerts()) == 10 and len(sent) == 5 and n.suppressed == 5
    assert "+5 repeated" in sent[1]  # the next message says what was held back


def test_telegram_min_severity_and_per_minute_cap():
    repo = Repository("sqlite://", ManualClock(T0))
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        n = Notifier(repo, telegram_enabled=True, bot_token="1:T", chat_id="42", transport=httpx.MockTransport(handler),
                     min_severity="warning", max_per_minute=3, monotonic=lambda: 0.0)
        await n.alert("trade_closed", "info alerts stay off the phone")
        for i in range(5):
            await n.alert("delta_imbalance", f"imbalance {i}", severity="warning", trade_id=f"arb{i}")
        await n.aclose()

    asyncio.run(scenario())
    assert len(sent) == 3 and len(repo.alerts()) == 6


def test_unknown_alert_kinds_and_severities_are_rejected():
    n = Notifier(Repository("sqlite://", ManualClock(T0)))
    with pytest.raises(ValueError):
        asyncio.run(n.alert("made_up_kind", "x"))
    with pytest.raises(ValueError):
        asyncio.run(n.alert("startup", "x", severity="loud"))


def test_telegram_is_off_by_default_and_never_called():
    repo = Repository("sqlite://", ManualClock(T0))
    calls = []
    n = Notifier(repo, transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200)))
    asyncio.run(n.alert("startup", "hello"))
    assert calls == [] and len(repo.alerts()) == 1


# ---- API -------------------------------------------------------------------------------------

def client(admin_token=TOKEN):
    rt = runtime(admin_api_token=admin_token)
    return TestClient(create_app(rt, start_runner=False)), rt


def body(**kw):
    return {"actor": "alice", "reason": "testing the switch", **kw}


def test_health_and_state_are_public_and_show_no_secrets():
    c, rt = client()
    rt.health.mark("database", True, "ok")
    h = c.get("/health").json()
    assert h["live_trading_enabled"] is False and h["run_mode"] == "paper" and "database" in h["components"]
    st = c.get("/state").json()
    assert st["kill_switch"] == {"pause_new_entries": False, "emergency_flatten": False}
    assert st["active_trades"] == [] and "target_leverage" in st["paper_defaults_in_use"]
    assert TOKEN not in c.get("/state").text and TOKEN not in c.get("/health").text


def test_admin_endpoints_need_the_token():
    c, rt = client()
    assert c.post("/admin/pause-new-entries", json=body()).status_code == 401
    assert c.post("/admin/pause-new-entries", json=body(), headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert not rt.kill.pause_new_entries
    r = c.post("/admin/pause-new-entries", json=body(), headers={"X-Admin-Token": TOKEN})
    assert r.status_code == 200 and rt.kill.pause_new_entries


def test_admin_api_is_disabled_when_no_token_is_configured():
    c, rt = client(admin_token=None)
    r = c.post("/admin/emergency-flatten", json=body(), headers={"X-Admin-Token": "anything"})
    assert r.status_code == 403 and not rt.kill.emergency_flatten


def test_flatten_latches_and_resume_is_refused_until_cleared():
    c, rt = client()
    h = {"X-Admin-Token": TOKEN}
    assert c.post("/admin/emergency-flatten", json=body(), headers=h).status_code == 200
    assert c.post("/admin/resume-entries", json=body(), headers=h).status_code == 409
    assert c.post("/admin/clear-emergency-flatten", json=body(), headers=h).status_code == 200
    assert rt.kill.pause_new_entries  # entries stay paused until resumed on purpose
    assert c.post("/admin/resume-entries", json=body(), headers=h).status_code == 200
    assert rt.kill.entries_allowed


def test_admin_actions_require_an_actor_and_a_reason_and_are_audited():
    c, rt = client()
    h = {"X-Admin-Token": TOKEN}
    assert c.post("/admin/pause-new-entries", json={"actor": "a"}, headers=h).status_code == 422
    assert c.post("/admin/pause-new-entries", json=body(reason="x"), headers=h).status_code == 422
    c.post("/admin/pause-new-entries", json=body(), headers=h)
    from app.persistence.models import AuditLog
    with rt.repo.session() as s:
        entries = s.query(AuditLog).filter(AuditLog.kind == "kill_switch").all()
    assert entries and entries[-1].data["actor"] == "alice" and entries[-1].data["action"] == "PAUSE_NEW_ENTRIES"


@pytest.mark.parametrize("scenario,reason", [("normal", "edge_decayed"), ("crash", "margin"), ("partial", "max_hold_reached"),
                                             ("stoploss", "exit reason: equity_at_or_below_controlled_ratio")])
def test_paper_demo_scenarios_run_to_a_closed_trade(scenario, reason, capsys):
    from app.tools.paper_demo import main
    asyncio.run(main(scenario))
    out = capsys.readouterr().out
    assert "state -> CLOSED" in out and reason in out and "total_realized_pnl" in out


def test_home_page_shows_status_and_links():
    c, _ = client()
    body_ = c.get("/").json()
    assert body_["run_mode"] == "paper" and body_["live_trading_enabled"] is False
    assert body_["links"]["state"] == "/state" and TOKEN not in c.get("/").text


def test_a_live_runtime_reports_live_trading_as_enabled_instead_of_always_off():
    """/, /health and the dashboard hard-coded live_trading_enabled=False, so a bot placing real orders said it was off."""
    from app.exchanges.private.credentials import LiveCredentials
    creds = LiveCredentials(_env_file=None, binance_api_key="bkey", binance_api_secret="bsecret-123",
                            bybit_api_key="ykey", bybit_api_secret="ysecret-456")
    rt = runtime(credentials=creds, **live_kw())
    c = TestClient(create_app(rt, start_runner=False))
    assert c.get("/health").json()["live_trading_enabled"] is True
    assert c.get("/").json()["live_trading_enabled"] is True
    assert c.get("/api/overview").json()["live_trading_enabled"] is True
    asyncio.run(rt.aclose())


@pytest.mark.parametrize("override", [
    {"paper_execution_mode": "hybrid_maker"},
    {"horizon_estimator": "gap_tolerant"},
    {"vol_max_missing_1m_candles": 2},
])
def test_live_runtime_refuses_paper_only_profitability_amendments(override):
    from app.exchanges.private.credentials import LiveCredentials
    creds = LiveCredentials(_env_file=None, binance_api_key="bkey", binance_api_secret="bsecret-123",
                            bybit_api_key="ykey", bybit_api_secret="ysecret-456")
    with pytest.raises(LiveGateError):
        runtime(credentials=creds, **live_kw(), **override)


def test_paper_runtime_accepts_new_profitability_params_and_clear_block_requires_auth():
    rt = runtime(
        admin_api_token=TOKEN,
        paper_execution_mode="hybrid_maker",
        horizon_estimator="gap_tolerant",
        vol_max_missing_1m_candles=2,
        fast_exit_edge_floor_bps_per_hour="-2",
        fast_exit_confirm_minutes=15,
        exit_settlement_grace_minutes=10,
    )
    assert rt.params.paper_execution_mode == "hybrid_maker"
    assert rt.params.exit_settlement_grace_minutes == 10
    c = TestClient(create_app(rt, start_runner=False))
    assert c.post("/admin/clear-block-new-trades", json=body()).status_code == 401
    c_off, _ = client(admin_token=None)
    assert c_off.post("/admin/clear-block-new-trades", json=body(), headers={"X-Admin-Token": "x"}).status_code == 403
