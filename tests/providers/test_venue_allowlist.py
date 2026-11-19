"""Funding venue scope: both transports, exact market identities and audit-only historical reads."""

import asyncio
from datetime import timedelta

import pytest

from app.core.config import ZeroDeltaSettings
from app.providers.zerodelta.callbacks import KNOWN_EXCHANGE_KEYS, asset_payload, coin_table_payload, exchange_keys
from app.providers.zerodelta.exceptions import ZeroDeltaParseError
from app.providers.zerodelta.provider import ZeroDeltaProvider
from app.providers.zerodelta.venues import VenueAllowlist
from app.strategy.pairs import generate_pairs
from tests.providers.helpers import T0, hours, response, row, trace
from tests.providers.test_zerodelta_postgres import history, provider, summary

VENUES = [
    "Binance USDT", "Binance USDC", "OKX", "Bybit USDT", "Bybit USDC", "Arcus",
    "Gate", "Deribit", "Hyperliquid", "Trade.xyz", "Lighter", "Variational",
]
KEYS = {
    "binance_usdt", "binance_usdc", "okx", "bybit_usdt", "bybit_usdc", "arcus",
    "gate", "deribit", "hyperliquid", "trade_xyz", "lighter", "variational",
}
OUTSIDE = ["BloFin USDT", "BloFin USDC", "Aster", "Bitget", "01xyz", "OKX xPerps", "Ligher on RH",
           "Markets by Kinetiq", "MEXC USDT", "MEXC USDC"]


def run(coro):
    return asyncio.run(coro)


def settings(**kwargs):
    return ZeroDeltaSettings(_env_file=None, allowed_venues=VENUES, **kwargs)


def payload(names):
    rows, traces = [], []
    for n, name in enumerate(names):
        settle = "USDC" if name.endswith("USDC") else "USDT"
        rows.append(row(name, symbol=f"BTC/{settle}:{settle}", rate=n / 100))
        traces.append(trace(name, hours(168), n * 10))
    return response(rows, traces)


def test_settings_accept_csv_and_deduplicate_by_exact_venue_identity(monkeypatch):
    monkeypatch.setenv("ZERO_DELTA_ALLOWED_VENUES", " Binance USDT,binance_usdt, Binance USDC, OKX ")
    assert ZeroDeltaSettings(_env_file=None).allowed_venues == ["Binance USDT", "Binance USDC", "OKX"]


@pytest.mark.parametrize("bad", [", ,", "!!!", ["   "]])
def test_malformed_allowlist_cannot_silently_enable_all_venues(bad):
    with pytest.raises(ValueError, match="ZERO_DELTA_ALLOWED_VENUES"):
        ZeroDeltaSettings(_env_file=None, allowed_venues=bad)


def test_example_configuration_retains_twelve_markets_across_ten_exchange_families():
    configured = ZeroDeltaSettings(_env_file=".env.example")
    assert set(configured.allowed_venues) == set(VENUES)
    assert len(configured.allowed_venues) == 12


@pytest.mark.parametrize("name", VENUES + ["bInAnCe_usdc", "trade_xyz"])
def test_allowed_market_names_match_without_merging_their_identities(name):
    assert VenueAllowlist(VENUES)(name)


@pytest.mark.parametrize("name", OUTSIDE)
def test_unlisted_venues_and_similar_names_are_not_allowed(name):
    assert not VenueAllowlist(VENUES)(name)


def test_unconfigured_allowlist_preserves_the_existing_full_universe():
    config = ZeroDeltaSettings(_env_file=None)
    assert VenueAllowlist(config.allowed_venues)("A previously unknown venue")
    assert exchange_keys(config) == KNOWN_EXCHANGE_KEYS


def test_both_dash_callbacks_send_only_the_selected_exchange_keys():
    config = settings(session_cookie="test-cookie", user_id=7)
    for body in (asset_payload("BTC", config), coin_table_payload(config)):
        selected = [i["value"] for i in body["inputs"]
                    if i["id"] in ("store-applied-exchanges", "exchange-dropdown")]
        assert len(selected) == 2
        assert all(set(keys) == KEYS for keys in selected)
    audit = asset_payload("BTC", config, extra_venues=["Aster"])
    assert set(next(i["value"] for i in audit["inputs"] if i["id"] == "exchange-dropdown")) == KEYS | {"aster"}
    assert set(exchange_keys(config)) == KEYS  # audit extras must not mutate normal discovery


def test_dash_filters_unrequested_response_markets_histories_and_issues():
    p = ZeroDeltaProvider(settings())
    body = payload(VENUES + OUTSIDE)
    body["response"]["store-latest-hourly"]["data"].append({"Exchange": "BloFin USDT"})
    analysis = p.analyze_response(body, "BTC", received_at=T0 + timedelta(hours=169))
    assert {m.snapshot.venue_name for m in analysis.markets} == set(VENUES)
    assert set(analysis.histories) == set(VENUES)
    assert analysis.issues == ()
    pairs = generate_pairs(analysis, p._settings)
    assert pairs
    assert all(leg.venue_name in VENUES for pair in pairs for leg in (pair.long_leg, pair.short_leg))
    assert {m.snapshot.market_identifier for m in analysis.markets if m.snapshot.venue_name.endswith("USDC")} == {
        "BTC/USDC:USDC"}


