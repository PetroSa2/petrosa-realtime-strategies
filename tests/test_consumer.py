"""
Tests for NATSConsumer to improve coverage.

Covers:
- Import fallback (lines 23-26)
- Start/stop exception handling (lines 132-135, 229-234)
- Connection and subscription methods
- Message processing edge cases
- Error handling paths
"""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest

from strategies.core.consumer import NATSConsumer
from strategies.core.publisher import TradeOrderPublisher
from strategies.models.market_data import MarketDataMessage
from strategies.services.depth_analyzer import DepthAnalyzer


@pytest.fixture
def mock_publisher():
    """Create a mock publisher."""
    publisher = Mock(spec=TradeOrderPublisher)
    publisher.publish_signal = AsyncMock()
    publisher.publish_order = AsyncMock()
    return publisher


@pytest.fixture
def consumer(mock_publisher):
    """Create a NATSConsumer instance."""
    return NATSConsumer(
        nats_url="nats://test:4222",
        topic="test.topic",
        consumer_name="test-consumer",
        consumer_group="test-group",
        publisher=mock_publisher,
    )


def test_consumer_import_fallback():
    """Test import fallback for petrosa_otel - covers lines 23-26."""
    # Test that consumer can be imported even without petrosa_otel
    # The fallback function should be defined
    from strategies.core.consumer import extract_trace_context

    # When petrosa_otel is not available, fallback returns None (line 26)
    # When it is available, it might return the data dict
    result = extract_trace_context({})
    # Either None (fallback) or dict (if petrosa_otel installed)
    assert result is None or isinstance(result, dict)


def test_consumer_initialization(consumer):
    """Test NATSConsumer initialization."""
    assert consumer.nats_url == "nats://test:4222"
    assert consumer.topic == "test.topic"
    assert consumer.consumer_name == "test-consumer"
    assert consumer.consumer_group == "test-group"
    assert consumer.nats_client is None
    assert consumer.subscription is None
    assert consumer.is_running is False
    assert consumer.message_count == 0
    assert consumer.error_count == 0


@pytest.mark.asyncio
async def test_consumer_start_exception_handling(consumer):
    """Test start() exception handling - covers lines 132-135, 194-196."""

    # Mock _connect_to_nats to raise exception
    async def mock_connect():
        raise Exception("Connection failed")

    consumer._connect_to_nats = mock_connect

    with pytest.raises(Exception):
        await consumer.start()


@pytest.mark.asyncio
async def test_consumer_stop_exception_handling(consumer):
    """Test stop() exception handling when closing NATS - covers lines 229-234."""
    consumer.is_running = True
    consumer.nats_client = AsyncMock()
    consumer.nats_client.is_connected = True
    consumer.nats_client.close = AsyncMock(side_effect=Exception("Close failed"))
    consumer.subscription = AsyncMock()
    consumer.subscription.drain = AsyncMock()

    # Should handle exception gracefully
    await consumer.stop()
    assert consumer.is_running is False


@pytest.mark.asyncio
async def test_consumer_connect_to_nats(consumer):
    """Test _connect_to_nats method."""
    mock_nats = AsyncMock()
    mock_nats.is_connected = True
    mock_nats.connect = AsyncMock()

    with patch("strategies.core.consumer.nats.NATS", return_value=mock_nats):
        await consumer._connect_to_nats()
        assert consumer.nats_client == mock_nats


@pytest.mark.asyncio
async def test_consumer_connect_to_nats_unlimited_reconnect_with_callbacks(consumer):
    """AC1/AC2: connect() must request unlimited reconnects, a jittered
    reconnect handler, and register all four lifecycle callbacks."""
    mock_nats = AsyncMock()
    mock_nats.is_connected = True
    mock_nats.connect = AsyncMock()

    with patch("strategies.core.consumer.nats.NATS", return_value=mock_nats):
        await consumer._connect_to_nats()

    _, kwargs = mock_nats.connect.call_args
    assert kwargs["max_reconnect_attempts"] == -1
    assert callable(kwargs["reconnect_to_server_handler"])
    assert kwargs["error_cb"] == consumer._on_nats_error
    assert kwargs["disconnected_cb"] == consumer._on_nats_disconnected
    assert kwargs["reconnected_cb"] == consumer._on_nats_reconnected
    assert kwargs["closed_cb"] == consumer._on_nats_closed


