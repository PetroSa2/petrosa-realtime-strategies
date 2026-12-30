"""#306: a slow data-manager must not stop the consumer workers and drop messages."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

import constants
from strategies.core.consumer import NATSConsumer
from strategies.services import config_manager as cm
from strategies.services.config_manager import StrategyConfigManager
from strategies.services.depth_analyzer import DepthAnalyzer
from strategies.utils.metrics import RealtimeStrategyMetrics


class Store:
    """Data-manager stand-in whose reads can be made to hang."""

    is_connected = True

    def __init__(self):
        self.answering = asyncio.Event()
        self.answering.set()
        self.reads = 0
        self.lifecycle = None
        self.parameters = {}

    async def ensure_connected(self):
        return True

    async def disconnect(self):
        pass

    async def get_lifecycle_state(self, strategy_id):
        self.reads += 1
        found = self.lifecycle
        await self.answering.wait()
        return found

    async def get_global_config(self, strategy_id):
        self.reads += 1
        found = {"strategy_id": strategy_id, "parameters": dict(self.parameters)}
        await self.answering.wait()
        return found

    async def upsert_lifecycle_state(self, strategy_id, state):
        self.lifecycle = {"strategy_id": strategy_id, **state}
        return strategy_id


@pytest.fixture
async def manager():
    manager = StrategyConfigManager(mongodb_client=Store())
    yield manager
    await manager.stop()


def expire(manager):
    """Make every cached setting old, as after the 60 s cache lifetime."""
    manager._cache.clear()
    manager._lifecycle_cache.clear()
    for key, (config, _) in list(getattr(manager, "_runtime", {}).items()):
        manager._runtime[key] = (config, float("-inf"))


def depth_message():
    levels = [[str(100 - i), "1"] for i in range(20)]
    asks = [[str(101 + i), "1"] for i in range(20)]
    data = {"s": "BTCUSDT", "E": 1, "b": levels, "a": asks}
    body = {"stream": "btcusdt@depth20@100ms", "data": data}
    return Mock(data=json.dumps(body).encode(), subject="binance.futures")


async def test_burst_is_not_dropped_while_data_manager_hangs(manager, monkeypatch):
    monkeypatch.setattr(constants, "NATS_CONSUMER_QUEUE_SIZE", 50)
    consumer = NATSConsumer(
        nats_url="nats://test:4222",
        topic="t",
        consumer_name="c",
        consumer_group="g",
        publisher=Mock(publish_signal=AsyncMock()),
        depth_analyzer=DepthAnalyzer(),
        config_manager=manager,
    )
    await manager.log_resolved_configs()  # what the service does before consuming
    expire(manager)
    manager.mongodb_client.answering.clear()

    workers = [
        asyncio.create_task(consumer._message_worker())
        for _ in range(constants.NATS_CONSUMER_WORKERS)
    ]
    try:
        for _ in range(10):
            for _ in range(40):
                await consumer._enqueue_message(depth_message())
            await asyncio.sleep(0.1)
        try:
            await asyncio.wait_for(consumer._message_queue.join(), timeout=10)
        except TimeoutError:
            pass
        assert consumer.error_count == 0
        assert consumer.message_count == 400
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_stale_settings_are_refreshed_in_the_background(manager):
    store = manager.mongodb_client
    store.parameters = {"high_threshold": 61.0}
    first = await manager.get_runtime_config("btc_dominance")
    assert first["parameters"]["high_threshold"] == 61.0

    store.parameters = {"high_threshold": 62.0}
    expire(manager)
    await manager.get_runtime_config("btc_dominance")
    await manager._runtime_tasks["btc_dominance"]
    second = await manager.get_runtime_config("btc_dominance")
    assert second["parameters"]["high_threshold"] == 62.0


async def test_only_one_refresh_runs_per_strategy(manager):
    await manager.get_runtime_config("btc_dominance")
    expire(manager)
    manager.mongodb_client.answering.clear()
    before = manager.mongodb_client.reads
    for _ in range(20):
        await manager.get_runtime_config("btc_dominance")
        await asyncio.sleep(0)
    assert manager.mongodb_client.reads == before + 1
    manager.mongodb_client.answering.set()


async def test_pause_applies_at_once_even_when_reads_hang(manager):
    await manager.get_runtime_config("btc_dominance")
    ok, _, _ = await manager.set_lifecycle_state("btc_dominance", "paused", "tester")
    assert ok
    manager.mongodb_client.answering.clear()
    config = await manager.get_runtime_config("btc_dominance")
    assert config["parameters"]["enabled"] is False


async def test_a_read_started_before_a_pause_does_not_undo_it(manager):
    store = manager.mongodb_client
    await manager.get_runtime_config("btc_dominance")
    manager._runtime["btc_dominance"] = (
        manager._runtime["btc_dominance"][0],
        float("-inf"),
    )
    manager._cache.clear()  # lifecycle stays cached; the settings read hangs
    store.answering.clear()
    await manager.get_runtime_config("btc_dominance")
    await asyncio.sleep(0)
    ok, _, _ = await manager.set_lifecycle_state("btc_dominance", "paused", "tester")
    assert ok
    store.answering.set()
    await manager._runtime_tasks["btc_dominance"]
    config = await manager.get_runtime_config("btc_dominance")
    assert config["parameters"]["enabled"] is False


async def test_first_read_wait_is_bounded(manager, monkeypatch):
    monkeypatch.setattr(cm, "RUNTIME_FIRST_READ_SECONDS", 0.05)
    manager.mongodb_client.answering.clear()
    with pytest.raises(TimeoutError):
        await manager.get_runtime_config("btc_dominance")


async def test_failed_refresh_keeps_the_last_settings(manager, monkeypatch):
    first = await manager.get_runtime_config("btc_dominance")
    expire(manager)
    monkeypatch.setattr(manager, "get_config", AsyncMock(side_effect=RuntimeError))
    await manager.get_runtime_config("btc_dominance")
    await manager._runtime_tasks["btc_dominance"]
    assert await manager.get_runtime_config("btc_dominance") == first


def test_dropped_messages_have_their_own_outcome():
    metrics = RealtimeStrategyMetrics()
    metrics.messages_total = Mock()
    metrics.record_dropped()
    metrics.messages_total.add.assert_called_once_with(
        1, attributes={"stream": "unknown", "outcome": "dropped"}
    )
    assert metrics.summary()["outcomes"]["dropped"] == 1
