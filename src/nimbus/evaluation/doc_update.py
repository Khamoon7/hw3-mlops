"""Проверка обновления документа на отдельном корпусе: make doc-update.

1. Загружаем документ upload_limits v2 в корпус doc_update_<id> и ищем лимит Team.
2. Повторно загружаем ту же версию: число фрагментов и точек Qdrant не меняется (нет дубликатов).
3. Загружаем новую версию v3 (Team 2048 МиБ): поиск возвращает только v3, фрагменты v2 неактивны.
4. Пробуем загрузить v3 с другим текстом: отказ (та же версия с другим содержимым).
Основной корпус main не затрагивается. Результат: runs/doc_update/<id>.json
"""
import asyncio
import json
import uuid
from datetime import datetime, timezone

from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

from nimbus.app.kb import collection_name, read_jsonl
from nimbus.config import load_config
from nimbus.db import create_pool
from nimbus.evaluation.client import AppClient
from nimbus.settings import settings


async def counts(corpus: str, collection: str) -> dict:
    pool = await create_pool(settings.app_db_dsn, max_size=2)
    q = AsyncQdrantClient(url=settings.qdrant_url)
    try:
        rows = await pool.fetch("SELECT version, active, count(*) n FROM kb_chunks WHERE corpus=$1 GROUP BY 1,2 ORDER BY 1", corpus)
        flt = qm.Filter(must=[qm.FieldCondition(key="corpus", match=qm.MatchValue(value=corpus))])
        active = qm.Filter(must=[qm.FieldCondition(key="corpus", match=qm.MatchValue(value=corpus)),
                                 qm.FieldCondition(key="active", match=qm.MatchValue(value=True))])
        return {"pg_chunks": [dict(r) for r in rows],
                "qdrant_points": (await q.count(collection, count_filter=flt, exact=True)).count,
                "qdrant_active_points": (await q.count(collection, count_filter=active, exact=True)).count}
    finally:
        await q.close()
        await pool.close()


def main() -> None:
    c = AppClient()
    cfg = load_config()
    corpus = f"doc_update_{uuid.uuid4().hex[:6]}"
    collection = collection_name("kb", cfg.retrieval["embedding_model"])
    docs = {d["document_id"] + str(d["version"]): d for d in read_jsonl(settings.data_dir / "knowledge.jsonl")}
    v2 = docs["upload_limits2"]
    # В исходных данных между тарифом и лимитом длинное тире (U+2014)
    v3 = v2 | {"version": 3, "text": v2["text"].replace("Team \u2014 1024 МиБ", "Team \u2014 2048 МиБ")}
    query = "Какой максимальный размер файла на Team?"
    report = {"corpus": corpus, "query": query, "at": datetime.now(timezone.utc).isoformat(), "steps": []}

    def index(documents, label):
        r = c.http.post("/admin/kb/index", json={"corpus": corpus, "documents": documents}, headers=c.admin, timeout=120)
        return {"label": label, "http_status": r.status_code, "response": r.json()}

    def search(label):
        r = c.http.post("/admin/kb/search", params={"corpus": corpus, "q": query, "ns": "main", "user": "alice"},
                        headers=c.admin, timeout=60).json()
        return {"label": label, "index_version": r["index_version"],
                "results": [{k: x[k] for k in ("document_id", "version", "score", "decision")} | {"text": x["text"][:90]}
                            for x in r["results"]]}

    report["steps"].append(index([v2], "загрузка v2"))
    report["steps"].append(search("поиск после v2"))
    report["steps"].append({"label": "счетчики после v2"} | asyncio.run(counts(corpus, collection)))
    report["steps"].append(index([v2], "повторная загрузка v2"))
    report["steps"].append({"label": "счетчики после повтора v2"} | asyncio.run(counts(corpus, collection)))
    report["steps"].append(index([v3], "загрузка v3"))
    report["steps"].append(search("поиск после v3"))
    report["steps"].append({"label": "счетчики после v3"} | asyncio.run(counts(corpus, collection)))
    report["steps"].append(index([v3 | {"text": "Другой текст той же версии."}], "v3 с другим текстом"))

    s = report["steps"]
    after_v3 = s[6]["results"]
    report["checks"] = {
        "no_duplicates_on_reindex": s[2]["qdrant_points"] == s[4]["qdrant_points"] and s[2]["pg_chunks"] == s[4]["pg_chunks"],
        "only_v3_in_search": bool(after_v3) and all(x["version"] == 3 for x in after_v3),
        "v2_inactive": any(r["version"] == 2 and not r["active"] for r in s[7]["pg_chunks"]),
        "index_version_changed": s[1]["index_version"] != s[6]["index_version"],
        "same_version_conflict_rejected": s[8]["http_status"] == 409,
    }
    out = settings.project_root / "runs" / "doc_update"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{corpus}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report["checks"], ensure_ascii=False, indent=2))
    for st in s:
        if "results" in st:
            print(st["label"], [(x["document_id"], x["version"], x["score"]) for x in st["results"]])
    print(f"Готово: {path}")


if __name__ == "__main__":
    main()