@pytest.mark.asyncio
async def test_consumer_on_nats_disconnected_logs_and_records_error(consumer):
    """AC3/AC5: disconnected_cb fires -> structured log + error counter increments."""
    with patch.object(consumer.metrics, "record_error") as mock_record_error:
        await consumer._on_nats_disconnected()

    mock_record_error.assert_called_once_with("nats_disconnected")


@pytest.mark.asyncio
async def test_consumer_on_nats_error_records_error(consumer):
    """AC3: error_cb records realtime.errors.total with error_type=nats_error."""
    with patch.object(consumer.metrics, "record_error") as mock_record_error:
        await consumer._on_nats_error(Exception("boom"))

    mock_record_error.assert_called_once_with("nats_error")


@pytest.mark.asyncio
async def test_consumer_on_nats_reconnected_records_error(consumer):
    """AC3: reconnected_cb records realtime.errors.total with error_type=nats_reconnected."""
    with patch.object(consumer.metrics, "record_error") as mock_record_error:
        await consumer._on_nats_reconnected()

    mock_record_error.assert_called_once_with("nats_reconnected")


@pytest.mark.asyncio
async def test_consumer_on_nats_closed_records_error(consumer):
    """AC3: closed_cb records realtime.errors.total with error_type=nats_closed."""
    with patch.object(consumer.metrics, "record_error") as mock_record_error:
        await consumer._on_nats_closed()

    mock_record_error.assert_called_once_with("nats_closed")


@pytest.mark.asyncio
async def test_consumer_recovers_after_terminal_nats_close(consumer):
    """A terminal client close restores the connection and subscription."""
    consumer.is_running = True
    consumer._connect_to_nats = AsyncMock()
    consumer._subscribe_to_topic = AsyncMock()

    with patch("strategies.core.consumer.jittered_reconnect_delay", return_value=0):
        await consumer._on_nats_closed()
        await asyncio.wait_for(consumer._nats_recovery_task, timeout=1)

    consumer._connect_to_nats.assert_awaited_once()
    consumer._subscribe_to_topic.assert_awaited_once()


def test_consumer_nats_connected_property_reflects_client_state(consumer):
    """AC4/AC5: nats_connected is synchronously readable and flips with the
    underlying client's is_connected state -- no client, then connected, then
    disconnected (simulating the outage -> reconnect lifecycle)."""
    assert consumer.nats_connected is False

    consumer.nats_client = Mock()
    consumer.nats_client.is_connected = True
    assert consumer.nats_connected is True

    consumer.nats_client.is_connected = False
    assert consumer.nats_connected is False


@pytest.mark.asyncio
async def test_consumer_subscribe_to_topic(consumer):
    """Test _subscribe_to_topic method."""
    consumer.nats_client = AsyncMock()
    consumer.nats_client.subscribe = AsyncMock(return_value=AsyncMock())
    consumer.logger = Mock()

    await consumer._subscribe_to_topic()
    assert consumer.subscription is not None
    consumer.logger.warning.assert_called_once()
    warning_kwargs = consumer.logger.warning.call_args.kwargs
    assert warning_kwargs["event_type"] == "nats_subscription_active"
    assert warning_kwargs["topic"] == "test.topic"


@pytest.mark.asyncio
async def test_consumer_message_handler_error(consumer):
    """Test _message_handler error handling."""
    mock_msg = Mock()
    mock_msg.data = b"invalid json"

    # Should handle errors gracefully
    await consumer._message_handler(mock_msg)
    assert consumer.error_count > 0


@pytest.mark.asyncio
async def test_consumer_message_handler_yields_to_event_loop(consumer):
    """A callback yield prevents CPU-bound message work from starving probes."""
    consumer._process_message = AsyncMock()
    resumed = asyncio.Event()

    async def mark_resumed():
        resumed.set()

    asyncio.create_task(mark_resumed())
    await consumer._message_handler(Mock())

    assert resumed.is_set()


