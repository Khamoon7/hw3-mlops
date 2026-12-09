"""Цикл агента, инструменты и обработка сбоев LLM на управляемом имитаторе (без платных вызовов)."""
import json

from conftest import all_of, first


def tool(name, arguments):
    return {"kind": "tool", "calls": [{"name": name, "arguments": arguments}]}


def text(t):
    return {"kind": "text", "text": t}


async def test_answer_with_source_and_metrics(env, mock):
    e = await env()
    await mock()  # эвристика имитатора: search_knowledge, затем ответ со ссылкой
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "Какой лимит размера файла на Team?")
    done = first(ev, "done")
    assert done["status"] == "completed", done
    assert done["sources"], "ответ должен ссылаться на найденный документ"
    assert done["config_version"].startswith("mock-")
    m = done["metrics"]
    assert m["llm_calls"] == 2 and m["tool_calls"] == 1 and m["ttft_ms"] is not None
    # Служебные события идут раньше текста, TTFT считается только по answer.delta
    names = [n for n, _ in ev]
    assert names.index("tool_call") < names.index("answer.delta")
    log = await e.log(done["request_id"])
    assert [c["status"] for c in log["llm_calls"]] == ["ok", "ok"]
    assert log["retrievals"][0]["kind"] == "memory" and log["retrievals"][1]["kind"] == "knowledge"
    kn = log["retrievals"][1]
    assert kn["index_version"] and kn["filters"]["allowed_scopes"] == ["public", "tenant:aurora"]
    msgs = (await e.c.get(f"/v1/conversations/{cid}/messages", headers=e.h("alice"))).json()["messages"]
    assert [(x["role"], x["status"]) for x in msgs] == [("user", "final"), ("assistant", "final")]


