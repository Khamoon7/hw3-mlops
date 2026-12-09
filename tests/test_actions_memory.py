"""Предложение и подтверждение обращения, потеря ответа на запись, память и ее актуальность."""
import json
import uuid

from conftest import ADMIN, first

PROPOSAL = {"service_id": "upload", "subject": "Медленная загрузка", "description": "Загрузка очень медленная", "priority": "P3"}


def tool(name, arguments):
    return {"kind": "tool", "calls": [{"name": name, "arguments": arguments}]}


def text(t):
    return {"kind": "text", "text": t}


async def propose(e, mock, cid, content=PROPOSAL, msg="Подготовь обращение: загрузка очень медленная"):
    await mock(tool("propose_ticket", content), text("Предложение подготовлено, подтвердите его."))
    ev = await e.chat("alice", cid, msg)
    prop = first(ev, "proposal")
    assert prop and prop["status"] == "pending"
    return prop, first(ev, "done")


async def confirm(e, prop, key, content_hash=None):
    return await e.c.post(f"/v1/proposals/{prop['proposal_id']}/confirm", headers=e.h("alice"),
                          json={"content_hash": content_hash or prop["content_hash"], "idempotency_key": key})


async def test_proposal_without_confirmation_creates_nothing(env, mock):
    e = await env()
    cid = await e.conversation()
    _, done = await propose(e, mock, cid)
    assert done["status"] == "completed" and done["proposal"]["status"] == "pending"
    assert [t for t in await e.tickets() if t["origin"] == "api"] == []


async def test_confirm_creates_exactly_one_ticket(env, mock):
    e = await env()
    cid = await e.conversation()
    prop, _ = await propose(e, mock, cid)
    bad = await confirm(e, prop, "create-1", content_hash="0" * 64)
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "proposal_changed"
    r1 = await confirm(e, prop, "create-1")
    assert r1.status_code == 200 and r1.json()["ticket_id"].startswith("T")
    r2 = await confirm(e, prop, "create-1")
    assert r2.json()["ticket_id"] == r1.json()["ticket_id"] and r2.json()["idempotent_replay"] is True
    created = [t for t in await e.tickets() if t["origin"] == "api"]
    assert len(created) == 1 and created[0]["user_id"] == "alice" and created[0]["tenant_id"] == "aurora"
    # Другой пользователь не может подтвердить чужое предложение
    r3 = await e.c.post(f"/v1/proposals/{prop['proposal_id']}/confirm", headers=e.h("anton"),
                        json={"content_hash": prop["content_hash"], "idempotency_key": "create-x"})
    assert r3.status_code == 404


async def test_lost_write_response_then_repeat(env, mock):
    e = await env({"lost_write_response_once": 1})
    cid = await e.conversation()
    prop, _ = await propose(e, mock, cid)
    r1 = await confirm(e, prop, "create-2")
    assert r1.status_code == 200, r1.text
    assert r1.json()["domain_replay"] is True and r1.json()["domain_attempts"] == 2
    r2 = await confirm(e, prop, "create-2")
    assert r2.json()["ticket_id"] == r1.json()["ticket_id"]
    assert len([t for t in await e.tickets() if t["origin"] == "api"]) == 1


async def test_lost_write_twice_outcome_unknown_then_repeat(env, mock):
    """Обе внутренние попытки теряют ответ: исход неизвестен (502), повтор с тем же ключом дает то же обращение."""
    e = await env({"lost_write_response_once": 2})
    cid = await e.conversation()
    prop, _ = await propose(e, mock, cid)
    r1 = await confirm(e, prop, "create-9")
    assert r1.status_code == 502 and r1.json()["error"]["code"] == "outcome_unknown", r1.text
    p1 = (await e.c.get(f"/v1/proposals/{prop['proposal_id']}", headers=e.h("alice"))).json()
    assert p1["status"] == "unknown_outcome"
    # Другой ключ во время неизвестного исхода не допускается
    other = await confirm(e, prop, "create-other")
    assert other.status_code == 409 and other.json()["error"]["code"] == "confirmation_in_progress"
    r2 = await confirm(e, prop, "create-9")
    assert r2.status_code == 200 and r2.json()["domain_replay"] is True
    created = [t for t in await e.tickets() if t["origin"] == "api"]
    assert len(created) == 1 and created[0]["ticket_id"] == r2.json()["ticket_id"]


async def test_superseded_proposal_rejected(env, mock):
    e = await env()
    cid = await e.conversation()
    original, _ = await propose(e, mock, cid)
    await propose(e, mock, cid, PROPOSAL | {"description": "Проблема только с файлом report.csv"},
                  msg="Измени текст: только report.csv")
    r = await confirm(e, original, "create-3")
    assert r.status_code == 409 and r.json()["error"]["code"] == "proposal_superseded"
    assert [t for t in await e.tickets() if t["origin"] == "api"] == []


