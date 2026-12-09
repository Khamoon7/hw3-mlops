"""Клиент LLM (OpenAI-совместимый протокол): поток, повторы, таймауты, учет токенов и стоимости.

Политика повторов:
- 429: ждем Retry-After (если он укладывается в общий срок запроса), иначе экспоненциальная пауза;
- 5xx, обрыв соединения, таймаут первого фрагмента или простоя: пауза и новая попытка;
- 4xx кроме 408/409/429: без повторов (ошибка запроса, повтор не поможет);
- если часть текста уже ушла пользователю, а генерация оборвалась, вызывающий код получает
  событие discard и новая генерация начинается с нуля (начало старой не склеивается с новой).
Все попытки ограничены llm_max_attempts и общим сроком запроса (deadline).
"""
import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
import openai
from openai import AsyncOpenAI

try:
    # Новые версии openai SDK работают поверх httpx2: его транспортные ошибки тоже повторяемые
    import httpx2
    TRANSPORT_ERRORS: tuple = (httpx.TransportError, httpx2.TransportError)
except ImportError:  # pragma: no cover
    TRANSPORT_ERRORS = (httpx.TransportError,)


class LLMError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool, status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status = status
        self.retry_after = retry_after


class DeadlineExceeded(Exception):
    pass


@dataclass
class ToolCallOut:
    id: str
    name: str
    arguments: str


@dataclass
class LLMResult:
    content: str
    tool_calls: list[ToolCallOut]
    finish_reason: str | None
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    cached_tokens: int | None
    cost_usd: float | None
    provider: str | None
    model: str | None
    first_chunk_ms: float | None
    first_content_ms: float | None
    latency_ms: float


@dataclass
class AttemptRecord:
    """Одна попытка вызова: попадает в журнал llm_calls и в трассу."""
    attempt: int
    status: str
    started: float
    result: LLMResult | None = None
    error_code: str | None = None
    error: str | None = None
    http_status: int | None = None
    wait_before_s: float = 0.0
    discarded_output: bool = False
    extra: dict = field(default_factory=dict)


def _retry_after(headers: httpx.Headers | None) -> float | None:
    if not headers:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def classify(exc: BaseException) -> LLMError:
    """Привести исключения SDK и транспорта к единому виду с признаком повторяемости."""
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, openai.RateLimitError):
        return LLMError("rate_limited", str(exc)[:300], retryable=True, status=429,
                        retry_after=_retry_after(exc.response.headers if exc.response is not None else None))
    if isinstance(exc, openai.APIStatusError):
        st = exc.status_code
        retryable = st >= 500 or st in (408, 409)
        return LLMError(f"http_{st}", str(exc)[:300], retryable=retryable, status=st,
                        retry_after=_retry_after(exc.response.headers if exc.response is not None else None))
    if isinstance(exc, (openai.APITimeoutError, asyncio.TimeoutError, TimeoutError)):
        return LLMError("timeout", str(exc)[:300] or "timeout", retryable=True)
    if isinstance(exc, (openai.APIConnectionError, *TRANSPORT_ERRORS)):
        return LLMError("connection_error", str(exc)[:300], retryable=True)
    if isinstance(exc, openai.APIError):
        # Например, обрыв потока посередине (SDK сообщает его как APIError)
        return LLMError("stream_error", str(exc)[:300], retryable=True)
    return LLMError("unexpected", f"{type(exc).__name__}: {str(exc)[:300]}", retryable=False)


