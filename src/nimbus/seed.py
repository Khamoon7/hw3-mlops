"""make seed: загрузить выданные данные. Повторный запуск не создает дубликаты и не удаляет новые обращения."""
import asyncio
import hashlib
import json

import httpx
from qdrant_client import AsyncQdrantClient

from nimbus.app.embeddings import Embedder
from nimbus.app.kb import KnowledgeBase, read_jsonl
from nimbus.config import load_config
from nimbus.db import apply_schema, create_pool
from nimbus.domain.state import MAIN_NAMESPACE, load_state
from nimbus.settings import settings


def token_sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def seed_identities(pool, state: dict) -> dict:
    tokens = settings.user_tokens()
    created, missing = 0, []
    async with pool.acquire() as conn:
        async with conn.transaction():
            for ident in state["identities"]:
                tok = tokens.get(ident["user_id"])
                if not tok:
                    missing.append(ident["user_id"])
                    continue
                h = token_sha(tok)
                # Старые токены этого пользователя основного стенда отзываются
                await conn.execute(
                    "DELETE FROM identities WHERE namespace=$1 AND user_id=$2 AND token_sha256<>$3",
                    MAIN_NAMESPACE, ident["user_id"], h,
                )
                res = await conn.execute(
                    """INSERT INTO identities(token_sha256, namespace, user_id, tenant_id, role) VALUES($1,$2,$3,$4,$5)
                       ON CONFLICT (token_sha256) DO NOTHING""",
                    h, MAIN_NAMESPACE, ident["user_id"], ident["tenant_id"], ident["role"],
                )
                created += int(res.split()[-1])
    return {"identities_created": created, "identities_without_token": missing}


async def main() -> None:
    cfg = load_config()
    state = load_state(settings.data_dir / "service_state.json")
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(f"{settings.domain_api_url}/admin/seed", headers={"Authorization": f"Bearer {settings.admin_token}"})
        r.raise_for_status()
        domain = r.json()
    pool = await create_pool(settings.app_db_dsn)
    await apply_schema(pool, "app_schema.sql")
    idents = await seed_identities(pool, state)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, timeout=30)
    embedder = Embedder(cfg.retrieval["embedding_model"], settings.embedding_cache)
    kb = KnowledgeBase(pool, qdrant, embedder, chunk_max_chars=cfg.retrieval["chunk_max_chars"],
                       chunk_overlap_sentences=cfg.retrieval["chunk_overlap_sentences"])
    index = await kb.index_documents(read_jsonl(settings.data_dir / "knowledge.jsonl"), corpus=cfg.retrieval["corpus"])
    print(json.dumps({"domain": domain, "app": idents, "knowledge_index": index}, ensure_ascii=False, indent=2))
    await qdrant.close()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
