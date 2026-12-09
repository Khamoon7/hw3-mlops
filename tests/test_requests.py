"""Состояния запроса: параллельные сообщения, обрыв потока, отмена, идемпотентный повтор, перезапуск."""
import asyncio
import uuid

from conftest import first, read_sse, wait_status


def text(t, **kw):
    return {"kind": "text", "text": t} | kw


async def test_second_message_in_same_conversation_conflicts(env, mock, client):
    e = await env()
    await mock(text("медленный ответ из нескольких слов подряд", kind="slow_text", delay=0.3), text("Другой диалог."))
    cid = await e.conversation()
    cid2 = await e.conversation()
    async with client.stream("POST", f"/v1/conversations/{cid}/messages", json={"text": "первый"}, headers=e.h("alice")) as r1:
        first_events = await read_sse(r1, limit=1)
        rid = first_events[0][1]["request_id"]
        r2 = await client.post(f"/v1/conversations/{cid}/messages", json={"text": "второй"}, headers=e.h("alice"))
        assert r2.status_code == 409 and r2.json()["error"]["code"] == "conversation_busy"
        # Другой диалог обрабатывается параллельно
        done = first(await e.chat("alice", cid2, "параллельный"), "done")
        assert done["status"] == "completed"
        rest = await read_sse(r1)
    assert first(rest, "done")["status"] == "completed"
    assert (await wait_status(client, e, "alice", rid))["status"] == "completed"


async def test_client_disconnect_cancels_request(env, mock, client):
    e = await env()
    await mock(text("очень длинный ответ " * 20, kind="slow_text", delay=0.2))
    cid = await e.conversation()
    async with client.stream("POST", f"/v1/conversations/{cid}/messages", json={"text": "Привет"}, headers=e.h("alice")) as r:
        events = []
        async for chunk in read_until_delta(r):
            events.append(chunk)
        rid = events[0][1]["request_id"]
    # Соединение закрыто клиентом посреди ответа
    req = await wait_status(client, e, "alice", rid, statuses=("cancelled",))
    assert req["error_code"] == "client_disconnected"
    msgs = (await client.get(f"/v1/conversations/{cid}/messages", headers=e.h("alice"))).json()["messages"]
    statuses = {(m["role"], m["status"]) for m in msgs}
    assert ("assistant", "final") not in statuses and ("assistant", "cancelled") in statuses
    # Диалог свободен для следующего запроса, частичный ответ не попал в историю
    await mock(text("Новый ответ."))
    done = first(await e.chat("alice", cid, "Еще раз"), "done")
    assert done["status"] == "completed"
    sent = (await mock.requests())["requests"][-1]["messages"]
    assert not any(m["role"] == "assistant" for m in sent)


async def read_until_delta(r):
    event = None
    import json
    data = []
    async for line in r.aiter_lines():
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data.append(line[6:])
        elif line == "" and event:
            yield (event, json.loads("".join(data)))
            if event == "answer.delta":
                return
            event, data = None, []


async def test_explicit_cancel(env, mock, client):
    e = await env()
    await mock(text("длинный ответ " * 30, kind="slow_text", delay=0.2))
    cid = await e.conversation()
    async with client.stream("POST", f"/v1/conversations/{cid}/messages", json={"text": "Привет"}, headers=e.h("alice")) as r:
        head = await read_sse(r, limit=1)
        rid = head[0][1]["request_id"]
        await asyncio.sleep(0.5)
        c = await client.post(f"/v1/requests/{rid}/cancel", headers=e.h("alice"))
        assert c.json()["status"] == "cancelled"
        rest = await read_sse(r)
    done = first(rest, "done")
    assert done["status"] == "cancelled" and done["error_code"] == "user_cancelled"


async def test_idempotent_replay_and_key_conflict(env, mock):
    e = await env()
    await mock(text("Ответ один."))
    cid = await e.conversation()
    key = f"msg-{uuid.uuid4().hex}"
    d1 = first(await e.chat("alice", cid, "Вопрос", key=key), "done")
    n_llm = len((await mock.requests())["requests"])
    ev2 = await e.chat("alice", cid, "Вопрос", key=key)
    d2 = first(ev2, "done")
    assert d2["replay"] is True and d2["answer"] == d1["answer"] and d2["request_id"] == d1["request_id"]
    assert len((await mock.requests())["requests"]) == n_llm, "повтор не вызывает модель"
    ev3 = await e.chat("alice", cid, "Другой вопрос", key=key)
    assert ev3[0][1]["status"] == 409 and ev3[0][1]["body"]["error"]["code"] == "idempotency_key_reused"


async def test_retry_after_failure_is_new_attempt(env, mock):
    e = await env()
    await mock(*[{"kind": "http_error", "status": 500}] * 3, text("Со второй попытки."))
    cid = await e.conversation()
    key = f"msg-{uuid.uuid4().hex}"
    d1 = first(await e.chat("alice", cid, "Вопрос", key=key), "done")
    assert d1["status"] == "failed"
    ev = await e.chat("alice", cid, "Вопрос", key=key)
    assert first(ev, "request")["attempt"] == 2
    assert first(ev, "done")["status"] == "completed"


async def test_restart_recovery_marks_interrupted(stack):
    # Пул приложения живет в потоке сервера, поэтому проверяем через собственное соединение
    import asyncpg

    from nimbus.app.main import recover_interrupted
    from nimbus.settings import settings

    conn = await asyncpg.connect(settings.app_db_dsn)
    try:
        cid, rid = uuid.uuid4(), uuid.uuid4()
        await conn.execute("INSERT INTO conversations(id, namespace, user_id) VALUES($1,'test-recover','alice')", cid)
        await conn.execute(
            """INSERT INTO requests(id, conversation_id, namespace, user_id, idempotency_key, input_hash, input_text, status,
               config_name, config_version, deadline_at, worker)
               VALUES($1,$2,'test-recover','alice','k','h','t','running','mock','v', now() + interval '1 minute','test-recover-worker')""",
            rid, cid)

        # Минимальная обертка над соединением с интерфейсом пула
        class P:
            def acquire(self):
                return _Acq(conn)
        n = await recover_interrupted(P(), "test-recover-worker")
        assert n == 1
        assert await conn.fetchval("SELECT status FROM requests WHERE id=$1", rid) == "failed"
    finally:
        await conn.close()


class _Acq:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *a):
        return False
