"""Тестовый стенд без платных вызовов.

В процессе тестов поднимаются два HTTP-сервера на uvicorn (в отдельных потоках):
- имитатор LLM (nimbus.mockllm) с управляемыми сбоями;
- приложение агента с конфигурацией mock, хэш-эмбеддингами и отдельным корпусом test_hash.
PostgreSQL, Qdrant и учебный HTTP-сервис общие со стендом, но каждый тест работает в своем
изолированном namespace (test-...), поэтому данные основного стенда не меняются.
"""
import asyncio
import json
import threading
import time
import uuid

import httpx
import pytest
import uvicorn

from nimbus.app.embeddings import HashEmbedder
from nimbus.settings import settings

MOCK_PORT = 18090
APP_PORT = 18080
APP = f"http://127.0.0.1:{APP_PORT}"
MOCK = f"http://127.0.0.1:{MOCK_PORT}"
ADMIN = {"Authorization": f"Bearer {settings.admin_token}"}


def _serve(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    t0 = time.time()
    while not server.started:
        if time.time() - t0 > 60 or not thread.is_alive():
            raise RuntimeError(f"сервер на порту {port} не запустился")
        time.sleep(0.05)
    return server


@pytest.fixture(scope="session")
def stack():
    from nimbus.app.main import create_app
    from nimbus.mockllm.main import app as mock_app

    mock = _serve(mock_app, MOCK_PORT)
    app = create_app({"worker": "test", "config_name": "mock", "embedder": HashEmbedder(),
                      "llm_base_url": f"{MOCK}/v1", "llm_api_key": "mock-key", "corpus": "test_hash",
                      "index_on_start": True})
    server = _serve(app, APP_PORT)
    yield app
    server.should_exit = True
    mock.should_exit = True


@pytest.fixture
async def client(stack):
    async with httpx.AsyncClient(base_url=APP, timeout=30) as c:
        yield c


class Env:
    """Изолированный namespace с токенами пользователей и помощники для запросов."""

    def __init__(self, client: httpx.AsyncClient, ns: str, tokens: dict):
        self.c = client
        self.ns = ns
        self.tokens = tokens

    def h(self, user: str) -> dict:
        return {"Authorization": f"Bearer {self.tokens[user]}"}

    async def conversation(self, user: str = "alice") -> str:
        r = await self.c.post("/v1/conversations", json={}, headers=self.h(user))
        r.raise_for_status()
        return r.json()["conversation_id"]

    async def chat(self, user: str, cid: str, text: str, key: str | None = None) -> list[tuple[str, dict]]:
        body = {"text": text} | ({"idempotency_key": key} if key else {})
        events = []
        async with self.c.stream("POST", f"/v1/conversations/{cid}/messages", json=body, headers=self.h(user)) as r:
            if r.status_code != 200:
                await r.aread()
                return [("http_error", {"status": r.status_code, "body": r.json()})]
            events = await read_sse(r)
        return events

    async def tickets(self) -> list[dict]:
        r = await self.c.get(f"/admin/namespaces/{self.ns}/tickets", headers=ADMIN)
        return r.json()["tickets"]

    async def log(self, request_id: str) -> dict:
        r = await self.c.get(f"/admin/requests/{request_id}/log", headers=ADMIN)
        return r.json()


async def read_sse(response: httpx.Response, limit: int | None = None) -> list[tuple[str, dict]]:
    """Прочитать события SSE. Итератор строк сохраняется на ответе: частичное чтение не закрывает поток."""
    it = getattr(response, "_sse_lines", None)
    if it is None:
        it = response._sse_lines = response.aiter_lines()
    events, event, data = [], None, []
    while True:
        try:
            line = await it.__anext__()
        except StopAsyncIteration:
            break
        if line.startswith(":"):
            continue
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data.append(line[6:])
        elif line == "" and event:
            events.append((event, json.loads("\n".join(data))))
            event, data = None, []
            if limit and len(events) >= limit:
                break
    return events


def first(events, name):
    return next((d for e, d in events if e == name), None)


def all_of(events, name):
    return [d for e, d in events if e == name]


@pytest.fixture
async def env(client):
    async def make(faults: dict | None = None) -> Env:
        ns = f"test-{uuid.uuid4().hex[:10]}"
        r = await client.post(f"/admin/namespaces/{ns}/setup", json={"faults": faults or {}}, headers=ADMIN)
        r.raise_for_status()
        return Env(client, ns, r.json()["tokens"])
    return make


@pytest.fixture
async def mock():
    async with httpx.AsyncClient(base_url=MOCK, timeout=10) as c:
        async def script(*steps):
            r = await c.post("/_script", json={"steps": list(steps)})
            r.raise_for_status()

        async def requests():
            return (await c.get("/_requests")).json()

        script.requests = requests
        yield script
        # Не оставляем шаги следующему тесту
        await c.post("/_script", json={"steps": []})


async def wait_status(client, env: Env, user: str, request_id: str, statuses=("cancelled", "failed", "completed"),
                      timeout: float = 15) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = await client.get(f"/v1/requests/{request_id}", headers=env.h(user))
        if r.json()["status"] in statuses:
            return r.json()
        await asyncio.sleep(0.1)
    raise AssertionError("запрос не завершился вовремя")