@pytest.mark.asyncio
async def test_enqueue_message_does_not_block_when_queue_is_full(consumer):
    consumer._message_queue = asyncio.Queue(maxsize=1)
    consumer.metrics.record_dropped = Mock()

    await consumer._enqueue_message(Mock())
    await consumer._enqueue_message(Mock())

    assert consumer._message_queue.qsize() == 1
    assert consumer.error_count == 1
    consumer.metrics.record_dropped.assert_called_once_with()


@pytest.mark.asyncio
async def test_enqueue_message_rate_limits_queue_full_warnings(consumer):
    consumer._message_queue = asyncio.Queue(maxsize=1)
    consumer.metrics.record_dropped = Mock()
    consumer.logger = Mock()

    await consumer._enqueue_message(Mock())
    await consumer._enqueue_message(Mock())
    await consumer._enqueue_message(Mock())

    assert consumer.error_count == 2
    assert consumer.logger.warning.call_count == 1
    assert consumer.metrics.record_dropped.call_count == 2


@pytest.mark.asyncio
async def test_message_worker_processes_and_marks_message_done(consumer):
    message = Mock()
    consumer._message_queue.put_nowait(message)
    consumer._message_handler = AsyncMock()
    worker = asyncio.create_task(consumer._message_worker())

    await asyncio.wait_for(consumer._message_queue.join(), timeout=1)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    consumer._message_handler.assert_awaited_once_with(message)


@pytest.mark.asyncio
async def test_consumer_process_message_invalid_data(consumer):
    """Test _process_message with invalid data."""
    invalid_data = b"not json"

    # Should handle gracefully
    await consumer._process_message(invalid_data)
    assert consumer.error_count > 0


@pytest.mark.asyncio
async def test_consumer_process_market_data_unknown_type(consumer):
    """Test _process_market_data with unknown stream type - covers line 584."""
    # Create a mock MarketDataMessage where is_depth, is_trade, is_ticker all return False
    # This simulates an unknown stream type
    from unittest.mock import PropertyMock

    from strategies.models.market_data import DepthLevel, DepthUpdate

    depth_data = DepthUpdate(
        symbol="BTCUSDT",
        event_time=int(datetime.now(UTC).timestamp() * 1000),
        first_update_id=1,
        final_update_id=1,
        bids=[DepthLevel(price="50000.0", quantity="1.0")],
        asks=[DepthLevel(price="50001.0", quantity="1.0")],
    )

    market_data = MarketDataMessage(
        stream="btcusdt@unknown",
        data=depth_data,
        timestamp=datetime.now(UTC),
    )

    # Mock the properties to return False for all types using PropertyMock
    with (
        patch.object(
            MarketDataMessage, "is_depth", new_callable=PropertyMock, return_value=False
        ),
        patch.object(
            MarketDataMessage, "is_trade", new_callable=PropertyMock, return_value=False
        ),
        patch.object(
            MarketDataMessage,
            "is_ticker",
            new_callable=PropertyMock,
            return_value=False,
        ),
    ):
        # Create new instance with mocked properties
        market_data_mock = MarketDataMessage(
            stream="btcusdt@unknown",
            data=depth_data,
            timestamp=datetime.now(UTC),
        )
        await consumer._process_market_data(market_data_mock)
        # Should log warning for unknown stream type (line 584)


@pytest.mark.asyncio
async def test_consumer_process_market_data_exception(consumer):
    """Test _process_market_data exception handling - covers lines 591-592."""
    # Create market data that will cause exception
    from strategies.models.market_data import DepthLevel, DepthUpdate

    depth_data = DepthUpdate(
        symbol="BTCUSDT",
        event_time=int(datetime.now(UTC).timestamp() * 1000),
        first_update_id=1,
        final_update_id=1,
        bids=[DepthLevel(price="50000.0", quantity="1.0")],
        asks=[DepthLevel(price="50001.0", quantity="1.0")],
    )

    market_data = MarketDataMessage(
        stream="btcusdt@depth@20ms",
        data=depth_data,
        timestamp=datetime.now(UTC),
    )

    # Mock _process_depth_data to raise exception
    async def mock_process_depth(data):
        raise Exception("Processing error")

    consumer._process_depth_data = mock_process_depth

    await consumer._process_market_data(market_data)
    # Should handle exception gracefully


