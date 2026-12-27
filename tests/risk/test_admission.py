from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.core.trading_config import TradingSettings
from app.risk.admission import entry_block_reason
from tests.unit.helpers import T0


def closed(id, net, *, asset="BTC", shadow=False, mode="paper", when=T0):
    return SimpleNamespace(id=id, asset=asset, pnl={"total_realized_pnl": str(net)},
                           state="CLOSED", context={"shadow": shadow}, run_mode=mode, closed_at=when)


def check(rows, **kw):
    params = TradingSettings(_env_file=None, **kw).resolve()
    return entry_block_reason(rows, params=params, now=T0, asset="BTC", shadow=False)


def test_no_risk_budget_is_silently_invented():
    assert check([closed("a", -1000)]) is None
    p = TradingSettings(_env_file=None).resolve()
    assert p.max_daily_realized_loss_usd is None
    assert p.provenance["max_daily_realized_loss_usd"] == "unconfigured"


def test_daily_loss_is_utc_scoped_and_includes_the_limit_boundary():
    rows = [closed("a", -4), closed("b", -6), closed("c", -500, when=T0 - timedelta(days=1))]
    assert check(rows, max_daily_realized_loss_usd=10) == "daily_realized_loss_limit"
    rows.append(closed("d", 1))
    assert check(rows, max_daily_realized_loss_usd=10) is None


def test_live_research_and_profit_gated_results_do_not_contaminate_each_other():
    rows = [closed("a", -100, shadow=True), closed("b", -100, mode="live"), closed("c", -1)]
    assert check(rows, max_daily_realized_loss_usd=10) is None


def test_consecutive_losses_ignore_flat_records_but_a_win_resets_the_streak():
    rows = [closed("a", -1, when=T0 - timedelta(minutes=2)),
            closed("b", 0, when=T0 - timedelta(minutes=1)), closed("c", -1)]
    assert check(rows, max_consecutive_losses=2) == "consecutive_loss_limit"
    rows[1].pnl["total_realized_pnl"] = "1"
    assert check(rows, max_consecutive_losses=2) is None


def test_asset_cooldown_expires_exactly_at_its_boundary():
    assert check([closed("a", -1)], loss_reentry_cooldown_minutes=60) == "loss_reentry_cooldown"
    assert check([closed("a", -1, when=T0 - timedelta(hours=1))], loss_reentry_cooldown_minutes=60) is None
    assert check([closed("a", -1, asset="ETH")], loss_reentry_cooldown_minutes=60) is None


def test_acknowledgement_baseline_is_explicit_and_future_records_are_ignored():
    params = TradingSettings(_env_file=None, max_consecutive_losses=1).resolve()
    rows = [closed("a", -1), closed("b", -1, when=T0 + timedelta(hours=1))]
    assert entry_block_reason(rows, params=params, now=T0, asset="BTC", shadow=False, reset_at=T0) is None


@pytest.mark.parametrize("value", ["NaN", "Infinity", "broken"])
def test_bad_accounting_evidence_blocks_new_exposure(value):
    assert check([closed("a", value)], max_daily_realized_loss_usd=10) == "entry_loss_evidence_unavailable"


@pytest.mark.parametrize("field,value", [("max_daily_realized_loss_usd", -1), ("max_consecutive_losses", 0),
                                        ("loss_reentry_cooldown_minutes", -1)])
def test_invalid_guard_configuration_is_refused(field, value):
    with pytest.raises(ValueError):
        TradingSettings(_env_file=None, **{field: value})


def test_closed_trade_missing_closed_at_respects_reset_at_via_opened_at():
    params = TradingSettings(_env_file=None, max_consecutive_losses=1).resolve()
    legacy = SimpleNamespace(id="old", asset="BTC", pnl={"total_realized_pnl": "-5"},
                             state="CLOSED", context={"shadow": False}, run_mode="paper",
                             opened_at=T0 - timedelta(days=1), closed_at=None)
    # Without reset: fails closed.
    assert entry_block_reason([legacy], params=params, now=T0, asset="BTC", shadow=False) == "entry_loss_evidence_unavailable"
    # With reset at or after opened_at: ignored cleanly.
    assert entry_block_reason([legacy], params=params, now=T0, asset="BTC", shadow=False, reset_at=T0) is None
    assert entry_block_reason([legacy], params=params, now=T0, asset="BTC", shadow=False,
                              reset_at=legacy.opened_at) is None
    # Broken record opened AFTER reset_at: still fails closed!
    newer = SimpleNamespace(id="new", asset="BTC", pnl={"total_realized_pnl": "-5"},
                            state="CLOSED", context={"shadow": False}, run_mode="paper",
                            opened_at=T0 - timedelta(minutes=5), closed_at=None)
    assert (entry_block_reason([newer], params=params, now=T0, asset="BTC", shadow=False,
                               reset_at=T0 - timedelta(minutes=10)) == "entry_loss_evidence_unavailable")
    # Missing opened_at with closed_at=None: cannot prove it predates reset -> fails closed.
    no_open = SimpleNamespace(id="no_open", asset="BTC", pnl={"total_realized_pnl": "-5"},
                              state="CLOSED", context={"shadow": False}, run_mode="paper",
                              closed_at=None)
    assert (entry_block_reason([no_open], params=params, now=T0, asset="BTC", shadow=False,
                               reset_at=T0) == "entry_loss_evidence_unavailable")
