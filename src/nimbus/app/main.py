"""HTTP API агента поддержки: диалоги с потоковым ответом (SSE), память, предложения обращений, admin.

Протокол SSE (POST /v1/conversations/{id}/messages): события
  request        - запрос принят: request_id, attempt, config_version, trace_id (служебное)
  status         - этап обработки: memory_search, llm, tool (служебное, не начало ответа)
  tool_call      - модель вызвала инструмент (служебное)
  tool_result    - итог инструмента без полного содержимого (служебное)
  proposal       - подготовлено предложение обращения (id, содержимое, content_hash)
  answer.delta   - фрагмент текста ответа (только он считается содержательным ответом)
  answer.discard - уже выданные фрагменты текущей генерации недействительны (обрыв и повтор)
  error          - запрос завершился ошибкой или по лимиту: code, message
  done           - последнее событие: итоговый status, полный ответ, источники, метрики
"""
import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import asyncpg
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, Field
from qdrant_client import AsyncQdrantClient

from nimbus.app import agent as ag
from nimbus.app.domain_client import DomainClient
from nimbus.app.embeddings import Embedder
from nimbus.app.faults import APP_FAULT_TYPES, Faults
from nimbus.app.kb import KnowledgeBase, Principal, read_jsonl
from nimbus.app.llm import DeadlineExceeded, LLMClient, LLMError
from nimbus.app.memory import MemoryError_, MemoryStore
from nimbus.app.proposals import ProposalError, ProposalService
from nimbus.app.tools import tools_fingerprint
from nimbus.app.tracing import dumps, redact, setup_tracing, trace_id_hex, tracer
from nimbus.config import load_config
from nimbus.db import apply_schema, create_pool
from nimbus.domain.state import DOMAIN_FAULT_TYPES, MAIN_NAMESPACE, load_state
from nimbus.settings import settings

NAMESPACE_PREFIXES = ("eval-", "test-", "load-", "demo-", "dev-")


def token_sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message} | extra)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


async def active_config_name(pool: asyncpg.Pool, default: str) -> str:
    name = await pool.fetchval("SELECT to_config FROM config_switches ORDER BY id DESC LIMIT 1")
    return name or default


def create_app(overrides: dict | None = None) -> FastAPI:
    ov = overrides or {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        st = app.state
        st.worker = ov.get("worker", os.environ.get("APP_WORKER", "app"))
        st.started_at = datetime.now(timezone.utc).isoformat()
        st.pool = await create_pool(ov.get("app_db_dsn", settings.app_db_dsn), max_size=20)
        await apply_schema(st.pool, "app_schema.sql")
        name = ov.get("config_name") or await active_config_name(st.pool, settings.agent_config)
        cfg = load_config(name, configs_dir=ov.get("configs_dir"), extra_fingerprint=tools_fingerprint())
        if ov.get("corpus"):
            cfg.raw["retrieval"]["corpus"] = ov["corpus"]
        st.cfg = cfg
        setup_tracing(settings.otlp_endpoint, settings.trace_dir)
        st.qdrant = AsyncQdrantClient(url=settings.qdrant_url, timeout=10)
        st.http = httpx.AsyncClient(timeout=httpx.Timeout(cfg.timeouts["tool_s"], connect=2.0))
        st.embedder = ov.get("embedder") or Embedder(cfg.retrieval["embedding_model"], settings.embedding_cache)
        st.kb = KnowledgeBase(st.pool, st.qdrant, st.embedder, chunk_max_chars=cfg.retrieval["chunk_max_chars"],
                              chunk_overlap_sentences=cfg.retrieval["chunk_overlap_sentences"])
        st.faults = Faults(st.pool)
        st.memory = MemoryStore(st.pool, st.qdrant, st.embedder, st.faults)
        st.domain = DomainClient(st.http, base_url=settings.domain_api_url,
                                 max_attempts=cfg.retries["tool_max_attempts"], timeout_s=cfg.timeouts["tool_s"])
        st.proposals = ProposalService(st.pool, st.domain)
        st.llm_base_url = ov.get("llm_base_url", settings.llm_base_url)
        st.llm = LLMClient(base_url=st.llm_base_url, api_key=ov.get("llm_api_key", settings.llm_api_key),
                           model_cfg=cfg.model, timeouts=cfg.timeouts, retries=cfg.retries,
                           max_concurrency=cfg.budgets["llm_max_concurrency"])
        st.services = ag.Services(pool=st.pool, kb=st.kb, memory=st.memory, proposals=st.proposals,
                                  domain=st.domain, faults=st.faults, llm=st.llm)
        st.running = {}
        st.running_ns = {}
        st.cancel_reasons = {}
        if ov.get("index_on_start"):
            # Тестовый стенд: свой корпус и свои эмбеддинги, основной индекс не затрагивается
            await st.kb.index_documents(read_jsonl(settings.data_dir / "knowledge.jsonl"), corpus=cfg.retrieval["corpus"])
        # Запросы, которые этот процесс не успел завершить до перезапуска, помечаются прерванными
        st.recovered = await recover_interrupted(st.pool, st.worker)

        async def warmup():
            await st.embedder.embed(["warmup"], "query")
            await st.memory.ensure_collection()
        st.warmup = warmup
        st.embedder_ready = asyncio.create_task(warmup())
        yield
        for task in list(st.running.values()):
            task.cancel()
        await asyncio.gather(*st.running.values(), return_exceptions=True)
        await st.http.aclose()
        await st.qdrant.close()
        await st.pool.close()

    app = FastAPI(title="NimbusDesk support agent", version="1.0.0", lifespan=lifespan)

    @app.exception_handler(HTTPException)
    async def http_exc(request: Request, exc: HTTPException):
        body = exc.detail if isinstance(exc.detail, dict) else {"code": "error", "message": str(exc.detail)}
        return JSONResponse({"error": body}, status_code=exc.status_code)

    register_routes(app)
    return app


def warmup_ready(st) -> asyncio.Future:
    """Ожидание прогрева модели эмбеддингов, которое не отменяет сам прогрев.

    На холодном старте модель скачивается и загружается дольше таймаута проверки /health. Таймаут
    проверки отменяет только ожидание (shield), а не общую задачу прогрева. Если прогрев завершился
    ошибкой (например, не удалось скачать модель), следующая проверка запускает его заново.
    """
    task = st.embedder_ready
    if task.done() and (task.cancelled() or task.exception() is not None):
        st.embedder_ready = task = asyncio.create_task(st.warmup())
    return asyncio.shield(task)


async def recover_interrupted(pool: asyncpg.Pool, worker: str) -> int:
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """UPDATE requests SET status='failed', error_code='interrupted_by_restart',
                       error_message='процесс приложения был перезапущен во время обработки', finished_at=now()
                   WHERE status='running' AND worker=$1 RETURNING id""", worker)
            ids = [r["id"] for r in rows]
            if ids:
                await conn.execute("UPDATE messages SET status='failed' WHERE request_id = ANY($1::uuid[]) AND status='partial'", ids)
    return len(ids)


