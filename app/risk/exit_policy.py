"""Normal exit policy (project.md section 36). The spec leaves it undefined, so this is a labelled design choice.

`edge_decay` (paper default; live mode requires NORMAL_EXIT_POLICY to be set explicitly):
  exit when the AVERAGE net funding per hour (short - long, from the venues themselves) over the last
  `confirm_minutes` is at or below the floor, or when the trade has been open `max_hold_hours`.
Any other policy name is rejected at startup (fail closed) so a typo can never disable exits.

Why an average and not "below the floor for the whole window" (live 2026-10-25 to 11-01, arb0058 IOST long OKX /
short Bybit): the net reading of a pair swings around zero from minute to minute (this pair, 22 Oct 20:00-20:19 UTC:
-0.141 %, +0.001 %, -0.011 %, +0.023 %, +0.024 %, -0.002 %, +0.003 % per hour). Under the old rule any single reading
above the floor restarted the 60-minute window, so arb0058 was never exited while Bybit charged the short leg at every
hourly settlement for six days (-$18.66 funding; the paper rates match Bybit's published settlement history). Checked
against that history over 48 hours before the trade, the average of an hour's readings tracked the rate actually
settled (settled minus average: +0.012 percentage points on average), so the average is an unbiased signal.
The average fires whenever the old rule did (every reading below the floor means the average is too), and also when
the readings only flicker above the floor.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.core.trading_config import ResolvedParams

D = Decimal
KNOWN_POLICIES = ("edge_decay",)


class UnknownExitPolicy(ValueError):
    pass


@dataclass(frozen=True)
class ExitSignal:
    reason: str  # "edge_decayed" | "edge_decayed_fast" | "max_hold_reached"


def _minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


class EdgeWindow:
    """The average of the readings taken over the trailing `window`, kept as one-minute buckets (sum, count).

    The average only counts once readings reach back to the start of the window (within `slack`): a window that
    starts with a restart or a data gap never decides on a few readings. The buckets are small enough to save with
    the trade, so a restart does not throw away the readings already collected.
    """

    def __init__(self, window: timedelta, floor: Decimal, slack: timedelta | None = None, *,
                 retention: timedelta | None = None):
        self.window = window
        self.floor = floor
        self.slack = slack if slack is not None else max(timedelta(minutes=1), window / 12)
        self.retention = max(window, retention) if retention is not None else window
        self._buckets: dict[datetime, list] = {}  # minute -> [sum of readings, number of readings]

    def add(self, now: datetime, value: Decimal) -> None:
        bucket = self._buckets.setdefault(_minute(now), [D(0), 0])
        bucket[0] += value
        bucket[1] += 1
        self._prune(now)

    def _prune(self, now: datetime) -> None:
        start = _minute(now - self.retention)
        for minute in [m for m in self._buckets if m < start]:
            del self._buckets[minute]

    def covered_for(self, now: datetime, window: timedelta, slack: timedelta | None = None) -> bool:
        start = _minute(now - window)
        end = _minute(now)
        effective_slack = slack if slack is not None else max(timedelta(minutes=1), window / 12)
        in_window = [m for m in self._buckets if start <= m <= end]
        return bool(in_window) and min(in_window) <= start + effective_slack

    def covered(self, now: datetime) -> bool:
        return self.covered_for(now, self.window, self.slack)

    def mean_for(self, now: datetime, window: timedelta) -> Decimal | None:
        start = _minute(now - window)
        end = _minute(now)
        means = [b[0] / b[1] for m, b in self._buckets.items() if start <= m <= end and b[1]]
        return sum(means, D(0)) / len(means) if means else None

    def mean(self) -> Decimal | None:
        means = [b[0] / b[1] for b in self._buckets.values() if b[1]]
        return sum(means, D(0)) / len(means) if means else None

    def decayed(self, now: datetime) -> bool:
        self._prune(now)
        mean = self.mean_for(now, self.window)
        return self.covered_for(now, self.window, self.slack) and mean is not None and mean <= self.floor

    def snapshot(self) -> dict:
        return {"buckets": [[m.isoformat(), str(b[0]), b[1]] for m, b in sorted(self._buckets.items())]}

    def restore(self, state: dict | None) -> None:
        self._buckets = {}
        for minute, total, count in (state or {}).get("buckets", []):
            self._buckets[datetime.fromisoformat(minute)] = [D(total), int(count)]


class EdgeDecayMonitor:
    def __init__(self, params: ResolvedParams):
        if params.normal_exit_policy not in KNOWN_POLICIES:
            raise UnknownExitPolicy(f"NORMAL_EXIT_POLICY {params.normal_exit_policy!r} is not one of {KNOWN_POLICIES}")
        # the floor is configured in basis points per hour of leg notional; funding is a fraction per hour
        self.floor = params.normal_exit_edge_floor_bps_per_hour / D(10_000)
        self.confirm = timedelta(minutes=params.normal_exit_confirm_minutes)
        self.max_hold = timedelta(hours=params.max_hold_hours)
        self.fast_floor = (
            None
            if params.fast_exit_edge_floor_bps_per_hour is None
            else params.fast_exit_edge_floor_bps_per_hour / D(10_000)
        )
        self.fast_confirm = timedelta(minutes=params.fast_exit_confirm_minutes)
        self.settlement_grace = timedelta(minutes=params.exit_settlement_grace_minutes)
        retention = max(self.confirm, self.fast_confirm) if self.fast_floor is not None else self.confirm
        self.window = EdgeWindow(self.confirm, self.floor, retention=retention)

    def update(self, now: datetime, opened_at: datetime, net_funding_per_hour: Decimal, *,
               next_positive_settlement_at: datetime | None = None) -> ExitSignal | None:
        if now - opened_at >= self.max_hold:
            return ExitSignal("max_hold_reached")
        self.window.add(now, net_funding_per_hour)
        if self.fast_floor is not None and self.window.covered_for(now, self.fast_confirm):
            fast_mean = self.window.mean_for(now, self.fast_confirm)
            if fast_mean is not None and fast_mean <= self.fast_floor:
                return ExitSignal("edge_decayed_fast")
        if self.window.decayed(now):
            if (self.settlement_grace > timedelta(0)
                    and next_positive_settlement_at is not None
                    and timedelta(0) < next_positive_settlement_at - now <= self.settlement_grace):
                return None
            return ExitSignal("edge_decayed")
        return None

    def average(self) -> Decimal | None:
        return self.window.mean()

    def snapshot(self) -> dict:
        return self.window.snapshot()

    def restore(self, state: dict | None) -> None:
        self.window.restore(state)
