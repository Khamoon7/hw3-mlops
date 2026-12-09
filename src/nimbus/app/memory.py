"""Долговременная память пользователя.

Источник истины: таблица memories в PostgreSQL (владелец, ключ, версия, признак удаления).
Qdrant хранит только производный индекс: точка с id = memory.id, в payload номер версии.
Текст факта в контекст модели всегда берется из PostgreSQL после проверки:
  - запись существует, принадлежит этому пользователю этого namespace и не удалена;
  - версия в индексе совпадает с текущей; если индекс отстал (version меньше), берется
    текущее значение из PostgreSQL, а старое значение никогда не попадает в контекст.
Индекс можно перестроить из PostgreSQL (reindex); удаленные факты при этом не восстанавливаются.
Удаление мягкое: deleted=true и новая версия (значение в истории версий не повторяется).
Запись в PostgreSQL и в индекс не атомарны: если Qdrant недоступен после фиксации в PostgreSQL,
операция все равно успешна (index_updated=false), а поиск остается корректным за счет сверки
с PostgreSQL; индекс догоняет при следующем изменении или reindex.
"""
import logging
import time
import uuid

import asyncpg
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm
from qdrant_client.http.exceptions import UnexpectedResponse

from nimbus.app.kb import collection_name

log = logging.getLogger("nimbus.memory")


