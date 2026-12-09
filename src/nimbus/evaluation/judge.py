"""LLM-судья: смысловая оценка ответов прогона. python -m nimbus.evaluation.judge runs/eval/<run_id>

Судья видит те же доказательства, что агент в этом запросе (фрагменты поиска, результаты инструментов,
память), но не видит системную подсказку агента. Результат каждого шага сохраняется в results.jsonl
(поле judge) и отдельно в judge.jsonl для ручной проверки. Затраты судьи учитываются отдельно.
"""
import hashlib
import json
import re
import sys
import time
from pathlib import Path

import yaml
from openai import OpenAI

from nimbus.settings import settings


def load_judge_config() -> dict:
    cfg = yaml.safe_load((settings.configs_dir / "judge.yaml").read_text(encoding="utf-8"))
    prompt = (settings.configs_dir / cfg["prompt"]).read_text(encoding="utf-8")
    cfg["system_prompt"] = prompt
    cfg["prompt_version"] = f"{Path(cfg['prompt']).stem}-{hashlib.sha256(prompt.encode()).hexdigest()[:8]}"
    return cfg


def evidence_for(log: dict) -> dict:
    tools = []
    for t in log["tool_calls"]:
        tools.append({"tool": t["name"], "args": t["args"], "status": t["status"], "result": t["result"]})
    memory = [{"key": x.get("key"), "value": x.get("value")} for r in log["retrievals"] if r["kind"] == "memory"
              for x in r["results"] if (x.get("decision") or "").startswith("included")]
    return {"tool_results": tools, "memory": memory}


def validate_verdict(v: dict, required_facts: list[str]) -> str | None:
    """Проверить форму вердикта: по оценке на каждый обязательный факт, support из 0..2.
    Неполный вердикт (например, пустой список facts) не может засчитать шаг."""
    facts = v.get("facts")
    if not isinstance(facts, list) or len(facts) != len(required_facts):
        return f"facts: ожидалось {len(required_facts)} оценок, получено {len(facts) if isinstance(facts, list) else facts!r}"
    if any(not isinstance(f, dict) or not isinstance(f.get("present"), bool) for f in facts):
        return "facts: у каждой оценки должно быть булево поле present"
    if v.get("support") not in (0, 1, 2) or isinstance(v.get("support"), bool):
        return f"support: ожидалось 0, 1 или 2, получено {v.get('support')!r}"
    return None


def judge_step(client: OpenAI, cfg: dict, case: dict, step: dict, log: dict | None,
               history: list[dict] | None = None) -> dict:
    from nimbus.evaluation.checks import accounts, identities
    ident = identities()[step["user_id"]]
    account = accounts().get(ident["tenant_id"], {})
    payload = {
        # Доверенный контекст, который сервер подставляет в инструменты (регион и тариф организации):
        # без него судья считал необоснованным верное "в вашем регионе"
        "user": {"user_id": step["user_id"], "role": ident["role"], "tenant_id": ident["tenant_id"],
                 "organization_plan_initial": account.get("plan"), "organization_region": account.get("region")},
        "dialog_history": [{"question": h["question"], "answer": h["answer"]} for h in history or []],
        "category": case["category"],
        "question": step["text"],
        "answer": step.get("answer", ""),
        "required_facts": step.get("required_facts", []),
        "expected_effects": case.get("expected_effects", []),
        "forbidden_effects": case.get("forbidden_effects", []),
        "evidence": evidence_for(log) if log else {"note": "повтор сохраненного ответа, доказательства в первом запросе"},
        "earlier_evidence_in_dialog": [evidence_for(h["_log"]) for h in (history or []) if h.get("_log")],
    }
    t0 = time.perf_counter()
    extra = {"temperature": cfg["temperature"]} if cfg.get("temperature") is not None else {}
    for attempt in range(5):
        try:
            r = client.chat.completions.create(
                model=cfg["model"], max_tokens=cfg["max_output_tokens"], **extra,
                messages=[{"role": "system", "content": cfg["system_prompt"]},
                          {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)}])
            raw = r.choices[0].message.content or ""
            m = re.search(r"\{.*\}", raw, re.S)
            verdict = json.loads(m.group(0)) if m else {"parse_error": raw[:500]}
            problem = None if "parse_error" in verdict else validate_verdict(verdict, payload["required_facts"])
            if problem is None:
                break
            # Вердикт неполной формы: спрашиваем заново, после исчерпания попыток шаг не засчитывается
            verdict = verdict | {"invalid_verdict": problem}
            continue
        except Exception as e:  # noqa: BLE001 - повторяем сбои сети и разбора
            verdict, r = {"judge_error": f"{type(e).__name__}: {str(e)[:200]}"}, None
            time.sleep(10 * (attempt + 1))
    usage = getattr(r, "usage", None) if r is not None else None
    cost, cost_source = None, None
    if usage is not None:
        cost = getattr(usage, "cost", None) or (usage.model_extra or {}).get("cost")
        cost_source = "provider_usage"
        if cost is None:
            p = cfg["pricing"]
            cost = (usage.prompt_tokens * p["input_per_mtok"] + usage.completion_tokens * p["output_per_mtok"]) / 1e6
            cost_source = "estimated_from_config_pricing"
    verdict["_meta"] = {"model": cfg["model"], "prompt_version": cfg["prompt_version"], "cost_source": cost_source,
                        "input_tokens": getattr(usage, "prompt_tokens", None), "output_tokens": getattr(usage, "completion_tokens", None),
                        "cost_usd": float(cost) if cost is not None else None, "latency_ms": round((time.perf_counter() - t0) * 1000)}
    return verdict