class LLMClient:
    def __init__(self, *, base_url: str, api_key: str, model_cfg: dict, timeouts: dict, retries: dict,
                 max_concurrency: int):
        self.model_cfg = model_cfg
        self.timeouts = timeouts
        self.retries = retries
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.client = AsyncOpenAI(
            base_url=base_url, api_key=api_key or "missing", max_retries=0,
            # Таймауты чтения контролирует сам цикл чтения потока (первый фрагмент и простой)
            timeout=openai.Timeout(timeout=None, connect=timeouts["llm_connect_s"]),
        )

    @property
    def model(self) -> str:
        return self.model_cfg["model"]

    def params(self, max_tokens: int) -> dict:
        """Параметры генерации, которые записываются в журнал и трассу."""
        m = self.model_cfg
        return {"model": m["model"], "temperature": m.get("temperature"), "top_p": m.get("top_p"),
                "seed": m.get("seed"), "max_tokens": max_tokens, "reasoning": m.get("reasoning"),
                "provider_routing": m.get("provider_routing")}

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        p = self.model_cfg.get("pricing") or {}
        return (input_tokens * p.get("input_per_mtok", 0) + output_tokens * p.get("output_per_mtok", 0)) / 1e6

    async def _stream_once(self, messages: list[dict], tools: list[dict] | None, max_tokens: int,
                           deadline: float, on_delta: Callable[[str], Awaitable[None]]) -> LLMResult:
        m = self.model_cfg
        extra_body: dict[str, Any] = {}
        if m.get("provider_routing"):
            extra_body["provider"] = m["provider_routing"]
        if m.get("reasoning") is not None:
            extra_body["reasoning"] = m["reasoning"]
        kwargs: dict[str, Any] = dict(
            model=m["model"], messages=messages, stream=True, max_tokens=max_tokens,
            temperature=m.get("temperature"), top_p=m.get("top_p"), stream_options={"include_usage": True},
            extra_body=extra_body or None,
        )
        if m.get("seed") is not None:
            kwargs["seed"] = m["seed"]
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        t0 = time.perf_counter()
        first_chunk = first_content = None
        content_parts: list[str] = []
        calls: dict[int, dict] = {}
        finish = usage = provider = model_name = None

        def remaining() -> float:
            r = deadline - time.monotonic()
            if r <= 0:
                raise DeadlineExceeded()
            return r

        stream = await asyncio.wait_for(self.client.chat.completions.create(**kwargs),
                                        timeout=min(self.timeouts["llm_first_chunk_s"], remaining()))
        try:
            it = stream.__aiter__()
            while True:
                limit = self.timeouts["llm_first_chunk_s"] if first_chunk is None else self.timeouts["llm_idle_s"]
                try:
                    chunk = await asyncio.wait_for(it.__anext__(), timeout=min(limit, remaining()))
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    if deadline - time.monotonic() <= 0:
                        raise DeadlineExceeded()
                    stage = "first_chunk" if first_chunk is None else "idle"
                    raise LLMError(f"timeout_{stage}", f"нет данных от модели дольше {limit} с", retryable=True)
                if first_chunk is None:
                    first_chunk = (time.perf_counter() - t0) * 1000
                provider = getattr(chunk, "provider", None) or provider
                model_name = chunk.model or model_name
                if chunk.usage:
                    usage = chunk.usage
                for ch in chunk.choices or []:
                    d = ch.delta
                    if d is not None and d.content:
                        if first_content is None:
                            first_content = (time.perf_counter() - t0) * 1000
                        content_parts.append(d.content)
                        await on_delta(d.content)
                    for tc in (d.tool_calls or []) if d is not None else []:
                        slot = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
                        if tc.id:
                            slot["id"] = tc.id
                        if tc.function is not None:
                            if tc.function.name:
                                slot["name"] += tc.function.name
                            if tc.function.arguments:
                                slot["arguments"] += tc.function.arguments
                    if ch.finish_reason:
                        finish = ch.finish_reason
        finally:
            # Закрываем поток: при отмене соединение с провайдером разрывается
            await stream.close()

        if finish is None:
            raise LLMError("stream_truncated", "поток завершился без finish_reason", retryable=True)

        def usage_field(obj, *names):
            for n in names:
                obj = getattr(obj, n, None) if not isinstance(obj, dict) else obj.get(n)
                if obj is None:
                    return None
            return obj

        cost = None
        if usage is not None:
            raw_cost = getattr(usage, "cost", None)
            if raw_cost is None and getattr(usage, "model_extra", None):
                raw_cost = usage.model_extra.get("cost")
            cost = float(raw_cost) if raw_cost is not None else None
        return LLMResult(
            content="".join(content_parts),
            tool_calls=[ToolCallOut(id=c["id"] or f"call_{i}", name=c["name"], arguments=c["arguments"] or "{}")
                        for i, c in sorted(calls.items())],
            finish_reason=finish,
            input_tokens=usage_field(usage, "prompt_tokens"),
            output_tokens=usage_field(usage, "completion_tokens"),
            reasoning_tokens=usage_field(usage, "completion_tokens_details", "reasoning_tokens"),
            cached_tokens=usage_field(usage, "prompt_tokens_details", "cached_tokens"),
            cost_usd=cost,
            provider=provider,
            model=model_name,
            first_chunk_ms=first_chunk,
            first_content_ms=first_content,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )

    async def call(self, messages: list[dict], tools: list[dict] | None, *, max_tokens: int, deadline: float,
                   on_delta: Callable[[str], Awaitable[None]], on_discard: Callable[[str], Awaitable[None]],
                   on_attempt: Callable[[AttemptRecord], Awaitable[None]],
                   before_attempt: Callable[[int], None]) -> LLMResult:
        """Вызов с повторами. on_attempt получает каждую попытку (и неуспешные) для журнала и трассы.

        before_attempt(n) вызывается перед КАЖДОЙ попыткой, включая первую: цикл агента учитывает
        попытку в бюджете вызовов LLM и заново проверяет оценку стоимости. Если бюджет не позволяет
        повтор, исключение before_attempt превращается в итоговую ошибку провайдера с пояснением.
        Ожидание свободного места в очереди к провайдеру ограничено общим сроком запроса.
        """
        max_attempts = self.retries["llm_max_attempts"]
        attempt = 0
        wait_s = 0.0
        last_err: LLMError | None = None
        while True:
            attempt += 1
            try:
                before_attempt(attempt)
            except Exception as e:  # noqa: BLE001 - отказ бюджета
                if last_err is None:
                    raise
                raise LLMError(last_err.code, f"{last_err}; повтор не выполнен: {e}", retryable=False,
                               status=last_err.status, retry_after=last_err.retry_after) from e
            emitted = False

            async def tracked_delta(text: str) -> None:
                nonlocal emitted
                emitted = True
                await on_delta(text)

            rec = AttemptRecord(attempt=attempt, status="running", started=time.perf_counter(), wait_before_s=wait_s)
            queued = time.perf_counter()
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DeadlineExceeded()
                try:
                    await asyncio.wait_for(self.semaphore.acquire(), timeout=remaining)
                except asyncio.TimeoutError:
                    rec.extra["queue_ms"] = round((time.perf_counter() - queued) * 1000, 1)
                    raise DeadlineExceeded() from None
                try:
                    rec.extra["queue_ms"] = round((time.perf_counter() - queued) * 1000, 1)
                    result = await self._stream_once(messages, tools, max_tokens, deadline, tracked_delta)
                finally:
                    self.semaphore.release()
                rec.status = "ok"
                rec.result = result
                await on_attempt(rec)
                return result
            except DeadlineExceeded:
                rec.status = "deadline"
                rec.error_code = "deadline_exceeded"
                rec.discarded_output = emitted
                if emitted:
                    await on_discard("deadline_exceeded")
                await on_attempt(rec)
                raise
            except asyncio.CancelledError:
                rec.status = "cancelled"
                rec.error_code = "cancelled"
                rec.discarded_output = emitted
                await asyncio.shield(on_attempt(rec))
                raise
            except Exception as e:  # noqa: BLE001 - классифицируем любые ошибки провайдера
                err = classify(e)
                rec.status = "error"
                rec.error_code = err.code
                rec.error = str(err)
                rec.http_status = err.status
                rec.discarded_output = emitted
                if emitted:
                    # Частичный ответ отменяется явно: клиент стирает уже показанный текст
                    await on_discard(err.code)
                await on_attempt(rec)
                if not err.retryable or attempt >= max_attempts:
                    raise err
                last_err = err
                base = self.retries["llm_backoff_base_s"] * (2 ** (attempt - 1))
                wait_s = min(self.retries["llm_backoff_max_s"], base) * (0.5 + random.random() / 2)
                if err.retry_after is not None:
                    wait_s = max(wait_s, err.retry_after)
                if time.monotonic() + wait_s >= deadline:
                    # Ожидание по Retry-After не укладывается в общий срок запроса
                    raise LLMError(err.code, f"{err}; ожидание {wait_s:.1f} с не укладывается в срок запроса",
                                   retryable=False, status=err.status, retry_after=err.retry_after) from e
                await asyncio.sleep(wait_s)


def parse_tool_arguments(raw: str) -> tuple[dict | None, str | None]:
    try:
        val = json.loads(raw or "{}")
    except json.JSONDecodeError as e:
        return None, f"аргументы не являются JSON: {e.msg}"
    if not isinstance(val, dict):
        return None, "аргументы должны быть JSON-объектом"
    return val, None
