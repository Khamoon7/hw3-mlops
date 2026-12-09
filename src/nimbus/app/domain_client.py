"""Клиент учебного HTTP-сервиса. Доверенный контекст (namespace, user_id) берется из аутентификации
приложения, а не из аргументов модели. Модель не передает URL: адреса фиксированы в коде."""
import asyncio
import time
from dataclasses import dataclass

import httpx

from nimbus.app.kb import Principal
from nimbus.settings import settings


class DomainError(Exception):
    def __init__(self, code: str, message: str, *, status: int | None, retryable: bool):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable


@dataclass
class DomainResponse:
    status: int
    body: dict
    attempts: int
    latency_ms: float


class DomainClient:
    def __init__(self, http: httpx.AsyncClient, *, base_url: str, max_attempts: int, timeout_s: float):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.max_attempts = max_attempts
        self.timeout_s = timeout_s

    def _headers(self, p: Principal, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {settings.service_token}", "X-Namespace": p.namespace, "X-User-Id": p.user_id}
        return h | (extra or {})

    async def request(self, method: str, path: str, p: Principal, *, json: dict | None = None,
                      headers: dict | None = None, deadline: float | None = None) -> DomainResponse:
        """Запрос с ограниченными повторами. POST повторяется только с Idempotency-Key."""
        retry_allowed = method == "GET" or bool(headers and headers.get("Idempotency-Key"))
        t0 = time.perf_counter()
        last: DomainError | None = None
        for attempt in range(1, self.max_attempts + 1):
            timeout = self.timeout_s
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise DomainError("deadline_exceeded", "истек общий срок запроса", status=None, retryable=False)
            try:
                r = await self.http.request(method, f"{self.base_url}{path}", json=json,
                                            headers=self._headers(p, headers), timeout=timeout)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = DomainError("upstream_unavailable" if not isinstance(e, httpx.TimeoutException) else "upstream_timeout",
                                   f"{type(e).__name__}: {str(e)[:200]}", status=None, retryable=True)
            else:
                try:
                    body = r.json()
                except ValueError:
                    body = {}
                if r.status_code < 400:
                    return DomainResponse(r.status_code, body, attempt, (time.perf_counter() - t0) * 1000)
                detail = body.get("detail") if isinstance(body, dict) else None
                code = detail.get("code") if isinstance(detail, dict) else f"http_{r.status_code}"
                msg = detail.get("message") if isinstance(detail, dict) else r.text[:200]
                last = DomainError(code, msg, status=r.status_code, retryable=r.status_code >= 500)
            if not last.retryable or not retry_allowed or attempt == self.max_attempts:
                last.attempts = attempt  # type: ignore[attr-defined]
                raise last
            await asyncio.sleep(min(0.2 * attempt, 1.0))
        raise last  # pragma: no cover
