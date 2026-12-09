"""Создать .env из .env.example со случайными токенами тестовых пользователей и служебными секретами."""
import pathlib
import secrets

root = pathlib.Path(__file__).resolve().parents[1]
out = []
for line in (root / ".env.example").read_text(encoding="utf-8").splitlines():
    key = line.split("=", 1)[0]
    if key.startswith("TOKEN_"):
        line = f"{key}=tok_{key[6:].lower()}_{secrets.token_urlsafe(18)}"
    elif key in ("SERVICE_TOKEN", "ADMIN_TOKEN"):
        line = f"{key}={secrets.token_urlsafe(24)}"
    out.append(line)
(root / ".env").write_text("\n".join(out) + "\n", encoding="utf-8")
print("Создан .env; впишите LLM_API_KEY (и при необходимости LLM_BASE_URL)")
