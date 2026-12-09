"""Загрузка service_state.json в namespace доменного сервиса."""
import json
from pathlib import Path

import asyncpg

MAIN_NAMESPACE = "main"
# Управляемые сбои сервиса предметной области (только изолированные пространства).
# lost_write_response_once: запись выполнена, ответ потерян.
# write_unavailable_once: запись отклонена ответом 503 до выполнения, ничего не создано.
# http_500_once, slow_response_once: сбой и задержка чтения.
DOMAIN_FAULT_TYPES = frozenset({"lost_write_response_once", "write_unavailable_once", "http_500_once", "slow_response_once"})


def load_state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


async def seed_namespace(conn: asyncpg.Connection, namespace: str, state: dict, *, reset: bool) -> dict:
    """Загрузить исходное состояние.

    reset=False (основной стенд, make seed): справочники обновляются, исходные обращения
    вставляются только если их нет; созданные через API обращения не трогаются.
    reset=True (изолированные пространства оценки): все данные namespace удаляются и
    загружаются заново.
    """
    kind = "main" if namespace == MAIN_NAMESPACE else "isolated"
    if reset and kind == "main":
        raise ValueError("Сброс основного namespace запрещен")
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO namespaces(namespace, kind) VALUES($1, $2) ON CONFLICT (namespace) DO NOTHING",
            namespace, kind,
        )
        if reset:
            for table in ("identities", "accounts", "service_statuses", "tickets", "idempotency_keys", "faults"):
                await conn.execute(f"DELETE FROM {table} WHERE namespace = $1", namespace)
        for ident in state["identities"]:
            await conn.execute(
                """INSERT INTO identities(namespace, user_id, tenant_id, role) VALUES($1,$2,$3,$4)
                   ON CONFLICT (namespace, user_id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id, role = EXCLUDED.role""",
                namespace, ident["user_id"], ident["tenant_id"], ident["role"],
            )
        for acc in state["accounts"]:
            await conn.execute(
                """INSERT INTO accounts(namespace, tenant_id, name, plan, region, storage_used_gib, storage_limit_gib)
                   VALUES($1,$2,$3,$4,$5,$6,$7)
                   ON CONFLICT (namespace, tenant_id) DO UPDATE SET name = EXCLUDED.name, plan = EXCLUDED.plan,
                     region = EXCLUDED.region, storage_used_gib = EXCLUDED.storage_used_gib,
                     storage_limit_gib = EXCLUDED.storage_limit_gib""",
                namespace, acc["tenant_id"], acc["name"], acc["plan"], acc["region"],
                acc["storage_used_gib"], acc["storage_limit_gib"],
            )
        for st in state["service_statuses"]:
            await conn.execute(
                """INSERT INTO service_statuses(namespace, service_id, region, status, incident_id, description)
                   VALUES($1,$2,$3,$4,$5,$6)
                   ON CONFLICT (namespace, service_id, region) DO UPDATE SET status = EXCLUDED.status,
                     incident_id = EXCLUDED.incident_id, description = EXCLUDED.description""",
                namespace, st["service_id"], st["region"], st["status"], st["incident_id"], st["description"],
            )
        inserted = 0
        for t in state["tickets"]:
            res = await conn.execute(
                """INSERT INTO tickets(namespace, ticket_id, user_id, tenant_id, service_id, subject, description,
                                       priority, status, origin)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,'seed') ON CONFLICT (namespace, ticket_id) DO NOTHING""",
                namespace, t["ticket_id"], t["user_id"], t["tenant_id"], t["service_id"], t["subject"],
                t["description"], t["priority"], t["status"],
            )
            inserted += int(res.split()[-1])
        total = await conn.fetchval("SELECT count(*) FROM tickets WHERE namespace = $1", namespace)
    return {"namespace": namespace, "seed_tickets_inserted": inserted, "tickets_total": total}