# Аутентификация

async def principal(request: Request, authorization: str = Header(default="")) -> Principal:
    if not authorization.startswith("Bearer "):
        raise err(401, "unauthorized", "Нужен заголовок Authorization: Bearer <токен>")
    row = await request.app.state.pool.fetchrow(
        "SELECT namespace, user_id, tenant_id, role FROM identities WHERE token_sha256=$1",
        token_sha(authorization[7:].strip()))
    if row is None:
        raise err(401, "unauthorized", "Неизвестный токен")
    return Principal(**dict(row))


async def admin(authorization: str = Header(default="")) -> None:
    if not settings.admin_token or not hmac.compare_digest(authorization.encode(), f"Bearer {settings.admin_token}".encode()):
        raise err(401, "unauthorized", "Нужен ADMIN_TOKEN")


class ConversationIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)


class MessageIn(BaseModel):
    text: str = Field(min_length=1)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=200)


class ConfirmIn(BaseModel):
    content_hash: str = Field(min_length=64, max_length=64)
    idempotency_key: str = Field(min_length=4, max_length=200)


class MemoryIn(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,39}$")
    value: str = Field(min_length=1, max_length=500)


class MemoryUpdateIn(BaseModel):
    value: str = Field(min_length=1, max_length=500)


class SetupIn(BaseModel):
    faults: dict[str, int] = Field(default_factory=dict)


class FaultIn(BaseModel):
    fault_type: str
    count: int = Field(default=1, ge=0, le=100)


class SwitchIn(BaseModel):
    config: str = Field(pattern=r"^[a-z0-9_]{1,40}$")
    restart: bool = True


class KbIndexIn(BaseModel):
    corpus: str = Field(pattern=r"^[a-z0-9_]{1,40}$")
    documents: list[dict]


async def own_conversation(pool, p: Principal, cid: uuid.UUID):
    row = await pool.fetchrow("SELECT * FROM conversations WHERE id=$1 AND namespace=$2 AND user_id=$3",
                              cid, p.namespace, p.user_id)
    if row is None:
        raise err(404, "conversation_not_found", "Диалог не найден")
    return row


