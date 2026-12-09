"""Предложения обращений и их подтверждение.

Модель может только подготовить предложение (propose_ticket). Обращение создается отдельным
запросом клиента POST /v1/proposals/{id}/confirm, где клиент передает content_hash показанного
ему предложения и свой idempotency_key. Подтверждение привязано к пользователю, к id предложения
и к содержимому: новое предложение в диалоге помечает прежнее superseded, и его подтвердить нельзя.

Защита от повторного создания: ключ идемпотентности во внешнем сервисе выводится из id предложения
(proposal-<id>), поэтому повтор после потери ответа, повтор клиента и параллельное подтверждение
дают одно и то же обращение.

Переходы состояний атомарны (UPDATE ... WHERE status=...): подтверждение возможно только после
того, как запрос, создавший предложение, завершился успешно; итог "confirmed" и событие в
диалоге записываются ровно один раз, даже если два подтверждения с одним ключом идут параллельно;
поздняя ошибка параллельной попытки не перезаписывает уже подтвержденное предложение. При
окончательном отказе сервиса (4xx) предложение возвращается в pending без ключа: его можно
подтвердить заново.
"""
import hashlib
import json
import time
import uuid

import asyncpg

from nimbus.app.domain_client import DomainClient, DomainError
from nimbus.app.kb import Principal


class ProposalError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra or {}


def proposal_hash(content: dict) -> str:
    keys = ("service_id", "subject", "description", "priority")
    canon = json.dumps({k: content[k] for k in keys}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode()).hexdigest()


def proposal_out(row) -> dict:
    return {"proposal_id": str(row["id"]), "status": row["status"], "content": row["content"],
            "content_hash": row["content_hash"], "ticket_id": row["ticket_id"],
            "conversation_id": str(row["conversation_id"]), "created_at": row["created_at"].isoformat()}


