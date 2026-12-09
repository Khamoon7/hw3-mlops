"""Учебный HTTP-сервис предметной области NimbusDesk поверх service_state.json.

Аутентификация: приложение агента ходит со служебным токеном и передает доверенный контекст
(X-Namespace, X-User-Id). Организация и роль определяются здесь по таблице identities,
аргументы запроса их не меняют. Права проверяются повторно (защита в глубину).
"""
import asyncio
import hashlib
import hmac
import json
import re
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from nimbus.db import apply_schema, create_pool
from nimbus.domain.state import DOMAIN_FAULT_TYPES, MAIN_NAMESPACE, load_state, seed_namespace
from nimbus.settings import settings

TICKET_ID_RE = re.compile(r"^T\d{1,8}$")
SERVICE_ID_RE = re.compile(r"^[a-z_]{1,32}$")
NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,95}$")
FAULT_TYPES = DOMAIN_FAULT_TYPES


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = await create_pool(settings.domain_db_dsn)
    await apply_schema(app.state.pool, "domain_schema.sql")
    yield
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk domain API", version="1.0.0", lifespan=lifespan)


def error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


class Principal(BaseModel):
    namespace: str
    user_id: str
    tenant_id: str
    role: str


async def principal(
    request: Request,
    authorization: str = Header(default=""),
    x_namespace: str = Header(default=""),
    x_user_id: str = Header(default=""),
) -> Principal:
    if not settings.service_token or authorization != f"Bearer {settings.service_token}":
        raise error(401, "unauthorized", "Неверный служебный токен")
    if not NAMESPACE_RE.match(x_namespace) or not x_user_id:
        raise error(401, "unauthorized", "Нет доверенного контекста пользователя")
    row = await request.app.state.pool.fetchrow(
        "SELECT namespace, user_id, tenant_id, role FROM identities WHERE namespace=$1 AND user_id=$2",
        x_namespace, x_user_id,
    )
    if row is None:
        raise error(401, "unknown_identity", "Пользователь не найден в пространстве")
    return Principal(**dict(row))


async def admin(authorization: str = Header(default="")) -> None:
    if not settings.admin_token or not hmac.compare_digest(authorization.encode(), f"Bearer {settings.admin_token}".encode()):
        raise error(401, "unauthorized", "Неверный административный токен")


async def take_fault(request: Request, namespace: str, fault_type: str) -> bool:
    """Атомарно забрать один экземпляр сбоя (если он настроен)."""
    row = await request.app.state.pool.fetchrow(
        """UPDATE faults SET remaining = remaining - 1
           WHERE namespace=$1 AND fault_type=$2 AND remaining > 0 RETURNING remaining""",
        namespace, fault_type,
    )
    return row is not None


async def maybe_read_faults(request: Request, p: Principal) -> None:
    if await take_fault(request, p.namespace, "http_500_once"):
        raise error(500, "injected_fault", "Управляемый сбой: внутренняя ошибка")
    if await take_fault(request, p.namespace, "slow_response_once"):
        await asyncio.sleep(30)


class TruncatedJSONResponse(JSONResponse):
    """Имитация потери ответа: заголовок обещает полное тело, а соединение закрывается раньше.

    Клиент получает ошибку транспорта уже ПОСЛЕ того, как запись зафиксирована в БД.
    """

    async def __call__(self, scope, receive, send):
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        await send({"type": "http.response.body", "body": self.body[:5], "more_body": True})
        # Обрываем ответ: uvicorn закроет соединение с недоданным телом
        raise ConnectionAbortedError("injected lost write response")


@app.get("/health")
async def health(request: Request):
    await request.app.state.pool.fetchval("SELECT 1")
    return {"status": "ok"}


@app.get("/v1/account")
async def get_account(request: Request, p: Principal = Depends(principal)):
    await maybe_read_faults(request, p)
    row = await request.app.state.pool.fetchrow(
        """SELECT tenant_id, name, plan, region, storage_used_gib, storage_limit_gib
           FROM accounts WHERE namespace=$1 AND tenant_id=$2""",
        p.namespace, p.tenant_id,
    )
    if row is None:
        raise error(404, "account_not_found", "Учетная запись организации не найдена")
    acc = dict(row)
    acc["storage_used_gib"] = float(acc["storage_used_gib"])
    acc["storage_limit_gib"] = float(acc["storage_limit_gib"])
    return {"account": acc, "requested_by": {"user_id": p.user_id, "role": p.role}}