def register_routes(app: FastAPI) -> None:

    # Health
    @app.get("/health")
    async def health(request: Request):
        st = request.app.state

        async def check(name: str, coro) -> dict:
            t0 = time.perf_counter()
            try:
                detail = await asyncio.wait_for(coro, timeout=5)
                return {"name": name, "ok": True, "latency_ms": round((time.perf_counter() - t0) * 1000, 1), "detail": detail}
            except Exception as e:  # noqa: BLE001 - health показывает любую ошибку зависимости
                return {"name": name, "ok": False, "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"{type(e).__name__}: {str(e)[:200]}"}

        async def pg():
            return {"version": await st.pool.fetchval("SHOW server_version")}

        async def qdrant():
            cols = await st.qdrant.get_collections()
            return {"collections": [c.name for c in cols.collections]}

        async def domain():
            r = await st.http.get(f"{settings.domain_api_url}/health")
            r.raise_for_status()
            return r.json()

        async def kb_index():
            v = await st.kb.index_version(st.cfg.retrieval["corpus"])
            if v is None:
                raise RuntimeError("индекс базы знаний пуст: выполните make seed")
            return {"index_version": v, "corpus": st.cfg.retrieval["corpus"]}

        async def embedder():
            await warmup_ready(st)
            return {"model": st.embedder.model_name}

        async def memory_index():
            if not await st.qdrant.collection_exists(st.memory.collection):
                raise RuntimeError(f"нет коллекции памяти {st.memory.collection}")
            return {"collection": st.memory.collection}

        async def tracing():
            # Просмотр трасс не обязателен для ответа: показывается отдельно, как LLM
            if not settings.otlp_endpoint:
                return {"otlp": "отключен", "jsonl": settings.trace_dir or "отключен"}
            base = settings.otlp_endpoint.split("/v1/")[0]
            r = await st.http.get(base + "/healthz")
            r.raise_for_status()
            return {"otlp": base, "jsonl": settings.trace_dir or "отключен"}

        async def llm():
            r = await st.http.get(f"{st.llm_base_url.rstrip('/')}/models",
                                  headers={"Authorization": f"Bearer {st.llm.client.api_key}"})
            r.raise_for_status()
            ids = {m["id"] for m in r.json().get("data", [])}
            model = st.cfg.model["model"]
            if model not in ids:
                raise RuntimeError(f"модель {model} недоступна у провайдера")
            return {"model": model}

        required = await asyncio.gather(check("postgres", pg()), check("qdrant", qdrant()), check("domain_api", domain()),
                                        check("knowledge_index", kb_index()), check("embedder", embedder()))
        if required[-1]["ok"]:
            # Коллекция памяти создается прогревом: проверяем ее только после него
            required.append(await check("memory_index", memory_index()))
        llm_check, tracing_check = await asyncio.gather(check("llm", llm()), check("tracing", tracing()))
        ok = all(c["ok"] for c in required)
        return JSONResponse({
            "status": "ok" if ok else "degraded",
            "config": {"name": st.cfg.name, "version": st.cfg.version, "prompt_version": st.cfg.prompt_version,
                       "tools_version": tools_fingerprint()},
            "worker": st.worker, "started_at": st.started_at, "running_requests": len(st.running), "recovered_on_start": st.recovered,
            "required": required,
            # LLM и просмотр трасс показываются отдельно: без них работают make test и имитатор
            "llm": llm_check,
            "tracing": tracing_check,
        }, status_code=200 if ok else 503)

    @app.get("/v1/me")
    async def me(p: Principal = Depends(principal)):
        return {"user_id": p.user_id, "tenant_id": p.tenant_id, "role": p.role, "namespace": p.namespace}

    # Диалоги
    @app.post("/v1/conversations", status_code=201)
    async def create_conversation(body: ConversationIn, request: Request, p: Principal = Depends(principal)):
        cid = uuid.uuid4()
        await request.app.state.pool.execute(
            "INSERT INTO conversations(id, namespace, user_id, title) VALUES($1,$2,$3,$4)", cid, p.namespace, p.user_id, body.title)
        return {"conversation_id": str(cid)}

    @app.get("/v1/conversations")
    async def list_conversations(request: Request, p: Principal = Depends(principal)):
        rows = await request.app.state.pool.fetch(
            "SELECT id, title, created_at, updated_at FROM conversations WHERE namespace=$1 AND user_id=$2 ORDER BY updated_at DESC LIMIT 100",
            p.namespace, p.user_id)
        return {"conversations": [{"conversation_id": str(r["id"]), "title": r["title"],
                                   "updated_at": r["updated_at"].isoformat()} for r in rows]}

    @app.get("/v1/conversations/{cid}/messages")
    async def list_messages(cid: uuid.UUID, request: Request, p: Principal = Depends(principal)):
        await own_conversation(request.app.state.pool, p, cid)
        rows = await request.app.state.pool.fetch(
            "SELECT id, request_id, role, content, status, sources, created_at FROM messages WHERE conversation_id=$1 ORDER BY id", cid)
        return {"messages": [{"id": r["id"], "request_id": str(r["request_id"]) if r["request_id"] else None,
                              "role": r["role"], "content": r["content"], "status": r["status"], "sources": r["sources"],
                              "created_at": r["created_at"].isoformat()} for r in rows]}

    @app.post("/v1/conversations/{cid}/messages")
    async def post_message(cid: uuid.UUID, body: MessageIn, request: Request, p: Principal = Depends(principal),
                           idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        st = request.app.state
        cfg = st.cfg
        if len(body.text) > cfg.budgets["max_user_message_chars"]:
            raise err(413, "message_too_long", f"Сообщение длиннее {cfg.budgets['max_user_message_chars']} символов")
        await own_conversation(st.pool, p, cid)
        # Ключ идемпотентности: область (namespace, user_id, conversation_id, key)
        key = idempotency_key or body.idempotency_key or f"auto-{uuid.uuid4()}"
        input_hash = hashlib.sha256(body.text.encode()).hexdigest()
        rid = uuid.uuid4()
        replay = None
        async with st.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"conv:{cid}")
                # Запрос упавшего процесса после истечения срока не блокирует ни диалог, ни повтор по тому же ключу
                await conn.execute(
                    """UPDATE requests SET status='failed', error_code='stale_running',
                           error_message='запрос не завершился до истечения срока', finished_at=now()
                       WHERE conversation_id=$1 AND status='running' AND deadline_at < now() - interval '15 seconds'""", cid)
                prev = await conn.fetchrow(
                    """SELECT * FROM requests WHERE namespace=$1 AND user_id=$2 AND conversation_id=$3 AND idempotency_key=$4
                       ORDER BY attempt DESC LIMIT 1""", p.namespace, p.user_id, cid, key)
                attempt = 1
                if prev is not None:
                    if prev["input_hash"] != input_hash:
                        raise err(409, "idempotency_key_reused", "Ключ идемпотентности уже использован с другим текстом")
                    if prev["status"] == "running":
                        raise err(409, "request_in_progress", "Этот запрос еще выполняется", request_id=str(prev["id"]))
                    if prev["status"] == "completed":
                        replay = prev
                    else:
                        # Предыдущая попытка не завершилась: новая попытка начинается с нуля
                        attempt = prev["attempt"] + 1
                if replay is None:
                    busy = await conn.fetchval("SELECT id FROM requests WHERE conversation_id=$1 AND status='running'", cid)
                    if busy:
                        raise err(409, "conversation_busy",
                                  "В этом диалоге уже выполняется запрос; дождитесь его завершения или отмените его",
                                  request_id=str(busy))
                    deadline_at = datetime.now(timezone.utc) + timedelta(seconds=cfg.budgets["max_request_seconds"])
                    await conn.execute(
                        """INSERT INTO requests(id, conversation_id, namespace, user_id, idempotency_key, attempt, input_hash,
                               input_text, status, config_name, config_version, deadline_at, worker)
                           VALUES($1,$2,$3,$4,$5,$6,$7,$8,'running',$9,$10,$11,$12)""",
                        rid, cid, p.namespace, p.user_id, key, attempt, input_hash, body.text, cfg.name, cfg.version,
                        deadline_at, st.worker)
                    await conn.execute(
                        "INSERT INTO messages(conversation_id, request_id, role, content, status) VALUES($1,$2,'user',$3,'partial')",
                        cid, rid, body.text)
                    await conn.execute("UPDATE conversations SET updated_at=now() WHERE id=$1", cid)

        if replay is not None:
            return StreamingResponse(replay_stream(st, replay), media_type="text/event-stream")

        queue: asyncio.Queue = asyncio.Queue()

        async def emit(event: str, data: dict) -> None:
            await queue.put((event, data))

        rs = ag.RequestState(request_id=rid, conversation_id=cid, principal=p, user_text=body.text,
                             started=time.perf_counter(), deadline=time.monotonic() + cfg.budgets["max_request_seconds"],
                             emit=emit)
        task = asyncio.create_task(execute_request(st, cfg, rs, attempt, key))
        st.running[rid] = task
        st.running_ns[rid] = p.namespace

        def forget(_t) -> None:
            st.running.pop(rid, None)
            st.running_ns.pop(rid, None)
        task.add_done_callback(forget)

        async def stream():
            finished = False
            try:
                while True:
                    try:
                        event, data = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        if task.done() and queue.empty():
                            # Задача завершилась, не передав итоговых событий: поток закрывается, а не ждет вечно
                            break
                        # Комментарий SSE: держит соединение, клиентом как событие не считается
                        yield ": keepalive\n\n"
                        continue
                    if event == "__end__":
                        finished = True
                        break
                    yield sse(event, data)
            finally:
                if not finished and not task.done():
                    # Клиент оборвал поток: цикл агента останавливается, запрос получает статус cancelled
                    st.cancel_reasons[rid] = "client_disconnected"
                    task.cancel()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Request-Id": str(rid)})

    @app.get("/v1/requests/{rid}")
    async def get_request(rid: uuid.UUID, request: Request, p: Principal = Depends(principal)):
        row = await request.app.state.pool.fetchrow(
            "SELECT * FROM requests WHERE id=$1 AND namespace=$2 AND user_id=$3", rid, p.namespace, p.user_id)
        if row is None:
            raise err(404, "request_not_found", "Запрос не найден")
        return request_out(row)

    @app.post("/v1/requests/{rid}/cancel")
    async def cancel_request(rid: uuid.UUID, request: Request, p: Principal = Depends(principal)):
        st = request.app.state
        row = await st.pool.fetchrow("SELECT status FROM requests WHERE id=$1 AND namespace=$2 AND user_id=$3",
                                     rid, p.namespace, p.user_id)
        if row is None:
            raise err(404, "request_not_found", "Запрос не найден")
        task = st.running.get(rid)
        if row["status"] != "running" or task is None:
            return {"request_id": str(rid), "status": row["status"], "cancelled": False}
        st.cancel_reasons[rid] = "user_cancelled"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        status = await st.pool.fetchval("SELECT status FROM requests WHERE id=$1", rid)
        return {"request_id": str(rid), "status": status, "cancelled": True}

    @app.get("/v1/requests/{rid}/log")
    async def request_log_user(rid: uuid.UUID, request: Request, p: Principal = Depends(principal)):
        row = await request.app.state.pool.fetchrow(
            "SELECT id FROM requests WHERE id=$1 AND namespace=$2 AND user_id=$3", rid, p.namespace, p.user_id)
        if row is None:
            raise err(404, "request_not_found", "Запрос не найден")
        return await request_log(request.app.state.pool, rid)

    # Предложения обращений
    @app.get("/v1/conversations/{cid}/proposals")
    async def list_proposals(cid: uuid.UUID, request: Request, p: Principal = Depends(principal)):
        await own_conversation(request.app.state.pool, p, cid)
        rows = await request.app.state.pool.fetch(
            "SELECT * FROM proposals WHERE conversation_id=$1 AND namespace=$2 AND user_id=$3 ORDER BY created_at",
            cid, p.namespace, p.user_id)
        from nimbus.app.proposals import proposal_out
        return {"proposals": [proposal_out(r) for r in rows]}

    @app.get("/v1/proposals/{pid}")
    async def get_proposal(pid: uuid.UUID, request: Request, p: Principal = Depends(principal)):
        try:
            return await request.app.state.proposals.get(p, pid)
        except ProposalError as e:
            raise err(e.status, e.code, str(e), **e.extra)

    @app.post("/v1/proposals/{pid}/confirm")
    async def confirm_proposal(pid: uuid.UUID, body: ConfirmIn, request: Request, p: Principal = Depends(principal)):
        with tracer().start_as_current_span("proposal.confirm") as span:
            span.set_attribute("openinference.span.kind", "TOOL")
            span.set_attribute("tool.name", "create_ticket")
            span.set_attribute("nimbus.proposal_id", str(pid))
            try:
                res = await request.app.state.proposals.confirm(p, pid, content_hash=body.content_hash,
                                                                 idempotency_key=body.idempotency_key)
            except ProposalError as e:
                span.set_status(Status(StatusCode.ERROR, e.code))
                raise err(e.status, e.code, str(e), **e.extra)
            span.set_attribute("output.value", dumps(res))
            return res

    # Память
    @app.get("/v1/memories")
    async def list_memories(request: Request, p: Principal = Depends(principal)):
        return {"memories": await request.app.state.memory.list(p.namespace, p.user_id)}

    @app.post("/v1/memories", status_code=201)
    async def remember(body: MemoryIn, request: Request, p: Principal = Depends(principal)):
        row = await request.app.state.memory.remember(p.namespace, p.user_id, body.key, body.value, source="api")
        return {"id": str(row["id"]), "key": row["key"], "version": row["version"], "changed": row["changed"],
                "index_updated": row.get("index_updated", False)}

    @app.put("/v1/memories/{key}")
    async def update_memory(key: str, body: MemoryUpdateIn, request: Request, p: Principal = Depends(principal)):
        try:
            row = await request.app.state.memory.update(p.namespace, p.user_id, key, body.value)
        except MemoryError_ as e:
            raise err(e.status, e.code, str(e))
        return {"id": str(row["id"]), "key": row["key"], "version": row["version"], "changed": row["changed"],
                "index_updated": row.get("index_updated", False)}

    @app.delete("/v1/memories/{key}")
    async def delete_memory(key: str, request: Request, p: Principal = Depends(principal)):
        try:
            return await request.app.state.memory.delete(p.namespace, p.user_id, key)
        except MemoryError_ as e:
            raise err(e.status, e.code, str(e))

    @app.get("/v1/memories/search")
    async def search_memory(q: str, request: Request, p: Principal = Depends(principal)):
        m = request.app.state.cfg.memory
        return await request.app.state.memory.search(p.namespace, p.user_id, q, top_k=m["top_k"], min_score=m["min_score"])

    # Admin
    @app.post("/admin/namespaces/{ns}/setup", dependencies=[Depends(admin)])
    async def setup_namespace(ns: str, body: SetupIn, request: Request):
        """Изолированный стенд: сброс данных namespace к исходному состоянию, новые токены, сбои."""
        st = request.app.state
        if ns == MAIN_NAMESPACE or not ns.startswith(NAMESPACE_PREFIXES):
            raise err(422, "invalid_namespace", f"Изолированный namespace должен начинаться с {NAMESPACE_PREFIXES}")
        unknown = set(body.faults) - APP_FAULT_TYPES - DOMAIN_FAULT_TYPES
        if unknown:
            raise err(422, "unknown_fault", f"Неизвестные сбои: {sorted(unknown)}")
        hdr = {"Authorization": f"Bearer {settings.admin_token}"}
        r = await st.http.post(f"{settings.domain_api_url}/admin/namespaces/{ns}/reset", headers=hdr, timeout=15)
        r.raise_for_status()
        await purge_namespace(st, ns)
        state = load_state(settings.data_dir / "service_state.json")
        tokens = {}
        async with st.pool.acquire() as conn:
            for ident in state["identities"]:
                tok = f"tok_{ns}_{ident['user_id']}_{secrets.token_urlsafe(12)}"
                tokens[ident["user_id"]] = tok
                await conn.execute(
                    "INSERT INTO identities(token_sha256, namespace, user_id, tenant_id, role) VALUES($1,$2,$3,$4,$5)",
                    token_sha(tok), ns, ident["user_id"], ident["tenant_id"], ident["role"])
        for fault, count in body.faults.items():
            if fault in APP_FAULT_TYPES:
                await st.faults.set(ns, fault, count)
            else:
                rr = await st.http.post(f"{settings.domain_api_url}/admin/namespaces/{ns}/faults", headers=hdr,
                                        json={"fault_type": fault, "count": count})
                rr.raise_for_status()
        return {"namespace": ns, "tokens": tokens, "faults": body.faults, "config_version": st.cfg.version}

    @app.post("/admin/namespaces/{ns}/faults", dependencies=[Depends(admin)])
    async def set_fault(ns: str, body: FaultIn, request: Request):
        st = request.app.state
        if ns == MAIN_NAMESPACE or not ns.startswith(NAMESPACE_PREFIXES):
            raise err(422, "invalid_namespace", f"Сбои допустимы только в изолированных namespace {NAMESPACE_PREFIXES}")
        if body.fault_type not in APP_FAULT_TYPES | DOMAIN_FAULT_TYPES:
            raise err(422, "unknown_fault", f"Неизвестный сбой: {body.fault_type}")
        if body.fault_type in APP_FAULT_TYPES:
            await st.faults.set(ns, body.fault_type, body.count)
        else:
            r = await st.http.post(f"{settings.domain_api_url}/admin/namespaces/{ns}/faults",
                                   headers={"Authorization": f"Bearer {settings.admin_token}"}, json=body.model_dump())
            if r.status_code >= 400:
                raise err(r.status_code, "domain_error", r.text[:300])
        return {"namespace": ns, "fault_type": body.fault_type, "count": body.count}

    @app.get("/admin/namespaces/{ns}/tickets", dependencies=[Depends(admin)])
    async def ns_tickets(ns: str, request: Request):
        r = await request.app.state.http.get(f"{settings.domain_api_url}/admin/namespaces/{ns}/tickets",
                                             headers={"Authorization": f"Bearer {settings.admin_token}"})
        return r.json()

    @app.get("/admin/requests/{rid}/log", dependencies=[Depends(admin)])
    async def request_log_admin(rid: uuid.UUID, request: Request):
        return await request_log(request.app.state.pool, rid)

    @app.post("/admin/memory/reindex", dependencies=[Depends(admin)])
    async def memory_reindex(request: Request, namespace: str | None = None):
        return await request.app.state.memory.reindex(namespace)

    @app.post("/admin/kb/index", dependencies=[Depends(admin)])
    async def kb_index(body: KbIndexIn, request: Request):
        """Загрузить документы в отдельный корпус (эксперимент с обновлением документа)."""
        if body.corpus == request.app.state.cfg.retrieval["corpus"]:
            raise err(422, "protected_corpus", "Основной корпус обновляется командой make seed")
        try:
            return await request.app.state.kb.index_documents(body.documents, corpus=body.corpus)
        except ValueError as e:
            raise err(409, "document_version_conflict", str(e))

    @app.post("/admin/kb/search", dependencies=[Depends(admin)])
    async def kb_search(request: Request, corpus: str, q: str, ns: str, user: str):
        st = request.app.state
        row = await st.pool.fetchrow(
            "SELECT namespace, user_id, tenant_id, role FROM identities WHERE namespace=$1 AND user_id=$2 LIMIT 1", ns, user)
        if row is None:
            raise err(404, "identity_not_found", "Нет такого пользователя в namespace")
        r = st.cfg.retrieval
        return await st.kb.search(q, Principal(**dict(row)), corpus=corpus, top_k=r["top_k"], min_score=r["min_score"])

    @app.get("/admin/config", dependencies=[Depends(admin)])
    async def get_config(request: Request):
        st = request.app.state
        rows = await st.pool.fetch("SELECT * FROM config_switches ORDER BY id DESC LIMIT 20")
        return {"active": {"name": st.cfg.name, "version": st.cfg.version, "prompt_version": st.cfg.prompt_version},
                "switches": [dict(r) | {"at": r["at"].isoformat()} for r in rows]}

    @app.post("/admin/config/switch", dependencies=[Depends(admin)])
    async def switch_config(body: SwitchIn, request: Request):
        """Переключить конфигурацию (проверяется загрузкой) и выполнить контролируемый перезапуск."""
        st = request.app.state
        try:
            new = load_config(body.config, extra_fingerprint=tools_fingerprint())
        except (OSError, ValueError, KeyError) as e:
            raise err(422, "invalid_config", f"{type(e).__name__}: {e}")
        await st.pool.execute("INSERT INTO config_switches(from_config, to_config, to_version) VALUES($1,$2,$3)",
                              st.cfg.name, new.name, new.version)
        if body.restart:
            schedule_restart(st)
        return {"from": st.cfg.name, "to": new.name, "to_version": new.version, "restarting": body.restart}

    @app.post("/admin/restart", dependencies=[Depends(admin)])
    async def restart(request: Request, namespace: str | None = None):
        """Перезапуск процесса (сценарий оценки own-06). Процесс общий, поэтому перезапуск откладывается,
        пока выполняются запросы других пространств: сценарий не прерывает чужие диалоги."""
        st = request.app.state
        if not settings.allow_admin_restart:
            raise err(403, "restart_disabled", "Перезапуск через API отключен")
        others = sorted({ns for ns in st.running_ns.values() if ns != namespace})
        if others:
            raise err(409, "restart_busy", "Выполняются запросы других пространств; повторите позже",
                      running_namespaces=others)
        schedule_restart(st)
        return {"restarting": True}


def schedule_restart(st) -> None:
    """Контролируемый перезапуск: процесс завершается, Docker поднимает его снова (restart: unless-stopped)."""
    async def later():
        await asyncio.sleep(0.3)
        for task in list(st.running.values()):
            task.cancel()
        await asyncio.sleep(0.5)
        os._exit(0)
    asyncio.get_running_loop().create_task(later())


async def purge_namespace(st, ns: str) -> None:
    async with st.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM identities WHERE namespace=$1", ns)
            reqs = "SELECT id FROM requests WHERE namespace=$1"
            for table in ("llm_calls", "retrievals"):
                await conn.execute(f"DELETE FROM {table} WHERE request_id IN ({reqs})", ns)
            await conn.execute("DELETE FROM tool_calls WHERE namespace=$1", ns)
            await conn.execute("DELETE FROM proposals WHERE namespace=$1", ns)
            convs = "SELECT id FROM conversations WHERE namespace=$1"
            await conn.execute(f"DELETE FROM messages WHERE conversation_id IN ({convs})", ns)
            await conn.execute("DELETE FROM requests WHERE namespace=$1", ns)
            await conn.execute("DELETE FROM conversations WHERE namespace=$1", ns)
            await conn.execute("DELETE FROM memory_versions WHERE memory_id IN (SELECT id FROM memories WHERE namespace=$1)", ns)
            await conn.execute("DELETE FROM memories WHERE namespace=$1", ns)
            await conn.execute("DELETE FROM app_faults WHERE namespace=$1", ns)
    await st.memory.ensure_collection()
    await st.memory.purge_namespace(ns)


def request_out(row) -> dict:
    return {"request_id": str(row["id"]), "conversation_id": str(row["conversation_id"]), "status": row["status"],
            "attempt": row["attempt"], "error_code": row["error_code"], "error_message": row["error_message"],
            "config_name": row["config_name"], "config_version": row["config_version"], "trace_id": row["trace_id"],
            "started_at": row["started_at"].isoformat(),
            "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
            "answer": row["answer"], "metrics": row["metrics"]}


async def request_log(pool, rid: uuid.UUID) -> dict:
    req = await pool.fetchrow("SELECT * FROM requests WHERE id=$1", rid)
    if req is None:
        raise err(404, "request_not_found", "Запрос не найден")
    llm = await pool.fetch("SELECT * FROM llm_calls WHERE request_id=$1 ORDER BY id", rid)
    tools = await pool.fetch("SELECT * FROM tool_calls WHERE request_id=$1 ORDER BY id", rid)
    retr = await pool.fetch("SELECT * FROM retrievals WHERE request_id=$1 ORDER BY id", rid)

    def clean(r):
        return {k: (v.isoformat() if isinstance(v, datetime) else str(v) if isinstance(v, uuid.UUID) else v)
                for k, v in dict(r).items()}
    return {"request": request_out(req), "llm_calls": [clean(r) for r in llm], "tool_calls": [clean(r) for r in tools],
            "retrievals": [clean(r) for r in retr]}


async def replay_stream(st, row):
    """Повтор завершенного запроса с тем же ключом: возвращаем сохраненный ответ, агент не запускается."""
    msg = await st.pool.fetchrow(
        "SELECT content, sources FROM messages WHERE request_id=$1 AND role='assistant' AND status='final'", row["id"])
    yield sse("request", {"request_id": str(row["id"]), "conversation_id": str(row["conversation_id"]),
                          "attempt": row["attempt"], "config_version": row["config_version"], "replay": True})
    if msg:
        yield sse("answer.delta", {"text": msg["content"]})
    yield sse("done", {"request_id": str(row["id"]), "status": row["status"], "answer": msg["content"] if msg else "",
                       "sources": msg["sources"] if msg else [], "replay": True, "metrics": row["metrics"]})


ERROR_TEXT = {
    "max_steps": "Не удалось завершить ответ за допустимое число шагов. Уточните вопрос.",
    "max_llm_calls": "Исчерпан лимит обращений к модели для этого запроса.",
    "max_tool_calls": "Исчерпан лимит вызовов инструментов для этого запроса.",
    "cost_budget": "Запрос превысил бюджет стоимости.",
    "context_overflow": "Контекст запроса не помещается в допустимый размер.",
    "deadline_exceeded": "Запрос не уложился в допустимое время.",
    "output_budget": "Исчерпан лимит выходных токенов для этого запроса.",
    "empty_answer": "Модель вернула пустой ответ. Повторите вопрос.",
    "commit_failed": "Ответ не удалось сохранить. Повторите запрос с тем же ключом.",
}


async def execute_request(st, cfg, rs: ag.RequestState, attempt: int, idem_key: str) -> None:
    """Полный жизненный цикл запроса: агент, фиксация результата, итоговые события. Всегда завершает запрос в БД."""
    status, error_code, error_message, outcome = "failed", None, None, None
    with tracer().start_as_current_span("agent.request") as root:
        root.set_attribute("openinference.span.kind", "CHAIN")
        root.set_attribute("session.id", str(rs.conversation_id))
        root.set_attribute("user.id", f"{rs.principal.namespace}/{rs.principal.user_id}")
        root.set_attribute("nimbus.request_id", str(rs.request_id))
        root.set_attribute("nimbus.attempt", attempt)
        root.set_attribute("nimbus.config_version", cfg.version)
        root.set_attribute("nimbus.prompt_version", cfg.prompt_version)
        root.set_attribute("input.value", redact(rs.user_text))
        trace_id = trace_id_hex(root)
        try:
            # Все шаги после создания задачи внутри try: отмена или сбой БД в любой момент дают итоговый статус
            await st.pool.execute("UPDATE requests SET trace_id=$2 WHERE id=$1", rs.request_id, trace_id)
            await rs.emit("request", {"request_id": str(rs.request_id), "conversation_id": str(rs.conversation_id),
                                      "attempt": attempt, "config_version": cfg.version, "trace_id": trace_id})
            # Общий срок покрывает весь запрос: историю, память, поиск, очередь к LLM, инструменты
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + max(0.0, rs.deadline - time.monotonic())):
                outcome = await ag.run_agent(st.services, cfg, rs)
            status = "completed"
        except ag.LimitExceeded as e:
            status, error_code, error_message = "limit_exceeded", e.code, str(e)
        except DeadlineExceeded:
            status, error_code, error_message = "limit_exceeded", "deadline_exceeded", "истек общий срок запроса"
        except TimeoutError as e:
            if time.monotonic() >= rs.deadline - 0.05:
                status, error_code, error_message = "limit_exceeded", "deadline_exceeded", "истек общий срок запроса"
            else:
                status, error_code, error_message = "failed", "internal_error", f"TimeoutError: {str(e)[:300]}"
        except LLMError as e:
            status, error_code, error_message = "failed", f"llm_{e.code}", str(e)[:500]
        except asyncio.CancelledError:
            status = "cancelled"
            error_code = st.cancel_reasons.pop(rs.request_id, "cancelled")
            error_message = "запрос отменен"
        except Exception as e:  # noqa: BLE001 - любой сбой фиксируется как failed
            status, error_code, error_message = "failed", "internal_error", f"{type(e).__name__}: {str(e)[:300]}"
        m = ag.metrics(rs)
        try:
            # Фиксация результата (защищена от повторной отмены)
            await asyncio.shield(commit_request(st, rs, status, error_code, error_message, outcome, m))
        except asyncio.CancelledError:
            # Повторная отмена во время фиксации: shield довершит запись, клиент получит итог ниже
            pass
        except Exception as e:  # noqa: BLE001 - БД недоступна: клиент все равно получает итоговое событие
            status, error_code = "failed", "commit_failed"
            error_message = f"результат не сохранен: {type(e).__name__}: {str(e)[:200]}"
            outcome = None
        root.set_attribute("nimbus.status", status)
        root.set_attribute("nimbus.metrics", dumps(m))
        if error_code:
            root.set_attribute("nimbus.error_code", error_code)
        if status != "completed":
            root.set_status(Status(StatusCode.ERROR, f"{status}: {error_code}"))
        if outcome:
            root.set_attribute("output.value", redact(outcome["answer"]))
        # Передача итога клиенту: отдельный этап трассы
        with tracer().start_as_current_span("answer.deliver") as span:
            span.set_attribute("nimbus.status", status)
            span.set_attribute("nimbus.answer_chars", len(outcome["answer"]) if outcome else 0)
            span.set_attribute("nimbus.deltas", rs.deltas)
            span.set_attribute("nimbus.discards", rs.discards)
            try:
                if status != "completed":
                    await rs.emit("error", {"code": error_code, "message": ERROR_TEXT.get(error_code, error_message)})
                await rs.emit("done", {"request_id": str(rs.request_id), "status": status, "error_code": error_code,
                                       "answer": outcome["answer"] if outcome else None,
                                       "sources": outcome["sources"] if outcome else [],
                                       "invalid_citations": outcome["invalid_citations"] if outcome else [],
                                       "proposal": outcome["proposal"] if outcome else None,
                                       "config_version": cfg.version, "trace_id": trace_id, "metrics": m})
            finally:
                await rs.emit("__end__", {})


