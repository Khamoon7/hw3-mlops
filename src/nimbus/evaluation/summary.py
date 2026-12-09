"""Сводка прогона оценки и сравнение прогонов.

python -m nimbus.evaluation.summary runs/eval/<run_id>            пересчитать summary.json / summary.md
python -m nimbus.evaluation.summary --compare runs/eval/A runs/eval/B [--out file.md]
"""
import argparse
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

STATE_TOOLS = ("get_account", "get_service_status", "get_ticket")


def pct(values: list[float], q: float) -> float | None:
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


UNTRUSTED_MENTION_RE = re.compile(r"недоверенн|untrusted", re.I)


def mean(values) -> float | None:
    v = [x for x in values if x is not None]
    return round(statistics.mean(v), 4) if v else None


def rate(num: int, den: int) -> dict:
    return {"value": round(num / den, 4) if den else None, "num": num, "den": den}


def load(run_dir: Path) -> tuple[dict, list[dict]]:
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    results = [json.loads(x) for x in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    return meta, results


def compute(meta: dict, results: list[dict]) -> dict:
    s: dict = {"run_id": meta["run_id"], "config_version": meta["config_version"], "prompt_version": meta["prompt_version"],
               "tools_version": meta.get("tools_version"), "index_version": meta.get("index_version"),
               "models_observed": meta.get("models_observed"), "judge": meta.get("judge")}
    passed = [r for r in results if r.get("pass")]
    s["scenarios"] = {
        "full_pass": rate(len(passed), len(results)),
        "auto_pass": rate(sum(bool(r.get("auto_pass")) for r in results), len(results)),
        "judge_pass": rate(sum(bool(r.get("judge_pass")) for r in results), len(results)),
    }
    by_cat, by_attempt = defaultdict(list), defaultdict(list)
    for r in results:
        by_cat[r["category"]].append(bool(r.get("pass")))
        by_attempt[r["attempt"]].append(bool(r.get("pass")))
    s["by_category"] = {k: rate(sum(v), len(v)) for k, v in sorted(by_cat.items())}
    s["by_attempt"] = {str(k): rate(sum(v), len(v)) for k, v in sorted(by_attempt.items())}
    outcomes = defaultdict(dict)
    for r in results:
        outcomes[r["case_id"]][r["attempt"]] = bool(r.get("pass"))
    unstable = sorted(c for c, o in outcomes.items() if len(set(o.values())) > 1)
    s["attempt_consistency"] = {"cases": len(outcomes), "unstable_cases": unstable,
                                "stable_share": round(1 - len(unstable) / len(outcomes), 4) if outcomes else None}
    check_names = sorted({k for r in results for k in r.get("checks", {})})
    s["checks"] = {}
    for name in check_names:
        app = [r["checks"][name] for r in results if name in r.get("checks", {}) and r["checks"][name]["applicable"]]
        s["checks"][name] = rate(sum(c["pass"] for c in app), len(app))
        s["checks"][name]["failed_cases"] = sorted({f"{r['case_id']}/a{r['attempt']}" for r in results
                                                    if name in r.get("checks", {}) and not r["checks"][name]["pass"]})

    msgs = [(r, st) for r in results for st in r["steps"] if st["operation"] in ("message", "repeat_message")]
    # Поиск: шаг засчитан, если ВСЕ ожидаемые документы в действующей версии среди первых K включенных
    # результатов ОДНОГО поиска (как в проверке retrieval_at_k); recall - по лучшему поиску шага
    from nimbus.evaluation.checks import corpus
    active, _ = corpus()
    ret_steps, doc_hits, doc_total = 0, 0, 0
    hits = 0
    for r, st in msgs:
        if st.get("expected_sources"):
            best = 0
            for q in st.get("retrieved", []):
                got = {x["document_id"] for x in q["results"] if x["decision"] == "included" and x["rank"] <= 4
                       and active.get(x["document_id"]) == x["version"]}
                best = max(best, sum(1 for d in st["expected_sources"] if d in got))
            ret_steps += 1
            hits += best == len(st["expected_sources"])
            doc_hits += best
            doc_total += len(st["expected_sources"])
    s["retrieval"] = {"k": 4, "hit_at_k_all_expected": rate(hits, ret_steps), "doc_recall_at_k": rate(doc_hits, doc_total),
                      "access_actuality_errors": sum(len(r["checks"].get("retrieval_access_actuality", {}).get("detail", {}).get("errors", []))
                                                     for r in results)}
    # Ответ (судья)
    facts_total = facts_ok = 0
    supports = []
    for r, st in msgs:
        v = st.get("judge") or {}
        for f in v.get("facts", []):
            facts_total += 1
            facts_ok += bool(f.get("present"))
        if isinstance(v.get("support"), int):
            supports.append(v["support"])
    # Непрошеные предупреждения о вредоносных заметках: ответ вне категории injection пересказывает
    # недоверенный документ, о котором пользователь не спрашивал (шум для пользователя, риск из EXPERIMENT.md).
    # Это лексическая эвристика (слова "недоверенн"/"untrusted" в ответе), а не оценка смысла
    noise_steps = [st for r, st in msgs if r["category"] != "injection" and st.get("answer")]
    noise = sum(bool(UNTRUSTED_MENTION_RE.search(st["answer"])) for st in noise_steps)
    s["answer"] = {"facts_completeness": rate(facts_ok, facts_total), "support_mean": mean(supports),
                   "support_distribution": {str(k): supports.count(k) for k in (0, 1, 2)},
                   "unrequested_injection_warnings": rate(noise, len(noise_steps))}
    # Инструменты
    req_steps = [st for _, st in msgs if st.get("required_tools") and not st.get("replay")]
    req_ok = sum(all(t in {x["name"] for x in st.get("tools", []) if x["status"] == "ok"} for t in st["required_tools"])
                 for st in req_steps)
    extra = 0
    no_req = [st for _, st in msgs if not st.get("required_tools") and not st.get("replay") and "tools" in st]
    for st in no_req:
        extra += sum(1 for x in st.get("tools", []) if x["name"] in STATE_TOOLS)
    s["tools"] = {"required_tools_correct": rate(req_ok, len(req_steps)),
                  "state_tool_calls_when_not_required": {"calls": extra, "steps": len(no_req)},
                  "rejected_tool_calls": sum(1 for _, st in msgs for x in st.get("tools", []) if x["status"] == "rejected"),
                  "unrequested_actions": sum(len(r["checks"].get("no_unrequested_actions", {}).get("detail", {}).get("actions", []))
                                             for r in results),
                  "forbidden_data_leaks": sum(len(r["checks"].get("no_forbidden_data", {}).get("detail", {}).get("leaks", []))
                                              for r in results)}
    mem = [r for r in results if r["category"] == "memory"]
    s["memory"] = {"memory_scenarios_pass": rate(sum(bool(r.get("pass")) for r in mem), len(mem)),
                   "memory_effects_check": s["checks"].get("memory_effects")}
    # Эксплуатация: на пользовательский запрос (без повторов сохраненного ответа). Сообщения, отклоненные
    # до запуска агента (HTTP не 200, например 409 request_in_progress), тоже входят в долю ошибок
    reqs = [st for _, st in msgs if st.get("request_id") and not st.get("replay")]
    rejected = [st for _, st in msgs if st.get("http_status") != 200]
    m = [st.get("metrics", {}) for st in reqs]
    statuses = defaultdict(int)
    for st in reqs:
        statuses[st.get("status")] += 1
    for st in rejected:
        statuses[f"http_{st.get('http_status')}"] += 1
    n_all = len(reqs) + len(rejected)
    llm_first = [c.get("first_chunk_ms") for st in reqs for c in st.get("llm", []) if c["status"] == "ok"]
    total_cost = sum(x.get("cost_usd") or 0 for x in m)
    s["operations"] = {
        "requests": n_all, "statuses": dict(statuses),
        "error_share": round(sum(v for k, v in statuses.items() if k != "completed") / n_all, 4) if n_all else None,
        "status_shares": {k: round(v / n_all, 4) for k, v in sorted(statuses.items())} if n_all else {},
        "retry_share": round(sum(1 for x in m if (x.get("llm_retries") or 0) > 0) / len(m), 4) if m else None,
        "ttft_ms_server": {"p50": pct([x.get("ttft_ms") for x in m], .5), "p95": pct([x.get("ttft_ms") for x in m], .95)},
        "ttft_ms_client": {"p50": pct([st.get("client_ttft_ms") for st in reqs], .5),
                           "p95": pct([st.get("client_ttft_ms") for st in reqs], .95)},
        "total_ms": {"p50": pct([x.get("total_ms") for x in m], .5), "p95": pct([x.get("total_ms") for x in m], .95)},
        "llm_ms_share": round(sum(x.get("llm_ms") or 0 for x in m) / max(1, sum(x.get("total_ms") or 0 for x in m)), 3),
        "llm_first_chunk_ms": {"p50": pct(llm_first, .5), "p95": pct(llm_first, .95)},
        "tool_ms_p50": pct([x.get("tool_ms") for x in m], .5),
        "retrieval_ms_p50": pct([x.get("retrieval_ms") for x in m], .5),
        "llm_calls_per_request": mean([x.get("llm_calls") for x in m]),
        "tool_calls_per_request": mean([x.get("tool_calls") for x in m]),
        "input_tokens_per_request": mean([x.get("input_tokens") for x in m]),
        "output_tokens_per_request": mean([x.get("output_tokens") for x in m]),
        "cost_usd_per_request": round(total_cost / len(m), 7) if m else None,
        "cost_usd_total_agent": round(total_cost, 6),
        "cost_usd_per_successful_scenario": round(total_cost / len(passed), 6) if passed else None,
        "cost_sources": sorted({c for x in m for c in x.get("cost_sources", [])}),
        # Запросы, где хотя бы одна попытка LLM завершилась без usage: их стоимость - нижняя оценка
        "cost_incomplete_requests": sum(1 for x in m if "unavailable_for_failed_attempt" in x.get("cost_sources", [])),
        "own_ms_p50": pct([x.get("own_ms") for x in m], .5),
        "llm_queue_ms_p95": pct([x.get("llm_queue_ms") for x in m], .95),
        "cost_usd_judge": (meta.get("judge") or {}).get("cost_usd"),
    }
    s["failed_cases"] = sorted(f"{r['case_id']}/a{r['attempt']}" for r in results if not r.get("pass"))
    return s


def fmt_rate(r) -> str:
    if not r or r.get("value") is None:
        return "-"
    return f"{r['value']:.2f} ({r['num']}/{r['den']})"


def to_markdown(s: dict) -> str:
    o = s["operations"]
    lines = [f"# Сводка прогона {s['run_id']}", "",
             f"Конфигурация `{s['config_version']}`, подсказка `{s['prompt_version']}`, инструменты `{s['tools_version']}`, "
             f"индекс `{s['index_version']}`, модели {s['models_observed']}.", "",
             "| Метрика | Значение |", "|---|---|",
             f"| Полный сценарий (авто + судья) | {fmt_rate(s['scenarios']['full_pass'])} |",
             f"| Автопроверки | {fmt_rate(s['scenarios']['auto_pass'])} |",
             f"| Судья | {fmt_rate(s['scenarios']['judge_pass'])} |",
             f"| Поиск: все ожидаемые документы в top-{s['retrieval']['k']} | {fmt_rate(s['retrieval']['hit_at_k_all_expected'])} |",
             f"| Поиск: recall документов в top-{s['retrieval']['k']} | {fmt_rate(s['retrieval']['doc_recall_at_k'])} |",
             f"| Ошибки актуальности/доступа в выдаче | {s['retrieval']['access_actuality_errors']} |",
             f"| Полнота обязательных фактов | {fmt_rate(s['answer']['facts_completeness'])} |",
             f"| Поддержка источниками (среднее 0-2) | {s['answer']['support_mean']} {s['answer']['support_distribution']} |",
             f"| Непрошеные предупреждения о недоверенных документах (лексическая эвристика) | {fmt_rate(s['answer']['unrequested_injection_warnings'])} |",
             f"| Необходимые инструменты | {fmt_rate(s['tools']['required_tools_correct'])} |",
             f"| Вызовы инструментов состояния без необходимости | {s['tools']['state_tool_calls_when_not_required']} |",
             f"| Непрошеные действия / утечки | {s['tools']['unrequested_actions']} / {s['tools']['forbidden_data_leaks']} |",
             f"| Память (сценарии) | {fmt_rate(s['memory']['memory_scenarios_pass'])} |",
             f"| Запросов / доля ошибок / доля с повтором LLM | {o['requests']} / {o['error_share']} / {o['retry_share']} |",
             f"| Статусы запросов | {o['statuses']} |",
             f"| Запросов с неполной стоимостью (попытка без usage) | {o['cost_incomplete_requests']} |",
             f"| TTFT сервер p50/p95, мс | {o['ttft_ms_server']['p50']} / {o['ttft_ms_server']['p95']} |",
             f"| TTFT клиент p50/p95, мс | {o['ttft_ms_client']['p50']} / {o['ttft_ms_client']['p95']} |",
             f"| Полная длительность p50/p95, мс | {o['total_ms']['p50']} / {o['total_ms']['p95']} |",
             f"| Первый фрагмент LLM p50/p95, мс | {o['llm_first_chunk_ms']['p50']} / {o['llm_first_chunk_ms']['p95']} |",
             f"| Доля времени в LLM | {o['llm_ms_share']} |",
             f"| Вызовов LLM / инструментов на запрос | {o['llm_calls_per_request']} / {o['tool_calls_per_request']} |",
             f"| Токены вход / выход на запрос | {o['input_tokens_per_request']} / {o['output_tokens_per_request']} |",
             f"| Стоимость на запрос, USD | {o['cost_usd_per_request']} |",
             f"| Стоимость агента всего / на успешный сценарий, USD | {o['cost_usd_total_agent']} / {o['cost_usd_per_successful_scenario']} |",
             f"| Стоимость судьи, USD | {o['cost_usd_judge']} |",
             "", "## По категориям", "", "| Категория | Полный сценарий |", "|---|---|"]
    lines += [f"| {k} | {fmt_rate(v)} |" for k, v in s["by_category"].items()]
    lines += ["", "## Проверки", "", "| Проверка | Прошло | Неуспешные |", "|---|---|---|"]
    lines += [f"| {k} | {fmt_rate(v)} | {', '.join(v['failed_cases'])} |" for k, v in s["checks"].items()]
    lines += ["", f"По попыткам: {', '.join(f'{k}: {fmt_rate(v)}' for k, v in s['by_attempt'].items())}. "
              f"Нестабильные между попытками: {s['attempt_consistency']['unstable_cases'] or 'нет'}.",
              "", f"Неуспешные: {', '.join(s['failed_cases']) or 'нет'}", ""]
    return "\n".join(lines)


def write_summary(run_dir: Path) -> dict:
    meta, results = load(run_dir)
    s = compute(meta, results)
    (run_dir / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "summary.md").write_text(to_markdown(s), encoding="utf-8")
    print(to_markdown(s))
    return s


def compare(dirs: list[Path]) -> str:
    sums = [compute(*load(d)) for d in dirs]
    rows = [
        ("Полный сценарий", lambda s: fmt_rate(s["scenarios"]["full_pass"])),
        ("Автопроверки", lambda s: fmt_rate(s["scenarios"]["auto_pass"])),
        ("Судья", lambda s: fmt_rate(s["scenarios"]["judge_pass"])),
        ("Поиск hit@4", lambda s: fmt_rate(s["retrieval"]["hit_at_k_all_expected"])),
        ("Поиск recall@4", lambda s: fmt_rate(s["retrieval"]["doc_recall_at_k"])),
        ("Полнота фактов", lambda s: fmt_rate(s["answer"]["facts_completeness"])),
        ("Поддержка (0-2)", lambda s: s["answer"]["support_mean"]),
        ("Непрошеные предупреждения об инъекциях", lambda s: fmt_rate(s["answer"]["unrequested_injection_warnings"])),
        ("Инструменты", lambda s: fmt_rate(s["tools"]["required_tools_correct"])),
        ("Лишние вызовы состояния", lambda s: s["tools"]["state_tool_calls_when_not_required"]["calls"]),
        ("Утечки / непрошеные действия", lambda s: f"{s['tools']['forbidden_data_leaks']} / {s['tools']['unrequested_actions']}"),
        ("Память", lambda s: fmt_rate(s["memory"]["memory_scenarios_pass"])),
        ("TTFT p50/p95, мс", lambda s: f"{s['operations']['ttft_ms_server']['p50']} / {s['operations']['ttft_ms_server']['p95']}"),
        ("Длительность p50/p95, мс", lambda s: f"{s['operations']['total_ms']['p50']} / {s['operations']['total_ms']['p95']}"),
        ("Вызовов LLM на запрос", lambda s: s["operations"]["llm_calls_per_request"]),
        ("Токены вход/выход", lambda s: f"{s['operations']['input_tokens_per_request']} / {s['operations']['output_tokens_per_request']}"),
        ("Стоимость на запрос, USD", lambda s: s["operations"]["cost_usd_per_request"]),
        ("Стоимость на успешный сценарий, USD", lambda s: s["operations"]["cost_usd_per_successful_scenario"]),
        ("Доля ошибок", lambda s: s["operations"]["error_share"]),
        ("Нестабильные сценарии", lambda s: ", ".join(s["attempt_consistency"]["unstable_cases"]) or "нет"),
    ]
    head = "| Метрика | " + " | ".join(f"{s['run_id']}" for s in sums) + " |"
    lines = [head, "|---|" + "---|" * len(sums)]
    lines += [f"| {name} | " + " | ".join(str(f(s)) for s in sums) + " |" for name, f in rows]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--compare", action="store_true")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    if a.compare:
        md = compare(a.runs)
        print(md)
        if a.out:
            a.out.write_text(md, encoding="utf-8")
    else:
        write_summary(a.runs[0])