class MemoryError_(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def memory_text(key: str, value: str) -> str:
    return f"{key.replace('_', ' ')}: {value}"


class MemoryStore:
    def __init__(self, pool: asyncpg.Pool, qdrant: AsyncQdrantClient, embedder, faults):
        self.pool = pool
        self.qdrant = qdrant
        self.embedder = embedder
        self.faults = faults
        self.collection = collection_name("mem", embedder.model_name)

    async def ensure_collection(self) -> None:
        if await self.qdrant.collection_exists(self.collection):
            return
        try:
            await self.qdrant.create_collection(
                self.collection, vectors_config=qm.VectorParams(size=self.embedder.dim, distance=qm.Distance.COSINE))
            for f in ("namespace", "owner_user_id"):
                await self.qdrant.create_payload_index(self.collection, f, qm.PayloadSchemaType.KEYWORD)
        except UnexpectedResponse as e:
            # Коллекцию одновременно создал другой процесс или задача
            if e.status_code != 409:
                raise

    async def _index(self, row: dict) -> None:
        [vec] = await self.embedder.embed([memory_text(row["key"], row["value"])], "passage")
        await self.qdrant.upsert(self.collection, wait=True, points=[qm.PointStruct(
            id=str(row["id"]), vector=vec,
            payload={"namespace": row["namespace"], "owner_user_id": row["owner_user_id"], "key": row["key"],
                     "version": row["version"], "memory_id": str(row["id"])},
        )])

    async def _stale_index(self, namespace: str) -> bool:
        """Сбой stale_vector_memory: изменение не доходит до векторного индекса."""
        return await self.faults.take(namespace, "stale_vector_memory")

    async def _try_index(self, row: dict) -> bool:
        try:
            await self._index(row)
            return True
        except Exception as e:  # noqa: BLE001 - PostgreSQL уже зафиксирован, индекс догонит позже
            log.warning("индекс памяти не обновлен для %s: %s", row["id"], type(e).__name__)
            return False

    async def remember(self, namespace: str, user_id: str, key: str, value: str, *, source: str,
                       require_existing: bool = False) -> dict:
        """Сохранить факт (создать или заменить значение по ключу). Возвращает текущую запись.

        require_existing=True (PATCH /v1/memory/{key}): проверка существования и изменение идут
        в одной транзакции под блокировкой строки, поэтому параллельное удаление не воскрешает факт.
        """
        inserted = False
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM memories WHERE namespace=$1 AND owner_user_id=$2 AND key=$3 FOR UPDATE",
                    namespace, user_id, key)
                if row is None and not require_existing:
                    row = await conn.fetchrow(
                        """INSERT INTO memories(id, namespace, owner_user_id, key, value, version)
                           VALUES($1,$2,$3,$4,$5,1)
                           ON CONFLICT (namespace, owner_user_id, key) DO NOTHING RETURNING *""",
                        uuid.uuid4(), namespace, user_id, key, value)
                    inserted = row is not None
                    if row is None:
                        # Одновременная первая запись того же ключа: берем строку, вставленную другой транзакцией
                        row = await conn.fetchrow(
                            "SELECT * FROM memories WHERE namespace=$1 AND owner_user_id=$2 AND key=$3 FOR UPDATE",
                            namespace, user_id, key)
                if require_existing and (row is None or row["deleted"]):
                    raise MemoryError_(404, "memory_not_found", f"Факт с ключом {key} не найден")
                if not inserted:
                    if not row["deleted"] and row["value"] == value:
                        return dict(row) | {"changed": False}
                    row = await conn.fetchrow(
                        """UPDATE memories SET value=$2, version=version+1, deleted=false, updated_at=now()
                           WHERE id=$1 RETURNING *""", row["id"], value)
                await conn.execute(
                    "INSERT INTO memory_versions(memory_id, version, value, deleted) VALUES($1,$2,$3,false)",
                    row["id"], row["version"], value)
        row = dict(row)
        # Сбой отставания индекса имитируется только для изменения существующего факта
        indexed = False
        if not (not inserted and await self._stale_index(namespace)):
            indexed = await self._try_index(row)
        return row | {"changed": True, "source": source, "index_updated": indexed}

    async def update(self, namespace: str, user_id: str, key: str, value: str) -> dict:
        return await self.remember(namespace, user_id, key, value, source="api_update", require_existing=True)

    async def deleted_keys_since(self, namespace: str, user_id: str, since) -> list[str]:
        """Ключи фактов, удаленных после момента since (начала диалога). Значения не возвращаются."""
        rows = await self.pool.fetch(
            """SELECT key FROM memories WHERE namespace=$1 AND owner_user_id=$2 AND deleted AND updated_at >= $3
               ORDER BY key""", namespace, user_id, since)
        return [r["key"] for r in rows]

    async def delete(self, namespace: str, user_id: str, key: str) -> dict:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """UPDATE memories SET deleted=true, version=version+1, updated_at=now()
                       WHERE namespace=$1 AND owner_user_id=$2 AND key=$3 AND NOT deleted RETURNING *""",
                    namespace, user_id, key)
                if row is None:
                    raise MemoryError_(404, "memory_not_found", f"Факт с ключом {key} не найден")
                # В истории версий значение удаленного факта не повторяем
                await conn.execute(
                    "INSERT INTO memory_versions(memory_id, version, value, deleted) VALUES($1,$2,'',true)",
                    row["id"], row["version"])
        indexed = False
        if not await self._stale_index(namespace):
            try:
                await self.qdrant.delete(self.collection, wait=True,
                                         points_selector=qm.PointIdsList(points=[str(row["id"])]))
                indexed = True
            except Exception as e:  # noqa: BLE001 - удаление уже зафиксировано; поиск отсеет точку по PostgreSQL
                log.warning("точка памяти %s не удалена из индекса: %s", row["id"], type(e).__name__)
        return {"id": str(row["id"]), "key": key, "version": row["version"], "deleted": True,
                "index_updated": indexed}

    async def list(self, namespace: str, user_id: str) -> list[dict]:
        rows = await self.pool.fetch(
            """SELECT id, key, value, version, updated_at FROM memories
               WHERE namespace=$1 AND owner_user_id=$2 AND NOT deleted ORDER BY key""", namespace, user_id)
        return [{"id": str(r["id"]), "key": r["key"], "value": r["value"], "version": r["version"],
                 "updated_at": r["updated_at"].isoformat()} for r in rows]

    async def search(self, namespace: str, user_id: str, query: str, *, top_k: int, min_score: float) -> dict:
        """Поиск по смыслу с проверкой актуальности каждой найденной записи по PostgreSQL."""
        t0 = time.perf_counter()
        [vec] = await self.embedder.embed([query], "query")
        flt = qm.Filter(must=[
            qm.FieldCondition(key="namespace", match=qm.MatchValue(value=namespace)),
            qm.FieldCondition(key="owner_user_id", match=qm.MatchValue(value=user_id)),
        ])
        res = await self.qdrant.query_points(self.collection, query=vec, query_filter=flt, limit=top_k, with_payload=True)
        ids = [uuid.UUID(p.payload["memory_id"]) for p in res.points if p.payload and p.payload.get("memory_id")]
        rows = {r["id"]: r for r in await self.pool.fetch("SELECT * FROM memories WHERE id = ANY($1::uuid[])", ids)}
        results = []
        for rank, p in enumerate(res.points, start=1):
            pl = p.payload or {}
            row = rows.get(uuid.UUID(pl["memory_id"])) if pl.get("memory_id") else None
            item = {"rank": rank, "memory_id": pl.get("memory_id"), "key": pl.get("key"),
                    "index_version": pl.get("version"), "score": round(float(p.score), 4)}
            if row is None or row["namespace"] != namespace or row["owner_user_id"] != user_id:
                item["decision"] = "dropped_not_owned_or_missing"
            elif row["deleted"]:
                item["decision"] = "dropped_deleted"
                item["db_version"] = row["version"]
            elif p.score < min_score:
                item["decision"] = "dropped_low_score"
            else:
                item["decision"] = "included" if row["version"] == pl.get("version") else "included_index_stale"
                item["db_version"] = row["version"]
                item["value"] = row["value"]
            results.append(item)
        return {"query": query,
                "filters": {"namespace": namespace, "owner_user_id": user_id, "top_k": top_k, "min_score": min_score},
                "index_version": self.collection, "results": results,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

    async def reindex(self, namespace: str | None = None) -> dict:
        """Перестроить индекс памяти из PostgreSQL. Удаленные записи в индекс не попадают."""
        await self.ensure_collection()
        flt = None
        if namespace:
            flt = qm.Filter(must=[qm.FieldCondition(key="namespace", match=qm.MatchValue(value=namespace))])
        await self.qdrant.delete(self.collection, wait=True,
                                 points_selector=qm.FilterSelector(filter=flt or qm.Filter(must=[])))
        q = "SELECT * FROM memories WHERE NOT deleted" + (" AND namespace=$1" if namespace else "")
        rows = [dict(r) for r in await self.pool.fetch(q, *([namespace] if namespace else []))]
        for r in rows:
            await self._index(r)
        return {"collection": self.collection, "namespace": namespace, "indexed": len(rows)}

    async def purge_namespace(self, namespace: str) -> None:
        await self.qdrant.delete(self.collection, wait=True, points_selector=qm.FilterSelector(
            filter=qm.Filter(must=[qm.FieldCondition(key="namespace", match=qm.MatchValue(value=namespace))])))