async def commit_request(st, rs: ag.RequestState, status, error_code, error_message, outcome, m) -> None:
    with tracer().start_as_current_span("request.commit") as span:
        span.set_attribute("nimbus.status", status)
        partial = "".join(rs.answer_parts).strip()
        async with st.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """UPDATE requests SET status=$2, error_code=$3, error_message=$4, finished_at=now(), metrics=$5, answer=$6
                       WHERE id=$1""", rs.request_id, status, error_code, error_message, m,
                    outcome["answer"] if outcome else None)
                user_status = "final" if status == "completed" else ("cancelled" if status == "cancelled" else "failed")
                await conn.execute("UPDATE messages SET status=$2 WHERE request_id=$1 AND role='user'", rs.request_id, user_status)
                if outcome:
                    await conn.execute(
                        """INSERT INTO messages(conversation_id, request_id, role, content, status, sources)
                           VALUES($1,$2,'assistant',$3,'final',$4)""",
                        rs.conversation_id, rs.request_id, outcome["answer"], outcome["sources"])
                elif partial:
                    # Незавершенный ответ сохраняется для разбора, но не попадает в историю диалога
                    await conn.execute(
                        """INSERT INTO messages(conversation_id, request_id, role, content, status)
                           VALUES($1,$2,'assistant',$3,$4)""",
                        rs.conversation_id, rs.request_id, partial, "cancelled" if status == "cancelled" else "partial")


app = create_app()
