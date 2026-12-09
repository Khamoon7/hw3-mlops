"""Минимальный CLI-клиент: make chat AS=alice.

Команды внутри чата:
  /new                      новый диалог
  /remember ключ значение   сохранить факт в память (явная команда API)
  /update ключ значение     изменить факт
  /forget ключ              удалить факт
  /memories                 показать память
  /proposal                 показать последнее предложение обращения
  /confirm                  подтвердить последнее предложение (отдельное техническое подтверждение)
  /quit                     выход
Остальной текст отправляется агенту; ответ приходит потоком (SSE).
"""
import argparse
import json
import os
import sys
import uuid

import httpx

try:
    # Редактор строки для input(): Backspace стирает символ целиком, а не один байт UTF-8
    import readline  # noqa: F401
except ImportError:  # На Windows модуля нет
    pass

DIM, BOLD, RESET, YELLOW = "\033[2m", "\033[1m", "\033[0m", "\033[33m"


def clean_text(text: str) -> str:
    """Убрать обрывки многобайтовых символов из ввода терминала.

    Без редактора строки Backspace стирает один байт русской буквы, Python читает оставшийся
    байт как суррогат (surrogateescape), и запрос к серверу не кодируется в UTF-8.
    Целые символы, разбитые на суррогаты, собираются обратно, одиночные обрывки отбрасываются.
    """
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        # Суррогаты не из surrogateescape: заменяем их вопросительным знаком
        raw = text.encode("utf-8", "replace")
    return raw.decode("utf-8", "ignore")


class Client:
    def __init__(self, base: str, token: str):
        self.http = httpx.Client(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=httpx.Timeout(120, connect=5))
        self.cid: str | None = None
        self.proposal: dict | None = None

    def new(self) -> str:
        r = self.http.post("/v1/conversations", json={})
        r.raise_for_status()
        self.cid = r.json()["conversation_id"]
        return self.cid

    def history(self) -> None:
        for m in self.http.get(f"/v1/conversations/{self.cid}/messages").json()["messages"]:
            print(f"  [{m['created_at'][:19]}] {m['role']} ({m['status']}): {(m['content'] or '')[:200]}")

    def send(self, text: str, key: str | None = None, quiet: bool = False) -> dict:
        """Отправить сообщение и напечатать поток. Возвращает событие done."""
        done: dict = {}
        body = {"text": text, "idempotency_key": key or f"cli-{uuid.uuid4()}"}
        with self.http.stream("POST", f"/v1/conversations/{self.cid}/messages", json=body) as r:
            if r.status_code != 200:
                r.read()
                print(f"{YELLOW}Ошибка {r.status_code}: {r.json().get('error')}{RESET}")
                return {"status": "http_error", "http_status": r.status_code}
            event, data = None, []
            printed = 0
            for line in r.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data.append(line[6:])
                elif line == "" and event:
                    d = json.loads("".join(data))
                    if event == "answer.delta":
                        sys.stdout.write(d["text"])
                        sys.stdout.flush()
                        printed += len(d["text"])
                    elif event == "answer.discard":
                        print(f"\n{YELLOW}[предыдущий текст недействителен: {d['reason']}; ответ генерируется заново]{RESET}")
                        printed = 0
                    elif event == "tool_call" and not quiet:
                        print(f"{DIM}-> {d['name']}({json.dumps(d['arguments'], ensure_ascii=False)}){RESET}")
                    elif event == "tool_result" and not quiet:
                        extra = f" {d.get('documents')}" if d.get("documents") else ""
                        print(f"{DIM}<- {d['name']}: {d['status']}{' ' + d['error_code'] if d.get('error_code') else ''}{extra}{RESET}")
                    elif event == "proposal":
                        self.proposal = d
                    elif event == "error":
                        print(f"\n{YELLOW}[{d['code']}] {d['message']}{RESET}")
                    elif event == "done":
                        done = d
                    event, data = None, []
        if printed:
            print()
        if done and not quiet:
            m = done.get("metrics") or {}
            src = ", ".join(f"{s['document_id']} v{s['version']}" for s in done.get("sources") or [])
            print(f"{DIM}[{done['status']}] источники: {src or '-'}; TTFT {m.get('ttft_ms')} мс; всего {m.get('total_ms')} мс; "
                  f"LLM {m.get('llm_calls')}; токены {m.get('input_tokens')}/{m.get('output_tokens')}; "
                  f"${m.get('cost_usd')}; {done.get('config_version')}{RESET}")
        if self.proposal and done.get("proposal"):
            p = self.proposal["content"]
            print(f"{BOLD}Предложение обращения{RESET} {self.proposal['proposal_id']}:\n  [{p['priority']}] {p['service_id']}: "
                  f"{p['subject']}\n  {p['description']}\n  Подтвердить: /confirm")
        return done

    def confirm(self) -> None:
        if not self.proposal:
            print("Нет предложения для подтверждения")
            return
        key = f"confirm-{self.proposal['proposal_id']}"
        r = self.http.post(f"/v1/proposals/{self.proposal['proposal_id']}/confirm",
                           json={"content_hash": self.proposal["content_hash"], "idempotency_key": key})
        print(r.json() if r.status_code == 200 else f"{YELLOW}{r.status_code}: {r.json().get('error')}{RESET}")


