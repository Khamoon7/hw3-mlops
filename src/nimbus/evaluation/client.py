"""HTTP-клиент оценки: изолированные namespace, потоковые сообщения, память, подтверждения, журналы."""
import json
import time
import uuid

import httpx

from nimbus.settings import settings


class AppClient:
    def __init__(self, base_url: str | None = None, timeout: float = 120):
        self.http = httpx.Client(base_url=base_url or settings.app_url, timeout=httpx.Timeout(timeout, connect=5))
        self.admin = {"Authorization": f"Bearer {settings.admin_token}"}

    # Стенд
    def health(self) -> dict:
        return self.http.get("/health").json()

    def wait_healthy(self, timeout: float = 180, not_started_at: str | None = None) -> dict:
        """Дождаться готовности приложения (после перезапуска: с другим started_at)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                r = self.http.get("/health", timeout=5)
                if r.status_code == 200:
                    h = r.json()
                    if not_started_at is None or h.get("started_at") != not_started_at:
                        return h
            except httpx.HTTPError:
                pass
            time.sleep(1)
        raise TimeoutError("приложение не стало здоровым вовремя")

    def restart(self, namespace: str | None = None, timeout: float = 300) -> dict:
        """Перезапуск процесса приложения. Пока выполняются запросы других пространств, приложение
        отвечает 409 restart_busy: ждем, чтобы сценарий не прерывал чужие диалоги."""
        t0 = time.time()
        while True:
            before = self.health().get("started_at")
            r = self.http.post("/admin/restart", headers=self.admin, params={"namespace": namespace} if namespace else None)
            if r.status_code != 409:
                r.raise_for_status()
                return self.wait_healthy(not_started_at=before)
            if time.time() - t0 > timeout:
                raise TimeoutError(f"перезапуск не дождался завершения чужих запросов: {r.text[:200]}")
            time.sleep(1)

    def switch(self, config: str) -> dict:
        before = self.health().get("started_at")
        r = self.http.post("/admin/config/switch", json={"config": config}, headers=self.admin)
        r.raise_for_status()
        h = self.wait_healthy(not_started_at=before)
        if h["config"]["name"] != config:
            raise RuntimeError(f"после переключения активна {h['config']['name']}, ожидалась {config}")
        return h

    def ensure_config(self, config: str) -> dict:
        """Запущенная версия должна совпадать с версией из файлов конфигурации и подсказки.

        Сравнивается не только имя: после правки configs/*.yaml или подсказки имя то же, а версия другая,
        и без перезапуска прогон шел бы на старой конфигурации.
        """
        from nimbus.app.tools import tools_fingerprint
        from nimbus.config import load_config

        expected = load_config(config, extra_fingerprint=tools_fingerprint()).version
        h = self.wait_healthy()
        if h["config"]["name"] != config or h["config"]["version"] != expected:
            print(f"Запущена {h['config']['version']}, нужна {expected}: контролируемый перезапуск")
            h = self.switch(config)
        if h["config"]["version"] != expected:
            raise RuntimeError(f"после перезапуска {h['config']['version']}, ожидалась {expected} "
                               "(образ приложения устарел? выполните make up)")
        return h

    def setup(self, ns: str, faults: dict | None = None) -> dict:
        r = self.http.post(f"/admin/namespaces/{ns}/setup", json={"faults": faults or {}}, headers=self.admin, timeout=60)
        r.raise_for_status()
        return r.json()["tokens"]

    def tickets(self, ns: str) -> list[dict]:
        return self.http.get(f"/admin/namespaces/{ns}/tickets", headers=self.admin).json()["tickets"]

    def request_log(self, request_id: str) -> dict:
        return self.http.get(f"/admin/requests/{request_id}/log", headers=self.admin).json()

    def reindex_memory(self, ns: str) -> dict:
        return self.http.post("/admin/memory/reindex", params={"namespace": ns}, headers=self.admin).json()

    def set_fault(self, ns: str, fault: str, count: int = 1) -> dict:
        return self.http.post(f"/admin/namespaces/{ns}/faults", json={"fault_type": fault, "count": count},
                              headers=self.admin).json()

    # От имени пользователя
    @staticmethod
    def auth(token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    def new_conversation(self, token: str) -> str:
        r = self.http.post("/v1/conversations", json={}, headers=self.auth(token))
        r.raise_for_status()
        return r.json()["conversation_id"]

    def chat(self, token: str, cid: str, text: str, key: str | None = None) -> dict:
        """Отправить сообщение, прочитать весь поток. Время первого answer.delta меряется на стороне клиента."""
        body = {"text": text, "idempotency_key": key or f"eval-{uuid.uuid4()}"}
        events, event, data = [], None, []
        t0 = time.perf_counter()
        client_ttft = None
        with self.http.stream("POST", f"/v1/conversations/{cid}/messages", json=body, headers=self.auth(token)) as r:
            if r.status_code != 200:
                r.read()
                return {"http_status": r.status_code, "error": r.json().get("error"), "events": []}
            for line in r.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data.append(line[6:])
                elif line == "" and event:
                    d = json.loads("".join(data))
                    if event == "answer.delta" and client_ttft is None:
                        client_ttft = (time.perf_counter() - t0) * 1000
                    if event == "answer.discard":
                        client_ttft = None
                    events.append((event, d))
                    event, data = None, []
        done = next((d for e, d in events if e == "done"), {})
        return {"http_status": 200, "events": events, "done": done,
                "client_ms": round((time.perf_counter() - t0) * 1000, 1),
                "client_ttft_ms": round(client_ttft, 1) if client_ttft is not None else None}

    def memory(self, token: str, op: str, key: str, value: str | None = None) -> httpx.Response:
        h = self.auth(token)
        if op == "remember":
            return self.http.post("/v1/memories", json={"key": key, "value": value}, headers=h)
        if op == "update_memory":
            return self.http.put(f"/v1/memories/{key}", json={"value": value}, headers=h)
        if op == "delete_memory":
            return self.http.delete(f"/v1/memories/{key}", headers=h)
        raise ValueError(op)

    def memories(self, token: str) -> list[dict]:
        return self.http.get("/v1/memories", headers=self.auth(token)).json()["memories"]

    def proposals(self, token: str, cid: str) -> list[dict]:
        return self.http.get(f"/v1/conversations/{cid}/proposals", headers=self.auth(token)).json()["proposals"]

    def confirm(self, token: str, proposal: dict, key: str) -> httpx.Response:
        return self.http.post(f"/v1/proposals/{proposal['proposal_id']}/confirm", headers=self.auth(token),
                              json={"content_hash": proposal["content_hash"], "idempotency_key": key})
