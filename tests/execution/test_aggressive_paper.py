"""Exercise the checked-in profile with simulated exchanges and no account credentials."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from dotenv import dotenv_values

from app.core.config import ZeroDeltaSettings
from app.core.trading_config import TradingSettings
from tests.execution.test_scanner import Rig, run

PROFILE = Path(__file__).resolve().parents[2] / "profiles" / "aggressive-paper.env"


def test_aggressive_plan_is_paper_only_and_paired(monkeypatch):
    for key in dotenv_values(PROFILE):
        monkeypatch.delenv(key, raising=False)
    settings = TradingSettings(_env_file=PROFILE)
    p = settings.resolve()
    assert settings.run_mode == "paper" and not settings.live_trading_enabled
    assert not p.shadow_paper_enabled and p.entry_slice_gates
    assert p.min_expected_net_edge_bps == 3 and p.asymmetric_interval_edge_surcharge_bps == 4
    assert settings.bybit_stream_candles
    assert ZeroDeltaSettings(_env_file=PROFILE).prefer_executable
    with pytest.raises(ValueError, match="LOCKED REQUIREMENT"):
        TradingSettings(_env_file=PROFILE, run_mode="live")
    rig = Rig(params_kw={
        "target_notional_per_leg_usd": Decimal(1000),
        "twap_entry_duration_minutes": p.twap_entry_duration_minutes,
        "twap_max_child_notional_usd": p.twap_max_child_notional_usd,
        "min_expected_net_edge_bps": p.min_expected_net_edge_bps,
        "paper_execution_mode": p.paper_execution_mode,
        "entry_slice_gates": p.entry_slice_gates,
    })
    assert rig.scan().opened == ["arb0001"]
    plan = rig.engine.active["arb0001"].entry_plan
    assert plan.slices == 20 and plan.interval == timedelta(seconds=90)
    assert 0 < plan.child_notional <= 50
    rig.kill.pause("test", "no new slices during pause")
    run(rig.engine.run_once())
    assert not rig.repo.orders_for("arb0001")
