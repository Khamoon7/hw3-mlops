"""Демонстрация переключения baseline -> candidate и отката без потери диалогов: make switch-demo.

Один диалог в отдельном пространстве demo-switch-<время> продолжается через три версии:
baseline -> (switch) candidate -> (rollback) baseline. После каждого переключения (контролируемый
перезапуск приложения) проверяется, что все прежние реплики на месте, а новый запрос записан с
фактической версией конфигурации. Протокол: runs/switch_demo/<время>.json и .md
"""
import json
from datetime import datetime, timezone

from nimbus.evaluation.client import AppClient
from nimbus.settings import settings

QUESTIONS = ["Какой максимальный размер одного файла на тарифе Team?",
             "А сколько дней хранится корзина на этом тарифе?",
             "Напомни коротко, о каких двух ограничениях мы говорили в этом диалоге?"]


def main() -> None:
    c = AppClient()
    ts = f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
    ns = f"demo-switch-{ts}"
    log: list[dict] = []
    lines = [f"# Переключение конфигурации без потери диалогов ({ns})", ""]

    def note(text: str) -> None:
        print(text)
        lines.append(text)

    def history(tok: str, cid: str) -> list[dict]:
        return c.http.get(f"/v1/conversations/{cid}/messages", headers=c.auth(tok)).json()["messages"]

    if c.health()["config"]["name"] != "baseline":
        h = c.switch("baseline")
        note(f"Исходное состояние: переключено на {h['config']['version']}")
    tok = c.setup(ns)["alice"]
    cid = c.new_conversation(tok)
    plan = [("baseline", None), ("candidate", "switch"), ("baseline", "rollback")]
    ok = True
    for (expected, action), q in zip(plan, QUESTIONS):
        if action:
            before = history(tok, cid)
            started = c.health()["started_at"]
            if action == "switch":
                h = c.switch("candidate")
            else:
                hist = c.http.get("/admin/config", headers=c.admin).json()["switches"]
                h = c.switch(hist[0]["from_config"])
            after = history(tok, cid)
            same = [(m["id"], m["content"]) for m in before] == [(m["id"], m["content"]) for m in after]
            ok &= same and h["config"]["name"] == expected and h["started_at"] != started
            note(f"\n## {action}: {h['config']['version']} (перезапуск: started_at {started} -> {h['started_at']})")
            note(f"- реплик до: {len(before)}, после: {len(after)}, совпадают: {same}")
        r = c.chat(tok, cid, q)
        done = r["done"]
        req = c.http.get(f"/v1/requests/{done['request_id']}", headers=c.auth(tok)).json()
        ok &= req["config_name"] == expected and done["status"] == "completed"
        note(f"\n**alice:** {q}\n\n**агент ({req['config_name']} {req['config_version']}):** {done['answer'].strip()}")
        log.append({"question": q, "request_id": done["request_id"], "config_name": req["config_name"],
                    "config_version": req["config_version"], "status": done["status"], "trace_id": done.get("trace_id")})
    final = history(tok, cid)
    note(f"\n## Итог\n\nРеплик в диалоге: {len(final)} (ожидается {2 * len(QUESTIONS)}).")
    note("| Запрос | Версия конфигурации | Статус |\n|---|---|---|")
    for x in log:
        note(f"| {x['request_id']} | {x['config_version']} | {x['status']} |")
    ok &= len(final) == 2 * len(QUESTIONS)
    switches = c.http.get("/admin/config", headers=c.admin).json()["switches"][:3]
    note(f"\nЖурнал переключений (последние): {[(s['from_config'], s['to_config'], s['at'][:19]) for s in switches]}")
    note(f"\nРезультат: {'OK' if ok else 'НЕ ВЫПОЛНЕНО'}")
    out = settings.project_root / "runs" / "switch_demo"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{ts}.json").write_text(json.dumps({"namespace": ns, "conversation_id": cid, "ok": ok, "requests": log,
                                                "messages": final, "switches": switches}, ensure_ascii=False, indent=2,
                                               default=str), encoding="utf-8")
    (out / f"{ts}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Протокол: runs/switch_demo/{ts}.md")


if __name__ == "__main__":
    main()
