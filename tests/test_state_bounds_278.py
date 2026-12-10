"""Bounded strategy state containers and the strategy_state_entries gauge (#278)."""

import time

import pytest
from prometheus_client import generate_latest

from strategies.market_logic import (
    btc_dominance,
    cross_exchange_spread,
    onchain_metrics,
)
from strategies.market_logic.btc_dominance import BitcoinDominanceStrategy
from strategies.market_logic.cross_exchange_spread import CrossExchangeSpreadStrategy
from strategies.market_logic.onchain_metrics import OnChainMetricsStrategy
from strategies.utils.bounded_state import (
    STATE_STRUCTURES,
    STRATEGY_STATE_ENTRIES,
    set_bounded,
)
from tests.test_btc_dominance import make_mdm
from tests.test_cross_exchange_spread import make_ticker_mdm


def _gauge(structure: str) -> float:
    return float(STRATEGY_STATE_ENTRIES.labels(structure=structure)._value.get())


def test_set_bounded_evicts_oldest_write() -> None:
    d: dict = {}
    for i in range(5):
        set_bounded(d, i, i, 3)
    set_bounded(d, 2, "again", 3)
    assert list(d) == [3, 4, 2]


def test_btc_dominance_price_history_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(btc_dominance, "MAX_PRICE_SYMBOLS", 5)
    strat = BitcoinDominanceStrategy()
    for i in range(50):
        strat._update_price_history(make_mdm(f"S{i}USDT"))
    assert len(strat.price_history) == 5
    assert "S49USDT" in strat.price_history
    assert "S0USDT" not in strat.price_history
    assert _gauge("btc_dominance_price_history") == 5


@pytest.mark.asyncio
async def test_cross_exchange_price_cache_and_history_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cross_exchange_spread, "MAX_CACHE_ENTRIES", 5)
    strat = CrossExchangeSpreadStrategy()
    for i in range(50):
        await strat._update_binance_price(make_ticker_mdm(f"S{i}USDT", "10.0"))
        strat._update_spread_history(f"S{i}USDT", 0.1, "a", "b")
    assert len(strat.price_cache) == 5
    assert len(strat.spread_history) == 5
    assert _gauge("cross_exchange_price_cache") == 5
    assert _gauge("cross_exchange_spread_history") == 5


def test_onchain_history_capped_and_gauges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(onchain_metrics, "MAX_ASSETS", 3)
    strat = OnChainMetricsStrategy()
    for i in range(20):
        strat._update_metrics_history(f"A{i}", {"x": i})
    assert len(strat.metrics_history) == 3
    assert _gauge("onchain_metrics_history") == 3


def test_gauge_label_set_is_bounded_on_metrics_output() -> None:
    out = generate_latest().decode()
    labels = {
        line.split('structure="')[1].split('"')[0]
        for line in out.splitlines()
        if line.startswith("strategy_state_entries{")
    }
    assert labels == set(STATE_STRUCTURES)


class _FakeResponse:
    status = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def json(self) -> dict:
        return self._payload

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeSession:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def get(self, url: str) -> _FakeResponse:
        return _FakeResponse(self._payload)


@pytest.mark.asyncio
async def test_external_exchange_writes_are_bounded_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cross_exchange_spread, "MAX_CACHE_ENTRIES", 3)
    strat = CrossExchangeSpreadStrategy()
    for i in range(3):
        await strat._update_binance_price(make_ticker_mdm(f"S{i}USDT", "10.0"))
    coinbase = _FakeSession({"data": {"rates": {"USD": "50000"}}})
    kraken = _FakeSession({"result": {"XXBTZUSD": {"c": ["50010"]}}})
    await strat._fetch_exchange_price(coinbase, "coinbase")  # type: ignore[arg-type]
    assert len(strat.price_cache) == 3
    assert "coinbase_BTCUSDT" in strat.price_cache
    assert _gauge("cross_exchange_price_cache") == 3
    await strat._fetch_exchange_price(kraken, "kraken")  # type: ignore[arg-type]
    assert len(strat.price_cache) == 3
    assert "kraken_BTCUSDT" in strat.price_cache
    assert _gauge("cross_exchange_price_cache") == 3


@pytest.mark.asyncio
async def test_btc_dominance_inputs_survive_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(btc_dominance, "MAX_PRICE_SYMBOLS", 5)
    strat = BitcoinDominanceStrategy()
    now = time.time()
    for sym, base in (("BTCUSDT", 100.0), ("ETHUSDT", 10.0), ("BNBUSDT", 1.0)):
        strat.price_history[sym] = btc_dominance._TimeSeries(value_key="price")
        strat.price_history[sym].insert(now - 3000, base)
        strat.price_history[sym].insert(now - 10, base * 1.1)
    before = await strat._calculate_btc_dominance()
    for i in range(50):
        strat._update_price_history(make_mdm(f"S{i}USDT"))
    assert len(strat.price_history) <= 5
    assert {"BTCUSDT", "ETHUSDT", "BNBUSDT"} <= set(strat.price_history)
    assert before is not None
    assert await strat._calculate_btc_dominance() == before