@pytest.mark.asyncio
async def test_consumer_process_depth_data_error(consumer):
    """Test _process_depth_data error handling - covers lines 626-627."""
    from strategies.models.market_data import DepthLevel, DepthUpdate

    depth_data = DepthUpdate(
        symbol="BTCUSDT",
        event_time=int(datetime.now(UTC).timestamp() * 1000),
        first_update_id=1,
        final_update_id=1,
        bids=[DepthLevel(price="50000.0", quantity="1.0")],
        asks=[DepthLevel(price="50001.0", quantity="1.0")],
    )

    market_data = MarketDataMessage(
        stream="btcusdt@depth@20ms",
        data=depth_data,
        timestamp=datetime.now(UTC),
    )

    # Mock depth_analyzer to raise exception
    consumer.depth_analyzer = Mock()
    consumer.depth_analyzer.analyze = Mock(side_effect=Exception("Analyzer error"))

    await consumer._process_depth_data(market_data)
    # Should handle error gracefully


@pytest.mark.asyncio
async def test_consumer_process_microstructure_strategies_error(consumer):
    """Test _process_microstructure_strategies error handling - covers lines 665-667."""
    # Mock microstructure strategies
    consumer.microstructure_strategies = {"test_strategy": Mock()}
    consumer.microstructure_strategies["test_strategy"].analyze = Mock(
        side_effect=Exception("Strategy error")
    )

    await consumer._process_microstructure_strategies(
        "BTCUSDT", [(50000.0, 1.0)], [(50001.0, 1.0)]
    )
    # Should handle error gracefully


@pytest.mark.asyncio
async def test_consumer_microstructure_strategies_apply_dynamic_config(consumer):
    """Per #192: microstructure strategies must be re-applied live config on each
    processing call, exactly like market_logic strategies were wired in #197.
    Previously spread_liquidity/iceberg_detector were never passed through
    _apply_dynamic_config, so /api/v1/strategies/** writes had zero effect on them.
    """
    strategy = Mock()
    strategy.analyze = Mock(return_value=None)
    strategy.spread_threshold_bps = 10.0
    consumer.microstructure_strategies = {"spread_liquidity": strategy}

    consumer.config_manager = AsyncMock()
    consumer.config_manager.get_runtime_config = AsyncMock(
        return_value={"parameters": {"spread_threshold_bps": 25.0}}
    )

    await consumer._process_microstructure_strategies(
        "BTCUSDT", [(50000.0, 1.0)], [(50001.0, 1.0)]
    )

    consumer.config_manager.get_runtime_config.assert_awaited_once_with(
        "spread_liquidity"
    )
    assert strategy.spread_threshold_bps == 25.0
    strategy.analyze.assert_called_once()


@pytest.mark.asyncio
async def test_consumer_microstructure_strategies_no_config_manager_noop(consumer):
    """When no config_manager is wired (e.g. Mongo unavailable at startup), dynamic
    config application must be a no-op rather than raising."""
    strategy = Mock()
    strategy.analyze = Mock(return_value=None)
    consumer.microstructure_strategies = {"iceberg_detector": strategy}
    consumer.config_manager = None

    await consumer._process_microstructure_strategies(
        "BTCUSDT", [(50000.0, 1.0)], [(50001.0, 1.0)]
    )

    strategy.analyze.assert_called_once()


@pytest.mark.asyncio
async def test_consumer_get_metrics(consumer):
    """Test get_metrics method."""
    consumer.message_count = 10
    consumer.error_count = 2
    for value in (0.1, 0.2, 0.3):
        consumer.processing_times.add(value)

    metrics = consumer.get_metrics()
    assert "message_count" in metrics
    assert "error_count" in metrics
    assert metrics["message_count"] == 10


@pytest.mark.asyncio
async def test_consumer_get_health_status(consumer):
    """Test get_health_status method."""
    consumer.is_running = True
    consumer.nats_client = AsyncMock()
    consumer.nats_client.is_connected = True
    consumer.subscription = AsyncMock()  # Required for health check
    consumer.error_count = 5

    status = consumer.get_health_status()
    assert "healthy" in status
    assert status["healthy"] is True


