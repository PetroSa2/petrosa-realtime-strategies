import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from strategies.utils import metrics as metrics_module


@pytest.fixture
def consumer():
    from strategies.core.consumer import NATSConsumer
    from strategies.core.publisher import TradeOrderPublisher

    publisher = Mock(spec=TradeOrderPublisher)
    publisher.publish_signal = AsyncMock()
    publisher.publish_order = AsyncMock()
    return NATSConsumer(
        nats_url="nats://test:4222",
        topic="test.topic",
        consumer_name="test-consumer",
        consumer_group="test-group",
        publisher=publisher,
    )


def test_nats_histograms_export_contract(monkeypatch):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(
        metrics_module,
        "get_meter",
        provider.get_meter,
    )
    monkeypatch.setattr(metrics_module.constants, "DEPLOYMENT_TIER", "qa")

    metrics = metrics_module.RealtimeStrategyMetrics()
    metrics.record_nats_message(1024, 0.1, "binance.trade")
    metrics.record_nats_message(2048, 0.2, "qa.secret.trade")
    data = reader.get_metrics_data()
    instruments = {
        metric.name: metric
        for scope in data.resource_metrics
        for sm in scope.scope_metrics
        for metric in sm.metrics
    }

    assert set(instruments) >= {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    for name in (
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    ):
        points = list(instruments[name].data.data_points)
        assert tuple(points[0].explicit_bounds) == (
            (256, 1024, 4096, 16384, 65536, 262144, 1048576)
            if name == "petrosa_nats_message_size_bytes"
            else (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
        )
        assert {"environment", "service", "nats_subject_family"} == set(
            points[0].attributes
        )
        assert {point.attributes["nats_subject_family"] for point in points} == {
            "production",
            "qa",
        }
        assert {point.attributes["environment"] for point in points} == {"qa"}


def test_worker_records_after_processing_and_survives_metric_failure(consumer):
    message = Mock(data=b"{}", subject="qa.market.data")
    consumer.metrics.record_nats_message = Mock(
        side_effect=RuntimeError("metric error")
    )
    consumer._process_message = AsyncMock()

    async def run():
        await consumer._message_handler((message, 0.0))

    asyncio.run(run())
    consumer._process_message.assert_awaited_once_with(message)
    consumer.metrics.record_nats_message.assert_called_once()


def test_enqueue_to_worker_latency_includes_queue_wait(consumer):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    test_metrics = metrics_module.RealtimeStrategyMetrics()
    test_metrics.meter = provider.get_meter("test")
    test_metrics.nats_message_size_bytes = test_metrics.meter.create_histogram(
        name="petrosa_nats_message_size_bytes",
        unit="By",
        explicit_bucket_boundaries_advisory=test_metrics.NATS_SIZE_BUCKETS,
    )
    test_metrics.nats_consumer_latency_seconds = test_metrics.meter.create_histogram(
        name="petrosa_nats_consumer_latency_seconds",
        unit="s",
        explicit_bucket_boundaries_advisory=test_metrics.NATS_LATENCY_BUCKETS,
    )
    consumer.metrics = test_metrics
    message = Mock(data=b"{}", subject="binance.trade")
    consumer._process_message = AsyncMock()

    async def run():
        await consumer._enqueue_message(message)
        await asyncio.sleep(0.02)
        queued = await consumer._message_queue.get()
        await consumer._message_handler(queued)
        consumer._message_queue.task_done()

    asyncio.run(run())
    data = reader.get_metrics_data()
    latency = next(
        metric
        for scope in data.resource_metrics
        for sm in scope.scope_metrics
        for metric in sm.metrics
        if metric.name == "petrosa_nats_consumer_latency_seconds"
    )
    assert list(latency.data.data_points)[0].sum >= 0.02
