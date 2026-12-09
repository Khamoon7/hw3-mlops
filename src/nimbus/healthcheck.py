"""make health: опросить /health приложения и вывести состояние зависимостей."""
import json
import sys
import urllib.error
import urllib.request

from nimbus.settings import settings


def main() -> int:
    url = f"{settings.app_url}/health"
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            body, code = json.load(r), r.status
    except urllib.error.HTTPError as e:
        body, code = json.load(e), e.code
    except Exception as e:  # noqa: BLE001
        print(f"Приложение недоступно ({url}): {e}")
        return 2
    print(f"Приложение: {body['status']}  конфигурация: {body['config']['name']} ({body['config']['version']})")
    for c in body["required"]:
        mark = "OK  " if c["ok"] else "FAIL"
        print(f"  [{mark}] {c['name']:<16} {c['latency_ms']:>7} ms  {c.get('detail') or c.get('error')}")
    llm = body["llm"]
    print(f"LLM (отдельно): [{'OK  ' if llm['ok'] else 'FAIL'}] {llm.get('detail') or llm.get('error')}")
    tr = body.get("tracing")
    if tr:
        print(f"Трассы (отдельно): [{'OK  ' if tr['ok'] else 'FAIL'}] {tr.get('detail') or tr.get('error')}")
    return 0 if code == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