@pytest.mark.asyncio
async def test_consumer_get_health_status_unhealthy(consumer):
    """Test get_health_status when unhealthy."""
    consumer.is_running = False
    consumer.error_count = 150

    status = consumer.get_health_status()
    assert status["healthy"] is False


@pytest.mark.asyncio
async def test_consumer_transform_depth_data_error(consumer):
    """Test _transform_depth_data error handling - covers lines 516-518."""
    # Invalid data that will cause exception during DepthUpdate creation
    # Use data that causes exception in DepthLevel validation (invalid price/quantity)
    invalid_data = {
        "s": "BTCUSDT",
        "E": int(datetime.now(UTC).timestamp() * 1000),
        "bids": [["invalid_price", "1.0"]],  # Invalid price will fail validation
        "asks": [
            ["50001.0", "invalid_quantity"]
        ],  # Invalid quantity will fail validation
    }

    result = consumer._transform_depth_data(invalid_data)
    # Should return None on error (line 518)
    assert result is None


@pytest.mark.asyncio
async def test_consumer_transform_depth_data_real_binance_keys(consumer):
    """Regression test for #181: live Binance diff-depth payloads use the
    short keys "b"/"a", not "bids"/"asks". Prior to the fix, `bids in data`
    was always False for real payloads, so `bids`/`asks` stayed empty and
    every downstream imbalance/pressure calculation was silently 0.0.
    """
    # Real captured Binance Futures diff-depth WebSocket payload (see issue #181).
    real_payload = {
        "e": "depthUpdate",
        "E": 1787622635217,
        "T": 1787622635151,
        "s": "BTCUSDT",
        "ps": "BTCUSDT",
        "U": 410706805751,
        "u": 410706808244,
        "pu": 410706801858,
        "b": [["79667.70", "368.0138"], ["79667.60", "1.2000"]],
        "a": [["79686.20", "0.0714"], ["79686.30", "2.5000"]],
        "st": 1,
    }

    result = consumer._transform_depth_data(real_payload)

    assert result is not None
    assert len(result.bids) == 2
    assert len(result.asks) == 2
    assert result.bids[0].price == "79667.70"
    assert result.bids[0].quantity == "368.0138"
    assert result.asks[0].price == "79686.20"
    assert result.asks[0].quantity == "0.0714"


@pytest.mark.asyncio
async def test_consumer_transform_depth_data_legacy_bids_asks_fallback(consumer):
    """Defensive fallback: if a differently-shaped message source ever sends
    "bids"/"asks" keys directly, they should still populate correctly.
    """
    legacy_payload = {
        "s": "ETHUSDT",
        "E": int(datetime.now(UTC).timestamp() * 1000),
        "bids": [["2000.0", "1.0"]],
        "asks": [["2001.0", "0.5"]],
    }

    result = consumer._transform_depth_data(legacy_payload)

    assert result is not None
    assert len(result.bids) == 1
    assert len(result.asks) == 1


def test_depth_transform_feeds_nonzero_imbalance_to_analyzer(consumer):
    """Regression test for #181: a non-symmetric real Binance depth payload,
    once transformed by `_transform_depth_data`, must produce a non-empty
    order book that yields non-zero imbalance/net_pressure from
    `DepthAnalyzer.analyze_depth`. Prior to the fix this was always
    imbalance_percent == 0.0 / net_pressure == 0.0 because bids/asks were
    silently empty for every real payload.
    """
    real_payload = {
        "e": "depthUpdate",
        "E": 1787622635217,
        "s": "BTCUSDT",
        "U": 410706805751,
        "u": 410706808244,
        # Deliberately non-symmetric book (bid volume >> ask volume).
        "b": [["79667.70", "368.0138"], ["79667.60", "10.0"]],
        "a": [["79686.20", "0.0714"], ["79686.30", "0.05"]],
    }

    depth_update = consumer._transform_depth_data(real_payload)
    assert depth_update is not None

    bids = [(float(b.price), float(b.quantity)) for b in depth_update.bids]
    asks = [(float(a.price), float(a.quantity)) for a in depth_update.asks]

    analyzer = DepthAnalyzer()
    metrics = analyzer.analyze_depth("BTCUSDT", bids, asks)

    assert metrics.imbalance_percent != 0.0
    assert metrics.net_pressure != 0.0