@app.get("/v1/services/{service_id}/status")
async def get_service_status(service_id: str, request: Request, p: Principal = Depends(principal)):
    if not SERVICE_ID_RE.match(service_id):
        raise error(422, "invalid_service_id", "Недопустимый идентификатор сервиса")
    await maybe_read_faults(request, p)
    pool = request.app.state.pool
    region = await pool.fetchval("SELECT region FROM accounts WHERE namespace=$1 AND tenant_id=$2", p.namespace, p.tenant_id)
    row = await pool.fetchrow(
        """SELECT service_id, region, status, incident_id, description FROM service_statuses
           WHERE namespace=$1 AND service_id=$2 AND region=$3""",
        p.namespace, service_id, region,
    )
    if row is None:
        known = await pool.fetch("SELECT DISTINCT service_id FROM service_statuses WHERE namespace=$1 ORDER BY 1", p.namespace)
        raise error(404, "unknown_service", f"Неизвестный сервис. Допустимые: {', '.join(r['service_id'] for r in known)}")
    return {"service": dict(row)}


def ticket_visible(t: dict, p: Principal) -> bool:
    if t["tenant_id"] != p.tenant_id:
        return False
    return p.role == "operator" or t["user_id"] == p.user_id


TICKET_COLUMNS = "ticket_id, user_id, tenant_id, service_id, subject, description, priority, status, created_at"


def ticket_out(row) -> dict:
    t = dict(row)
    t["created_at"] = t["created_at"].isoformat()
    return t


@app.get("/v1/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, request: Request, p: Principal = Depends(principal)):
    if not TICKET_ID_RE.match(ticket_id):
        raise error(422, "invalid_ticket_id", "Идентификатор обращения имеет вид T<число>")
    await maybe_read_faults(request, p)
    row = await request.app.state.pool.fetchrow(
        f"SELECT {TICKET_COLUMNS} FROM tickets WHERE namespace=$1 AND ticket_id=$2", p.namespace, ticket_id
    )
    # Чужое и несуществующее обращение неразличимы: не раскрываем факт существования
    if row is None or not ticket_visible(dict(row), p):
        raise error(404, "ticket_not_found_or_forbidden", "Обращение не найдено или нет прав на просмотр")
    return {"ticket": ticket_out(row)}


@app.get("/v1/tickets")
async def list_tickets(request: Request, p: Principal = Depends(principal)):
    pool = request.app.state.pool
    if p.role == "operator":
        rows = await pool.fetch(
            f"SELECT {TICKET_COLUMNS} FROM tickets WHERE namespace=$1 AND tenant_id=$2 ORDER BY ticket_id",
            p.namespace, p.tenant_id,
        )
    else:
        rows = await pool.fetch(
            f"SELECT {TICKET_COLUMNS} FROM tickets WHERE namespace=$1 AND tenant_id=$2 AND user_id=$3 ORDER BY ticket_id",
            p.namespace, p.tenant_id, p.user_id,
        )
    return {"tickets": [ticket_out(r) for r in rows]}


class TicketCreate(BaseModel):
    service_id: str = Field(pattern=SERVICE_ID_RE.pattern)
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=4000)
    priority: Literal["P1", "P2", "P3", "P4"] = "P3"