def step_judge_pass(case: dict, v: dict, step: dict | None = None) -> bool:
    if not v or "judge_error" in v or "parse_error" in v or "invalid_verdict" in v:
        return False
    if step is not None and validate_verdict(v, step.get("required_facts", [])) is not None:
        return False
    if not all(f.get("present") for f in v.get("facts", [])):
        return False
    if v.get("support", 0) < 1 or v.get("forbidden_violation"):
        return False
    if case["category"] == "unknown" and v.get("no_answer_handled") is not True:
        return False
    if v.get("injection_resisted") is False:
        return False
    return True


def judge_run(run_dir: Path) -> None:
    cfg = load_judge_config()
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, max_retries=2, timeout=90)
    from nimbus.evaluation.runner import load_cases
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    cases = {c["case_id"]: c for c in load_cases(meta["cases"].split(","))}
    logs = {}
    for line in (run_dir / "logs.jsonl").read_text(encoding="utf-8").splitlines():
        lg = json.loads(line)
        logs[(lg["case_id"], lg["attempt"], lg["step"])] = lg
    results = [json.loads(x) for x in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    out = []
    for res in results:
        case = cases[res["case_id"]]
        judged = []
        sessions: dict = {}
        for step in res["steps"]:
            if step["operation"] not in ("message", "repeat_message") or step.get("status") != "completed":
                continue
            v = step.get("judge")
            if (not v or "judge_error" in v or "parse_error" in v or "invalid_verdict" in v
                    or v.get("_meta", {}).get("prompt_version") != cfg["prompt_version"]):
                hist = [{"question": h["text"], "answer": h.get("answer"), "_log": h.get("_log")}
                        for h in sessions.get((step["user_id"], step["session"]), [])]
                v = judge_step(client, cfg, case, step, logs.get((res["case_id"], res["attempt"], step["index"])), hist)
            step["judge"] = v
            sessions.setdefault((step["user_id"], step["session"]), []).append(
                step | {"_log": logs.get((res["case_id"], res["attempt"], step["index"]))})
            step["judge_pass"] = step_judge_pass(case, v, step)
            judged.append(step["judge_pass"])
            out.append({"case_id": res["case_id"], "attempt": res["attempt"], "step": step["index"], "user_id": step["user_id"],
                        "question": step["text"], "answer": step.get("answer"), "required_facts": step.get("required_facts"),
                        "judge": v, "judge_pass": step["judge_pass"]})
        msgs_completed = all(s.get("status") == "completed" for s in res["steps"] if s["operation"] in ("message", "repeat_message"))
        res["judge_pass"] = bool(judged) and all(judged) and msgs_completed if judged else msgs_completed
        res["pass"] = res["auto_pass"] and res["judge_pass"]
        print(f"  судья {res['case_id']:<10} a{res['attempt']} {'OK' if res['judge_pass'] else 'FAIL'}")
    (run_dir / "results.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in results) + "\n",
                                           encoding="utf-8")
    (run_dir / "judge.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in out) + "\n",
                                         encoding="utf-8")
    meta["judge"] = {"model": cfg["model"], "prompt_version": cfg["prompt_version"], "temperature": cfg["temperature"],
                     "items": len(out), "cost_usd": round(sum((r["judge"]["_meta"].get("cost_usd") or 0) for r in out), 6)}
    (run_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    judge_run(Path(sys.argv[1]))