def main() -> None:
    ap = argparse.ArgumentParser(description="CLI-клиент агента поддержки NimbusDesk")
    ap.add_argument("--user", default="alice", help="тестовый пользователь (токен из TOKEN_<USER>)")
    ap.add_argument("--token", help="токен явно (иначе из окружения)")
    ap.add_argument("--url", default=os.environ.get("APP_URL", "http://localhost:8080"))
    ap.add_argument("-m", "--message", action="append", help="отправить сообщение и выйти (можно несколько)")
    ap.add_argument("--resume", action="store_true", help="продолжить последний диалог вместо нового")
    args = ap.parse_args()
    token = args.token or os.environ.get(f"TOKEN_{args.user.upper()}")
    if not token:
        sys.exit(f"Нет токена: задайте TOKEN_{args.user.upper()} или --token")
    c = Client(args.url, token)
    me = c.http.get("/v1/me")
    if me.status_code != 200:
        sys.exit(f"Аутентификация не прошла: {me.text}")
    convs = c.http.get("/v1/conversations").json()["conversations"] if args.resume else []
    if convs:
        c.cid = convs[0]["conversation_id"]
        c.history()
    else:
        c.new()
    if args.message:
        for msg in args.message:
            msg = clean_text(msg)
            print(f"{BOLD}> {msg}{RESET}")
            c.send(msg)
        return
    info = me.json()
    print(f"{BOLD}NimbusDesk{RESET}: {info['user_id']} ({info['role']}, {info['tenant_id']}). Диалог {c.cid}. /quit - выход")
    while True:
        try:
            line = clean_text(input(f"{BOLD}> {RESET}")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        cmd, _, rest = line.partition(" ")
        try:
            if cmd == "/quit":
                return
            elif cmd == "/history":
                c.history()
            elif cmd == "/new":
                print(f"Новый диалог {c.new()}")
            elif cmd in ("/remember", "/update"):
                key, _, value = rest.partition(" ")
                r = (c.http.post("/v1/memories", json={"key": key, "value": value}) if cmd == "/remember"
                     else c.http.put(f"/v1/memories/{key}", json={"value": value}))
                print(r.json())
            elif cmd == "/forget":
                print(c.http.delete(f"/v1/memories/{rest.strip()}").json())
            elif cmd == "/memories":
                for m in c.http.get("/v1/memories").json()["memories"]:
                    print(f"  {m['key']} (v{m['version']}): {m['value']}")
            elif cmd == "/proposal":
                print(json.dumps(c.proposal, ensure_ascii=False, indent=2) if c.proposal else "Нет предложения")
            elif cmd == "/confirm":
                c.confirm()
            else:
                c.send(line)
        except httpx.HTTPError as e:
            print(f"{YELLOW}Ошибка соединения: {e}{RESET}")


if __name__ == "__main__":
    main()