class ProposalService:
    def __init__(self, pool: asyncpg.Pool, domain: DomainClient):
        self.pool = pool
        self.domain = domain

    async def create(self, p: Principal, conversation_id: uuid.UUID, request_id: uuid.UUID, content: dict) -> dict:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                superseded = await conn.fetch(
                    """UPDATE proposals SET status='superseded'
                       WHERE conversation_id=$1 AND namespace=$2 AND user_id=$3 AND status IN ('pending','unknown_outcome')
                       RETURNING id""", conversation_id, p.namespace, p.user_id)
                row = await conn.fetchrow(
                    """INSERT INTO proposals(id, namespace, user_id, conversation_id, request_id, content, content_hash, status)
                       VALUES($1,$2,$3,$4,$5,$6,$7,'pending') RETURNING *""",
                    uuid.uuid4(), p.namespace, p.user_id, conversation_id, request_id, content, proposal_hash(content))
        out = proposal_out(row)
        out["superseded"] = [str(r["id"]) for r in superseded]
        return out

    async def get(self, p: Principal, proposal_id: uuid.UUID) -> dict:
        row = await self.pool.fetchrow("SELECT * FROM proposals WHERE id=$1 AND namespace=$2 AND user_id=$3",
                                       proposal_id, p.namespace, p.user_id)
        if row is None:
            raise ProposalError(404, "proposal_not_found", "Предложение не найдено")
        return proposal_out(row)

    async def confirm(self, p: Principal, proposal_id: uuid.UUID, *, content_hash: str, idempotency_key: str) -> dict:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM proposals WHERE id=$1 AND namespace=$2 AND user_id=$3 FOR UPDATE",
                    proposal_id, p.namespace, p.user_id)
                if row is None:
                    # Чужое и несуществующее предложение неразличимы
                    raise ProposalError(404, "proposal_not_found", "Предложение не найдено")
                if row["status"] == "superseded":
                    raise ProposalError(409, "proposal_superseded",
                                        "Предложение заменено новым; подтвердите актуальное предложение")
                if row["content_hash"] != content_hash:
                    raise ProposalError(409, "proposal_changed", "Содержимое предложения не совпадает с подтверждаемым")
                if row["status"] == "confirmed":
                    return {"proposal_id": str(row["id"]), "status": "confirmed", "ticket_id": row["ticket_id"],
                            "idempotent_replay": True}
                if row["request_id"] is not None:
                    req_status = await conn.fetchval("SELECT status FROM requests WHERE id=$1", row["request_id"])
                    if req_status != "completed":
                        raise ProposalError(409, "proposal_request_not_completed",
                                            "Ответ с этим предложением не завершился успешно; подтверждать нечего",
                                            {"request_status": req_status})
                if row["idempotency_key"] and row["idempotency_key"] != idempotency_key:
                    raise ProposalError(409, "confirmation_in_progress",
                                        "Подтверждение уже начато с другим ключом; повторите его с тем же ключом")
                other = await conn.fetchval(
                    "SELECT id FROM proposals WHERE namespace=$1 AND user_id=$2 AND idempotency_key=$3 AND id<>$4",
                    p.namespace, p.user_id, idempotency_key, proposal_id)
                if other is not None:
                    raise ProposalError(409, "idempotency_key_reused", "Ключ идемпотентности уже использован для другого предложения")
                try:
                    await conn.execute(
                        "UPDATE proposals SET status='confirming', idempotency_key=$2 WHERE id=$1 AND status<>'confirmed'",
                        proposal_id, idempotency_key)
                except asyncpg.UniqueViolationError:
                    # Тот же ключ одновременно занят подтверждением другого предложения
                    raise ProposalError(409, "idempotency_key_reused",
                                        "Ключ идемпотентности уже использован для другого предложения") from None
                content = row["content"]
                conversation_id = row["conversation_id"]

        t0 = time.perf_counter()
        try:
            resp = await self.domain.request("POST", "/v1/tickets", p, json=content,
                                             headers={"Idempotency-Key": f"proposal-{proposal_id}"})
        except DomainError as e:
            status = "unknown_outcome" if e.retryable or e.status is None else "pending"
            # Только из confirming: параллельная попытка могла уже подтвердить предложение.
            # Окончательный отказ освобождает ключ: следующее подтверждение начинается заново.
            await self.pool.execute(
                """UPDATE proposals SET status=$2, last_error=$3,
                       idempotency_key = CASE WHEN $2='pending' THEN NULL ELSE idempotency_key END
                   WHERE id=$1 AND status='confirming'""",
                proposal_id, status, f"{e.code}: {e}")
            await self._log(p, proposal_id, content, "error", e.code, {"message": str(e)},
                            getattr(e, "attempts", 1), (time.perf_counter() - t0) * 1000)
            if status == "unknown_outcome":
                raise ProposalError(502, "outcome_unknown",
                                    "Результат создания неизвестен; повторите подтверждение с тем же ключом",
                                    {"retry_with_same_key": True})
            raise ProposalError(422 if e.status and e.status < 500 else 502, e.code, str(e))
        ticket = resp.body["ticket"]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                first = await conn.fetchval(
                    """UPDATE proposals SET status='confirmed', ticket_id=$2, confirmed_at=now(), last_error=NULL
                       WHERE id=$1 AND status<>'confirmed' RETURNING id""",
                    proposal_id, ticket["ticket_id"])
                if first is not None:
                    # Событие пишется один раз: его создает только та попытка, что перевела предложение в confirmed
                    await conn.execute(
                        """INSERT INTO messages(conversation_id, role, content, status)
                           VALUES($1,'event',$2,'final')""",
                        conversation_id, f"Пользователь подтвердил предложение {proposal_id}; создано обращение "
                                         f"{ticket['ticket_id']} ({ticket['subject']}).")
        await self._log(p, proposal_id, content, "ok", None,
                        {"ticket_id": ticket["ticket_id"], "domain_replay": resp.body.get("idempotent_replay", False)},
                        resp.attempts, resp.latency_ms)
        return {"proposal_id": str(proposal_id), "status": "confirmed", "ticket_id": ticket["ticket_id"],
                "ticket": ticket, "idempotent_replay": False, "domain_attempts": resp.attempts,
                "domain_replay": resp.body.get("idempotent_replay", False)}

    async def _log(self, p: Principal, proposal_id, args, status, code, result, attempts, latency_ms) -> None:
        await self.pool.execute(
            """INSERT INTO tool_calls(proposal_id, namespace, user_id, name, args, status, error_code, result, attempts, latency_ms)
               VALUES($1,$2,$3,'create_ticket',$4,$5,$6,$7,$8,$9)""",
            proposal_id, p.namespace, p.user_id, args, status, code, result, attempts, latency_ms)
