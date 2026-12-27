"""Step 2 of the plan: choose the best pairs and say which exchanges they are on.

The selection rule is deliberately plain and visible: rank by ONE metric, the 7-day average funding edge (or the
median, by setting), and take the top N. project.md forbids inventing a weighted score, so nothing else is blended in.
Steadiness, sign flips and volume are shown next to each pick so a human can judge it, and every trade still has to
pass the live safety checks before any (paper) order.

Two lists are produced from the same ranking:
  best in the market   the top N of ALL pairs, tradable or not, so it is always clear what the best opportunities are
  best we can trade    the top N of the pairs both of whose venues have an adapter and are different exchanges
Only tradable pairs can lead to an order. The scanner also uses this ranking without a display cap to find
entry alternatives that aren't in the top N.

Filters (not scores) applied before taking the top N, each switchable:
  one_per_asset       one pair per coin, so three picks are three different opportunities (not one short leg paired
                      with three interchangeable long legs)
  require_live_edge   the pair's CURRENT funding edge must still be positive: a 7-day average whose edge has already
                      gone cannot be entered (the spread rule would refuse it)
  blocked             a reason per pair that stops it being traded now (the stock earnings blackout); such a pair can
                      still appear in the market list, marked, but never in the tradable list
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from app.strategy.pairs import PairAnalytics
from app.providers.zerodelta.models import SummaryBatch
from itertools import combinations

APR = Decimal(8760)


def screen_summary(batch: SummaryBatch, assets: set[str] | None, excluded: set[str], min_volume: Decimal,
                   count: int, source_for_venue: Callable, *,
                   prefer_executable: bool = False,
                   skip_assets: set[str] | None = None,
                   skip_pairs: set[tuple[str, str, str]] | None = None) -> list[dict]:
    """Rank provisional spreads, retaining alternatives and filling spare slots with research routes."""
    grouped = {}
    for m in batch.markets:
        if m.coin not in excluded and (assets is None or m.coin in assets) and m.avg_volume_usd > min_volume:
            if m.avg_apr_7d is not None:
                grouped.setdefault(m.coin, []).append(m)
    candidates = []
    live_24h_keys: set[tuple[str, str, str]] = set()
    for coin, markets in grouped.items():
        for a, b in combinations(markets, 2):
            low, high = sorted((a, b), key=lambda m: (m.avg_apr_7d, m.exchange))
            edge = high.avg_apr_7d - low.avg_apr_7d
            if edge <= 0 or low.venue_name == high.venue_name:
                continue
            ls, ss = source_for_venue(low.venue_name), source_for_venue(high.venue_name)
            hi_24 = high.apr_windows.get("avg_apr_24h")
            lo_24 = low.apr_windows.get("avg_apr_24h")
            if hi_24 is None or lo_24 is None or hi_24 - lo_24 > 0:
                live_24h_keys.add((coin, low.exchange, high.exchange))
            candidates.append({"asset": coin, "long": low.venue_name, "short": high.venue_name,
                "long_exchange": low.exchange, "short_exchange": high.exchange,
                "provisional_apr": float(edge), "executable": ls is not None and ss is not None and ls is not ss})
    candidates.sort(key=lambda p: (-p["provisional_apr"], p["asset"], p["long_exchange"], p["short_exchange"]))

    def diversified(rows):
        seen, first, rest = set(), [], []
        for r in rows:
            (rest if r["asset"] in seen else first).append(r)
            seen.add(r["asset"])
        return first + rest

    def skipped(p: dict) -> bool:
        if skip_assets and p["asset"] in skip_assets:
            return True
        if skip_pairs and (
            (p["asset"], p["long"], p["short"]) in skip_pairs
            or (p["asset"], p["long_exchange"], p["short_exchange"]) in skip_pairs
        ):
            return True
        return False

    exec_all = [p for p in candidates if p["executable"] and not skipped(p)]
    live_exec = [p for p in exec_all if (p["asset"], p["long_exchange"], p["short_exchange"]) in live_24h_keys]
    stale_exec = [p for p in exec_all if (p["asset"], p["long_exchange"], p["short_exchange"]) not in live_24h_keys]
    executable = diversified(live_exec) + diversified(stale_exec)
    reserved = count // 2
    # If every slot goes to a different coin, alternatives never get their history validated. Give the leading
    # executable coins space for a fallback, then use any unclaimed slots to diversify as before.
    backup_slots = reserved // 2
    primary = executable[:reserved - backup_slots]
    remaining = executable[len(primary):]
    primary_assets = {p["asset"] for p in primary}
    backups = diversified([p for p in remaining if p["asset"] in primary_assets])[:backup_slots]
    tradable = (primary + backups + [p for p in remaining if p not in backups])[:reserved]
    out, keys = [], set()
    # Keep the existing primary and fallback reservations. Prefer the other usable routes
    # over research-only pairs when requested, without dropping the broader summary.
    priority = tradable + executable if prefer_executable else tradable
    for p in priority + diversified(candidates):
        key = (p["asset"], p["long_exchange"], p["short_exchange"])
        if key not in keys:
            keys.add(key)
            out.append(p)
        if len(out) == count:
            break
    return sorted(out, key=lambda p: (-p["provisional_apr"], p["asset"], p["long_exchange"], p["short_exchange"]))


@dataclass(frozen=True)
class Pick:
    rank: int
    pair: PairAnalytics
    score_apr: Decimal  # the ranking metric, as annualised percent
    tradable: bool
    why_not: str | None  # plain reason when it cannot be traded


def score(pair: PairAnalytics, metric: str) -> Decimal:
    """Annualised percent. The pair's edge is percent per hour, so x 8760."""
    stats = pair.stats
    return (stats.median if metric == "median" else stats.mean) * APR