@pytest.mark.asyncio
async def test_consumer_transform_depth_data_drops_zero_quantity_levels(consumer):
    """Regression test for #188 AC3: a quantity of "0" means "delete this
    level" on a diff-depth stream. Such levels must never reach
    OrderBookTracker (which would count the delete-then-restore sequence as
    an iceberg refill) -- so they must be filtered at the transform layer.
    """
    payload = {
        "s": "BTCUSDT",
        "E": int(datetime.now(UTC).timestamp() * 1000),
        "b": [["50000.0", "0"], ["49999.0", "1.0"]],
        "a": [["50001.0", "0.0"], ["50002.0", "2.0"]],
    }

    result = consumer._transform_depth_data(payload)

    assert result is not None
    assert len(result.bids) == 1
    assert result.bids[0].price == "49999.0"
    assert len(result.asks) == 1
    assert result.asks[0].price == "50002.0"


def test_validate_depth_snapshot_clean_book_has_no_violations(consumer):
    """A well-formed, sorted, non-crossed book reports no violations."""
    bids = [(100.0, 1.0), (99.5, 2.0), (99.0, 1.0)]
    asks = [(100.5, 1.0), (101.0, 2.0), (101.5, 1.0)]

    assert consumer._validate_depth_snapshot(bids, asks) == []


def test_validate_depth_snapshot_flags_zero_quantity(consumer):
    """Defense-in-depth: even if a zero-quantity level slipped through, the
    validator flags it explicitly (per #188 AC2/AC5)."""
    bids = [(100.0, 0.0)]
    asks = [(100.5, 1.0)]

    violations = consumer._validate_depth_snapshot(bids, asks)

    assert "zero_or_negative_bid_quantity" in violations


def test_validate_depth_snapshot_flags_unsorted_levels(consumer):
    """Diff-depth deltas carry no sort guarantee -- unsorted levels must be
    detected (per #188 AC1/AC2)."""
    bids = [(99.0, 1.0), (100.0, 1.0)]  # ascending -- wrong for bids
    asks = [(101.5, 1.0), (100.5, 1.0)]  # descending -- wrong for asks

    violations = consumer._validate_depth_snapshot(bids, asks)

    assert "bids_not_sorted_descending" in violations
    assert "asks_not_sorted_ascending" in violations


def test_validate_depth_snapshot_flags_crossed_book(consumer):
    """best_ask <= best_bid is never legitimate (per #188 AC4)."""
    bids = [(100.5, 1.0)]
    asks = [(100.0, 1.0)]  # best_ask below best_bid

    violations = consumer._validate_depth_snapshot(bids, asks)

    assert "book_crossed_best_bid_gte_best_ask" in violations


@pytest.mark.asyncio
async def test_process_depth_data_records_malformed_depth_error_on_violation(
    consumer,
):
    """Per #188 AC5: a malformed snapshot increments
    realtime.errors.total{error_type="malformed_depth"} so drift from the
    expected sorted-snapshot contract is observable, not silent."""
    from strategies.models.market_data import DepthLevel, DepthUpdate

    consumer.depth_analyzer = DepthAnalyzer()
    consumer.microstructure_strategies = {}
    consumer.metrics.record_error = Mock()

    depth_update = DepthUpdate(
        symbol="BTCUSDT",
        event_time=1,
        first_update_id=1,
        final_update_id=2,
        bids=[DepthLevel(price="100.0", quantity="1.0")],
        asks=[DepthLevel(price="99.0", quantity="1.0")],  # crossed book
    )
    market_data = MarketDataMessage.model_construct(
        stream="btcusdt@depth20@100ms", data=depth_update, timestamp=datetime.now(UTC)
    )

    await consumer._process_depth_data(market_data)

    consumer.metrics.record_error.assert_any_call("malformed_depth")


