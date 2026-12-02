from unittest.mock import Mock

from strategies.utils import metrics as metrics_module


def test_nats_histograms_use_bounded_attributes(monkeypatch):
    meter = Mock()
    size = Mock()
    latency = Mock()
    meter.create_histogram.side_effect = [size, latency, Mock()]
    monkeypatch.setattr(metrics_module, "get_meter", lambda name: meter)

    metrics = metrics_module.RealtimeStrategyMetrics()
    metrics.record_nats_message(0, 0.0, "qa.secret.account.BTCUSDT")

    attributes = size.record.call_args.kwargs["attributes"]
    assert attributes == {
        "environment": "qa",
        "service": "petrosa-realtime-strategies",
        "nats_subject_family": "qa",
    }
    assert "secret" not in str(attributes)
    assert size.record.call_args.args[0] == 0
    assert latency.record.call_args.args[0] == 0.0


def test_nats_histograms_accept_fixed_bucket_boundaries(monkeypatch):
    meter = Mock()
    size = Mock()
    latency = Mock()
    meter.create_histogram.side_effect = [size, latency, Mock()]
    monkeypatch.setattr(metrics_module, "get_meter", lambda name: meter)

    metrics = metrics_module.RealtimeStrategyMetrics()
    for size_bytes, latency_seconds in ((1, 0.001), (1024, 0.1), (1024 * 1024, 10.0)):
        metrics.record_nats_message(size_bytes, latency_seconds, "binance.trade")

    assert [call.args[0] for call in size.record.call_args_list] == [
        1,
        1024,
        1024 * 1024,
    ]
    assert [call.args[0] for call in latency.record.call_args_list] == [
        0.001,
        0.1,
        10.0,
    ]