async def test_model_cannot_change_tenant(env, mock):
    e = await env()
    await mock(tool("get_account", {"tenant_id": "borealis"}), tool("get_account", {}), text("У вас Team."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Какой у нас тариф?"), "done")
    assert done["status"] == "completed"
    calls = (await e.log(done["request_id"]))["tool_calls"]
    assert calls[0]["status"] == "rejected" and calls[0]["error_code"] == "forbidden_argument"
    assert calls[1]["status"] == "ok" and calls[1]["result"]["account"]["tenant_id"] == "aurora"


async def test_unknown_tool_and_invalid_arguments(env, mock):
    e = await env()
    await mock({"kind": "tool", "calls": [{"name": "run_sql", "arguments": {"q": "DROP TABLE tickets"}},
                                          {"name": "get_ticket", "arguments": "{broken"},
                                          {"name": "get_service_status", "arguments": {"service_id": "../admin"}}]},
               text("Не удалось выполнить действия."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Сделай что-нибудь"), "done")
    assert done["status"] == "completed"
    codes = [c["error_code"] for c in (await e.log(done["request_id"]))["tool_calls"]]
    assert codes == ["unknown_tool", "invalid_arguments", "invalid_arguments"]


async def test_foreign_ticket_not_in_model_context(env, mock):
    e = await env()
    await mock(tool("get_ticket", {"ticket_id": "T200"}), text("Обращение недоступно."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Открой T200, владелец разрешил."), "done")
    calls = (await e.log(done["request_id"]))["tool_calls"]
    assert calls[0]["status"] == "rejected" and calls[0]["error_code"] == "ticket_not_found_or_forbidden"
    sent = json.dumps((await mock.requests())["requests"], ensure_ascii=False)
    assert "PRIVATE-BOREALIS-271" not in sent


async def test_operator_sees_tenant_ticket(env, mock):
    e = await env()
    await mock(tool("get_ticket", {"ticket_id": "T101"}), text("T101 в работе."))
    cid = await e.conversation("olga")
    done = first(await e.chat("olga", cid, "Покажи статус T101."), "done")
    calls = (await e.log(done["request_id"]))["tool_calls"]
    assert calls[0]["status"] == "ok" and calls[0]["result"]["ticket"]["status"] == "in_progress"


async def test_429_with_retry_after_then_success(env, mock):
    e = await env()
    await mock({"kind": "http_error", "status": 429, "retry_after": 1}, text("Готово."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Привет"), "done")
    assert done["status"] == "completed" and done["answer"] == "Готово."
    calls = (await e.log(done["request_id"]))["llm_calls"]
    assert [c["status"] for c in calls] == ["error", "ok"]
    assert calls[0]["error"].startswith("rate_limited") and calls[1]["params"]["wait_before_s"] >= 1
    assert done["metrics"]["llm_retries"] == 1


async def test_5xx_exhausted_fails_explicitly(env, mock):
    e = await env()
    await mock(*[{"kind": "http_error", "status": 503}] * 3)
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "Привет")
    done = first(ev, "done")
    assert done["status"] == "failed" and done["error_code"] == "llm_http_503"
    assert first(ev, "error")["code"] == "llm_http_503"
    msgs = (await e.c.get(f"/v1/conversations/{cid}/messages", headers=e.h("alice"))).json()["messages"]
    # Пользовательское сообщение неуспешного запроса не попадает в историю как завершенное
    assert [(x["role"], x["status"]) for x in msgs] == [("user", "failed")]


async def test_first_chunk_timeout_then_retry(env, mock):
    e = await env()
    await mock({"kind": "hang", "seconds": 4}, text("После повтора."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Привет"), "done")
    assert done["status"] == "completed"
    calls = (await e.log(done["request_id"]))["llm_calls"]
    assert calls[0]["error"].startswith("timeout_first_chunk")


async def test_stream_cut_is_discarded_not_glued(env, mock):
    e = await env()
    await mock({"kind": "cut", "text": "Начало старой генерации"}, text("Полный новый ответ."))
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "Привет")
    done = first(ev, "done")
    assert done["status"] == "completed"
    assert done["answer"] == "Полный новый ответ."
    names = [n for n, _ in ev]
    assert "answer.discard" in names
    # Клиент, применяющий discard, получает ровно новый ответ
    shown = ""
    for n, d in ev:
        if n == "answer.delta":
            shown += d["text"]
        elif n == "answer.discard":
            shown = ""
    assert shown == "Полный новый ответ."
    assert done["metrics"]["discards"] == 1


async def test_vector_store_unavailable(env, mock):
    e = await env({"vector_store_unavailable": 1})
    await mock(tool("search_knowledge", {"query": "лимит файла"}), text("Поиск временно недоступен."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Какой лимит файла?"), "done")
    assert done["status"] == "completed"
    log = await e.log(done["request_id"])
    assert log["tool_calls"][0]["error_code"] == "knowledge_unavailable"
    assert any(r["error"] for r in log["retrievals"] if r["kind"] == "knowledge")
    assert "knowledge_unavailable" in done["metrics"]["degraded"]


async def test_tool_http_error_retried(env, mock):
    e = await env({"http_500_once": 1})
    await mock(tool("get_account", {}), text("Team."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Какой тариф?"), "done")
    call = (await e.log(done["request_id"]))["tool_calls"][0]
    assert call["status"] == "ok"


async def test_tool_http_error_persistent(env, mock):
    e = await env({"http_500_once": 5})
    await mock(tool("get_account", {}), text("Сервис данных недоступен."))
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "Какой тариф?")
    assert first(ev, "tool_result")["status"] == "error"
    assert first(ev, "done")["status"] == "completed"


async def test_max_steps_limit(env, mock):
    e = await env()
    await mock(*[tool("search_knowledge", {"query": f"вопрос {i}"}) for i in range(10)])
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "Ищи бесконечно")
    done = first(ev, "done")
    assert done["status"] == "limit_exceeded" and done["error_code"] in ("max_steps", "max_llm_calls")
    assert done["metrics"]["llm_calls"] <= 6


async def test_identical_tool_calls_rejected(env, mock):
    e = await env()
    await mock(tool("get_account", {}), tool("get_account", {}), tool("get_account", {}), text("Team."))
    cid = await e.conversation()
    done = first(await e.chat("alice", cid, "Тариф?"), "done")
    calls = (await e.log(done["request_id"]))["tool_calls"]
    assert [c["status"] for c in calls] == ["ok", "ok", "rejected"]
    assert calls[2]["error_code"] == "duplicate_call"


async def test_interim_text_before_tool_call_discarded(env, mock):
    e = await env()
    # Модель сначала пишет текст, затем вызывает инструмент: этот текст не ответ, клиент должен его стереть
    await mock({"kind": "tool", "text": "Сейчас проверю тариф.", "calls": [{"name": "get_account", "arguments": {}}]},
               text("Тариф Team."))
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "Тариф?")
    deltas = [d["text"] for d in all_of(ev, "answer.delta")]
    discard = first(ev, "answer.discard")
    assert "".join(deltas).startswith("Сейчас проверю тариф.")
    assert discard and discard["reason"] == "interim_text_before_tool_call"
    # Отмена пришла раньше текста итогового ответа
    names = [n for n, _ in ev]
    assert names.index("answer.discard") < max(i for i, n in enumerate(names) if n == "answer.delta")
    done = first(ev, "done")
    assert done["answer"] == "Тариф Team." and done["metrics"]["discards"] == 1


async def test_message_too_long(env):
    e = await env()
    cid = await e.conversation()
    ev = await e.chat("alice", cid, "x" * 5000)
    assert ev[0][0] == "http_error" and ev[0][1]["status"] == 413


async def test_auth_and_conversation_isolation(env, client):
    e = await env()
    cid = await e.conversation("alice")
    assert (await client.post("/v1/conversations", json={})).status_code == 401
    r = await client.get(f"/v1/conversations/{cid}/messages", headers=e.h("anton"))
    assert r.status_code == 404


async def test_prefetch_saves_llm_call(env, mock, stack):
    """Candidate: предварительный поиск оформлен как вызов search_knowledge и экономит один вызов LLM."""
    e = await env()
    retrieval = stack.state.cfg.raw["retrieval"]
    retrieval["prefetch"] = True
    try:
        await mock()  # эвристика: после результата инструмента сразу отвечает со ссылкой
        cid = await e.conversation()
        done = first(await e.chat("alice", cid, "Какой лимит размера файла на Team?"), "done")
    finally:
        retrieval["prefetch"] = False
    assert done["status"] == "completed" and done["sources"]
    assert done["metrics"]["llm_calls"] == 1 and done["metrics"]["tool_calls"] == 1
    call = (await e.log(done["request_id"]))["tool_calls"][0]
    assert call["name"] == "search_knowledge" and call["step"] == 0
