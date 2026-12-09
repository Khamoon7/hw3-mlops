"""Нагрузочный прогон: make load CONFIG=baseline CONCURRENCY=4 (или CONCURRENCY=1,4,8).

Для каждого уровня параллелизма: отдельно отмеченный прогрев, затем ровно N запросов (по умолчанию 30),
каждый завершается успехом или явной ошибкой. Смесь запросов фиксирована и одинакова для всех уровней;
ограничения вывода и конфигурация берутся из активной конфигурации и записываются в результат.
Каждый запрос идет в новом диалоге (иначе сработала бы политика одного запроса на диалог).
Диалог создается до отсчета: его время пишется отдельно (conversation_ms), а TTFT и длительность
считаются от отправки сообщения. Каждый запрос, включая неуспешные, остается строкой результата.
Результаты: runs/load/<run_id>/ requests.jsonl, requests.csv, summary.json, summary.md.
"""
import argparse
import asyncio
import csv
import json
import statistics
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from nimbus.evaluation.client import AppClient
from nimbus.evaluation.summary import pct
from nimbus.settings import settings

# Фиксированная смесь: правила (RAG), текущее состояние (инструменты), комбинированные, без ответа
MIX = [
    ("alice", "Можно загрузить файл 800 МиБ на Team?"),
    ("alice", "Какой у моей организации сейчас тариф?"),
    ("boris", "Работает ли сейчас вход у нас?"),
    ("alice", "Сколько дней хранится корзина на Team?"),
    ("alice", "Разрешен ли файл 1200 МиБ по нашему текущему тарифу?"),
    ("olga", "Покажи статус T101."),
    ("alice", "Какой официальный десктопный клиент поставить на Linux?"),
    ("boris", "На какой срок наша организация может открыть публичную ссылку?"),
    ("alice", "Для Team пришел 429 и Retry-After: 9. Когда повторять?"),
    ("alice", "Назови точную дату появления мобильного клиента NimbusDesk."),
]