def rank(pairs: list[PairAnalytics], metric: str = "mean") -> list[PairAnalytics]:
    """Best first. Only complete, positive-edge pairs take part; ties break on steadiness, then names (stable)."""
    usable = [p for p in pairs if p.status == "OK" and p.stats is not None and score(p, metric) > 0]
    return sorted(usable, key=lambda p: (-score(p, metric), -p.stats.direction_consistency_ratio,
                                         p.long_leg.venue_name, p.short_leg.venue_name, p.asset))


def why_not_tradable(pair: PairAnalytics, source_for_venue: Callable[[str], object | None],
                     missing_label: str = "no adapter yet for") -> str | None:
    long_src, short_src = source_for_venue(pair.long_leg.venue_name), source_for_venue(pair.short_leg.venue_name)
    missing = [n for n, s in ((pair.long_leg.venue_name, long_src), (pair.short_leg.venue_name, short_src)) if s is None]
    if missing:
        return f"{missing_label} " + " and ".join(missing)
    if long_src is short_src:
        return "both legs are on the same exchange"
    return None


def _top(flagged: list[tuple[PairAnalytics, str | None]], count: int, one_per_asset: bool
         ) -> list[tuple[PairAnalytics, str | None]]:
    out, seen = [], set()
    for p, why in flagged:
        if one_per_asset and p.asset in seen:
            continue
        seen.add(p.asset)
        out.append((p, why))
        if len(out) == count:
            break
    return out


def select(pairs: list[PairAnalytics], count: int, metric: str,
           source_for_venue: Callable[[str], object | None], *, one_per_asset: bool = False,
           require_live_edge: bool = False,
           blocked: Callable[[PairAnalytics], str | None] | None = None,
           missing_label: str = "no adapter yet for") -> tuple[list[Pick], list[Pick]]:
    """(best in the market, best we can trade), each at most `count` long, ranked from 1."""
    ranked = rank(pairs, metric)
    if require_live_edge:
        ranked = [p for p in ranked if p.current_funding_edge > 0]
    flagged = []
    for p in ranked:
        why = why_not_tradable(p, source_for_venue, missing_label)
        if why is None and blocked is not None:
            why = blocked(p)
        flagged.append((p, why))
    overall = [Pick(i + 1, p, score(p, metric), why is None, why)
               for i, (p, why) in enumerate(_top(flagged, count, one_per_asset))]
    tradable = [Pick(i + 1, p, score(p, metric), True, None)
                for i, (p, _) in enumerate(_top([f for f in flagged if f[1] is None], count, one_per_asset))]
    return overall, tradable