@pytest.mark.asyncio
async def test_consumer_transform_trade_data_error(consumer):
    """Test _transform_trade_data error handling - covers lines 537-539."""
    # Invalid data that will cause exception
    invalid_data = {
        "s": "",  # Empty symbol will fail validation
        "p": "invalid_price",  # Invalid price format
    }

    result = consumer._transform_trade_data(invalid_data)
    assert result is None


@pytest.mark.asyncio
async def test_consumer_transform_ticker_data_error(consumer):
    """Test _transform_ticker_data error handling - covers lines 569-571."""
    # Invalid data that will cause exception
    invalid_data = {
        "s": "",  # Empty symbol will fail validation
        "c": "invalid_price",  # Invalid price format
    }

    result = consumer._transform_ticker_data(invalid_data)
    assert result is None


@pytest.mark.asyncio
async def test_consumer_process_trade_data(consumer):
    """Test _process_trade_data method."""
    from strategies.models.market_data import TradeData

    trade_data = TradeData(
        symbol="BTCUSDT",
        trade_id=12345,
        price="50000.0",
        quantity="1.0",
        buyer_order_id=1,
        seller_order_id=2,
        trade_time=int(datetime.now(UTC).timestamp() * 1000),
        is_buyer_maker=False,
        event_time=int(datetime.now(UTC).timestamp() * 1000),
    )

    market_data = MarketDataMessage(
        stream="btcusdt@trade",
        data=trade_data,
        timestamp=datetime.now(UTC),
    )

    await consumer._process_trade_data(market_data)
    # Should process without errors


@pytest.mark.asyncio
async def test_consumer_process_ticker_data(consumer):
    """Test _process_ticker_data method."""
    from strategies.models.market_data import TickerData

    ticker_data = TickerData(
        symbol="BTCUSDT",
        event_time=int(datetime.now(UTC).timestamp() * 1000),
        price_change="100.0",
        price_change_percent="0.2",
        weighted_avg_price="50000.0",
        prev_close_price="49900.0",
        last_price="50000.0",
        last_qty="1.0",
        bid_price="49999.0",
        bid_qty="1.0",
        ask_price="50001.0",
        ask_qty="1.0",
        open_price="49900.0",
        high_price="50100.0",
        low_price="49800.0",
        volume="1000.0",
        quote_volume="50000000.0",
        open_time=int(datetime.now(UTC).timestamp() * 1000),
        close_time=int(datetime.now(UTC).timestamp() * 1000),
        first_id=1,
        last_id=1000,
        count=1000,
    )

    market_data = MarketDataMessage(
        stream="btcusdt@ticker",
        data=ticker_data,
        timestamp=datetime.now(UTC),
    )

    await consumer._process_ticker_data(market_data)
    # Should process without errors


@pytest.mark.asyncio
async def test_consumer_process_market_logic_strategies(consumer):
    """Test _process_market_logic_strategies method."""
    from strategies.models.market_data import DepthLevel, DepthUpdate

    depth_data = DepthUpdate(
        symbol="BTCUSDT",
        event_time=int(datetime.now(UTC).timestamp() * 1000),
        first_update_id=1,
        final_update_id=1,
        bids=[DepthLevel(price="50000.0", quantity="1.0")],
        asks=[DepthLevel(price="50001.0", quantity="1.0")],
    )

    market_data = MarketDataMessage(
        stream="btcusdt@depth@20ms",
        data=depth_data,
        timestamp=datetime.now(UTC),
    )

    await consumer._process_market_logic_strategies(market_data)
    # Should process through market logic strategies


@pytest.mark.asyncio
async def test_consumer_process_market_logic_strategies_exception(consumer):
    """Test _process_market_logic_strategies exception handling - covers lines 732-736."""
    from strategies.models.market_data import DepthLevel, DepthUpdate

    depth_data = DepthUpdate(
        symbol="BTCUSDT",
        event_time=int(datetime.now(UTC).timestamp() * 1000),
        first_update_id=1,
        final_update_id=1,
        bids=[DepthLevel(price="50000.0", quantity="1.0")],
        asks=[DepthLevel(price="50001.0", quantity="1.0")],
    )

    market_data = MarketDataMessage(
        stream="btcusdt@depth@20ms",
        data=depth_data,
        timestamp=datetime.now(UTC),
    )

    # Mock a strategy to raise exception
    if consumer.market_logic_strategies:
        strategy_name = list(consumer.market_logic_strategies.keys())[0]
        original_strategy = consumer.market_logic_strategies[strategy_name]
        consumer.market_logic_strategies[strategy_name] = Mock()
        consumer.market_logic_strategies[strategy_name].process_market_data = AsyncMock(
            side_effect=Exception("Strategy error")
        )

    await consumer._process_market_logic_strategies(market_data)
    # Should handle exception gracefully


