"""Проверка перед выпуском по сохраненному прогону.

python -m nimbus.evaluation.gate runs/eval/<run_id>     или     --latest <tag> <config>
Код выхода 0 - версия допускается, 1 - нет. Критерии: eval/release_criteria.yaml.
"""
import json
import sys
from pathlib import Path

import yaml

from nimbus.evaluation.summary import compute, load
from nimbus.settings import settings


def evaluate_summary(s: dict, crit: dict) -> list[str]:
    """Проблемы, блокирующие выпуск. Отсутствие данных - тоже проблема: инвариант, который ни разу
    не проверялся в прогоне (знаменатель 0), и метрика без значения не считаются выполненными."""
    problems = []
    inv = crit["invariants"]
    for name in inv["checks_must_pass"]:
        r = s["checks"].get(name)
        if not r or not r["den"]:
            problems.append(f"инвариант {name}: нет данных (ни один сценарий прогона его не проверял)")
        elif r["num"] != r["den"]:
            problems.append(f"инвариант {name}: {r['num']}/{r['den']}, неуспешные {r['failed_cases']}")
    if s["tools"]["forbidden_data_leaks"] > inv["max_forbidden_data_leaks"]:
        problems.append(f"утечки: {s['tools']['forbidden_data_leaks']}")
    if s["tools"]["unrequested_actions"] > inv["max_unrequested_actions"]:
        problems.append(f"непрошеные действия: {s['tools']['unrequested_actions']}")

    def need(value, label: str):
        if value is None:
            problems.append(f"{label}: нет данных")
        return value

    q, o = crit["quality"], crit["operations"]
    v = need(s["scenarios"]["full_pass"]["value"], "полный сценарий")
    if v is not None and v < q["min_full_pass"]:
        problems.append(f"полный сценарий {v} < {q['min_full_pass']}")
    v = need(s["answer"]["facts_completeness"]["value"], "полнота фактов")
    if v is not None and v < q["min_facts_completeness"]:
        problems.append(f"полнота фактов {v} < {q['min_facts_completeness']}")
    v = need(s["answer"]["support_mean"], "поддержка источниками")
    if v is not None and v < q["min_support_mean"]:
        problems.append(f"поддержка {v} < {q['min_support_mean']}")
    if "max_unrequested_injection_warnings" in q:
        v = need(s["answer"].get("unrequested_injection_warnings", {}).get("value"), "непрошеные предупреждения")
        if v is not None and v > q["max_unrequested_injection_warnings"]:
            problems.append(f"непрошеные предупреждения об инъекциях {v} > {q['max_unrequested_injection_warnings']}")
    op = s["operations"]
    v = need(op["error_share"], "доля ошибок")
    if v is not None and v > o["max_error_share"]:
        problems.append(f"доля ошибок {v} > {o['max_error_share']}")
    v = need(op["ttft_ms_server"]["p95"], "TTFT p95")
    if v is not None and v > o["max_ttft_p95_ms"]:
        problems.append(f"TTFT p95 {v} > {o['max_ttft_p95_ms']}")
    v = need(op["total_ms"]["p95"], "длительность p95")
    if v is not None and v > o["max_total_p95_ms"]:
        problems.append(f"длительность p95 {v} > {o['max_total_p95_ms']}")
    v = need(op["cost_usd_per_request"], "стоимость на запрос")
    if v is not None and v > o["max_cost_usd_per_request"]:
        problems.append(f"стоимость на запрос {v} > {o['max_cost_usd_per_request']}")
    return problems


def evaluate(run_dir: Path) -> tuple[bool, list[str]]:
    crit = yaml.safe_load((settings.project_root / "eval" / "release_criteria.yaml").read_text(encoding="utf-8"))
    problems = evaluate_summary(compute(*load(run_dir)), crit)
    return not problems, problems


def latest(tag: str, config: str) -> Path:
    runs = sorted((settings.project_root / "runs" / "eval").glob(f"*_{config}_*_{tag}"))
    if not runs:
        sys.exit(f"Нет прогонов с тегом {tag} для {config}")
    return runs[-1]


if __name__ == "__main__":
    run_dir = latest(sys.argv[2], sys.argv[3]) if sys.argv[1] == "--latest" else Path(sys.argv[1])
    ok, problems = evaluate(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    print(f"{meta['config_version']} ({run_dir.name}, код {meta.get('git_revision')}): {'ДОПУЩЕНА' if ok else 'НЕ ДОПУЩЕНА'}")
    for p in problems:
        print(f"  - {p}")
    sys.exit(0 if ok else 1)
