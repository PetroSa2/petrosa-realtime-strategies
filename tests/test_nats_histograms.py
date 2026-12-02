from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from strategies.utils import metrics as metrics_module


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
        assert {"environment", "service", "nats_subject_family"} == set(
            points[0].attributes
        )
        assert {point.attributes["nats_subject_family"] for point in points} == {
            "production",
            "qa",
        }
        assert {point.attributes["environment"] for point in points} == {"qa"}
