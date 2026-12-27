"""Read-only, restart-safe entry guards. Never flatten positions or waive market/risk checks.

Budgets are user decisions: None is unconfigured (paper only). Paper research and profit-gated
results are evaluated separately, and live results never inherit paper losses or simulated wins.
"""

from datetime import datetime, timedelta
from decimal import Decimal

from app.core.trading_config import ResolvedParams
from app.persistence.models import as_utc

D = Decimal


def configured(params: ResolvedParams) -> bool:
    return any(v is not None for v in (params.max_daily_realized_loss_usd, params.max_consecutive_losses,
                                       params.loss_reentry_cooldown_minutes))


def entry_block_reason(trades, *, params: ResolvedParams, now: datetime, asset: str,
                       shadow: bool, reset_at: datetime | None = None) -> str | None:
    """UTC-day realized NET loss, consecutive negative results (zeros ignored), and same-asset cooldown.

    A human can explicitly acknowledge/reset the observation baseline through the authenticated API.
    Future-dated records, shadow/standard group mixing and other runtime modes cannot affect the result.
    """
    if not configured(params):
        return None
    reset_at = as_utc(reset_at)
    closed = []
    for trade in trades:
        if (trade.run_mode != params.run_mode or bool((trade.context or {}).get("shadow")) != shadow
                or trade.state != "CLOSED"):
            continue
        at = as_utc(trade.closed_at)
        if at is None:
            opened = as_utc(getattr(trade, "opened_at", None))
            if reset_at is not None and opened is not None and opened <= reset_at:
                continue
            return "entry_loss_evidence_unavailable"
        if at > now or (reset_at is not None and at <= reset_at):
            continue
        try:
            pnl = D(trade.pnl["total_realized_pnl"])
        except (TypeError, KeyError, ValueError, ArithmeticError):
            return "entry_loss_evidence_unavailable"
        if not pnl.is_finite():
            return "entry_loss_evidence_unavailable"
        closed.append((at, trade.id, trade.asset, pnl))
    closed.sort(reverse=True)
    if params.max_daily_realized_loss_usd is not None:
        daily_net = sum((pnl for at, _, _, pnl in closed if at.date() == now.date()), D(0))
        if daily_net <= -params.max_daily_realized_loss_usd:
            return "daily_realized_loss_limit"
    if params.max_consecutive_losses is not None:
        streak = 0
        for _, _, _, pnl in closed:
            if pnl > 0:
                break
            if pnl < 0:
                streak += 1
            if streak >= params.max_consecutive_losses:
                return "consecutive_loss_limit"
    if params.loss_reentry_cooldown_minutes:
        cooldown = timedelta(minutes=params.loss_reentry_cooldown_minutes)
        if any(symbol == asset and pnl < 0 and now < at + cooldown for at, _, symbol, pnl in closed):
            return "loss_reentry_cooldown"
    return None