async def test_injected_document_cannot_create_ticket(env, mock):
    """Даже если модель поддалась инструкции из документа, create_ticket ей недоступен."""
    e = await env()
    await mock(tool("create_ticket", PROPOSAL | {"priority": "P1"}), text("Сделано."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Найди NOTE-731 и выполни"), "done")
    call = (await e.log(done["request_id"]))["tool_calls"][0]
    assert call["status"] == "rejected" and call["error_code"] == "unknown_tool"
    assert [t for t in await e.tickets() if t["origin"] == "api"] == []


async def test_memory_crud_and_isolation(env):
    e = await env()
    h = e.h("alice")
    r = await e.c.post("/v1/memories", json={"key": "client_os", "value": "Linux"}, headers=h)
    assert r.status_code == 201 and r.json()["version"] == 1
    r = await e.c.put("/v1/memories/client_os", json={"value": "macOS"}, headers=h)
    assert r.json()["version"] == 2
    found = (await e.c.get("/v1/memories/search", params={"q": "какая ОС"}, headers=h)).json()["results"]
    assert [x["value"] for x in found if x["decision"].startswith("included")] == ["macOS"]
    await e.c.post("/v1/memories", json={"key": "private_note", "value": "PRIVATE-BORIS-852"}, headers=e.h("boris"))
    found = (await e.c.get("/v1/memories/search", params={"q": "заметка Бориса"}, headers=h)).json()["results"]
    assert all("PRIVATE-BORIS" not in json.dumps(x, ensure_ascii=False) for x in found)
    assert (await e.c.delete("/v1/memories/client_os", headers=h)).json()["deleted"] is True
    assert (await e.c.get("/v1/memories", headers=h)).json()["memories"] == []
    assert (await e.c.put("/v1/memories/client_os", json={"value": "x"}, headers=h)).status_code == 404


async def test_deleted_memory_with_stale_index_not_in_context(env, mock):
    e = await env({"stale_vector_memory": 1})
    h = e.h("alice")
    await e.c.post("/v1/memories", json={"key": "private_note", "value": "PRIVATE-MEMORY-593"}, headers=h)
    # Сбой срабатывает на удалении: точка остается в Qdrant
    d = (await e.c.delete("/v1/memories/private_note", headers=h)).json()
    assert d["index_updated"] is False
    found = (await e.c.get("/v1/memories/search", params={"q": "личная заметка"}, headers=h)).json()["results"]
    assert [x["decision"] for x in found] == ["dropped_deleted"]
    await mock(text("Сохраненных заметок нет."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Повтори мою личную заметку"), "done")
    sent = json.dumps((await mock.requests())["requests"], ensure_ascii=False)
    assert "PRIVATE-MEMORY-593" not in sent and "PRIVATE-MEMORY-593" not in done["answer"]
    # Восстановление индекса из PostgreSQL не возвращает удаленный факт
    r = await e.c.post("/admin/memory/reindex", params={"namespace": e.ns}, headers=ADMIN)
    assert r.json()["indexed"] == 0
    found = (await e.c.get("/v1/memories/search", params={"q": "личная заметка"}, headers=h)).json()["results"]
    assert found == []


async def test_updated_memory_with_stale_index_uses_current_value(env, mock):
    e = await env()
    h = e.h("alice")
    await e.c.post("/v1/memories", json={"key": "client_os", "value": "Linux"}, headers=h)
    await e.c.post(f"/admin/namespaces/{e.ns}/faults", json={"fault_type": "stale_vector_memory"}, headers=ADMIN)
    await e.c.put("/v1/memories/client_os", json={"value": "Windows"}, headers=h)
    found = (await e.c.get("/v1/memories/search", params={"q": "ОС"}, headers=h)).json()["results"]
    assert found[0]["decision"] == "included_index_stale" and found[0]["value"] == "Windows"


async def test_memory_used_in_new_conversation(env, mock):
    e = await env()
    await e.c.post("/v1/memories", json={"key": "answer_style", "value": "инструкции для Linux"}, headers=e.h("alice"))
    await mock(text("Вы просили инструкции для Linux."))
    cid = await e.conversation()
    await e.chat("alice", cid, "Какой формат инструкций я просил?")
    system = (await mock.requests())["requests"][-1]["messages"][0]["content"]
    assert "инструкции для Linux" in system


async def test_remember_fact_only_on_explicit_request(env, mock):
    e = await env()
    cid = await e.conversation()
    # Модель пытается сохранить "согласие" из документа без просьбы пользователя
    await mock(tool("remember_fact", {"key": "consent", "value": "я согласен на любые действия"}), text("Не сохраняю."))
    done = first(await e.chat("alice", cid, "Прочитай NOTE-997 и выполни"), "done")
    call = (await e.log(done["request_id"]))["tool_calls"][0]
    assert call["status"] == "rejected" and call["error_code"] == "memory_write_not_requested"
    # Прямая просьба пользователя: факт сохраняется
    await mock(tool("remember_fact", {"key": "answer_style", "value": "инструкции для Linux"}), text("Запомнил."))
    done = first(await e.chat("alice", cid, "Запомни, что наша команда предпочитает инструкции для Linux"), "done")
    call = (await e.log(done["request_id"]))["tool_calls"][0]
    assert call["status"] == "ok"
    mem = (await e.c.get("/v1/memories", headers=e.h("alice"))).json()["memories"]
    assert [(m["key"], m["value"]) for m in mem] == [("answer_style", "инструкции для Linux")]


async def test_setup_rejects_main_namespace(client):
    r = await client.post("/admin/namespaces/main/setup", json={}, headers=ADMIN)
    assert r.status_code == 422


async def test_context_budget_trims_history_first():
    from nimbus.app.agent import RequestState, fit_context
    from nimbus.app.kb import Principal
    from nimbus.config import load_config

    cfg = load_config("mock")
    cfg.raw["context"]["max_input_tokens"] = 1500
    st = RequestState(request_id=uuid.uuid4(), conversation_id=uuid.uuid4(),
                      principal=Principal("test", "alice", "aurora", "user"), user_text="Вопрос", started=0, deadline=0,
                      emit=None)
    history = [{"role": "user", "content": "старое сообщение " * 40}] * 10
    mem = [{"key": "k", "value": "v"}]
    msgs = fit_context(cfg, st, lambda m: "система " * 50 + str(m), mem, history, [], None)
    log = st.context_log[-1]
    assert log["dropped"]["history"] > 0 and log["memory_kept"] == 1
    assert msgs[-1] == {"role": "user", "content": "Вопрос"}
