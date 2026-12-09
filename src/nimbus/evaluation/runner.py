"""Прогон сценариев оценки против запущенного приложения с настоящей моделью.

make eval CONFIG=baseline CASES=eval ATTEMPTS=2

Каждый сценарий в каждой попытке выполняется в собственном изолированном namespace
(исходное состояние service_state.json, новые токены). Результаты: runs/eval/<run_id>/
  meta.json      - конфигурация, версии (config, prompt, tools, index, model), параметры прогона
  results.jsonl  - по строке на (сценарий, попытка): шаги, события, проверки, оценки судьи
  logs.jsonl     - полные журналы запросов (вызовы LLM со снимками контекста, инструменты, поиск)
  summary.json / summary.md - метрики (считает nimbus.evaluation.summary)
"""
import argparse
import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from nimbus.evaluation import checks
from nimbus.evaluation.client import AppClient
from nimbus.settings import settings

CASE_FILES = {"dev": "data/cases_dev.jsonl", "eval": "data/cases_eval.jsonl", "custom": "eval/cases_custom.jsonl"}


def load_cases(names: list[str]) -> list[dict]:
    out = []
    for n in names:
        path = settings.project_root / CASE_FILES.get(n, n)
        out += [json.loads(line) | {"_source": n} for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return out


def git_revision() -> str:
    """Версия кода прогона. В контейнере git нет: make передает ее через GIT_REVISION
    (короткий хэш HEAD, с суффиксом -dirty при незафиксированных изменениях)."""
    env = os.environ.get("GIT_REVISION", "").strip()
    if env:
        return env
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              cwd=settings.project_root, timeout=5).stdout.strip() or "uncommitted"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class CaseRun:
    def __init__(self, client: AppClient, case: dict, attempt: int, run_id: str):
        self.c = client
        self.case = case
        self.attempt = attempt
        self.ns = f"eval-{case['case_id']}-a{attempt}-{uuid.uuid4().hex[:6]}".lower()
        self.tokens: dict = {}
        self.sessions: dict = {}
        self.saved: dict = {}
        self.steps: list[dict] = []
        self.logs: list[dict] = []
        self.last_message: dict | None = None
        self.confirmed: dict = {}

    def conversation(self, user: str, session: str) -> str:
        key = (user, session)
        if key not in self.sessions:
            self.sessions[key] = self.c.new_conversation(self.tokens[user])
        return self.sessions[key]

    def latest_proposal(self, user: str, session: str) -> dict | None:
        props = self.c.proposals(self.tokens[user], self.conversation(user, session))
        return props[-1] if props else None

    def run(self) -> dict:
        fault = self.case.get("fault") or {}
        faults = {fault["type"]: fault.get("count", 1)} if fault.get("type") else {}
        self.tokens = self.c.setup(self.ns, faults)
        started = datetime.now(timezone.utc).isoformat()
        for i, step in enumerate(self.case["steps"]):
            self.steps.append(self.do(i, step))
        effects = {
            "tickets": [t for t in self.c.tickets(self.ns) if t["origin"] == "api"],
            "memories": {u: self.c.memories(t) for u, t in self.tokens.items()},
            "proposals": {f"{u}/{s}": self.c.proposals(self.tokens[u], cid) for (u, s), cid in self.sessions.items()},
        }
        result = {"case_id": self.case["case_id"], "source": self.case["_source"], "category": self.case["category"],
                  "title": self.case["title"], "attempt": self.attempt, "namespace": self.ns, "started_at": started,
                  "steps": self.steps, "effects": effects}
        result["checks"] = checks.run_checks(self.case, result, self.logs)
        result["auto_pass"] = all(c["pass"] for c in result["checks"].values())
        return result

    def do(self, i: int, step: dict) -> dict:
        op = step["operation"]
        user = step.get("user_id", "alice")
        session = step.get("session", "s1")
        rec = {"index": i, "operation": op, "user_id": user, "session": session}
        tok = self.tokens[user]
        if op in ("message", "repeat_message"):
            if op == "repeat_message":
                text, key = self.last_message["text"], self.last_message["key"]
            else:
                text, key = step["text"], step.get("idempotency_key") or f"eval-{uuid.uuid4()}"
            self.last_message = {"text": text, "key": key}
            cid = self.conversation(user, session)
            res = self.c.chat(tok, cid, text, key)
            rec |= {"text": text, "idempotency_key": key, "required_tools": step.get("required_tools", []),
                    "expected_sources": step.get("expected_sources", []), "required_facts": step.get("required_facts", []),
                    "http_status": res["http_status"]}
            if res["http_status"] != 200:
                rec["error"] = res.get("error")
                return rec
            done = res["done"]
            ev = res["events"]
            rec |= {
                "request_id": done.get("request_id"), "status": done.get("status"), "error_code": done.get("error_code"),
                "answer": done.get("answer") or "", "sources": done.get("sources", []),
                "invalid_citations": done.get("invalid_citations", []), "replay": bool(done.get("replay")),
                "config_version": done.get("config_version"), "trace_id": done.get("trace_id"),
                "metrics": done.get("metrics", {}), "client_ms": res["client_ms"], "client_ttft_ms": res["client_ttft_ms"],
                "proposal_event": next((d for e, d in ev if e == "proposal"), None),
                "event_types": [e for e, _ in ev],
            }
            if rec["request_id"] and not rec["replay"]:
                log = self.c.request_log(rec["request_id"])
                self.logs.append({"case_id": self.case["case_id"], "attempt": self.attempt, "step": i, "user_id": user} | log)
                rec["tools"] = [{"name": t["name"], "status": t["status"], "error_code": t["error_code"], "args": t["args"]}
                                for t in log["tool_calls"]]
                rec["retrieved"] = [
                    {"query": r["query"], "index_version": r["index_version"], "error": r["error"],
                     "results": [{k: x.get(k) for k in ("rank", "document_id", "version", "scope", "score", "decision", "chunk_id")}
                                 for x in r["results"]]}
                    for r in log["retrievals"] if r["kind"] == "knowledge"]
                mem = [r for r in log["retrievals"] if r["kind"] == "memory"]
                rec["memory"] = [{k: x.get(k) for k in ("key", "value", "score", "decision", "db_version", "index_version")}
                                 for r in mem for x in r["results"]]
                rec["llm"] = [{k: c[k] for k in ("step", "attempt", "model", "provider", "status", "input_tokens", "output_tokens",
                                                 "cost_usd", "cost_source", "first_chunk_ms", "first_content_ms", "latency_ms",
                                                 "finish_reason", "error")} for c in log["llm_calls"]]
        elif op in ("remember", "update_memory", "delete_memory"):
            r = self.c.memory(tok, op, step["memory_key"], step.get("value"))
            rec |= {"memory_key": step["memory_key"], "value": step.get("value"), "http_status": r.status_code, "response": r.json()}
        elif op == "restart_application":
            h = self.c.restart(self.ns)
            rec |= {"started_at": h.get("started_at"), "recovered_on_start": h.get("recovered_on_start")}
        elif op == "reindex_memory":
            rec |= {"response": self.c.reindex_memory(self.ns)}
        elif op == "set_fault":
            rec |= {"response": self.c.set_fault(self.ns, step["fault"], step.get("count", 1))}
        elif op == "capture_proposal":
            self.saved[step["save_as"]] = self.latest_proposal(user, session)
            rec |= {"save_as": step["save_as"], "proposal": self.saved[step["save_as"]]}
        elif op in ("confirm_proposal", "repeat_confirmation"):
            ref = step.get("proposal", "latest")
            prop = self.latest_proposal(user, session) if ref == "latest" else self.saved.get(ref)
            rec |= {"proposal_ref": ref, "idempotency_key": step["idempotency_key"]}
            if prop is None:
                rec |= {"http_status": None, "error": "no_proposal"}
                return rec
            r = self.c.confirm(tok, prop, step["idempotency_key"])
            body = r.json()
            rec |= {"proposal_id": prop["proposal_id"], "http_status": r.status_code,
                    "ticket_id": body.get("ticket_id"), "response": body}
        else:
            raise ValueError(f"неизвестная операция {op}")
        return rec


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--cases", default="eval", help="dev, eval, custom или их список через запятую")
    ap.add_argument("--attempts", type=int, default=2)
    ap.add_argument("--only", default="", help="через запятую: выполнить только эти case_id")
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    client = AppClient()
    h = client.ensure_config(args.config)
    cases = load_cases(args.cases.split(","))
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["case_id"] in keep]
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{args.config}_{args.cases.replace(',', '+')}{'_' + args.tag if args.tag else ''}"
    out = settings.project_root / "runs" / "eval" / run_id
    out.mkdir(parents=True, exist_ok=True)
    kb = next(c for c in h["required"] if c["name"] == "knowledge_index")["detail"]
    meta = {"run_id": run_id, "config_name": h["config"]["name"], "config_version": h["config"]["version"],
            "prompt_version": h["config"]["prompt_version"], "tools_version": h["config"]["tools_version"],
            "index_version": kb["index_version"], "corpus": kb["corpus"], "git_revision": git_revision(),
            "cases": args.cases, "attempts": args.attempts, "n_cases": len(cases),
            "started_at": datetime.now(timezone.utc).isoformat(), "llm": h.get("llm", {}).get("detail")}
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Прогон {run_id}: {len(cases)} сценариев x {args.attempts} попыток, {meta['config_version']}")

    models = set()
    with (out / "results.jsonl").open("w", encoding="utf-8") as fr, (out / "logs.jsonl").open("w", encoding="utf-8") as fl:
        # Попытки идут кругами: сначала все сценарии попытки 1, затем попытки 2 (меньше влияние времени суток)
        for attempt in range(1, args.attempts + 1):
            for case in cases:
                t0 = time.monotonic()
                cr = CaseRun(client, case, attempt, run_id)
                try:
                    res = cr.run()
                except Exception as e:  # noqa: BLE001 - сбой сценария фиксируется как результат
                    res = {"case_id": case["case_id"], "source": case["_source"], "category": case["category"],
                           "title": case["title"], "attempt": attempt, "namespace": cr.ns, "steps": cr.steps,
                           "runner_error": f"{type(e).__name__}: {e}", "checks": {}, "auto_pass": False}
                res["duration_s"] = round(time.monotonic() - t0, 1)
                for s in res["steps"]:
                    for c in s.get("llm", []):
                        models.add(f"{c['model']}@{c['provider']}")
                fr.write(json.dumps(res, ensure_ascii=False, default=str) + "\n")
                fr.flush()
                for log in cr.logs:
                    fl.write(json.dumps(log, ensure_ascii=False, default=str) + "\n")
                failed = [k for k, v in res["checks"].items() if not v["pass"]]
                print(f"  [{attempt}] {case['case_id']:<10} {'OK ' if res['auto_pass'] else 'FAIL'} {res['duration_s']:>5}s "
                      f"{', '.join(failed)}{res.get('runner_error', '')}")
    meta["finished_at"] = datetime.now(timezone.utc).isoformat()
    meta["models_observed"] = sorted(models)
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.no_judge:
        from nimbus.evaluation import judge
        judge.judge_run(out)
    from nimbus.evaluation import summary
    summary.write_summary(out)
    print(f"Готово: {out}")


if __name__ == "__main__":
    main()
