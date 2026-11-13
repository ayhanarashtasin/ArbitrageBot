"""Compact, lossless storage of the funding evidence frozen with each saved pick.

Every hourly observation repeated its asset, venue and market identifier. With 337 points per leg a saved pick
was about 290 KB, 97 % of it evidence, and the bot wrote six such rows every hour (audit 2026-11-13, H4: about
40 MB a day on a nearly full disk). The compact form keeps every value: the constant fields once per venue, the
rest as rows under a column list. The only reader counts the points, so both forms read the same.
"""

from typing import Any

EVIDENCE_FORMAT = "columns_v1"
CONSTANT_FIELDS = ("asset", "venue_name", "venue_type", "market_identifier")
COLUMNS = ("timestamp", "funding_rate_raw", "funding_interval_hours", "funding_apr",
           "normalized_funding_rate_per_hour", "price", "basis", "volume", "source_time", "funding_kind")
_ALL_FIELDS = frozenset(CONSTANT_FIELDS) | frozenset(COLUMNS)


def compact(evidence: Any) -> dict | None:
    """{venue: [observation dict, ...]} -> the two detail keys of the compact form.

    None when the evidence cannot be stored losslessly (an unknown or missing field, or a "constant" field that
    varies within one venue): the caller then keeps it exactly as it was.
    """
    if not isinstance(evidence, dict):
        return None
    rows: dict[str, list[list]] = {}
    constants: dict[str, dict] = {}
    for venue, points in evidence.items():
        if not isinstance(points, list) or not all(isinstance(p, dict) for p in points):
            return None
        if any(set(p) != _ALL_FIELDS for p in points):
            return None
        if points:
            const = {k: points[0][k] for k in CONSTANT_FIELDS}
            if any(p[k] != const[k] for p in points for k in CONSTANT_FIELDS):
                return None
            constants[venue] = const
        rows[venue] = [[p[c] for c in COLUMNS] for p in points]
    return {"funding_evidence": rows,
            "funding_evidence_format": {"format": EVIDENCE_FORMAT, "columns": list(COLUMNS), "constants": constants}}


def expand(detail: dict) -> dict[str, list[dict]]:
    """The evidence of a saved pick as observation dicts, whichever form it was stored in."""
    evidence = detail.get("funding_evidence") or {}
    form = detail.get("funding_evidence_format")
    if not form:
        return evidence
    columns, constants = form["columns"], form.get("constants", {})
    return {venue: [{**constants.get(venue, {}), **dict(zip(columns, row, strict=True))} for row in points]
            for venue, points in evidence.items()}


def sample_counts(detail: dict) -> dict[str, int]:
    """Points per venue: the same for both forms."""
    return {venue: len(points) for venue, points in (detail.get("funding_evidence") or {}).items()}
