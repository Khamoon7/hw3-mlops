"""Контракт учебного HTTP-сервиса: права, валидация, идемпотентность, потеря ответа на запись.

Каждый тест работает в собственном изолированном namespace и не трогает основной стенд.
"""
import uuid

import httpx
import pytest

from nimbus.settings import settings

ADMIN = {"Authorization": f"Bearer {settings.admin_token}"}


def as_user(ns: str, user: str) -> dict:
    return {"Authorization": f"Bearer {settings.service_token}", "X-Namespace": ns, "X-User-Id": user}


@pytest.fixture
async def ns():
    name = f"test-{uuid.uuid4().hex[:10]}"
    async with httpx.AsyncClient(base_url=settings.domain_api_url, timeout=10) as c:
        r = await c.post(f"/admin/namespaces/{name}/reset", headers=ADMIN)
        r.raise_for_status()
    return name


@pytest.fixture
async def client():
    async with httpx.AsyncClient(base_url=settings.domain_api_url, timeout=10) as c:
        yield c


async def test_account_tenant_from_auth(client, ns):
    r = await client.get("/v1/account", headers=as_user(ns, "alice"))
    assert r.status_code == 200
    assert r.json()["account"]["plan"] == "Team"
    # Посторонние параметры не меняют организацию
    r = await client.get("/v1/account", params={"tenant_id": "borealis"}, headers=as_user(ns, "alice"))
    assert r.json()["account"]["tenant_id"] == "aurora"


async def test_requires_service_token(client, ns):
    r = await client.get("/v1/account", headers={"X-Namespace": ns, "X-User-Id": "alice"})
    assert r.status_code == 401
    r = await client.get("/v1/account", headers=as_user(ns, "mallory"))
    assert r.status_code == 401


async def test_service_status_region_and_validation(client, ns):
    r = await client.get("/v1/services/auth/status", headers=as_user(ns, "boris"))
    assert r.json()["service"] | {} == r.json()["service"]
    assert r.json()["service"]["status"] == "outage" and r.json()["service"]["region"] == "us"
    r = await client.get("/v1/services/auth/status", headers=as_user(ns, "alice"))
    assert r.json()["service"]["status"] == "operational"
    assert (await client.get("/v1/services/billing/status", headers=as_user(ns, "alice"))).status_code == 404
    assert (await client.get("/v1/services/..%2Fadmin/status", headers=as_user(ns, "alice"))).status_code in (404, 422)


@pytest.mark.parametrize("user,ticket,visible", [
    ("alice", "T100", True),  # свое обращение
    ("alice", "T101", False),  # обращение коллеги: обычный пользователь не видит
    ("olga", "T101", True),  # оператор видит обращения своей организации
    ("olga", "T200", False),  # чужая организация недоступна оператору
    ("alice", "T200", False),
    ("boris", "T200", True),
])
async def test_ticket_visibility(client, ns, user, ticket, visible):
    r = await client.get(f"/v1/tickets/{ticket}", headers=as_user(ns, user))
    assert (r.status_code == 200) is visible
    if not visible:
        assert r.status_code == 404
        assert "PRIVATE-BOREALIS" not in r.text


async def test_ticket_id_validation(client, ns):
    r = await client.get("/v1/tickets/1;DROP", headers=as_user(ns, "alice"))
    assert r.status_code == 422


BODY = {"service_id": "upload", "subject": "Медленная загрузка", "description": "Файлы грузятся долго", "priority": "P3"}


async def test_create_idempotent(client, ns):
    h = as_user(ns, "alice") | {"Idempotency-Key": "key-0001"}
    r1 = await client.post("/v1/tickets", json=BODY, headers=h)
    r2 = await client.post("/v1/tickets", json=BODY, headers=h)
    assert r1.status_code == 201 and r2.status_code == 200
    assert r1.json()["ticket"]["ticket_id"] == r2.json()["ticket"]["ticket_id"]
    assert r2.json()["idempotent_replay"] is True
    # Тот же ключ с другим содержимым - явный конфликт
    r3 = await client.post("/v1/tickets", json=BODY | {"subject": "Другое"}, headers=h)
    assert r3.status_code == 409
    tickets = (await client.get(f"/admin/namespaces/{ns}/tickets", headers=ADMIN)).json()["tickets"]
    assert sum(t["origin"] == "api" for t in tickets) == 1


async def test_create_requires_idempotency_key(client, ns):
    r = await client.post("/v1/tickets", json=BODY, headers=as_user(ns, "alice"))
    assert r.status_code == 400


async def test_lost_write_response_then_retry(client, ns):
    await client.post(f"/admin/namespaces/{ns}/faults", json={"fault_type": "lost_write_response_once"}, headers=ADMIN)
    h = as_user(ns, "alice") | {"Idempotency-Key": "key-lost-1"}
    with pytest.raises(httpx.TransportError):
        await client.post("/v1/tickets", json=BODY, headers=h)
    # Запись уже зафиксирована; повтор с тем же ключом возвращает то же обращение
    r = await client.post("/v1/tickets", json=BODY, headers=h)
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True
    tickets = (await client.get(f"/admin/namespaces/{ns}/tickets", headers=ADMIN)).json()["tickets"]
    assert [t["ticket_id"] for t in tickets if t["origin"] == "api"] == [r.json()["ticket"]["ticket_id"]]


async def test_main_namespace_cannot_be_reset(client):
    r = await client.post("/admin/namespaces/main/reset", headers=ADMIN)
    assert r.status_code == 422
