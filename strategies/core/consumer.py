"""
NATS Consumer for processing market data messages.

This module handles consuming messages from NATS streams and routing them
to the appropriate strategy processors.
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Optional, Union

import nats
import structlog
from nats.aio.client import Client as NATSClient
from nats.aio.subscription import Subscription
from nats.errors import SlowConsumerError
from opentelemetry import trace

# Conditional import for CI compatibility
try:
    from petrosa_otel import extract_trace_context
except ImportError:
    # Fallback for CI environments without petrosa_otel
    def extract_trace_context(data):
        return None


import constants
from strategies.core.publisher import TradeOrderPublisher
from strategies.market_logic.btc_dominance import BitcoinDominanceStrategy
from strategies.market_logic.cross_exchange_spread import CrossExchangeSpreadStrategy
from strategies.market_logic.iceberg_detector import IcebergDetectorStrategy
from strategies.market_logic.onchain_metrics import OnChainMetricsStrategy
from strategies.market_logic.spread_liquidity import SpreadLiquidityStrategy
from strategies.models.market_data import (
    DepthLevel,
    DepthUpdate,
    MarketDataMessage,
    MarkPriceData,
    TickerData,
    TradeData,
)
from strategies.utils.error_window import WindowedErrorTracker
from strategies.utils.metrics import (
    MetricsContext,
    RealtimeStrategyMetrics,
    initialize_metrics,
)
from strategies.utils.nats_reconnect import (
    DEFAULT_MAX_RECONNECT_WAIT,
    jittered_reconnect_delay,
    make_reconnect_handler,
)
from strategies.utils.rolling_stats import RollingStats


# OpenTelemetry tracer - lazy-loaded to ensure it uses the current provider
# Note: get_tracer() returns a tracer that uses the current tracer provider
# dynamically. We always get a fresh tracer to ensure it uses the current provider
# at the time spans are created, not when the module is imported or cached.
def get_tracer():
    """Get tracer, always using current provider."""
    return trace.get_tracer(__name__)


class SignalPublishError(Exception):
    """A generated signal could not be published (#302)."""


class NATSConsumer:
    """NATS consumer for processing market data messages."""

    def __init__(
        self,
        nats_url: str,
        topic: str,
        consumer_name: str,
        consumer_group: str,
        publisher: TradeOrderPublisher,
        logger: structlog.BoundLogger | None = None,
        depth_analyzer=None,
        config_manager=None,
    ):
        """Initialize the NATS consumer."""
        self.nats_url = nats_url
        self.topic = topic
        self.consumer_name = consumer_name
        self.consumer_group = consumer_group
        self.publisher = publisher
        self.logger = logger or structlog.get_logger()
        self.depth_analyzer = depth_analyzer
        # Per #197: wires StrategyConfigManager (MongoDB-backed runtime config) into
        # the actual strategy construction/processing path. Previously this was only
        # passed to the health server, so `/api/v1/strategies/**` config changes had
        # zero effect on running strategy instances.
        self.config_manager = config_manager

        # NATS client and subscription
        self.nats_client: NATSClient | None = None
        self.subscription: Subscription | None = None
        self._nats_recovery_task: asyncio.Task | None = None
        self._message_queue: asyncio.Queue = asyncio.Queue(
            maxsize=constants.NATS_CONSUMER_QUEUE_SIZE
        )
        self._worker_tasks: list[asyncio.Task] = []

        # Processing state
        self.is_running = False
        self.shutdown_event = asyncio.Event()
        self.message_count = 0
        self.error_count = 0
        self.dropped_count = 0
        self.error_tracker = WindowedErrorTracker()
        self.last_message_time = None
        self._last_queue_full_warning_at = 0.0

        # Performance metrics.
        # Per #191 AC1/AC3: fixed-size ring buffer with O(1) running sum and
        # a true windowed max (not a lifetime high-water mark). See
        # `_update_processing_metrics` and `strategies/utils/rolling_stats.py`.
        self.processing_times = RollingStats(maxlen=1000)

        # Initialize OpenTelemetry custom business metrics
        self.metrics = initialize_metrics()
        self.logger.info(
            "Custom business metrics initialized",
            event_type="metrics_initialized",
            meter_name="petrosa.realtime.strategies",
        )

        # Initialize market logic strategies (from QTZD adaptation)
        self.market_logic_strategies = {}
        if constants.STRATEGY_ENABLED_BTC_DOMINANCE:
            self.market_logic_strategies["btc_dominance"] = BitcoinDominanceStrategy(
                logger=self.logger
            )
            self.logger.info(
                "Strategy initialized",
                event_type="strategy_initialized",
                strategy="btc_dominance",
                strategy_type="market_logic",
            )

        if constants.STRATEGY_ENABLED_CROSS_EXCHANGE_SPREAD:
            self.market_logic_strategies["cross_exchange_spread"] = (
                CrossExchangeSpreadStrategy(logger=self.logger)
            )
            self.logger.info(
                "Strategy initialized",
                event_type="strategy_initialized",
                strategy="cross_exchange_spread",
                strategy_type="market_logic",
            )

        if constants.STRATEGY_ENABLED_ONCHAIN_METRICS:
            self.market_logic_strategies["onchain_metrics"] = OnChainMetricsStrategy(
                logger=self.logger
            )
            self.logger.info(
                "Strategy initialized",
                event_type="strategy_initialized",
                strategy="onchain_metrics",
                strategy_type="market_logic",
            )

        # Initialize microstructure strategies
        self.microstructure_strategies = {}
        if constants.STRATEGY_ENABLED_SPREAD_LIQUIDITY:
            self.microstructure_strategies["spread_liquidity"] = (
                SpreadLiquidityStrategy()
            )
            self.logger.info(
                "Strategy initialized",
                event_type="strategy_initialized",
                strategy="spread_liquidity",
                strategy_type="microstructure",
            )

        if constants.STRATEGY_ENABLED_ICEBERG_DETECTOR:
            self.microstructure_strategies["iceberg_detector"] = (
                IcebergDetectorStrategy()
            )
            self.logger.info(
                "Strategy initialized",
                event_type="strategy_initialized",
                strategy="iceberg_detector",
                strategy_type="microstructure",
            )

    async def start(self) -> None:
        """Start the NATS consumer."""
        self.logger.info(
            "Starting NATS consumer",
            nats_url=self.nats_url,
            topic=self.topic,
            consumer_name=self.consumer_name,
        )

        try:
            # Connect to NATS
            await self._connect_to_nats()

            # Subscribe to topic
            await self._subscribe_to_topic()

            self.is_running = True
            self._worker_tasks = [
                asyncio.create_task(self._message_worker())
                for _ in range(constants.NATS_CONSUMER_WORKERS)
            ]

            # Per #191 AC4: start the OrderBookTracker's periodic sweep task
            # (if the iceberg_detector strategy is enabled) now that we have
            # a running event loop, decoupling level eviction from the
            # per-message hot path entirely.
            iceberg_strategy = self.microstructure_strategies.get("iceberg_detector")
            if iceberg_strategy is not None and hasattr(iceberg_strategy, "tracker"):
                iceberg_strategy.tracker.start_periodic_sweep()

            # Return immediately after subscribing
            self.logger.info(
                "NATS consumer started",
                event_type="consumer_started",
                nats_url=self.nats_url,
                topic=self.topic,
            )

        except Exception as e:
            self.logger.error("Failed to start NATS consumer", error=str(e))
            raise

    async def stop(self) -> None:
        """Stop the NATS consumer gracefully."""
        self.logger.info(
            "Stopping NATS consumer",
            event_type="consumer_stopping",
            message_count=self.message_count,
            error_count=self.error_count,
        )

        # Signal shutdown
        self.shutdown_event.set()
        self.is_running = False

        if self._worker_tasks:
            try:
                await asyncio.wait_for(self._message_queue.join(), timeout=5.0)
            except TimeoutError:
                self.logger.warning(
                    "Timed out draining NATS message queue",
                    event_type="consumer_queue_drain_timeout",
                    pending_messages=self._message_queue.qsize(),
                )
            for task in self._worker_tasks:
                task.cancel()
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
            self._worker_tasks = []

        if self._nats_recovery_task is not None:
            self._nats_recovery_task.cancel()
            await asyncio.gather(self._nats_recovery_task, return_exceptions=True)
            self._nats_recovery_task = None

        # Per #191 AC4: stop the OrderBookTracker's periodic sweep task.
        iceberg_strategy = self.microstructure_strategies.get("iceberg_detector")
        if iceberg_strategy is not None and hasattr(iceberg_strategy, "tracker"):
            iceberg_strategy.tracker.stop_periodic_sweep()

        # Close any strategy-owned HTTP sessions (#187: cross_exchange_spread
        # now holds a shared aiohttp.ClientSession across the strategy's lifetime).
        cross_exchange_strategy = self.market_logic_strategies.get(
            "cross_exchange_spread"
        )
        if cross_exchange_strategy is not None and hasattr(
            cross_exchange_strategy, "close"
        ):
            try:
                await cross_exchange_strategy.close()
            except Exception as e:
                self.logger.warning(
                    "Error closing cross_exchange_spread HTTP session",
                    event_type="strategy_session_close_error",
                    error=str(e),
                )

        # Close subscription
        if self.subscription:
            await self.subscription.drain()
            self.logger.info(
                "NATS subscription drained",
                event_type="subscription_drained",
                topic=self.topic,
            )

        # Close NATS connection
        if self.nats_client:
            try:
                await self.nats_client.close()
                self.logger.info(
                    "NATS connection closed",
                    event_type="nats_disconnected",
                    nats_url=self.nats_url,
                )
            except Exception as e:
                self.logger.warning(
                    "Error closing NATS connection",
                    event_type="nats_disconnect_error",
                    error=str(e),
                )

        self.logger.info(
            "NATS consumer stopped",
            event_type="consumer_stopped",
            total_messages=self.message_count,
            total_errors=self.error_count,
        )

    async def _connect_to_nats(self) -> None:
        """Connect to NATS server."""
        try:
            self.nats_client = nats.NATS()
            await self.nats_client.connect(
                self.nats_url,
                name=self.consumer_name,
                reconnect_time_wait=2,
                max_reconnect_attempts=-1,  # unlimited: never give up permanently
                connect_timeout=10,
                reconnect_to_server_handler=make_reconnect_handler(),
                error_cb=self._on_nats_error,
                disconnected_cb=self._on_nats_disconnected,
                reconnected_cb=self._on_nats_reconnected,
                closed_cb=self._on_nats_closed,
            )
            self.logger.info(
                "Connected to NATS server",
                event_type="nats_connected",
                nats_url=self.nats_url,
                consumer_name=self.consumer_name,
            )

        except Exception as e:
            self.logger.error("Failed to connect to NATS", error=str(e))
            raise

    async def _on_nats_error(self, exception: Exception) -> None:
        """Handle NATS client errors (e.g. slow-consumer drops, protocol errors)."""
        self.logger.warning(
            "NATS client error",
            event_type="nats_error",
            error=str(exception),
            consumer_name=self.consumer_name,
        )
        if isinstance(exception, SlowConsumerError):
            # The client calls this once for each message that it dropped.
            self.dropped_count += 1
            self.metrics.record_dropped()
            return
        self.metrics.record_error("nats_error")

    async def _on_nats_disconnected(self) -> None:
        """Handle NATS disconnection (client will keep retrying indefinitely)."""
        self.logger.debug(
            "NATS client disconnected",
            event_type="nats_disconnected",
            nats_url=self.nats_url,
            consumer_name=self.consumer_name,
        )
        self.metrics.record_error("nats_disconnected")

    async def _on_nats_reconnected(self) -> None:
        """Handle successful NATS reconnection after an outage."""
        self.logger.debug(
            "NATS client reconnected",
            event_type="nats_reconnected",
            nats_url=self.nats_url,
            consumer_name=self.consumer_name,
        )
        self.metrics.record_error("nats_reconnected")

    async def _on_nats_closed(self) -> None:
        """Handle NATS connection being permanently closed."""
        self.logger.warning(
            "NATS connection closed permanently",
            event_type="nats_closed",
            nats_url=self.nats_url,
            consumer_name=self.consumer_name,
        )
        self.metrics.record_error("nats_closed")
        if self.is_running and not self.shutdown_event.is_set():
            self._schedule_nats_recovery()

    def _schedule_nats_recovery(self) -> None:
        """Schedule recovery after nats-py reaches its terminal closed state."""
        if self._nats_recovery_task is None or self._nats_recovery_task.done():
            self._nats_recovery_task = asyncio.create_task(
                self._recover_nats_connection()
            )

    async def _recover_nats_connection(self) -> None:
        """Replace a terminal NATS client and restore its subscription."""
        delay = 2.0
        while self.is_running and not self.shutdown_event.is_set():
            await asyncio.sleep(
                jittered_reconnect_delay(
                    base_seconds=delay,
                    max_seconds=DEFAULT_MAX_RECONNECT_WAIT,
                )
            )
            try:
                self.subscription = None
                await self._connect_to_nats()
                await self._subscribe_to_topic()
                self.logger.info(
                    "Recovered NATS consumer after terminal close",
                    event_type="nats_recovery_succeeded",
                    nats_url=self.nats_url,
                    consumer_name=self.consumer_name,
                )
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.metrics.record_error("nats_recovery_error")
                self.logger.warning(
                    "NATS consumer recovery attempt failed",
                    event_type="nats_recovery_failed",
                    error=str(e),
                    retry_delay_seconds=delay,
                    nats_url=self.nats_url,
                )
                delay = min(delay * 2, DEFAULT_MAX_RECONNECT_WAIT)

    @property
    def nats_connected(self) -> bool:
        """True connection-state, synchronously readable (no await required).

        Reflects the underlying ``nats_client.is_connected`` value so the
        health server (and any other caller) can poll live connection state
        without needing to await a coroutine.
        """
        return bool(self.nats_client and self.nats_client.is_connected)

    async def _subscribe_to_topic(self) -> None:
        """Subscribe to the specified topic."""
        try:
            # Create subscription with callback
            self.subscription = await self.nats_client.subscribe(
                subject=self.topic,
                queue=self.consumer_group,
                cb=self._enqueue_message,
                pending_msgs_limit=constants.NATS_PENDING_MSGS_LIMIT,
                pending_bytes_limit=constants.NATS_PENDING_BYTES_LIMIT,
            )
            self.logger.info(
                "Subscribed to topic",
                event_type="topic_subscribed",
                topic=self.topic,
                consumer_name=self.consumer_name,
                consumer_group=self.consumer_group,
            )
            self.logger.warning(
                "NATS subscription active",
                event_type="nats_subscription_active",
                topic=self.topic,
                consumer_name=self.consumer_name,
                consumer_group=self.consumer_group,
                nats_connected=self.nats_connected,
            )

        except Exception as e:
            self.logger.error("Failed to subscribe to topic", error=str(e))
            raise

    async def _message_handler(self, msg) -> None:
        """Handle incoming NATS messages."""
        start_time = msg[1] if isinstance(msg, tuple) else time.perf_counter()
        message = msg[0] if isinstance(msg, tuple) else msg
        try:
            await self._process_message(message)
        except Exception as e:
            self.logger.error("Error in message handler", error=str(e))
            self.error_count += 1
            self.error_tracker.record_error()
        finally:
            payload = getattr(message, "data", b"")
            if isinstance(payload, (bytes, bytearray)):
                try:
                    self.metrics.record_nats_message(
                        len(payload),
                        time.perf_counter() - start_time,
                        getattr(message, "subject", ""),
                    )
                except Exception as e:
                    self.logger.error("Failed to record NATS metrics", error=str(e))
            await asyncio.sleep(0)

    async def _enqueue_message(self, msg) -> None:
        """Accept messages without making the NATS reader await processing.

        Drop policy: when the queue is full the newest message is dropped, counted as
        ``petrosa_realtime_messages_total{outcome="dropped"}`` and logged every 30 s.
        """
        try:
            self._message_queue.put_nowait((msg, time.perf_counter()))
        except asyncio.QueueFull:
            self.dropped_count += 1
            now = time.monotonic()
            if now - self._last_queue_full_warning_at >= 30:
                self.logger.warning(
                    "Consumer processing queue is full; dropping messages",
                    event_type="consumer_queue_full",
                    queue_size=self._message_queue.maxsize,
                    dropped_messages=self.dropped_count,
                )
                self._last_queue_full_warning_at = now
            self.error_count += 1
            self.error_tracker.record_error()
            self.metrics.record_dropped()

    async def _message_worker(self) -> None:
        """Process queued messages independently from the NATS reader loop."""
        while True:
            msg = await self._message_queue.get()
            try:
                await self._message_handler(msg)
            finally:
                self._message_queue.task_done()

    async def _process_message(self, msg) -> None:
        """Process a single NATS message with trace context extraction."""
        start_time = time.perf_counter()
        processing_time = 0.0
        message_data = None

        try:
            # Parse message data
            message_data = json.loads(msg.data.decode())
            # Guard the per-message debug log with is_enabled_for(): avoids
            # the per-call structlog event-dict/kwarg overhead on the hot
            # path when DEBUG is disabled (see #221 — this call site was a
            # prime suspect for the 420K debug-log spike shipped to Grafana
            # Loki, and #191/#206 flagged it as a cheap perf win on the
            # consumer event loop). structlog's BoundLogger exposes
            # `is_enabled_for` (snake_case), not stdlib's `isEnabledFor`.
            if self.logger.is_enabled_for(logging.DEBUG):
                self.logger.debug("Received message", data=message_data)

            # Extract trace context from message (with error handling)
            try:
                ctx = extract_trace_context(message_data)
            except Exception as e:
                self.logger.warning(
                    "Failed to extract trace context, using current context",
                    error=str(e),
                )
                ctx = None

            # Create span with extracted context for distributed tracing
            with get_tracer().start_as_current_span(
                "process_market_data_message",
                context=ctx if ctx is not None else None,
                kind=trace.SpanKind.CONSUMER,
            ) as span:
                try:
                    # Set messaging attributes for observability
                    span.set_attribute("messaging.system", "nats")
                    span.set_attribute("messaging.destination", self.topic)
                    span.set_attribute("messaging.operation", "receive")
                    span.set_attribute(
                        "market_data.symbol", message_data.get("s", "unknown")
                    )

                    # Validate and parse market data message
                    market_data = self._parse_market_data(message_data)
                    if not market_data:
                        self.logger.debug("Invalid market data message")
                        self.metrics.record_error("invalid_message")
                        span.set_status(
                            trace.Status(
                                trace.StatusCode.ERROR,
                                description="Invalid market data message",
                            )
                        )
                        return

                    # Determine message type for metrics
                    message_type = market_data.stream_type or "unknown"
                    symbol = market_data.symbol or "UNKNOWN"

                    # Add business context attributes for observability
                    # Use market_data.* prefix for consistency with existing market_data.symbol attribute
                    span.set_attribute("market_data.symbol", symbol)
                    # Extract interval from stream if available (e.g., "btcusdt@ticker_1s", "btcusdt@depth5@100ms")
                    # Safely handle both real MarketDataMessage objects and test mocks
                    try:
                        if hasattr(market_data, "stream") and market_data.stream:
                            stream_value = str(market_data.stream)
                            # Only process if it's a valid string with "@" separator (not a MagicMock representation)
                            if (
                                stream_value
                                and "@" in stream_value
                                and not stream_value.startswith("<")
                            ):
                                stream_parts = stream_value.split("@")
                                if len(stream_parts) > 1:
                                    # Extract interval from stream (e.g., "100ms", "1s", "5m")
                                    interval = stream_parts[-1]
                                    if interval and interval.strip():
                                        span.set_attribute(
                                            "market_data.interval", interval
                                        )
                    except (AttributeError, TypeError):
                        # Ignore errors when stream is not available or is a mock object
                        pass

                    # Record message type received
                    self.metrics.record_message_type(message_type)

                    # Process message through strategies
                    await self._process_market_data(market_data)

                    # Update metrics
                    self.message_count += 1
                    self.last_message_time = time.time()
                    processing_time = (time.perf_counter() - start_time) * 1000

                    # Record NATS message processing latency
                    self.metrics.record_message_latency(processing_time, message_type)
                    # Update processing time metrics (legacy internal tracking)
                    self._update_processing_metrics(processing_time)

                    # Record message processed with OpenTelemetry metrics
                    self.metrics.record_message_processed(symbol, message_type)

                    # Update consumer lag: time.time() (endpoint 1, now, when we
                    # finish processing) minus market_data.timestamp (endpoint 2,
                    # the upstream event/ingest time resolved in
                    # `_resolve_event_timestamp` -- envelope timestamp from
                    # petrosa-socket-client, else Binance `E`). Per #194 this
                    # must be a genuine upstream time, not one generated here.
                    if hasattr(market_data, "timestamp") and market_data.timestamp:
                        lag_seconds = time.time() - market_data.timestamp.timestamp()
                        self.metrics.update_consumer_lag(max(0, lag_seconds))

                    self.logger.debug(
                        "Message processed successfully",
                        message_count=self.message_count,
                        processing_time_ms=processing_time,
                    )

                    # Mark span as successful
                    span.set_status(trace.Status(trace.StatusCode.OK))

                except Exception as processing_error:
                    # Mark span as error
                    span.set_status(
                        trace.Status(
                            trace.StatusCode.ERROR,
                            description=f"Message processing failed: {processing_error}",
                        )
                    )
                    span.record_exception(processing_error)
                    # Re-raise to be caught by outer handler
                    raise

        except Exception as e:
            self.logger.error(
                "Error processing message",
                error=str(e),
                message_data=message_data if message_data else None,
            )
            self.error_count += 1
            self.error_tracker.record_error()
            self.metrics.record_error("message_processing")

    def _parse_market_data(
        self, message_data: dict[str, Any]
    ) -> MarketDataMessage | None:
        """Parse and validate market data message."""
        try:
            # Extract stream and data
            stream = message_data.get("stream")
            data = message_data.get("data")

            if not stream or not data:
                return None

            # Transform raw data based on stream type
            transformed_data = self._transform_binance_data(stream, data)
            if not transformed_data:
                return None

            # Create market data message using model_construct to bypass Union validation
            # since we've already validated the specific type in the transformation.
            #
            # Per #194: `timestamp` here is the reference used to compute
            # `realtime.consumer.lag` (see `_process_message`), so it MUST be
            # a genuine upstream event/ingest time -- never a value generated
            # here at parse time (that previously made lag structurally
            # incapable of exceeding a few milliseconds).
            market_data = MarketDataMessage.model_construct(
                stream=stream,
                data=transformed_data,
                timestamp=self._resolve_event_timestamp(message_data, transformed_data),
            )

            return market_data

        except Exception as e:
            self.logger.error("Failed to parse market data", error=str(e))
            return None

    def _resolve_event_timestamp(
        self,
        message_data: dict[str, Any],
        transformed_data: Union[DepthUpdate, TradeData, TickerData, MarkPriceData],
    ) -> datetime:
        """Resolve the true upstream timestamp used for consumer-lag measurement.

        Per #194, `realtime.consumer.lag` must measure real pipeline lag, i.e.
        `time.time() - <endpoint 2>`, where endpoint 2 is chosen with this
        priority (most authoritative first):

        1. The NATS envelope `timestamp` set by `petrosa-socket-client` at
           websocket-frame-ingest time (`socket_client/models/message.py`
           `WebSocketMessage.to_nats_message`) -- present on every message
           regardless of stream type.
        2. The Binance-native `event_time` (`E` field) carried on the
           transformed payload, used only if the envelope field is missing
           or unparseable.
        3. `datetime.now(UTC)` as a last resort when neither source is
           available -- this degrades lag to ~0 for that single message
           (the pre-existing behavior), it is not a new failure mode.
        """
        raw_envelope_ts = message_data.get("timestamp")
        if raw_envelope_ts:
            try:
                normalized = (
                    raw_envelope_ts[:-1] + "+00:00"
                    if isinstance(raw_envelope_ts, str)
                    and raw_envelope_ts.endswith("Z")
                    else raw_envelope_ts
                )
                parsed = datetime.fromisoformat(normalized)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return parsed
            except (ValueError, TypeError) as e:
                self.logger.warning(
                    "Failed to parse envelope timestamp, falling back to event_time",
                    raw_timestamp=raw_envelope_ts,
                    error=str(e),
                )

        event_time_ms = getattr(transformed_data, "event_time", None)
        if event_time_ms:
            try:
                return datetime.fromtimestamp(event_time_ms / 1000, tz=UTC)
            except (ValueError, OSError, TypeError) as e:
                self.logger.warning(
                    "Failed to parse Binance event_time, falling back to now()",
                    event_time=event_time_ms,
                    error=str(e),
                )

        return datetime.now(UTC)

    def _transform_binance_data(
        self, stream: str, data: dict[str, Any]
    ) -> Union[DepthUpdate, TradeData, TickerData, MarkPriceData] | None:
        """Transform raw Binance WebSocket data to expected format."""
        try:
            stream_type = stream.split("@")[1] if "@" in stream else None
            self.logger.debug(
                "Transforming data",
                stream_type=stream_type,
                data_keys=list(data.keys()),
            )

            if "depth" in stream_type:
                return self._transform_depth_data(data)
            elif "trade" in stream_type:
                return self._transform_trade_data(data)
            elif "ticker" in stream_type:
                return self._transform_ticker_data(data)
            elif "markPrice" in stream_type:
                return self._transform_mark_price_data(data)
            else:
                self.logger.debug("Unknown stream type")
                return None

        except Exception as e:
            self.logger.error(
                "Failed to transform Binance data",
                error=str(e),
                stream=stream,
                data=data,
            )
            return None

    def _transform_depth_data(self, data: dict[str, Any]) -> DepthUpdate | None:
        """Transform depth data to DepthUpdate model."""
        try:
            # Extract symbol from the data if available, otherwise use a default
            symbol = data.get("s", "BTCUSDT")  # Default fallback

            # Transform bids and asks from arrays to DepthLevel objects.
            # Live Binance Futures diff-depth WebSocket messages use the short
            # keys "b"/"a" (see depthUpdate payload). "bids"/"asks" are kept as
            # a defensive fallback only, in case a differently-shaped message
            # source is ever used (e.g. REST snapshot format).
            raw_bids = data.get("b", data.get("bids", []))
            raw_asks = data.get("a", data.get("asks", []))

            # Per #188: quantity "0" on a diff-depth (@depth) stream means
            # "delete this level" -- it is not a real resting order and must
            # never reach OrderBookTracker, which would otherwise count the
            # delete-then-restore sequence as an iceberg refill. The
            # currently-configured stream (@depth20, a sorted partial-book
            # snapshot -- see socket-client's BINANCE_STREAMS) should not
            # legitimately emit zero-quantity levels, but this filter is kept
            # unconditionally as defense-in-depth against that assumption
            # ever becoming false (upstream stream change, malformed data).
            bids = []
            for bid in raw_bids:
                if len(bid) >= 2 and float(bid[1]) > 0:
                    bids.append(DepthLevel(price=bid[0], quantity=bid[1]))

            asks = []
            for ask in raw_asks:
                if len(ask) >= 2 and float(ask[1]) > 0:
                    asks.append(DepthLevel(price=ask[0], quantity=ask[1]))

            return DepthUpdate(
                symbol=symbol,
                event_time=data.get("E", int(time.time() * 1000)),
                first_update_id=data.get("U", 0),
                final_update_id=data.get("u", 0),
                bids=bids,
                asks=asks,
            )

        except Exception as e:
            self.logger.error("Failed to transform depth data", error=str(e), data=data)
            return None

    def _validate_depth_snapshot(
        self, bids: list[tuple[float, float]], asks: list[tuple[float, float]]
    ) -> list[str]:
        """
        Validate order-book snapshot invariants (per #188 AC2/AC5).

        The consumer treats depth data as a maintained, sorted snapshot --
        which the currently-configured `@depth20` partial-book stream (see
        `petrosa-socket-client`'s `BINANCE_STREAMS`) provides. This check
        makes that assumption explicit and observable rather than implicit
        and silent:

        - No zero/negative-quantity levels (would mean a diff-stream delete).
        - Bids sorted descending by price, asks sorted ascending by price.
        - The book is not crossed (best_bid < best_ask).

        Returns a list of violation codes; an empty list means the snapshot
        satisfied every invariant. Violations are counted via
        `realtime.errors.total{error_type="malformed_depth"}` by the caller --
        this is a detection mechanism, not an enforcement one, so a future
        upstream change (e.g. a switch to the diff `@depth` stream) is caught
        immediately instead of silently corrupting downstream signals.
        """
        violations: list[str] = []

        if any(qty <= 0 for _, qty in bids):
            violations.append("zero_or_negative_bid_quantity")
        if any(qty <= 0 for _, qty in asks):
            violations.append("zero_or_negative_ask_quantity")

        if len(bids) > 1 and any(
            bids[i][0] < bids[i + 1][0] for i in range(len(bids) - 1)
        ):
            violations.append("bids_not_sorted_descending")
        if len(asks) > 1 and any(
            asks[i][0] > asks[i + 1][0] for i in range(len(asks) - 1)
        ):
            violations.append("asks_not_sorted_ascending")

        if bids and asks and bids[0][0] >= asks[0][0]:
            violations.append("book_crossed_best_bid_gte_best_ask")

        return violations

    def _transform_trade_data(self, data: dict[str, Any]) -> TradeData | None:
        """Transform trade data to TradeData model."""
        try:
            # Map Binance trade fields to our model
            # Binance fields: s=symbol, t=trade_id, p=price, q=quantity, T=trade_time, m=is_buyer_maker, E=event_time
            return TradeData(
                symbol=data.get("s", ""),
                trade_id=data.get("t", 0),
                price=data.get("p", "0"),
                quantity=data.get("q", "0"),
                buyer_order_id=data.get("b", 0),  # Not present in trade data, use 0
                seller_order_id=data.get("a", 0),  # Not present in trade data, use 0
                trade_time=data.get("T", 0),
                is_buyer_maker=data.get("m", False),
                event_time=data.get("E", 0),
            )

        except Exception as e:
            self.logger.error("Failed to transform trade data", error=str(e), data=data)
            return None

    def _transform_ticker_data(self, data: dict[str, Any]) -> TickerData | None:
        """Transform ticker data to TickerData model."""
        try:
            return TickerData(
                symbol=data.get("s", ""),
                price_change=data.get("P", "0"),
                price_change_percent=data.get("P", "0"),
                weighted_avg_price=data.get("w", "0"),
                prev_close_price=data.get("x", "0"),
                last_price=data.get("c", "0"),
                last_qty=data.get("Q", "0"),
                bid_price=data.get("b", "0"),
                bid_qty=data.get("B", "0"),
                ask_price=data.get("a", "0"),
                ask_qty=data.get("A", "0"),
                open_price=data.get("o", "0"),
                high_price=data.get("h", "0"),
                low_price=data.get("l", "0"),
                volume=data.get("v", "0"),
                quote_volume=data.get("q", "0"),
                open_time=data.get("O", 0),
                close_time=data.get("C", 0),
                first_id=data.get("F", 0),
                last_id=data.get("L", 0),
                count=data.get("n", 0),
                event_time=data.get("E", 0),
            )

        except Exception as e:
            self.logger.error("Failed to transform ticker data", error=str(e))
            return None

    def _transform_mark_price_data(self, data: dict[str, Any]) -> MarkPriceData | None:
        """Transform mark price data to MarkPriceData model."""
        try:
            return MarkPriceData(
                symbol=data.get("s", ""),
                mark_price=data.get("p", "0"),
                index_price=data.get("i", "0"),
                estimated_settle_price=data.get("P", "0"),
                funding_rate=data.get("r", "0"),
                next_funding_time=data.get("T", 0),
                event_time=data.get("E", 0),
            )
        except Exception as e:
            self.logger.error("Failed to transform mark price data", error=str(e))
            return None

    async def _process_market_data(self, market_data: MarketDataMessage) -> None:
        """Process market data through strategies."""
        try:
            # Process through existing stream-based strategies
            if market_data.is_depth:
                await self._process_depth_data(market_data)
            elif market_data.is_trade:
                await self._process_trade_data(market_data)
            elif market_data.is_ticker:
                await self._process_ticker_data(market_data)
            elif market_data.is_mark_price:
                await self._process_mark_price_data(market_data)
            else:
                self.logger.warning(
                    "Unknown stream type", stream_type=market_data.stream_type
                )

            # Process through market logic strategies (QTZD-style processing)
            await self._process_market_logic_strategies(market_data)

        except SignalPublishError:
            raise
        except Exception as e:
            self.logger.error("Error processing market data", error=str(e))

    async def _process_depth_data(self, market_data: MarketDataMessage) -> None:
        """Process depth (order book) data."""
        try:
            # Analyze depth data if depth analyzer is available
            if (
                self.depth_analyzer
                and hasattr(market_data.data, "bids")
                and hasattr(market_data.data, "asks")
            ):
                depth_data = market_data.data
                symbol = market_data.symbol or market_data.stream.split("@")[0].upper()

                # Convert DepthLevel objects to tuples for analyzer
                bids = [(float(b.price), float(b.quantity)) for b in depth_data.bids]
                asks = [(float(a.price), float(a.quantity)) for a in depth_data.asks]

                # Per #188 AC2/AC5: make the "sorted snapshot" contract explicit
                # rather than silently trusting whatever arrived. This does not
                # block processing (the configured @depth20 stream is expected
                # to satisfy these invariants) -- it is a detection mechanism so
                # a future upstream change (e.g. a switch to the diff @depth
                # stream) is caught via the metric immediately instead of
                # silently corrupting signals.
                violations = self._validate_depth_snapshot(bids, asks)
                if violations:
                    self.metrics.record_error("malformed_depth")
                    self.logger.warning(
                        "Malformed depth snapshot detected",
                        symbol=symbol,
                        violations=violations,
                    )

                # Analyze and store metrics
                metrics = self.depth_analyzer.analyze_depth(symbol, bids, asks)

                # Record market metrics processed
                self.metrics.record_market_metrics_processed(symbol, "depth")

                self.logger.debug(
                    "Depth data analyzed",
                    symbol=symbol,
                    net_pressure=round(metrics.net_pressure, 2),
                    imbalance_percent=round(metrics.imbalance_percent, 2),
                )

                # Process microstructure strategies
                await self._process_microstructure_strategies(symbol, bids, asks)
            else:
                self.logger.debug(
                    "Processing depth data (no analyzer)", symbol=market_data.symbol
                )
        except SignalPublishError:
            raise
        except Exception as e:
            self.logger.error(f"Error analyzing depth data: {e}", error=str(e))

    async def _process_microstructure_strategies(
        self, symbol: str, bids: list, asks: list
    ) -> None:
        """Process microstructure strategies (spread liquidity, iceberg detector)."""
        publish_errors: list[str] = []
        try:
            for strategy_name, strategy in self.microstructure_strategies.items():
                if not await self._apply_dynamic_config(strategy_name, strategy):
                    continue
                # Use metrics context for timing and signal recording
                with MetricsContext(
                    strategy=strategy_name, symbol=symbol, metrics=self.metrics
                ) as ctx:
                    try:
                        # Per #192: microstructure strategies were never re-read from
                        # live config after construction (only market_logic strategies
                        # were wired in #197). Apply the same pattern here so
                        # /api/v1/strategies/** writes reach spread_liquidity and
                        # iceberg_detector too.
                        # Analyze order book
                        signal = strategy.analyze(symbol=symbol, bids=bids, asks=asks)

                        if signal:
                            # Record signal in metrics
                            ctx.record_signal(
                                signal.signal_type.value,
                                signal.confidence_score,
                                signal.signal_action.value,
                            )

                            # Publish signal. A failed publish is not a
                            # processed message: remember it and raise after
                            # the remaining strategies ran (#302).
                            try:
                                await self.publisher.publish_signal(signal)
                            except Exception as pub_err:
                                ctx.record_failure()
                                publish_errors.append(f"{strategy_name}: {pub_err}")
                                self.logger.error(
                                    f"Failed to publish {strategy_name} signal",
                                    error=str(pub_err),
                                    symbol=symbol,
                                )
                                continue

                            self.logger.info(
                                f"Microstructure signal: {strategy_name}",
                                symbol=symbol,
                                action=signal.signal_action,
                                confidence=signal.confidence_score,
                            )
                    except Exception as e:
                        self.logger.error(
                            f"Error in {strategy_name} strategy",
                            error=str(e),
                            symbol=symbol,
                        )
                        # Error is automatically recorded by MetricsContext
            if publish_errors:
                raise SignalPublishError("; ".join(publish_errors))
        except SignalPublishError:
            raise
        except Exception as e:
            self.logger.error(f"Error processing microstructure strategies: {e}")
            self.metrics.record_error("microstructure_processing")

    async def _process_trade_data(self, market_data: MarketDataMessage) -> None:
        """Process trade data."""
        # This will be implemented by the strategy processor
        self.logger.debug("Processing trade data", symbol=market_data.symbol)

    async def _process_ticker_data(self, market_data: MarketDataMessage) -> None:
        """Process ticker data."""
        # This will be implemented by the strategy processor
        self.logger.debug("Processing ticker data", symbol=market_data.symbol)

    async def _process_mark_price_data(self, market_data: MarketDataMessage) -> None:
        """Process mark price data."""
        # This will be implemented by the strategy processor
        self.logger.debug("Processing mark price data", symbol=market_data.symbol)

    # Per #197 AC4: config keys returned by StrategyConfigManager._get_from_environment
    # don't always match the strategy instance's attribute names 1:1. Remap here rather
    # than renaming attributes across strategy classes (smaller, reversible diff).
    _CONFIG_ATTR_REMAP: dict[str, dict[str, str]] = {
        "cross_exchange_spread": {"spread_threshold_percent": "spread_threshold"},
    }

    async def _apply_dynamic_config(self, strategy_name: str, strategy: Any) -> bool:
        """
        Apply the live StrategyConfigManager config onto a strategy instance.

        Per #197: strategies were constructed once from frozen `constants.py` values
        and never re-read config afterwards, so `/api/v1/strategies/**` changes had no
        runtime effect. This re-applies the *current* resolved config (cache/MongoDB/
        env/defaults) onto matching instance attributes before each processing call.
        Unknown parameter keys (i.e. no matching attribute) are ignored — this only
        ever narrows to parameters the strategy already declares via `constants.py`.

        Returns whether the strategy may run. It may not while its settings are unknown or too old.
        """
        if self.config_manager is None:
            return True
        try:
            config = await self.config_manager.get_runtime_config(strategy_name)
        except Exception as e:
            self.logger.error(
                "Settings lookup failed; not running the strategy",
                strategy=strategy_name,
                error=str(e),
            )
            return False
        if config is None:  # unknown or too old: it may be disabled by now (#306)
            return False
        remap = self._CONFIG_ATTR_REMAP.get(strategy_name, {})
        parameters = config.get("parameters") or {}
        enabled = parameters.get("enabled", True)
        for key, value in parameters.items():
            attr: str = remap.get(key) or key
            if hasattr(strategy, attr):
                setattr(strategy, attr, value)
        return enabled is not False

    async def _process_market_logic_strategies(
        self, market_data: MarketDataMessage
    ) -> None:
        """
        Process market data through market logic strategies.

        Adapted from QTZD MS Cash NoSQL service processing logic.
        """
        try:
            signals_to_publish = []
            symbol = market_data.symbol or "UNKNOWN"

            # Process through each enabled market logic strategy
            for strategy_name, strategy in self.market_logic_strategies.items():
                if not await self._apply_dynamic_config(strategy_name, strategy):
                    continue
                # Use metrics context for timing and signal recording
                with MetricsContext(
                    strategy=strategy_name, symbol=symbol, metrics=self.metrics
                ) as ctx:
                    try:
                        if strategy_name == "btc_dominance":
                            # Bitcoin Dominance Strategy
                            signal = await strategy.process_market_data(market_data)
                            if signal:
                                ctx.record_signal(
                                    signal.signal_type.value,
                                    signal.confidence_score,
                                    signal.signal_action.value,
                                )
                                signals_to_publish.append(signal)

                        elif strategy_name == "cross_exchange_spread":
                            # Cross-Exchange Spread Strategy (can return multiple signals)
                            signals = await strategy.process_market_data(market_data)
                            if signals:
                                if isinstance(signals, list):
                                    for sig in signals:
                                        ctx.record_signal(
                                            sig.signal_type.value,
                                            sig.confidence_score,
                                            sig.signal_action.value,
                                        )
                                    signals_to_publish.extend(signals)
                                else:
                                    ctx.record_signal(
                                        signals.signal_type.value,
                                        signals.confidence_score,
                                        signals.signal_action.value,
                                    )
                                    signals_to_publish.append(signals)

                        elif strategy_name == "onchain_metrics":
                            # On-Chain Metrics Strategy
                            signal = await strategy.process_market_data(market_data)
                            if signal:
                                ctx.record_signal(
                                    signal.signal_type.value,
                                    signal.confidence_score,
                                    signal.signal_action.value,
                                )
                                signals_to_publish.append(signal)

                    except Exception as e:
                        self.logger.error(
                            f"Error in {strategy_name} strategy", error=str(e)
                        )
                        # Error is automatically recorded by MetricsContext

            # Publish generated signals (QTZD-style batch publishing)
            if signals_to_publish:
                await self._publish_market_logic_signals(signals_to_publish)

        except SignalPublishError:
            raise
        except Exception as e:
            self.logger.error("Error processing market logic strategies", error=str(e))
            self.metrics.record_error("market_logic_processing")

    async def _publish_market_logic_signals(self, signals) -> None:
        """
        Publish market logic signals to the trade engine via CIO.

        Routes through cio.intent.trading so the LLM governance layer
        (regime analysis, strategy assessment, action classification) is
        consulted before any order reaches the tradeengine.
        """
        errors: list[str] = []
        for signal in signals:
            try:
                # Publish signal via CIO intent topic (same path as microstructure)
                await self.publisher.publish_signal(signal)
            except Exception as e:
                self.logger.error(
                    "Error publishing market logic signal",
                    strategy=signal.strategy_name,
                    error=str(e),
                )
                errors.append(f"{signal.strategy_name}: {e}")
                continue

            self.logger.info(
                "Market logic signal published",
                strategy=signal.strategy_name,
                symbol=signal.symbol,
                signal_type=signal.signal_type,
                confidence=signal.confidence_score,
            )

        if errors:
            raise SignalPublishError("; ".join(errors))

    def _update_processing_metrics(self, processing_time: float) -> None:
        """Update processing time metrics.

        Per #191 AC1: O(1) amortized -- no list slice-rebuild, no `sum()`
        over the window. See `strategies/utils/rolling_stats.py`.
        """
        self.processing_times.add(processing_time)

    @property
    def max_processing_time(self) -> float:
        """Windowed max processing time (per #191 AC3 -- decays, not lifetime)."""
        return self.processing_times.windowed_max

    @property
    def avg_processing_time(self) -> float:
        """Average processing time over the current window."""
        return self.processing_times.average

    def get_metrics(self) -> dict[str, Any]:
        """Get consumer metrics."""
        return {
            "message_count": self.message_count,
            "error_count": self.error_count,
            "dropped_count": self.dropped_count,
            "is_running": self.is_running,
            "last_message_time": self.last_message_time,
            "max_processing_time_ms": self.max_processing_time,
            "avg_processing_time_ms": self.avg_processing_time,
            "processing_times_count": self.processing_times.count,
        }

    def get_health_status(self) -> dict[str, Any]:
        """Get health status for the consumer."""
        is_healthy = (
            self.is_running
            and self.nats_connected
            and self.subscription
            and self.error_tracker.is_within_threshold
        )

        return {
            "healthy": is_healthy,
            "is_running": self.is_running,
            "nats_connected": self.nats_connected,
            "subscription_active": self.subscription is not None,
            "message_count": self.message_count,
            "error_count": self.error_count,
            "recent_error_count": self.error_tracker.count_in_window,
            "last_message_time": self.last_message_time,
        }