@pytest.mark.asyncio
async def test_publish_market_logic_signals_uses_publish_signal(
    consumer, mock_publisher
):
    """Verify _publish_market_logic_signals routes via publish_signal (CIO path), not publish_order."""
    from datetime import UTC, datetime

    from strategies.models.signals import (
        Signal,
        SignalAction,
        SignalConfidence,
        SignalType,
    )

    signal = Signal(
        symbol="BTCUSDT",
        signal_type=SignalType.BUY,
        signal_action=SignalAction.OPEN_LONG,
        confidence=SignalConfidence.HIGH,
        confidence_score=0.85,
        price=50000.0,
        timestamp=datetime.now(UTC),
        strategy_name="btc_dominance",
    )

    await consumer._publish_market_logic_signals([signal])

    mock_publisher.publish_signal.assert_called_once_with(signal)


@pytest.mark.asyncio
async def test_consumer_update_processing_metrics(consumer):
    """Test _update_processing_metrics method (per #191: RollingStats-backed,
    O(1) per update instead of the previous list-slice + `sum()` pattern)."""
    # Add processing times
    consumer._update_processing_metrics(0.1)
    consumer._update_processing_metrics(0.2)
    consumer._update_processing_metrics(0.3)

    assert len(consumer.processing_times) == 3
    assert consumer.max_processing_time == 0.3
    assert consumer.avg_processing_time > 0


@pytest.mark.asyncio
async def test_consumer_update_processing_metrics_cleanup(consumer):
    """Test _update_processing_metrics enforces the 1000-sample window
    (per #191 AC1: fixed-size ring buffer, no unbounded growth)."""
    for _ in range(1500):
        consumer._update_processing_metrics(0.1)
    assert len(consumer.processing_times) == 1000

    consumer._update_processing_metrics(0.2)
    assert len(consumer.processing_times) <= 1000


@pytest.mark.asyncio
async def test_consumer_get_health_status_with_subscription(consumer):
    """Test get_health_status with subscription - covers lines 871-879."""
    consumer.is_running = True
    consumer.nats_client = AsyncMock()
    consumer.nats_client.is_connected = True
    consumer.subscription = AsyncMock()
    consumer.error_count = 5

    status = consumer.get_health_status()
    assert "healthy" in status
    assert "is_running" in status
    assert "nats_connected" in status
    assert "subscription_active" in status
    assert status["healthy"] is True


@pytest.mark.asyncio
async def test_consumer_windowed_error_rate_replaces_lifetime_cliff(consumer):
    """#186 AC4: a burst of past errors must not permanently fail health.

    The old logic compared the lifetime `error_count` against a fixed
    cliff (< 100), so a long-running consumer that had ever accumulated
    100+ errors stayed unhealthy forever. The windowed tracker instead
    only counts errors within a recent time window.
    """
    consumer.is_running = True
    consumer.nats_client = AsyncMock()
    consumer.nats_client.is_connected = True
    consumer.subscription = AsyncMock()

    # Simulate a large burst of errors that all happened well in the past.
    old_time = consumer.error_tracker._timestamps
    for _ in range(150):
        consumer.error_count += 1
        old_time.append(0.0)  # epoch: guaranteed to be outside any window

    status = consumer.get_health_status()
    assert status["error_count"] == 150
    assert status["recent_error_count"] == 0
    assert status["healthy"] is True

    # But a burst of *recent* errors still trips the windowed check.
    for _ in range(consumer.error_tracker.max_errors_in_window):
        consumer.error_tracker.record_error()

    status = consumer.get_health_status()
    assert status["recent_error_count"] >= consumer.error_tracker.max_errors_in_window
    assert status["healthy"] is False