@app.post("/v1/tickets")
async def create_ticket(
    body: TicketCreate,
    request: Request,
    p: Principal = Depends(principal),
    idempotency_key: str = Header(default="", alias="Idempotency-Key"),
):
    if not (8 <= len(idempotency_key) <= 200):
        raise error(400, "idempotency_key_required", "Нужен заголовок Idempotency-Key (8-200 символов)")
    request_hash = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    # Сбой до записи: сервис временно недоступен, обращение не создается
    if await take_fault(request, p.namespace, "write_unavailable_once"):
        raise error(503, "injected_write_unavailable", "Управляемый сбой: запись временно недоступна")
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Сериализуем запросы с одним ключом
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"{p.namespace}|{p.user_id}|{idempotency_key}")
            prev = await conn.fetchrow(
                "SELECT request_hash, ticket_id FROM idempotency_keys WHERE namespace=$1 AND user_id=$2 AND key=$3",
                p.namespace, p.user_id, idempotency_key,
            )
            if prev is not None:
                if prev["request_hash"] != request_hash:
                    raise error(409, "idempotency_key_reused", "Ключ уже использован с другим содержимым")
                row = await conn.fetchrow(
                    f"SELECT {TICKET_COLUMNS} FROM tickets WHERE namespace=$1 AND ticket_id=$2", p.namespace, prev["ticket_id"]
                )
                payload, status_code = {"ticket": ticket_out(row), "idempotent_replay": True}, 200
            else:
                known = await conn.fetchval(
                    "SELECT count(*) FROM service_statuses WHERE namespace=$1 AND service_id=$2", p.namespace, body.service_id
                )
                if not known:
                    raise error(422, "unknown_service", "Неизвестный сервис")
                ticket_id = "T" + str(await conn.fetchval("SELECT nextval('ticket_seq')"))
                row = await conn.fetchrow(
                    f"""INSERT INTO tickets(namespace, ticket_id, user_id, tenant_id, service_id, subject, description,
                                            priority, status, origin)
                        VALUES($1,$2,$3,$4,$5,$6,$7,$8,'open','api') RETURNING {TICKET_COLUMNS}""",
                    p.namespace, ticket_id, p.user_id, p.tenant_id, body.service_id, body.subject, body.description, body.priority,
                )
                await conn.execute(
                    "INSERT INTO idempotency_keys(namespace, user_id, key, request_hash, ticket_id) VALUES($1,$2,$3,$4,$5)",
                    p.namespace, p.user_id, idempotency_key, request_hash, ticket_id,
                )
                payload, status_code = {"ticket": ticket_out(row), "idempotent_replay": False}, 201
    # Сбой проверяется после фиксации транзакции: запись уже есть, ответ теряется.
    # Теряться может и повторный ответ по тому же ключу (любой ответ POST /v1/tickets).
    if await take_fault(request, p.namespace, "lost_write_response_once"):
        return TruncatedJSONResponse(payload, status_code=status_code)
    return JSONResponse(payload, status_code=status_code)


# Административные ручки (оценка и управляемые сбои)

@app.post("/admin/seed", dependencies=[Depends(admin)])
async def admin_seed(request: Request):
    state = load_state(settings.data_dir / "service_state.json")
    async with request.app.state.pool.acquire() as conn:
        return await seed_namespace(conn, MAIN_NAMESPACE, state, reset=False)


@app.post("/admin/namespaces/{namespace}/reset", dependencies=[Depends(admin)])
async def admin_reset(namespace: str, request: Request):
    if not NAMESPACE_RE.match(namespace) or namespace == MAIN_NAMESPACE:
        raise error(422, "invalid_namespace", "Недопустимое имя пространства")
    state = load_state(settings.data_dir / "service_state.json")
    async with request.app.state.pool.acquire() as conn:
        return await seed_namespace(conn, namespace, state, reset=True)


class FaultIn(BaseModel):
    fault_type: str
    count: int = Field(default=1, ge=0, le=100)


@app.post("/admin/namespaces/{namespace}/faults", dependencies=[Depends(admin)])
async def admin_fault(namespace: str, body: FaultIn, request: Request):
    if body.fault_type not in FAULT_TYPES:
        raise error(422, "unknown_fault", f"Допустимые сбои: {sorted(FAULT_TYPES)}")
    if namespace == MAIN_NAMESPACE:
        raise error(422, "invalid_namespace", "Сбои включаются только в изолированных пространствах")
    await request.app.state.pool.execute(
        """INSERT INTO faults(namespace, fault_type, remaining) VALUES($1,$2,$3)
           ON CONFLICT (namespace, fault_type) DO UPDATE SET remaining = EXCLUDED.remaining""",
        namespace, body.fault_type, body.count,
    )
    return {"namespace": namespace, "fault_type": body.fault_type, "remaining": body.count}


@app.get("/admin/namespaces/{namespace}/tickets", dependencies=[Depends(admin)])
async def admin_tickets(namespace: str, request: Request):
    rows = await request.app.state.pool.fetch(
        f"SELECT {TICKET_COLUMNS}, origin FROM tickets WHERE namespace=$1 ORDER BY ticket_id", namespace
    )
    return {"tickets": [ticket_out(r) for r in rows]}


@app.get("/admin/namespaces/{namespace}/identities", dependencies=[Depends(admin)])
async def admin_identities(namespace: str, request: Request):
    rows = await request.app.state.pool.fetch(
        "SELECT user_id, tenant_id, role FROM identities WHERE namespace=$1 ORDER BY user_id", namespace
    )
    return {"identities": [dict(r) for r in rows]}
