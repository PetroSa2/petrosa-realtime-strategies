"""Failures must not be reported as success (#302)."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from strategies.core.consumer import NATSConsumer, SignalPublishError
from strategies.models.signals import (
    Signal,
    SignalAction,
    SignalConfidence,
    SignalType,
)
from strategies.services.config_manager import StrategyConfigManager
from strategies.services.data_manager_client import DataManagerClient
from strategies.utils.metrics import MetricsContext


def _signal(name: str = "s") -> Any:
    return Signal(  # type: ignore[call-arg]
        symbol="BTCUSDT",
        signal_type=SignalType.BUY,
        signal_action=SignalAction.OPEN_LONG,
        confidence=SignalConfidence.HIGH,  # type: ignore[arg-type]
        confidence_score=0.85,
        price=50000.0,
        strategy_name=name,
        signal_id=f"id-{name}",
    )


# --- rollback response check -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,expected",
    [
        ({"success": True}, True),
        ({"success": False}, False),
        ({}, False),
        (None, False),
        ({"success": "true"}, False),
    ],
)
async def test_rollback_requires_explicit_success(body: Any, expected: bool) -> None:
    client = object.__new__(DataManagerClient)
    client._logger = Mock()
    client._client = Mock(post=AsyncMock(return_value=body))
    assert await client.rollback_strategy_config("s1", "me", None, 1, "why") is expected


@pytest.mark.asyncio
async def test_rollback_exception_is_false() -> None:
    client = object.__new__(DataManagerClient)
    client._logger = Mock()
    client._client = Mock(post=AsyncMock(side_effect=RuntimeError("500")))
    assert await client.rollback_strategy_config("s1", "me", None, 1, "why") is False


# --- publish failures --------------------------------------------------------


@pytest.fixture
def consumer() -> Any:
    publisher = Mock()
    publisher.publish_signal = AsyncMock(side_effect=RuntimeError("nats down"))
    c = NATSConsumer(
        nats_url="nats://test:4222",
        topic="t",
        consumer_name="c",
        consumer_group="g",
        publisher=publisher,
    )
    c.metrics = Mock()
    return c


@pytest.mark.asyncio
async def test_market_logic_publish_failure_is_raised(consumer: Any) -> None:
    with pytest.raises(SignalPublishError):
        await consumer._publish_market_logic_signals([_signal("a"), _signal("b")])
    # every signal was still attempted
    assert consumer.publisher.publish_signal.call_count == 2


@pytest.mark.asyncio
async def test_microstructure_publish_failure_is_raised_and_marked(
    consumer: Any,
) -> None:
    strategy = Mock()
    strategy.analyze = Mock(return_value=_signal())
    consumer.microstructure_strategies = {"spread_liquidity": strategy}
    with (
        patch.object(consumer, "_apply_dynamic_config", AsyncMock(return_value=True)),
        pytest.raises(SignalPublishError),
    ):
        await consumer._process_microstructure_strategies("BTCUSDT", [], [])
    assert consumer.metrics.record_strategy_execution.call_args.args == (
        "spread_liquidity",
        "failure",
        "BTCUSDT",
    )


@pytest.mark.asyncio
async def test_publish_failure_reaches_message_error_counter(
    consumer: Any,
) -> None:
    market_data = Mock(is_depth=False, is_trade=True)
    with (
        patch.object(
            consumer,
            "_process_market_logic_strategies",
            AsyncMock(side_effect=SignalPublishError("x")),
        ),
        patch.object(consumer, "_process_trade_data", AsyncMock()),
        pytest.raises(SignalPublishError),
    ):
        await consumer._process_market_data(market_data)


def test_metrics_context_failure_flag_beats_no_signal() -> None:
    metrics = Mock()
    with MetricsContext("s", "BTCUSDT", metrics) as ctx:
        ctx.record_failure()
    metrics.record_strategy_execution.assert_called_with("s", "failure", "BTCUSDT")


# --- lifecycle expiry --------------------------------------------------------


@pytest.mark.asyncio
async def test_expired_pause_not_reported_running_when_persist_fails() -> None:
    mongo = AsyncMock()
    mongo.is_connected = True
    pause = {
        "state": "paused",
        "reason": "CIO_PAUSE: x",
        "changed_at": datetime(2020, 1, 1, tzinfo=UTC),
        "expires_at": datetime(2020, 1, 1, 0, 30, tzinfo=UTC),
    }
    mongo.get_lifecycle_state.return_value = dict(pause)
    mongo.upsert_lifecycle_state.return_value = None
    manager = StrategyConfigManager(mongo)
    result = await manager._resume_expired_lifecycle("iceberg_detector", dict(pause))
    assert result["state"] == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [None, RuntimeError("read failed")])
async def test_expired_pause_kept_when_refresh_read_is_ambiguous(read: Any) -> None:
    mongo = AsyncMock()
    mongo.is_connected = True
    pause = {
        "state": "paused",
        "changed_at": datetime(2020, 1, 1, tzinfo=UTC),
        "expires_at": datetime(2020, 1, 1, 0, 30, tzinfo=UTC),
    }
    if isinstance(read, Exception):
        mongo.get_lifecycle_state.side_effect = read
    else:
        mongo.get_lifecycle_state.return_value = read
    manager = StrategyConfigManager(mongo)
    result = await manager._resume_expired_lifecycle("iceberg_detector", dict(pause))
    assert result["state"] == "paused"
    mongo.upsert_lifecycle_state.assert_not_called()