@pytest.mark.parametrize("excluded", ["Aster", "MEXC USDT", "MEXC USDC"])
def test_dash_audit_history_cannot_generate_candidates_on_excluded_venues(excluded):
    p = ZeroDeltaProvider(settings())
    analysis = p.analyze_response(payload(VENUES + [excluded]), "BTC",
                                  received_at=T0 + timedelta(hours=169), extra_venues=[excluded])
    assert analysis.histories[excluded]
    assert next(m for m in analysis.markets if m.snapshot.venue_name == excluded).eligible
    pairs = generate_pairs(analysis, p._settings)
    assert pairs
    assert all(leg.venue_name != excluded for pair in pairs for leg in (pair.long_leg, pair.short_leg))


def test_postgres_summary_and_history_reads_keep_only_the_selected_market_entries():
    p, db, _ = provider(allowed_venues=VENUES)
    db.rows = [summary(exchange=key, apr=n) for n, key in enumerate(sorted(KEYS))]
    db.rows += [summary(exchange=key, apr=10000) for key in
                ("blofin_usdt", "blofin_usdc", "aster", "okx_xperps", "lighter_rh", "bitget_usdt", "01xyz",
                 "mexc_usdt", "mexc_usdc")]
    db.rows.append(summary(coin="OUTSIDE_ONLY", exchange="aster", apr=10000))
    for n, key in enumerate(sorted(KEYS)):
        rows = history(key, rate=n / 10000)
        if key.endswith("_usdc"):
            for r in rows:
                r["symbol"] = "BTC/USDC:USDC"
        db.data[("BTC", key)] = rows
    batch = run(p.refresh_summary())
    assert {m.venue_name for m in batch.markets} == set(VENUES)
    assert {m.exchange for m in batch.markets} == KEYS
    assert [a.coin for a in run(p.list_assets())] == ["BTC"]
    analysis = run(p.fetch_asset("BTC"))
    assert {m.snapshot.venue_name for m in analysis.markets} == set(VENUES)
    assert {q[1] for q in db.requests} == KEYS
    assert set(analysis.histories) == set(VENUES)
    assert {m.snapshot.market_identifier for m in analysis.markets if m.snapshot.venue_name.endswith("USDC")} == {
        "BTC/USDC:USDC"}


def test_postgres_no_allowed_markets_fails_closed_instead_of_falling_back_to_all():
    p, db, _ = provider(allowed_venues=["Lighter"])
    with pytest.raises(ZeroDeltaParseError, match="configured venue scope"):
        run(p.refresh_summary())
    assert db.requests == []


@pytest.mark.parametrize("exchange, name", [("aster", "Aster"), ("mexc_usdt", "MEXC USDT"),
                                           ("mexc_usdc", "MEXC USDC")])
def test_postgres_old_pick_can_fetch_its_exact_excluded_market_for_assessment_only(exchange, name):
    p, db, _ = provider(allowed_venues=VENUES)
    db.rows.append(summary(exchange=exchange, apr=10000))
    rows = history(exchange, rate=.0048)
    symbol = "BTC/USDC:USDC" if exchange.endswith("_usdc") else "BTC/USDT:USDT"
    for r in rows:
        r["symbol"] = symbol
    db.data[("BTC", exchange)] = rows
    batch = run(p.refresh_summary())
    assert name not in {m.venue_name for m in batch.markets}
    analysis = run(p.fetch_asset("BTC", exchanges=["binance_usdt", "bybit_usdt", exchange],
                                symbols={exchange: symbol}, keep_days=14))
    assert len(analysis.histories[name]) == 337
    assert any(q[1] == exchange for q in db.requests)
    pairs = generate_pairs(analysis, p._settings)
    assert len(pairs) == 1
    assert {pairs[0].long_leg.venue_name, pairs[0].short_leg.venue_name} == {"Binance USDT", "Bybit USDT"}


def test_pair_generation_applies_scope_even_to_unfiltered_or_old_analysis():
    unrestricted = ZeroDeltaProvider(ZeroDeltaSettings(_env_file=None))
    analysis = unrestricted.analyze_response(payload(VENUES + OUTSIDE), "BTC",
                                            received_at=T0 + timedelta(hours=169))
    assert len(analysis.markets) > len(VENUES)
    pairs = generate_pairs(analysis, settings())
    assert pairs
    assert all(leg.venue_name in VENUES for pair in pairs for leg in (pair.long_leg, pair.short_leg))
