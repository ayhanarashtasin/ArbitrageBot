"""Verification must not age execution quotes while loading unrelated reference data."""

from types import SimpleNamespace

from app.strategy.pairs import generate_pairs
from app.strategy.verification import Outcome
from tests.execution.test_scanner import Rig, run


def pair_for(r):
    analysis = r.zd.inner.analyze_response(r.zd.payload, "BTC", received_at=r.clock.now())
    return generate_pairs(analysis, r.scanner.zd_settings)[0]


def slow_references(r):
    events = []
    for label, source in r.src.items():
        fee = source.get_fee_schedule
        history = source.get_funding_history
        funding = source.get_funding_info
        book = source.get_order_book

        async def read_fee(symbol, *, original=fee, name=label):
            events.append(("fee", name))
            r.clock.advance(seconds=4)
            return await original(symbol)

        async def read_history(symbol, limit=100, *, original=history, name=label):
            events.append(("history", name))
            r.clock.advance(seconds=4)
            return await original(symbol, limit)

        async def read_funding(symbol, *, original=funding, name=label):
            events.append(("funding", name))
            return await original(symbol)

        async def read_book(symbol, depth=50, *, original=book, name=label):
            events.append(("book", name))
            return await original(symbol, depth)

        source.get_fee_schedule = read_fee
        source.get_funding_history = read_history
        source.get_funding_info = read_funding
        source.get_order_book = read_book
    return events


def test_slow_reference_calls_finish_on_both_legs_before_fresh_funding_and_books():
    r = Rig()
    events = slow_references(r)
    decision = run(r.scanner.verify_pair(pair_for(r)))
    assert decision.outcome is Outcome.ENTER
    reference_positions = [i for i, (kind, _) in enumerate(events) if kind in ("fee", "history")]
    snapshot_positions = [i for i, (kind, _) in enumerate(events) if kind in ("funding", "book")]
    assert max(reference_positions) < min(snapshot_positions)
    assert sum(kind == "book" for kind, _ in events) == 2  # no avoidable stale-book retry


def test_slow_calendar_check_does_not_turn_fresh_quotes_into_stale_order_books():
    r = Rig()

    async def blackout(asset, asset_class):
        r.clock.advance(seconds=10)
        return None

    r.scanner.earnings = SimpleNamespace(blackout=blackout)
    decision = run(r.scanner.verify_pair(pair_for(r)))
    assert decision.outcome is Outcome.ENTER
    assert all(check.passed for check in decision.checks if check.name.endswith("_book_fresh"))


def test_expensive_volatility_calculation_is_followed_by_the_final_quote_freshness_check(monkeypatch):
    import app.workers.scanner as scanner_module

    r = Rig()
    original = scanner_module.low_vol_score

    def slow_score(*args, **kwargs):
        result = original(*args, **kwargs)
        r.clock.advance(seconds=4)
        return result

    monkeypatch.setattr(scanner_module, "low_vol_score", slow_score)
    decision = run(r.scanner.verify_pair(pair_for(r)))
    assert decision.outcome is Outcome.ENTER
    assert all(check.passed for check in decision.checks if check.name.endswith("_book_fresh"))


def test_provider_age_includes_time_spent_verifying_the_candidate():
    r = Rig()
    slow_references(r)
    decision = run(r.scanner.verify_pair(pair_for(r),
                                       zd_age_seconds=r.params.zero_delta_max_age_seconds - 1))
    check = next(c for c in decision.checks if c.name == "zero_delta_data_fresh")
    assert not check.passed and check.blocking == "wait"
