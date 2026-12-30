"""#306: a slow data-manager must not stop the consumer workers, nor enable a strategy.

Settings are read through the real client stack over a fake HTTP transport, because that
stack is what turned a failed read into "nothing stored, use the defaults".
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from nats.errors import SlowConsumerError

import constants
from strategies.core.consumer import NATSConsumer
from strategies.db.mongodb_client import MongoDBClient
from strategies.market_logic.defaults import STRATEGY_DEFAULTS
from strategies.services import config_manager as cm
from strategies.services.config_manager import StrategyConfigManager
from strategies.services.depth_analyzer import DepthAnalyzer
from strategies.utils.metrics import RealtimeStrategyMetrics

STRATEGY = "spread_liquidity"
PAUSED = {"strategy_id": STRATEGY, "state": "paused"}


class DataManager:
    """Fake data-manager HTTP API whose reads can fail or hang."""

    def __init__(self) -> None:
        self.answering = asyncio.Event()
        self.answering.set()
        self.failing = False
        self.healthy = True
        self.reads = 0
        self.lifecycle: dict[str, Any] | None = None
        self.settings: dict[str, Any] | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/health"):
            return httpx.Response(200, json={"ready": self.healthy})
        is_lifecycle = request.url.path.endswith("strategy_lifecycle_states")
        if request.method == "PUT":
            self.lifecycle = json.loads(request.content)["data"]
            return httpx.Response(200, json={"upserted": True})
        self.reads += 1
        found = self.lifecycle if is_lifecycle else self.settings
        await self.answering.wait()
        if self.failing:
            return httpx.Response(400, json={"detail": "not available"})
        return httpx.Response(200, json={"data": [found] if found else []})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
async def dm() -> DataManager:
    return DataManager()


@pytest.fixture
async def manager(dm: DataManager) -> AsyncIterator[StrategyConfigManager]:
    store = MongoDBClient()
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(dm), base_url="http://data-manager"
    )
    with patch.object(store.data_manager_client._client, "_client", http):
        manager = StrategyConfigManager(mongodb_client=store)
        yield manager
        await manager.stop()


def expire(manager: StrategyConfigManager) -> None:
    """Make every setting due for a new read."""
    manager._cache.clear()
    manager._lifecycle_cache.clear()
    manager._runtime_next_read.clear()


async def refresh(manager: StrategyConfigManager) -> None:
    """Let a message trigger a read and wait until that read ended."""
    expire(manager)
    await manager.get_runtime_config(STRATEGY)
    await manager._runtime_tasks[STRATEGY]


async def enabled(manager: StrategyConfigManager) -> bool | None:
    config = await manager.get_runtime_config(STRATEGY)
    return config["parameters"]["enabled"] if config else None


def depth_message() -> Mock:
    levels = [[str(100 - i), "1"] for i in range(20)]
    asks = [[str(101 + i), "1"] for i in range(20)]
    data = {"s": "BTCUSDT", "E": 1, "b": levels, "a": asks}
    body = {"stream": "btcusdt@depth20@100ms", "data": data}
    return Mock(data=json.dumps(body).encode(), subject="binance.futures")


def make_consumer(manager: StrategyConfigManager) -> NATSConsumer:
    return NATSConsumer(
        nats_url="nats://test:4222",
        topic="t",
        consumer_name="c",
        consumer_group="g",
        publisher=Mock(publish_signal=AsyncMock()),
        depth_analyzer=DepthAnalyzer(),
        config_manager=manager,
    )


async def run_message(consumer: NATSConsumer) -> int:
    """Send one message to a strategy that always signals; return the signals published."""
    signal = Mock(confidence_score=0.9)
    strategy = Mock(spec=["analyze"], analyze=Mock(return_value=signal))
    with (
        patch.object(consumer, "microstructure_strategies", {STRATEGY: strategy}),
        patch.object(consumer, "market_logic_strategies", {}),
        patch.object(consumer.publisher, "publish_signal", AsyncMock()) as publish,
    ):
        await consumer._process_message(depth_message())
    return publish.await_count


async def test_burst_is_not_dropped_while_data_manager_hangs(
    manager: StrategyConfigManager, dm: DataManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "NATS_CONSUMER_QUEUE_SIZE", 50)
    consumer = make_consumer(manager)
    await manager.log_resolved_configs()  # what the service does before consuming
    expire(manager)
    dm.answering.clear()
    before = dm.reads

    workers = [
        asyncio.create_task(consumer._message_worker())
        for _ in range(constants.NATS_CONSUMER_WORKERS)
    ]
    try:
        for _ in range(10):
            for _ in range(40):
                await consumer._enqueue_message(depth_message())
            # Each burst fits in the queue, so speed does not matter. The queue only
            # stays full when workers wait for data-manager, which never answers here.
            await asyncio.wait_for(consumer._message_queue.join(), timeout=60)
        assert dm.reads > before  # the reads did hang
        assert consumer.dropped_count == 0
        assert consumer.message_count == 400
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


@pytest.mark.parametrize("problem", ["hanging", "failing", "unreachable"])
async def test_no_signal_before_the_settings_were_read(
    manager: StrategyConfigManager,
    dm: DataManager,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    monkeypatch.setattr(cm, "RUNTIME_STARTUP_SECONDS", 0.05)
    dm.lifecycle = PAUSED
    if problem == "hanging":
        dm.answering.clear()
    dm.failing = problem == "failing"
    dm.healthy = problem != "unreachable"
    consumer = make_consumer(manager)

    await manager.log_resolved_configs()  # start-up goes on without settings
    assert await run_message(consumer) == 0
    assert await enabled(manager) is None

    # Once the settings can be read, they decide.
    dm.lifecycle, dm.failing, dm.healthy = None, False, True
    dm.answering.set()
    await asyncio.gather(*manager._runtime_tasks.values())
    with patch.object(manager.mongodb_client, "_next_connect_at", 0.0):
        await refresh(manager)
    assert await run_message(consumer) == 1


async def test_lookup_error_does_not_run_the_strategy(
    manager: StrategyConfigManager,
) -> None:
    consumer = make_consumer(manager)
    with patch.object(manager, "get_runtime_config", AsyncMock(side_effect=KeyError)):
        assert await run_message(consumer) == 0


@pytest.mark.parametrize("stored", ["lifecycle", "settings"])
async def test_failed_refresh_keeps_a_disabled_strategy_disabled(
    manager: StrategyConfigManager, dm: DataManager, stored: str
) -> None:
    if stored == "lifecycle":
        dm.lifecycle = PAUSED
    else:
        dm.settings = {"strategy_id": STRATEGY, "parameters": {"enabled": False}}
    consumer = make_consumer(manager)
    await refresh(manager)
    known = await manager.get_runtime_config(STRATEGY)
    assert await run_message(consumer) == 0

    dm.failing = True
    for _ in range(3):
        await refresh(manager)
        assert await manager.get_runtime_config(STRATEGY) == known
        assert await run_message(consumer) == 0


async def test_failed_refresh_keeps_an_enabled_strategy_and_its_values(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    dm.settings = {"strategy_id": STRATEGY, "parameters": {"lookback_ticks": 77}}
    await refresh(manager)
    dm.failing = True
    await refresh(manager)
    config = await manager.get_runtime_config(STRATEGY)
    assert config and config["parameters"]["lookback_ticks"] == 77
    assert await run_message(make_consumer(manager)) == 1


@pytest.mark.parametrize("problem", ["hanging", "failing"])
async def test_settings_older_than_the_limit_block_the_strategy(
    manager: StrategyConfigManager, dm: DataManager, problem: str
) -> None:
    clock = Clock()
    consumer = make_consumer(manager)
    metrics = cm.initialize_metrics()

    async def message_after(seconds: float) -> int:
        clock.now += seconds
        sent = await run_message(consumer)
        if problem == "failing":
            await manager._runtime_tasks[STRATEGY]
        return sent

    with (
        patch.object(cm.time, "monotonic", clock.monotonic),
        patch.object(metrics, "strategy_blocked_total") as blocked,
        patch.object(cm.logger, "error") as log,
    ):
        await refresh(manager)
        blocked.reset_mock()  # the first read was still running
        log.reset_mock()
        manager._runtime_next_blocked_log.clear()
        dm.failing = problem == "failing"
        if problem == "hanging":
            dm.answering.clear()
        assert await message_after(900) == 1
        blocked.add.assert_not_called()

        assert await message_after(1) == 0
        assert await message_after(1) == 0
        assert [call.args for call in blocked.add.call_args_list] == [(1,), (1,)]
        assert blocked.add.call_args.kwargs == {"attributes": {"strategy": STRATEGY}}
        logged = [c.args for c in log.call_args_list if "blocked" in c.args[0]]
        assert [args[1:] for args in logged] == [
            (STRATEGY, "its settings are 901 s old")
        ]

        # A successful read unblocks it.
        dm.failing = False
        dm.answering.set()
        await manager._runtime_tasks[STRATEGY]
        await refresh(manager)
        assert await message_after(0) == 1


async def test_blocked_series_exist_from_the_start(
    manager: StrategyConfigManager,
) -> None:
    with patch.object(cm.initialize_metrics(), "strategy_blocked_total") as blocked:
        await manager.log_resolved_configs()
    assert {c.kwargs["attributes"]["strategy"] for c in blocked.add.call_args_list} == (
        set(STRATEGY_DEFAULTS)
    )
    assert {c.args for c in blocked.add.call_args_list} == {(0,)}


async def test_a_slow_read_counts_as_old_from_its_start(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    clock = Clock()
    with patch.object(cm.time, "monotonic", clock.monotonic):
        dm.answering.clear()
        await manager.get_runtime_config(STRATEGY)
        async with asyncio.timeout(30):
            while not dm.reads:
                await asyncio.sleep(0)
        clock.now += 901
        dm.answering.set()
        await manager._runtime_tasks[STRATEGY]
        assert await manager.get_runtime_config(STRATEGY) is None


async def test_settings_are_read_again_after_a_minute_and_failures_sooner(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    clock = Clock()

    async def reads_after(seconds: float) -> int:
        clock.now += seconds
        before = dm.reads
        await manager.get_runtime_config(STRATEGY)
        await manager._runtime_tasks[STRATEGY]
        return dm.reads - before

    with patch.object(cm.time, "monotonic", clock.monotonic):
        assert await reads_after(0) == 2  # lifecycle and settings
        assert await reads_after(59) == 0
        dm.failing = True
        assert await reads_after(1) == 1
        assert await reads_after(4) == 0
        dm.failing = False
        assert await reads_after(1) == 2


async def test_failures_are_logged_once_a_minute_with_the_age(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    clock = Clock()
    with (
        patch.object(cm.time, "monotonic", clock.monotonic),
        patch.object(cm.logger, "error") as log,
    ):
        await refresh(manager)
        log.reset_mock()
        dm.failing = True
        for _ in range(13):
            clock.now += 5
            await refresh(manager)
    assert [call.args[2] for call in log.call_args_list] == [5.0, 65.0]


async def test_only_one_refresh_runs_per_strategy(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    await refresh(manager)
    expire(manager)
    dm.answering.clear()
    before = dm.reads
    for _ in range(20):
        await manager.get_runtime_config(STRATEGY)
        await asyncio.sleep(0)
    assert dm.reads == before + 1
    dm.answering.set()


async def test_pause_applies_at_once_even_when_reads_hang(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    await refresh(manager)
    ok, _, _ = await manager.set_lifecycle_state(STRATEGY, "paused", "tester")
    assert ok
    dm.answering.clear()
    assert await enabled(manager) is False


async def test_a_read_started_before_a_pause_does_not_undo_it(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    await refresh(manager)
    assert await manager.get_lifecycle_state(STRATEGY) is None  # cached for the pause
    manager._runtime_next_read.clear()
    dm.answering.clear()
    before = dm.reads
    await manager.get_runtime_config(STRATEGY)
    async with asyncio.timeout(30):
        while dm.reads == before:  # the read has seen "running"
            await asyncio.sleep(0)
    ok, _, _ = await manager.set_lifecycle_state(STRATEGY, "paused", "tester")
    assert ok
    dm.answering.set()
    await manager._runtime_tasks[STRATEGY]
    assert await enabled(manager) is False


async def test_stored_settings_with_dates_can_be_read(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    """Data-manager sends dates as text; that raised, so the settings had no effect."""
    date = "2026-12-01T00:00:00+00:00"
    dm.settings = {
        "strategy_id": STRATEGY,
        "parameters": {"enabled": False},
        "created_at": date,
        "updated_at": date,
    }
    await refresh(manager)
    config = await manager.get_runtime_config(STRATEGY)
    assert config and config["parameters"]["enabled"] is False
    assert config["updated_at"] == date
    assert (await manager.get_config(STRATEGY))["created_at"] == date


async def test_a_pause_does_not_change_the_shared_defaults(
    manager: StrategyConfigManager, dm: DataManager
) -> None:
    dm.lifecycle = PAUSED
    await refresh(manager)
    assert (await manager.get_config(STRATEGY))["parameters"]["enabled"] is False
    assert STRATEGY_DEFAULTS[STRATEGY]["enabled"] is True


Drop = Callable[[NATSConsumer], Awaitable[None]]


async def drop_when_the_queue_is_full(consumer: NATSConsumer) -> None:
    with patch.object(consumer, "_message_queue", asyncio.Queue(maxsize=1)):
        await consumer._enqueue_message(Mock())
        await consumer._enqueue_message(Mock())


async def drop_in_the_nats_client(consumer: NATSConsumer) -> None:
    error = SlowConsumerError(subject="s", reply="", sid=1, sub=Mock())
    await consumer._on_nats_error(error)


@pytest.mark.parametrize("drop", [drop_when_the_queue_is_full, drop_in_the_nats_client])
async def test_a_drop_is_counted_once_and_only_as_dropped(
    manager: StrategyConfigManager, drop: Drop
) -> None:
    consumer = make_consumer(manager)
    metrics = RealtimeStrategyMetrics()
    with (
        patch.object(consumer, "metrics", metrics),
        patch.object(metrics, "messages_total") as counter,
    ):
        await drop(consumer)
    counter.add.assert_called_once_with(
        1, attributes={"stream": "unknown", "outcome": "dropped"}
    )
    assert consumer.dropped_count == 1
