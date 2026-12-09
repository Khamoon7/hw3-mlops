# Один образ для app, domain-api, mock-llm и инструментов оценки (разные команды запуска)
FROM python:3.12.16-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    NIMBUS_ROOT=/app

WORKDIR /app

# Сначала только зависимости (кэш слоя), строго по uv.lock
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --group dev

COPY src ./src
COPY configs ./configs
COPY data ./data
COPY tests ./tests
COPY eval ./eval
RUN uv sync --frozen --group dev

EXPOSE 8080
CMD ["uvicorn", "nimbus.app.main:app", "--host", "0.0.0.0", "--port", "8080"]
