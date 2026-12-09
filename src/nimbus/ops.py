"""Переключение конфигурации и откат: make switch CONFIG=candidate, make rollback, make config-status.

Активная конфигурация хранится в PostgreSQL (таблица config_switches), поэтому она переживает
перезапуск и не требует правки .env. Переключение = запись + контролируемый перезапуск приложения;
диалоги, память и обращения не затрагиваются (они в PostgreSQL и учебном сервисе).
"""
import json
import sys

from nimbus.evaluation.client import AppClient


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    c = AppClient()
    if cmd == "status":
        print(json.dumps(c.http.get("/admin/config", headers=c.admin).json(), ensure_ascii=False, indent=2))
        return
    if cmd == "switch":
        target = sys.argv[2]
    elif cmd == "rollback":
        hist = c.http.get("/admin/config", headers=c.admin).json()["switches"]
        if not hist or not hist[0]["from_config"]:
            sys.exit("Нет предыдущей конфигурации для отката")
        target = hist[0]["from_config"]
    else:
        sys.exit("Команды: status | switch <config> | rollback")
    before = c.health()["config"]
    h = c.switch(target)
    print(f"{before['name']} ({before['version']}) -> {h['config']['name']} ({h['config']['version']})")


if __name__ == "__main__":
    main()
