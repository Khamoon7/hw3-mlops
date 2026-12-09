"""Трассировка: OpenTelemetry со спанами в формате OpenInference (Phoenix) и копия в JSONL.

Один пользовательский запрос = одна трасса. Корневой спан agent.request (CHAIN), внутри:
history.load, memory.search (RETRIEVER), llm.call (LLM, по спану на попытку), tool.<name> (TOOL)
с вложенным knowledge.search (RETRIEVER), request.commit, answer.deliver (передача итога клиенту).
Секреты в трассы не пишутся: снимки проходят redact(), а перед выгрузкой (Phoenix и JSONL) каждый
строковый атрибут и атрибут события проходит redact() еще раз (RedactingExporter), поэтому
пропущенный при записи атрибут тоже не уносит токен.
"""
import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import opentelemetry.sdk.trace as sdk_trace
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

PROJECT = "nimbus-hw3"
SECRET_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._\-]+|tok_[A-Za-z0-9_]+|sk-[A-Za-z0-9_\-]{8,}|svc_[A-Za-z0-9_]+|adm_[A-Za-z0-9_]+)")
_lock = threading.Lock()
_configured = False
# Часы спанов: настенное время в момент старта процесса + монотонный счетчик. В Docker Desktop/WSL
# системные часы иногда корректируются скачком на секунды; без этого спаны запроса получали
# заниженную длительность и неверный порядок (в 40 из 780 трасс итоговых прогонов).
_WALL_ANCHOR_NS = time.time_ns() - time.perf_counter_ns()


def span_clock_ns() -> int:
    return _WALL_ANCHOR_NS + time.perf_counter_ns()


def install_span_clock() -> None:
    # SDK берет время через time_ns, импортированный в свой модуль: подменяем его там
    sdk_trace.time_ns = span_clock_ns


def _known_secrets() -> list[str]:
    from nimbus.settings import settings

    vals = [settings.service_token, settings.admin_token, settings.llm_api_key, *settings.user_tokens().values()]
    return [v for v in vals if v and len(v) >= 8]


_SECRETS = _known_secrets()


def redact(value):
    """Убрать из снимка все, что похоже на токены доступа и ключи, и точные значения секретов окружения."""
    if isinstance(value, str):
        for s in _SECRETS:
            if s in value:
                value = value.replace(s, "[REDACTED]")
        return SECRET_RE.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if k.lower() in ("authorization", "api_key", "token") else redact(v)) for k, v in value.items()}
    return value


def dumps(value, limit: int = 60000) -> str:
    s = json.dumps(redact(value), ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "...[truncated]"


def _redact_attrs(attrs) -> dict:
    out = {}
    for k, v in (attrs or {}).items():
        if isinstance(v, str):
            v = redact(v)
        elif isinstance(v, (list, tuple)):
            v = tuple(redact(x) if isinstance(x, str) else x for x in v)
        out[k] = v
    return out


def redacted_span(s: ReadableSpan) -> ReadableSpan:
    """Копия завершенного спана с замаскированными атрибутами и событиями."""
    return ReadableSpan(
        name=s.name, context=s.context, parent=s.parent, resource=s.resource,
        attributes=_redact_attrs(s.attributes),
        events=[Event(e.name, _redact_attrs(e.attributes), e.timestamp) for e in s.events],
        links=s.links, kind=s.kind, status=s.status, start_time=s.start_time, end_time=s.end_time,
        instrumentation_scope=s.instrumentation_scope)


class RedactingExporter(SpanExporter):
    """Обертка над любым экспортером: маскирует секреты во всех спанах перед отправкой."""

    def __init__(self, inner: SpanExporter):
        self.inner = inner

    def export(self, spans) -> SpanExportResult:
        return self.inner.export([redacted_span(s) for s in spans])

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


class JsonlExporter(SpanExporter):
    """Копия каждого завершенного спана в runs/traces/<дата>.jsonl (для отчета и разборов без Phoenix)."""

    def __init__(self, directory: str):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def export(self, spans: list[ReadableSpan]) -> SpanExportResult:
        lines = []
        for s in spans:
            lines.append(json.dumps({
                "trace_id": format(s.context.trace_id, "032x"),
                "span_id": format(s.context.span_id, "016x"),
                "parent_id": format(s.parent.span_id, "016x") if s.parent else None,
                "name": s.name,
                "start": datetime.fromtimestamp(s.start_time / 1e9, timezone.utc).isoformat(),
                "duration_ms": round((s.end_time - s.start_time) / 1e6, 2),
                "status": s.status.status_code.name,
                "attributes": dict(s.attributes or {}),
                "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in s.events],
            }, ensure_ascii=False, default=str))
        if lines:
            path = self.dir / f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
            with _lock, path.open("a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


def setup_tracing(otlp_endpoint: str, trace_dir: str, service_name: str = "nimbus-agent") -> None:
    global _configured
    if _configured:
        return
    install_span_clock()
    provider = TracerProvider(resource=Resource.create({
        "service.name": service_name, "openinference.project.name": PROJECT}))
    if otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(RedactingExporter(OTLPSpanExporter(endpoint=otlp_endpoint))))
    if trace_dir:
        provider.add_span_processor(BatchSpanProcessor(RedactingExporter(JsonlExporter(trace_dir)),
                                                       schedule_delay_millis=1000))
    trace.set_tracer_provider(provider)
    _configured = True


def tracer():
    return trace.get_tracer("nimbus")


def trace_id_hex(span) -> str:
    return format(span.get_span_context().trace_id, "032x")


def set_io(span, input_value=None, output_value=None) -> None:
    if input_value is not None:
        span.set_attribute("input.value", input_value if isinstance(input_value, str) else dumps(input_value))
        span.set_attribute("input.mime_type", "text/plain" if isinstance(input_value, str) else "application/json")
    if output_value is not None:
        span.set_attribute("output.value", output_value if isinstance(output_value, str) else dumps(output_value))
        span.set_attribute("output.mime_type", "text/plain" if isinstance(output_value, str) else "application/json")


def set_llm_messages(span, messages: list[dict]) -> None:
    """Входные сообщения LLM в атрибутах OpenInference (видны в Phoenix как диалог)."""
    for i, m in enumerate(messages):
        span.set_attribute(f"llm.input_messages.{i}.message.role", m["role"])
        content = m.get("content")
        if content:
            span.set_attribute(f"llm.input_messages.{i}.message.content", redact(str(content))[:20000])
        for j, tc in enumerate(m.get("tool_calls") or []):
            span.set_attribute(f"llm.input_messages.{i}.message.tool_calls.{j}.tool_call.function.name", tc["function"]["name"])
            span.set_attribute(f"llm.input_messages.{i}.message.tool_calls.{j}.tool_call.function.arguments",
                               tc["function"]["arguments"])
