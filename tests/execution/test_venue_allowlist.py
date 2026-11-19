"""A narrower research universe cannot disable management or exits of existing positions."""

from datetime import timedelta
from types import SimpleNamespace

from app.core.config import ZeroDeltaSettings
from app.persistence.models import ZeroDeltaSummaryBatch
from app.providers.zerodelta.provider import ZeroDeltaProvider
from app.workers.scanner import Scanner
from tests.execution.test_postgres_flow import rig as postgres_rig
from tests.execution.test_scanner import Rig, run, zd_payload
from tests.providers.test_venue_allowlist import VENUES
from tests.providers.test_zerodelta_postgres import history, summary


def restrict(rig, names):
    config = ZeroDeltaSettings(_env_file=None, allowed_venues=names)
    rig.scanner = Scanner(params=rig.params, zd_settings=config, zd=rig.zd,
                          source_for_venue=rig.src.get, repo=rig.repo, engine=rig.engine,
                          notifier=rig.notifier, clock=rig.clock)


def test_unlisted_venues_cannot_be_new_candidates_even_when_a_provider_returns_them():
    r = Rig()
    restrict(r, ["L"])
    report = r.scan()  # FakeZD deliberately returns both L and S, ignoring the provider-level scope.
    assert report.pairs_found == 0 and report.opened == []
    assert r.scanner.last_selection["overall"] == []
    assert r.scanner.last_selection["tradable"] == []
    assert r.repo.all_trades() == []
    assert r.scanner._source_for("L") is r.src["L"]
    assert r.scanner._source_for("S") is None


def test_narrower_allowlist_preserves_existing_trades_and_their_protective_exit():
    r = Rig()
    assert r.scan().opened == ["arb0001"]
    restrict(r, ["L"])  # Existing S exposure is now outside the new-discovery universe.
    assert r.scanner._source_for("S") is None
    assert r.scan().pairs_found == 0
    assert len(r.repo.all_trades()) == 1
    run(r.engine.run_once())
    assert len(r.repo.orders_for("arb0001")) >= 2  # both legs still use the independent engine's lookup
    r.kill.flatten("test", "protect an existing position after narrowing discovery")
    for _ in range(90):
        r.clock.advance(seconds=1)
        run(r.engine.run_once())
        if r.repo.get_trade("arb0001").state == "CLOSED":
            break
    assert r.repo.get_trade("arb0001").state == "CLOSED"
    assert r.repo.orders_for("arb0001")  # no historical records were discarded


def test_restored_pairs_are_filtered_before_either_new_selection_list():
    r = Rig()
    r.scan()
    old_pairs = [pick.pair for pick in r.scanner.watch]
    if not old_pairs:
        old_pairs = [r.engine.active["arb0001"].pair]
    restrict(r, ["L"])
    assert r.scanner._select(old_pairs) == ([], [])


def test_dash_frozen_pick_requests_extra_history_without_widening_new_selection():
    r = Rig()
    restrict(r, ["L"])
    requests = []
    p = ZeroDeltaProvider(r.scanner.zd_settings)

    async def fetch(asset, days=None, keep_days=None, *, exchanges=None):
        requests.append(exchanges)
        return p.analyze_response(zd_payload(), asset, received_at=r.clock.now(), days=days, keep_days=keep_days,
                                  extra_venues=exchanges or ())

    r.scanner.zd = SimpleNamespace(fetch_asset=fetch)
    r.scanner._due_selections = [SimpleNamespace(asset="BTC", long_venue="L", short_venue="S")]
    analysis, failure, _ = run(r.scanner._analysis("BTC"))
    assert failure is None and requests == [["S"]]
    assert set(analysis.histories) == {"L", "S"}
    assert r.scanner._candidate_pairs(analysis, r.scanner._newest(analysis)) == ([], [])


def postgres_scope(r, db, names):
    config = r.scanner.zd_settings.model_copy(update={"allowed_venues": names})
    p = ZeroDeltaProvider(config, postgres_client=db, now=r.clock.now)
    sources = {"Binance USDT": r.src["L"], "Bybit USDT": r.src["S"]}
    r.scanner = Scanner(params=r.params, zd_settings=config, zd=p, source_for_venue=sources.get,
                        repo=r.repo, engine=r.engine, notifier=r.notifier, clock=r.clock)
    return p


def test_postgres_scanner_screens_and_saves_only_the_allowlisted_universe():
    r, db = postgres_rig()
    postgres_scope(r, db, VENUES)
    db.rows += [summary(exchange="aster", apr=10000),
                summary(exchange="mexc_usdt", apr=10000),
                summary(exchange="mexc_usdc", apr=-10000),
                summary("OUTSIDE_ONLY", exchange="aster", apr=-10000),
                summary("OUTSIDE_ONLY", exchange="blofin_usdt", apr=10000)]
    run(r.scanner.scan_all(["ALL"]))
    assert {q[1] for q in db.requests} == {"binance_usdt", "bybit_usdt"}
    assert {q[0] for q in db.requests} == {"BTC"}
    assert r.scanner.discovery["allowed_venues"] == VENUES
    assert r.scanner.discovery["summary_rows"] == 2
    assert [t.asset for t in r.repo.all_trades()] == ["BTC"]
    with r.repo.session() as session:
        batch = session.query(ZeroDeltaSummaryBatch).first()
        assert {m["venue_name"] for m in batch.detail["markets"]} == {"Binance USDT", "Bybit USDT"}


def test_narrowed_postgres_scope_scores_original_pick_without_reselecting_its_excluded_leg():
    r, db = postgres_rig()
    run(r.scanner.scan_all(["ALL"]))
    r.clock.advance(days=8)
    boundary = r.clock.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    db.data[("BTC", "binance_usdt")] = history(end=boundary)
    db.data[("BTC", "bybit_usdt")] = history("bybit_usdt", rate=.0024, end=boundary)
    db.requests = []
    postgres_scope(r, db, ["Binance USDT"])
    run(r.scanner.scan_all(["ALL"]))
    assert {q[1] for q in db.requests} == {"binance_usdt", "bybit_usdt"}  # original-direction assessment
    assert r.scanner.last_selection["overall"] == [] and r.scanner.last_selection["tradable"] == []
    assert r.scanner.watch == []
    assert r.repo.selection_track_record()
    assert len(r.repo.all_trades()) == 1  # the original trade is retained, not replaced or deleted