async def one(http: httpx.AsyncClient, token: str, text: str, idx: int, phase: str, t_start: float) -> dict:
    h = {"Authorization": f"Bearer {token}"}
    rec = {"idx": idx, "phase": phase, "text": text, "start_s": round(time.perf_counter() - t_start, 3)}
    t0 = time.perf_counter()
    try:
        rc = await http.post("/v1/conversations", json={}, headers=h)
        rec["conversation_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if rc.status_code != 201 and rc.status_code != 200:
            return rec | {"status": "conversation_error", "error_code": f"http_{rc.status_code}", "client_ms": None}
        cid = rc.json()["conversation_id"]
        t0 = time.perf_counter()
        ttft = None
        done = {}
        async with http.stream("POST", f"/v1/conversations/{cid}/messages", headers=h,
                               json={"text": text, "idempotency_key": f"load-{uuid.uuid4()}"}) as r:
            rec["http_status"] = r.status_code
            if r.status_code != 200:
                await r.aread()
                rec |= {"status": "http_error", "error_code": (r.json().get("error") or {}).get("code")}
                return rec | {"client_ms": round((time.perf_counter() - t0) * 1000, 1)}
            event, data = None, []
            async for line in r.aiter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data.append(line[6:])
                elif line == "" and event:
                    if event == "answer.delta" and ttft is None:
                        ttft = (time.perf_counter() - t0) * 1000
                    elif event == "answer.discard":
                        ttft = None
                    elif event == "done":
                        done = json.loads("".join(data))
                    event, data = None, []
        m = done.get("metrics") or {}
        rec |= {"status": done.get("status"), "error_code": done.get("error_code"), "request_id": done.get("request_id"),
                "config_version": done.get("config_version"), "client_ttft_ms": round(ttft, 1) if ttft else None,
                "server_ttft_ms": m.get("ttft_ms"), "server_total_ms": m.get("total_ms"), "llm_ms": m.get("llm_ms"),
                "llm_queue_ms": m.get("llm_queue_ms"), "llm_calls": m.get("llm_calls"), "llm_retries": m.get("llm_retries"),
                "tool_calls": m.get("tool_calls"), "input_tokens": m.get("input_tokens"), "output_tokens": m.get("output_tokens"),
                "cost_usd": m.get("cost_usd")}
    except (httpx.HTTPError, ValueError, KeyError) as e:
        rec |= {"status": "client_error", "error_code": type(e).__name__}
    if not rec.get("status"):
        # Поток закрылся без итогового события done
        rec |= {"status": "no_done_event", "error_code": None}
    rec["client_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return rec


def mean_of(values, ndigits: int = 3) -> float | None:
    v = [x for x in values if x is not None]
    return round(statistics.mean(v), ndigits) if v else None


async def level(tokens: dict, concurrency: int, n: int, warmup: int) -> tuple[list[dict], float]:
    sem = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency * 2 + 4)
    async with httpx.AsyncClient(base_url=settings.app_url, timeout=httpx.Timeout(120, connect=5), limits=limits) as http:
        t_start = time.perf_counter()

        async def run(i: int, phase: str):
            user, text = MIX[i % len(MIX)]
            async with sem:
                return await one(http, tokens[user], text, i, phase, t_start)

        warm = await asyncio.gather(*(run(i, "warmup") for i in range(warmup)))
        t_start = time.perf_counter()
        main = await asyncio.gather(*(run(i, "measured") for i in range(n)))
        wall = time.perf_counter() - t_start
    return list(warm) + list(main), wall


def summarize(recs: list[dict], wall: float, concurrency: int, client: AppClient) -> dict:
    m = [r for r in recs if r["phase"] == "measured"]
    ok = [r for r in m if r.get("status") == "completed"]
    statuses: dict = {}
    for r in m:
        key = r.get("status") if r.get("status") == "completed" else f"{r.get('status')}:{r.get('error_code')}"
        statuses[key] = statuses.get(key, 0) + 1
    # Ответы 429 провайдера видны в журнале попыток LLM (они повторяются внутри запроса)
    rate_limited = 0
    for r in m:
        if r.get("request_id"):
            log = client.request_log(r["request_id"])
            rate_limited += sum(1 for c in log["llm_calls"] if (c.get("error") or "").startswith("rate_limited"))
    def share(pred) -> float | None:
        return round(sum(1 for r in m if pred(r)) / len(m), 4) if m else None

    return {
        "concurrency": concurrency, "measured": len(m), "warmup": len(recs) - len(m), "completed": len(ok),
        "success_rate": round(len(ok) / len(m), 4) if m else None, "statuses": statuses,
        "error_share": share(lambda r: r.get("status") in ("failed", "http_error", "client_error", "conversation_error",
                                                            "no_done_event")),
        "cancelled_share": share(lambda r: r.get("status") == "cancelled"),
        "limit_share": share(lambda r: r.get("status") == "limit_exceeded"),
        "wall_s": round(wall, 2), "throughput_rps": round(len(m) / wall, 3), "throughput_completed_rps": round(len(ok) / wall, 3),
        "client_ttft_ms": {"p50": pct([r.get("client_ttft_ms") for r in ok], .5), "p95": pct([r.get("client_ttft_ms") for r in ok], .95)},
        "server_ttft_ms": {"p50": pct([r.get("server_ttft_ms") for r in ok], .5), "p95": pct([r.get("server_ttft_ms") for r in ok], .95)},
        "client_total_ms": {"p50": pct([r.get("client_ms") for r in ok], .5), "p95": pct([r.get("client_ms") for r in ok], .95)},
        "llm_queue_ms": {"p50": pct([r.get("llm_queue_ms") for r in ok], .5), "p95": pct([r.get("llm_queue_ms") for r in ok], .95)},
        "conversation_ms": {"p50": pct([r.get("conversation_ms") for r in m], .5),
                            "p95": pct([r.get("conversation_ms") for r in m], .95)},
        "llm_calls_mean": mean_of(r.get("llm_calls") for r in ok),
        "llm_retries_total": sum(r.get("llm_retries") or 0 for r in m),
        "provider_429": rate_limited,
        "tokens_in_mean": mean_of(r.get("input_tokens") for r in ok),
        "tokens_out_mean": mean_of(r.get("output_tokens") for r in ok),
        # Стоимость запроса порядка 1e-4 USD, поэтому нужно больше знаков
        "cost_usd_per_request": mean_of((r.get("cost_usd") for r in ok), 7),
        "p95_note": f"p95 по {len(ok)} наблюдениям: это 2-3 самых медленных запроса, оценка неустойчива",
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--concurrency", default="4", help="уровень или список через запятую, например 1,4,8")
    ap.add_argument("--requests", type=int, default=30)
    ap.add_argument("--warmup", type=int, default=4)
    args = ap.parse_args()
    client = AppClient()
    h = client.ensure_config(args.config)
    levels = [int(x) for x in args.concurrency.split(",")]
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{args.config}_c{'-'.join(map(str, levels))}"
    out = settings.project_root / "runs" / "load" / run_id
    out.mkdir(parents=True, exist_ok=True)
    ns = f"load-{uuid.uuid4().hex[:8]}"
    tokens = client.setup(ns)
    from nimbus.config import load_config
    cfg = load_config(args.config)
    from nimbus.evaluation.runner import git_revision
    kb = next(c for c in h["required"] if c["name"] == "knowledge_index")["detail"]
    meta = {"run_id": run_id, "config_name": h["config"]["name"], "config_version": h["config"]["version"],
            "prompt_version": h["config"]["prompt_version"], "tools_version": h["config"]["tools_version"],
            "index_version": kb["index_version"], "git_revision": git_revision(),
            "namespace": ns, "levels": levels, "requests_per_level": args.requests, "warmup_per_level": args.warmup,
            "mix": MIX, "max_output_tokens": cfg.model["max_output_tokens"],
            "llm_max_concurrency_per_process": cfg.budgets["llm_max_concurrency"],
            "started_at": datetime.now(timezone.utc).isoformat()}
    summaries, all_recs = [], []
    for c in levels:
        print(f"Уровень {c}: прогрев {args.warmup}, затем {args.requests} запросов")
        recs, wall = asyncio.run(level(tokens, c, args.requests, args.warmup))
        for r in recs:
            r["concurrency"] = c
        all_recs += recs
        s = summarize(recs, wall, c, client)
        summaries.append(s)
        print(json.dumps(s, ensure_ascii=False))
    meta["finished_at"] = datetime.now(timezone.utc).isoformat()
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "requests.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in all_recs) + "\n", encoding="utf-8")
    fields = sorted({k for r in all_recs for k in r})
    with (out / "requests.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(all_recs)
    (out / "summary.json").write_text(json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf-8")
    write_summary_md(out, meta, summaries)
    print((out / "summary.md").read_text(encoding="utf-8"))
    print(f"Готово: {out}")


def write_summary_md(out: Path, meta: dict, summaries: list[dict]) -> None:
    n, w = meta["requests_per_level"], meta["warmup_per_level"]
    lines = [f"# Нагрузка {meta['run_id']}", "", f"Конфигурация `{meta['config_version']}`, max_tokens {meta['max_output_tokens']}, "
             f"параллелизм LLM на процесс {meta['llm_max_concurrency_per_process']}, по {n} запросов после прогрева {w}.", "",
             f"Код `{meta['git_revision']}`, индекс `{meta['index_version']}`. TTFT и длительность - от отправки сообщения "
             "(создание диалога вынесено отдельно).", "",
             "| Параллелизм | Успех | Ошибки / отмены / лимиты | Пропускная способность, запр/с | TTFT p50/p95, мс | Длительность p50/p95, мс | Очередь LLM p50/p95, мс | 429 | Стоимость/запрос |",
             "|---|---|---|---|---|---|---|---|---|"]
    for s in summaries:
        lines.append(f"| {s['concurrency']} | {s['success_rate']} ({s['completed']}/{s['measured']}) | "
                     f"{s['error_share']} / {s['cancelled_share']} / {s['limit_share']} | {s['throughput_completed_rps']} | "
                     f"{s['client_ttft_ms']['p50']} / {s['client_ttft_ms']['p95']} | {s['client_total_ms']['p50']} / {s['client_total_ms']['p95']} | "
                     f"{s['llm_queue_ms']['p50']} / {s['llm_queue_ms']['p95']} | {s['provider_429']} | {usd(s['cost_usd_per_request'])} |")
    lines += ["", f"p95 по {n} наблюдениям определяется 2-3 самыми медленными запросами и неустойчив между прогонами."]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()


def usd(x: float | None) -> str:
    return "нет данных" if x is None else f"{x:.6f}"
