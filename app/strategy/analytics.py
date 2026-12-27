"""Seven-day funding-edge statistics for one ordered pair (project.md section 14).

Units: percent per hour (normalized funding, section 12). All arithmetic is Decimal.
Sign convention: positive funding = LONG pays SHORT, so the edge of a hedge is
    edge = short_funding_per_hour - long_funding_per_hour        (section 19)
Standard deviation is the population value over the complete 7-day window.
"""

import statistics
from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class EdgeStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    mean: Decimal
    median: Decimal
    minimum: Decimal
    maximum: Decimal
    stddev: Decimal
    positive_edge_ratio: Decimal  # share of hours with edge > 0
    direction_consistency_ratio: Decimal  # share of hours in the dominant direction
    sign_flip_count: int
    longest_positive_edge_streak: int  # consecutive hourly observations with edge > 0
    latest: Decimal  # last observation in the window
    largest_positive_contribution: Decimal | None = None
    top_three_positive_contribution: Decimal | None = None
    mean_without_largest: Decimal | None = None
    # Duration supported by adjacent positive hourly observations, not a promise of future persistence.
    median_positive_edge_streak_hours: Decimal | None = None
    # Contiguous 1h positive-edge run segments as (start_hour_offset, end_hour_offset) relative to timestamps[0]
    # (or 0-based index when timestamps is None). None on legacy records created before this field existed.
    positive_run_segments: tuple[tuple[int, int], ...] | None = None


def _sign(x: Decimal) -> int:
    return (x > 0) - (x < 0)


def compute_edge_stats(edges: list[Decimal], timestamps: list[datetime] | None = None) -> EdgeStats:
    """`edges` are hourly edge values in time order. Needs at least one value."""
    if not edges:
        raise ValueError("no edge values")
    if timestamps is not None and len(timestamps) != len(edges):
        raise ValueError("edge timestamps must match observations")
    n = len(edges)
    total = sum(edges, Decimal(0))
    positives = sorted((e for e in edges if e > 0), reverse=True)
    positive_total = sum(positives, Decimal(0))
    positive = sum(1 for e in edges if e > 0)
    negative = sum(1 for e in edges if e < 0)
    signs = [_sign(e) for e in edges if e != 0]
    flips = sum(1 for a, b in zip(signs, signs[1:]) if a != b)
    best = run = 0
    runs = []
    hourly_offsets: list[int] | None = None
    if timestamps is None:
        hourly_offsets = list(range(n))
    else:
        one_hour = timedelta(hours=1)
        if all(
            (t - timestamps[0]) % one_hour == timedelta(0) and (idx == 0 or t > timestamps[idx - 1])
            for idx, t in enumerate(timestamps)
        ):
            hourly_offsets = [int((t - timestamps[0]) // one_hour) for t in timestamps]
    segments: list[tuple[int, int]] | None = [] if hourly_offsets is not None else None
    seg_start: int | None = None
    seg_end: int | None = None
    for i, e in enumerate(edges):
        if timestamps is not None and i and timestamps[i] - timestamps[i - 1] != timedelta(hours=1):
            if run:
                runs.append(Decimal(max(0, run - 1)))
                if segments is not None and seg_start is not None and seg_end is not None:
                    segments.append((seg_start, seg_end))
            run = 0  # an absent hour is never evidence of continued positive funding
            seg_start = seg_end = None
        if e > 0:
            run += 1
            if hourly_offsets is not None:
                offset = hourly_offsets[i]
                if seg_start is None:
                    seg_start = offset
                seg_end = offset
        else:
            if run:
                runs.append(Decimal(max(0, run - 1)))
                if segments is not None and seg_start is not None and seg_end is not None:
                    segments.append((seg_start, seg_end))
            run = 0
            seg_start = seg_end = None
        best = max(best, run)
    if run:
        runs.append(Decimal(max(0, run - 1)))
        if segments is not None and seg_start is not None and seg_end is not None:
            segments.append((seg_start, seg_end))
    return EdgeStats(
        mean=statistics.mean(edges),
        median=statistics.median(edges),
        minimum=min(edges),
        maximum=max(edges),
        stddev=statistics.pstdev(edges),
        positive_edge_ratio=Decimal(positive) / n,
        direction_consistency_ratio=Decimal(max(positive, negative)) / n,
        sign_flip_count=flips,
        longest_positive_edge_streak=best,
        latest=edges[-1],
        largest_positive_contribution=positives[0] / positive_total if positive_total else None,
        top_three_positive_contribution=sum(positives[:3], Decimal(0)) / positive_total if positive_total else None,
        mean_without_largest=(total - max(edges)) / (n - 1) if n > 1 else None,
        median_positive_edge_streak_hours=statistics.median(runs) if runs else Decimal(0),
        positive_run_segments=tuple(segments) if segments is not None else None,
    )
