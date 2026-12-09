"""База знаний: загрузка документов, разбиение, индексация в Qdrant и поиск с фильтрами.

Правила:
- точка Qdrant имеет детерминированный id = uuid5(chunk_id), поэтому повторная индексация
  той же версии перезаписывает те же точки и не создает дубликатов;
- активна только старшая версия документа со status=current, остальные версии остаются
  в хранилище с active=false и не участвуют в обычном поиске;
- доступ (public / tenant / operator) применяется фильтром Qdrant ДО передачи фрагмента
  модели и повторно проверяется в коде: по полям точки и по PostgreSQL (kb_documents - источник
  истины об активной версии и области доступа). Расхождение индекса с базой (отставший индекс)
  не пропускает фрагмент к модели;
- при смене правила разбиения фрагменты, которых больше нет, удаляются и из PostgreSQL, и из Qdrant.
"""
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import asyncpg
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm
from qdrant_client.http.exceptions import UnexpectedResponse

CHUNK_NS = uuid.UUID("6f1d3c2a-7b7e-4c1a-9d55-3b1f0a9c4e21")
SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Principal:
    namespace: str
    user_id: str
    tenant_id: str
    role: str


def collection_name(prefix: str, embedding_model: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", embedding_model.lower().split("/")[-1]).strip("_")
    return f"{prefix}__{slug}"


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def content_hash(doc: dict) -> str:
    keys = ("document_id", "version", "title", "text", "scope", "tenant_id", "status", "source_kind")
    return hashlib.sha256(json.dumps({k: doc.get(k) for k in keys}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _split_long(part: str, start: int, max_chars: int) -> list[tuple[str, int, int]]:
    """Предложение длиннее max_chars режется по пробелам (или жестко, если пробелов нет)."""
    out = []
    while len(part) > max_chars:
        cut = part.rfind(" ", 0, max_chars + 1)
        if cut <= 0:
            cut = max_chars
        piece = part[:cut].rstrip()
        out.append((piece, start, start + len(piece)))
        rest = part[cut:]
        start += cut + (len(rest) - len(rest.lstrip()))
        part = rest.lstrip()
    if part:
        out.append((part, start, start + len(part)))
    return out


def chunk_text(text: str, max_chars: int, overlap_sentences: int) -> list[tuple[str, int, int]]:
    """Разбить по предложениям в куски не длиннее max_chars с перекрытием в N предложений.

    Ограничение жесткое: перекрытие сокращается, если с ним кусок не помещается, а слишком
    длинное предложение режется на части.
    """
    sentences, pos = [], 0
    for part in SENTENCE_RE.split(text.strip()):
        start = text.find(part, pos)
        sentences += _split_long(part, start, max_chars)
        pos = start + len(part)

    def size(items: list) -> int:
        return sum(len(x[0]) for x in items) + max(0, len(items) - 1)

    chunks, cur = [], []
    for s in sentences:
        if cur and size(cur + [s]) > max_chars:
            chunks.append(cur)
            cur = cur[-overlap_sentences:] if overlap_sentences else []
            while cur and size(cur + [s]) > max_chars:
                cur = cur[1:]
        cur.append(s)
    if cur:
        chunks.append(cur)
    return [(" ".join(x[0] for x in c), c[0][1], c[-1][2]) for c in chunks]


def active_versions(docs: list[dict]) -> dict[str, int]:
    """document_id -> активная версия (старшая среди status=current)."""
    out: dict[str, int] = {}
    for d in docs:
        if d["status"] == "current" and d["version"] > out.get(d["document_id"], -1):
            out[d["document_id"]] = d["version"]
    return out


def access_filter(principal: Principal, corpus: str) -> qm.Filter:
    """Фильтр актуальности и доступа для Qdrant."""
    allowed = [qm.FieldCondition(key="scope", match=qm.MatchValue(value="public"))]
    allowed.append(qm.Filter(must=[
        qm.FieldCondition(key="scope", match=qm.MatchValue(value="tenant")),
        qm.FieldCondition(key="tenant_id", match=qm.MatchValue(value=principal.tenant_id)),
    ]))
    if principal.role == "operator":
        allowed.append(qm.Filter(must=[
            qm.FieldCondition(key="scope", match=qm.MatchValue(value="operator")),
            qm.FieldCondition(key="tenant_id", match=qm.MatchValue(value=principal.tenant_id)),
        ]))
    return qm.Filter(
        must=[
            qm.FieldCondition(key="corpus", match=qm.MatchValue(value=corpus)),
            qm.FieldCondition(key="active", match=qm.MatchValue(value=True)),
        ],
        should=allowed,
    )


def access_allowed(payload: dict, principal: Principal) -> bool:
    """Повторная проверка в коде (на случай ошибки фильтра или отставания индекса)."""
    if not payload.get("active"):
        return False
    scope = payload.get("scope")
    if scope == "public":
        return True
    if payload.get("tenant_id") != principal.tenant_id:
        return False
    return scope == "tenant" or (scope == "operator" and principal.role == "operator")


def describe_filter(principal: Principal, corpus: str) -> dict:
    scopes = ["public", f"tenant:{principal.tenant_id}"]
    if principal.role == "operator":
        scopes.append(f"operator:{principal.tenant_id}")
    return {"corpus": corpus, "active": True, "allowed_scopes": scopes}


class KnowledgeBase:
    def __init__(self, pool: asyncpg.Pool, qdrant: AsyncQdrantClient, embedder, *, chunk_max_chars: int = 600,
                 chunk_overlap_sentences: int = 1):
        self.pool = pool
        self.qdrant = qdrant
        self.embedder = embedder
        self.chunk_max_chars = chunk_max_chars
        self.chunk_overlap_sentences = chunk_overlap_sentences
        self.collection = collection_name("kb", embedder.model_name)

    @property
    def chunker(self) -> dict:
        return {"type": "sentences", "max_chars": self.chunk_max_chars, "overlap_sentences": self.chunk_overlap_sentences}

    async def ensure_collection(self) -> None:
        if await self.qdrant.collection_exists(self.collection):
            return
        try:
            await self.qdrant.create_collection(
                self.collection, vectors_config=qm.VectorParams(size=self.embedder.dim, distance=qm.Distance.COSINE)
            )
            for field in ("corpus", "scope", "tenant_id", "document_id"):
                await self.qdrant.create_payload_index(self.collection, field, qm.PayloadSchemaType.KEYWORD)
            await self.qdrant.create_payload_index(self.collection, "active", qm.PayloadSchemaType.BOOL)
        except UnexpectedResponse as e:
            # Коллекцию одновременно создал другой процесс или задача
            if e.status_code != 409:
                raise

    async def index_documents(self, docs: list[dict], corpus: str = "main") -> dict:
        """Загрузить документы (новые версии поверх старых) и привести индекс в соответствие."""
        await self.ensure_collection()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for d in docs:
                    h = content_hash(d)
                    prev = await conn.fetchval(
                        "SELECT content_hash FROM kb_documents WHERE corpus=$1 AND document_id=$2 AND version=$3",
                        corpus, d["document_id"], d["version"],
                    )
                    if prev is not None and prev != h:
                        raise ValueError(f"{d['document_id']} v{d['version']}: та же версия с другим содержимым")
                    await conn.execute(
                        """INSERT INTO kb_documents(corpus, document_id, version, title, text, scope, tenant_id, status,
                                                    source_kind, content_hash)
                           VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT (corpus, document_id, version) DO NOTHING""",
                        corpus, d["document_id"], d["version"], d["title"], d["text"], d["scope"], d["tenant_id"],
                        d["status"], d.get("source_kind", "manual"), h,
                    )
                rows = [dict(r) for r in await conn.fetch("SELECT * FROM kb_documents WHERE corpus=$1", corpus)]
                active = active_versions(rows)
                for r in rows:
                    r["active"] = active.get(r["document_id"]) == r["version"]
                    await conn.execute(
                        "UPDATE kb_documents SET active=$4 WHERE corpus=$1 AND document_id=$2 AND version=$3",
                        corpus, r["document_id"], r["version"], r["active"],
                    )
                corpus_hash = hashlib.sha256(
                    "|".join(sorted(f"{r['document_id']}:{r['version']}:{r['content_hash']}:{r['active']}" for r in rows)).encode()
                ).hexdigest()
                index_version = "idx-" + hashlib.sha256(
                    json.dumps([self.embedder.model_name, self.chunker, corpus_hash], sort_keys=True).encode()
                ).hexdigest()[:12]

                chunks = []
                old_ids = {x["chunk_id"] for x in await conn.fetch("SELECT chunk_id FROM kb_chunks WHERE corpus=$1", corpus)}
                for r in rows:
                    for ord_, (text, start, end) in enumerate(chunk_text(r["text"], self.chunk_max_chars, self.chunk_overlap_sentences)):
                        chunk_id = f"{corpus}:{r['document_id']}:v{r['version']}:c{ord_}"
                        chunks.append((r, ord_, chunk_id, text, start, end))
                        await conn.execute(
                            """INSERT INTO kb_chunks(chunk_id, corpus, document_id, version, ord, text, char_start, char_end,
                                                     active, index_version)
                               VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                               ON CONFLICT (chunk_id) DO UPDATE SET ord=EXCLUDED.ord, text=EXCLUDED.text,
                                 char_start=EXCLUDED.char_start, char_end=EXCLUDED.char_end, active=EXCLUDED.active,
                                 index_version=EXCLUDED.index_version""",
                            chunk_id, corpus, r["document_id"], r["version"], ord_, text, start, end, r["active"], index_version,
                        )
                # Фрагменты, которых при текущем разбиении больше нет (сменилось правило разбиения)
                stale = sorted(old_ids - {c[2] for c in chunks})
                if stale:
                    await conn.execute("DELETE FROM kb_chunks WHERE chunk_id = ANY($1::text[])", stale)
        # Векторы: для эмбеддинга используем заголовок + текст фрагмента
        vectors = await self.embedder.embed([f"{c[0]['title']}. {c[3]}" for c in chunks], "passage")
        points = []
        for (r, ord_, chunk_id, text, start, end), vec in zip(chunks, vectors):
            points.append(qm.PointStruct(
                id=str(uuid.uuid5(CHUNK_NS, chunk_id)),
                vector=vec,
                payload={
                    "corpus": corpus, "chunk_id": chunk_id, "document_id": r["document_id"], "version": r["version"],
                    "ord": ord_, "title": r["title"], "text": text, "char_start": start, "char_end": end,
                    "scope": r["scope"], "tenant_id": r["tenant_id"], "status": r["status"],
                    "source_kind": r["source_kind"], "active": r["active"], "index_version": index_version,
                },
            ))
        if points:
            await self.qdrant.upsert(self.collection, points=points, wait=True)
        if stale:
            await self.qdrant.delete(self.collection, points_selector=qm.PointIdsList(
                points=[str(uuid.uuid5(CHUNK_NS, c)) for c in stale]), wait=True)
        n_active = sum(1 for c in chunks if c[0]["active"])
        async with self.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO kb_index_state(corpus, index_version, embedding_model, chunker, corpus_hash, documents, active_chunks)
                   VALUES($1,$2,$3,$4,$5,$6,$7)
                   ON CONFLICT (corpus) DO UPDATE SET index_version=EXCLUDED.index_version, embedding_model=EXCLUDED.embedding_model,
                     chunker=EXCLUDED.chunker, corpus_hash=EXCLUDED.corpus_hash, documents=EXCLUDED.documents,
                     active_chunks=EXCLUDED.active_chunks, updated_at=now()""",
                corpus, index_version, self.embedder.model_name, self.chunker, corpus_hash, len(rows), n_active,
            )
        return {"corpus": corpus, "documents": len(rows), "chunks": len(chunks), "active_chunks": n_active,
                "stale_chunks_removed": len(stale), "index_version": index_version, "collection": self.collection}

    async def index_version(self, corpus: str = "main") -> str | None:
        return await self.pool.fetchval("SELECT index_version FROM kb_index_state WHERE corpus=$1", corpus)

    async def search(self, query: str, principal: Principal, *, corpus: str = "main", top_k: int = 4,
                     min_score: float = 0.0) -> dict:
        """Поиск среди действующих и доступных документов. Возвращает и принятые, и отсеянные кандидаты."""
        t0 = time.perf_counter()
        [vec] = await self.embedder.embed([query], "query")
        res = await self.qdrant.query_points(
            self.collection, query=vec, query_filter=access_filter(principal, corpus), limit=top_k, with_payload=True
        )
        # Повторная проверка по PostgreSQL: активность и доступ берутся из kb_documents, а не из точки индекса
        ids = [(p.payload or {}).get("chunk_id") for p in res.points]
        db = {r["chunk_id"]: dict(r) for r in await self.pool.fetch(
            """SELECT c.chunk_id, d.active, d.scope, d.tenant_id FROM kb_chunks c
               JOIN kb_documents d USING (corpus, document_id, version)
               WHERE c.corpus=$1 AND c.chunk_id = ANY($2::text[])""", corpus, [i for i in ids if i])}
        results = []
        for rank, p in enumerate(res.points, start=1):
            pl = dict(p.payload or {})
            decision = "included"
            if not access_allowed(pl, principal):
                decision = "dropped_access_recheck"
            elif pl.get("chunk_id") not in db or not access_allowed(db[pl["chunk_id"]], principal):
                decision = "dropped_db_recheck"
            elif p.score < min_score:
                decision = "dropped_low_score"
            results.append({
                "rank": rank, "chunk_id": pl.get("chunk_id"), "document_id": pl.get("document_id"),
                "version": pl.get("version"), "title": pl.get("title"), "score": round(float(p.score), 4),
                "scope": pl.get("scope"), "source_kind": pl.get("source_kind"), "text": pl.get("text"),
                "index_version": pl.get("index_version"), "decision": decision,
            })
        return {
            "query": query,
            "filters": describe_filter(principal, corpus) | {"top_k": top_k, "min_score": min_score},
            "index_version": await self.index_version(corpus),
            "results": results,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
