"""Живая отмена запроса для трассы отчета.

python -m nimbus.evaluation.cancel_demo

В отдельном пространстве demo-cancel-<hex> alice задает вопрос с инструментом и длинным ответом. Как только
пришел первый фрагмент ответа, клиент вызывает POST /v1/requests/{id}/cancel и дочитывает поток.
Печатает события, итоговый статус из БД и trace_id.
"""
import json
import threading
import uuid

from nimbus.evaluation.client import AppClient

QUESTION = ("Подробно, по пунктам, расскажи про лимиты загрузки файлов на всех тарифах и проверь, "
            "работает ли сейчас загрузка у нас.")


def main() -> None:
    c = AppClient()
    ns = f"demo-cancel-{uuid.uuid4().hex[:6]}"
    token = c.setup(ns)["alice"]
    cid = c.new_conversation(token)
    body = {"text": QUESTION, "idempotency_key": f"cancel-{uuid.uuid4()}"}
    events, event, data, rid, cancel_resp = [], None, [], None, {}

    def cancel() -> None:
        cancel_resp.update(c.http.post(f"/v1/requests/{rid}/cancel", headers=c.auth(token)).json())

    with c.http.stream("POST", f"/v1/conversations/{cid}/messages", json=body, headers=c.auth(token)) as r:
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
            elif line == "" and event:
                d = json.loads("".join(data))
                events.append(event)
                rid = rid or d.get("request_id")
                # Отмена отдельным запросом, пока поток еще открыт
                if event == "answer.delta" and not cancel_resp and rid:
                    t = threading.Thread(target=cancel)
                    t.start()
                    t.join()
                event, data = None, []
    log = c.request_log(rid)
    req = log.get("request", {})
    print("пространство:", ns)
    print("события:", events)
    print("ответ на cancel:", cancel_resp)
    print("статус:", req.get("status"), req.get("error_code"), "trace_id:", req.get("trace_id"))


if __name__ == "__main__":
    main()
