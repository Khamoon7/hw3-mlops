"""Спаны не зависят от скачков системных часов: SDK получает время от монотонного счетчика с якорем."""
import time

import opentelemetry.sdk.trace as sdk_trace

from nimbus.app import tracing


def test_span_clock_installed_and_ignores_wall_clock_jump(monkeypatch):
    tracing.install_span_clock()
    assert sdk_trace.time_ns is tracing.span_clock_ns
    span = sdk_trace.TracerProvider().get_tracer("test").start_span("x")
    # Системные часы "откатываются" на 5 с посреди спана
    real = time.time_ns
    monkeypatch.setattr(time, "time_ns", lambda: real() - 5_000_000_000)
    time.sleep(0.02)
    span.end()
    duration_ms = (span.end_time - span.start_time) / 1e6
    assert 15 < duration_ms < 1000
    # Якорь близок к настенному времени (метки в трассах остаются читаемыми датами)
    assert abs(tracing.span_clock_ns() - real()) < 60 * 1e9
