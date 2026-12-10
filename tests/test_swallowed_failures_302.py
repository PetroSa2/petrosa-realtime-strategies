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


# --- audit failures ----------------------------------------------------------


def _manager(existing: Any, audit: Any) -> Any:
    mongo = AsyncMock()
    mongo.is_connected = True
    mongo.get_global_config.return_value = existing
    mongo.upsert_global_config.return_value = "id"
    mongo.create_audit_record.return_value = audit
    return StrategyConfigManager(mongodb_client=mongo, cache_ttl_seconds=60), mongo


@pytest.mark.asyncio
async def test_set_config_create_audit_failure_reverts_conditionally() -> None:
    manager, mongo = _manager(None, None)
    mongo.revert_config.return_value = True
    ok, cfg, errors = await manager.set_config(
        "iceberg_detector", {"enabled": True}, "me"
    )
    assert (ok, cfg) == (False, None)
    assert errors
    mongo.revert_config.assert_awaited_once_with("iceberg_detector", None, 1, None)


@pytest.mark.asyncio
async def test_set_config_update_audit_failure_restores_previous_version() -> None:
    existing = {
        "version": 2,
        "parameters": {"enabled": False},
        "metadata": {"reason": "old"},
        "created_at": datetime.now(UTC),
    }
    manager, mongo = _manager(existing, None)
    mongo.revert_config.return_value = True
    ok, _, errors = await manager.set_config(
        "iceberg_detector", {"enabled": True}, "me"
    )
    assert ok is False
    assert errors
    assert mongo.revert_config.await_args.args == (
        "iceberg_detector",
        None,
        3,
        existing,
    )


@pytest.mark.asyncio
async def test_concurrent_write_is_not_overwritten_and_flagged(caplog: Any) -> None:
    manager, mongo = _manager(None, None)
    mongo.revert_config.return_value = False  # version no longer matches
    manager._cache[manager._make_cache_key("iceberg_detector", None)] = "stale"
    ok, _, _ = await manager.set_config("iceberg_detector", {"enabled": True}, "me")
    assert ok is False
    assert "CONFIG_PARTIAL_WRITE" in caplog.text
    assert manager._make_cache_key("iceberg_detector", None) not in manager._cache


@pytest.mark.asyncio
async def test_revert_exception_is_partial_write(caplog: Any) -> None:
    manager, mongo = _manager(None, None)
    mongo.revert_config.side_effect = RuntimeError("boom")
    ok, _, _ = await manager.set_config("iceberg_detector", {"enabled": True}, "me")
    assert ok is False
    assert "CONFIG_COMPENSATION_ERROR" in caplog.text


@pytest.mark.asyncio
async def test_delete_config_audit_failure_restores_and_fails() -> None:
    existing = {"version": 1, "parameters": {"enabled": True}, "metadata": {}}
    manager, mongo = _manager(existing, None)
    mongo.restore_deleted_config.return_value = True
    ok, errors = await manager.delete_config("iceberg_detector", "me")
    assert ok is False
    assert errors
    mongo.restore_deleted_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_store_client_is_partial_write(caplog: Any) -> None:
    manager, _ = _manager(None, None)
    manager.mongodb_client = None
    await manager._compensate_config("s", None, None, 1)
    assert "CONFIG_PARTIAL_WRITE" in caplog.text


# --- conditional revert at the client ---------------------------------------


def _dm(update: Any = None, delete: Any = None, existing: Any = None) -> Any:
    client = object.__new__(DataManagerClient)
    client._logger = Mock()
    client._client = Mock(
        update=AsyncMock(return_value=update or {}),
        delete=AsyncMock(return_value=delete or {}),
        insert=AsyncMock(return_value={}),
        query=AsyncMock(return_value={"data": [existing] if existing else []}),
    )
    return client


@pytest.mark.asyncio
async def test_revert_update_filters_on_written_version() -> None:
    c = _dm(update={"updated_count": 1})
    prev = {"_id": "x", "version": 2, "parameters": {"a": 1}}
    assert await c.revert_config("s1", "BTCUSDT", 3, prev) is True
    kw = c._client.update.await_args.kwargs
    assert kw["filter"] == {"strategy_id": "s1", "symbol": "BTCUSDT", "version": 3}
    assert kw["upsert"] is False
    assert "_id" not in kw["data"]


@pytest.mark.asyncio
async def test_revert_update_no_match_is_false() -> None:
    c = _dm(update={"updated_count": 0})
    assert await c.revert_config("s1", None, 3, {"version": 2}) is False


@pytest.mark.asyncio
async def test_revert_delete_filters_on_written_version() -> None:
    c = _dm(delete={"deleted_count": 1})
    assert await c.revert_config("s1", None, 1, None) is True
    kw = c._client.delete.await_args.kwargs
    assert kw["filter"] == {"strategy_id": "s1", "version": 1}
    assert kw["collection"] == "strategy_configs_global"


@pytest.mark.asyncio
async def test_revert_exception_is_false() -> None:
    c = _dm()
    c._client.delete = AsyncMock(side_effect=RuntimeError("x"))
    assert await c.revert_config("s1", None, 1, None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", [None, "BTCUSDT"])
async def test_restore_deleted_inserts_when_absent(symbol: Any) -> None:
    c = _dm()
    assert await c.restore_deleted_config("s1", symbol, {"_id": "x", "v": 1}) is True
    assert c._client.insert.await_args.kwargs["data"] == {"v": 1}


@pytest.mark.asyncio
async def test_restore_deleted_keeps_newer_config() -> None:
    c = _dm(existing={"strategy_id": "s1", "version": 5})
    assert await c.restore_deleted_config("s1", None, {"v": 1}) is False
    c._client.insert.assert_not_called()


@pytest.mark.asyncio
async def test_restore_deleted_exception_is_false() -> None:
    c = _dm()
    c._client.insert = AsyncMock(side_effect=RuntimeError("x"))
    assert await c.restore_deleted_config("s1", None, {"v": 1}) is False


@pytest.mark.asyncio
async def test_audit_success_still_succeeds() -> None:
    manager, _ = _manager(None, "audit-1")
    ok, cfg, errors = await manager.set_config(
        "iceberg_detector", {"enabled": True}, "me"
    )
    assert ok is True
    assert cfg is not None
    assert errors == []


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
