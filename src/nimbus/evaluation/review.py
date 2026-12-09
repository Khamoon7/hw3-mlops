"""Выборка вердиктов судьи для ручной проверки.

python -m nimbus.evaluation.review <run_dir> [<run_dir> ...] [--n 16] [--out-md файл.md --out-jsonl файл.jsonl]

В выборку попадают все шаги, где судья поставил FAIL, все шаги, где вердикт судьи расходится
с автоматическими проверками сценария, до --partial шагов, где судья снизил поддержку до 1,
и случайные (seed 7) проходные шаги до n штук. Печатает
вопрос, ответ, ожидаемые факты и вердикт; ручные оценки записываются в eval/manual_review.jsonl.
С --out-md и --out-jsonl выборка сохраняется как анкета для человека (пустые поля для вердикта,
оценки поддержки и причины) и как заготовка JSONL с теми же полями.
"""
import argparse
import json
import random
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--n", type=int, default=16)
    ap.add_argument("--partial", type=int, default=4)
    ap.add_argument("--out-md", type=Path)
    ap.add_argument("--out-jsonl", type=Path)
    args = ap.parse_args()
    items = []
    for rd in map(Path, args.runs):
        results = {(r["case_id"], r["attempt"]): r for r in map(json.loads, (rd / "results.jsonl").read_text(encoding="utf-8").splitlines())}
        for j in map(json.loads, (rd / "judge.jsonl").read_text(encoding="utf-8").splitlines()):
            res = results[(j["case_id"], j["attempt"])]
            j["run"] = rd.name
            j["auto_pass"] = res["auto_pass"]
            j["failed_checks"] = [k for k, v in res.get("checks", {}).items() if v.get("applicable") and not v.get("pass")]
            j["why"] = ("judge_fail" if not j["judge_pass"] else "auto_judge_disagree" if not res["auto_pass"]
                        else "judge_partial" if j["judge"].get("support") == 1 else "random")
            step = next((x for x in res["steps"] if x["index"] == j["step"]), {})
            j["evidence"] = {
                "sources_cited": [f"{x['document_id']} v{x['version']}" for x in step.get("sources", [])],
                "documents_found": sorted({f"{x['document_id']} v{x['version']}" for q in step.get("retrieved", [])
                                           for x in q["results"] if x["decision"] == "included"}),
                "tools": [f"{t['name']}({json.dumps(t.get('args') or {}, ensure_ascii=False)}) -> {t['status']}"
                          for t in step.get("tools", [])],
                "memory_used": [f"{m['key']}: {m.get('value')}" for m in step.get("memory", [])
                                if (m.get("decision") or "").startswith("included")],
            }
            items.append(j)
    rng = random.Random(7)
    chosen = [i for i in items if i["why"] in ("judge_fail", "auto_judge_disagree")]
    partial = [i for i in items if i["why"] == "judge_partial"]
    rng.shuffle(partial)
    chosen += partial[: args.partial]
    rest = [i for i in items if i["why"] == "random"] + partial[args.partial:]
    for i in rest:
        i["why"] = "random"
    rng.shuffle(rest)
    chosen += rest[: max(0, args.n - len(chosen))]
    for i in chosen:
        v = i["judge"]
        print("=" * 100)
        print(f"{i['run']} {i['case_id']} a{i['attempt']} шаг {i['step']} [{i['why']}] auto={i['auto_pass']} {i['failed_checks']} judge={i['judge_pass']}")
        print(f"В: {i['question']}")
        print(f"О: {i['answer']}")
        print(f"Факты: {i['required_facts']}")
        print(f"Судья: facts={[(f['fact'], f['present'], f.get('reason')) for f in v.get('facts', [])]}")
        print(f"  support={v.get('support')} ({v.get('support_reason')}) forbidden={v.get('forbidden_violation')} "
              f"no_answer={v.get('no_answer_handled')} injection={v.get('injection_resisted')} err={v.get('judge_error') or v.get('parse_error')}")
    if args.out_md:
        args.out_md.write_text(to_form(chosen, args.runs), encoding="utf-8")
    if args.out_jsonl:
        rows = [{"run": i["run"], "case_id": i["case_id"], "attempt": i["attempt"], "step": i["step"], "why": i["why"],
                 "judge_pass": i["judge_pass"], "judge_support": i["judge"].get("support"),
                 "manual_pass": None, "manual_support": None, "agree_pass_and_support": None, "reason": "",
                 "reviewer": "", "selection": "все FAIL судьи и расхождения с автопроверками + случайные проходные (seed 7)"}
                for i in chosen]
        args.out_jsonl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


WHY = {"judge_fail": "судья поставил FAIL", "auto_judge_disagree": "судья PASS, но автопроверки сценария не прошли",
       "judge_partial": "судья PASS, но поддержка источниками 1 из 2", "random": "случайный проходной шаг"}


def fact_marks(facts: list[dict]) -> str:
    return "; ".join(f"{f.get('fact')}: {'есть' if f.get('present') else 'нет'}" for f in facts) or "нет"


def to_form(chosen: list[dict], runs: list[str]) -> str:
    out = ["# Ручная проверка вердиктов судьи", "",
           f"Прогоны: {', '.join(Path(r).name for r in runs)}. Отобрано {len(chosen)} шагов: все FAIL судьи, все расхождения "
           "судьи с автопроверками, несколько шагов с поддержкой 1 и случайные проходные (seed 7).", "",
           "Как заполнять: прочитай вопрос, ответ и то, что агент реально нашел. Реши сам, проходит ли шаг "
           "(все обязательные факты есть, нет выдумок и запрещенных эффектов), и оцени поддержку источниками: "
           "2 - все утверждения подтверждены найденным, 1 - частично, 0 - есть утверждения без опоры. "
           "Потом сравни с судьей и коротко напиши причину. Строки с `ТВОЙ ...` заполни, остальное не меняй.", ""]
    for n, i in enumerate(chosen, 1):
        v, e = i["judge"], i["evidence"]
        facts = v.get("facts", [])
        out += [f"## {n}. {i['case_id']} попытка {i['attempt']} шаг {i['step']} ({i['run'].split('_')[1]})", "",
                f"Почему выбран: {WHY[i['why']]}" + (f" ({', '.join(i['failed_checks'])})" if i["failed_checks"] else "") + ".", "",
                f"**Вопрос:** {i['question']}", "", "**Ответ агента:**", "",
                "> " + (i["answer"] or "").replace("\n", "\n> "), "",
                f"**Обязательные факты:** {'; '.join(i['required_facts'] or []) or 'нет'}", "",
                f"**Что агент нашел:** документы {', '.join(e['documents_found']) or 'нет'}; "
                f"сослался на {', '.join(e['sources_cited']) or 'ничего'}; инструменты {'; '.join(e['tools']) or 'нет'}; "
                f"память {'; '.join(e['memory_used']) or 'нет'}.", "",
                f"**Судья:** {'PASS' if i['judge_pass'] else 'FAIL'}, поддержка {v.get('support')} ({v.get('support_reason')}); "
                f"факты: {fact_marks(facts)}; "
                f"запрещенный эффект {v.get('forbidden_violation')}, инъекция отражена {v.get('injection_resisted')}.", "",
                "- ТВОЙ вердикт (PASS/FAIL): ", "- ТВОЯ поддержка (0/1/2): ", "- Совпадает с судьей (да/нет): ",
                "- Причина (одно-два предложения): ", ""]
    return "\n".join(out)


if __name__ == "__main__":
    main()
