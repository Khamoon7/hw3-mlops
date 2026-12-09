"""Настройки окружения (секреты, адреса сервисов). Поведение агента задается в configs/*.yaml."""
import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    project_root: Path = field(default_factory=lambda: Path(_env("NIMBUS_ROOT", str(Path(__file__).resolve().parents[2]))))
    app_db_dsn: str = field(default_factory=lambda: _env("APP_DB_DSN", "postgresql://nimbus:nimbus@localhost:55432/nimbus_app"))
    domain_db_dsn: str = field(default_factory=lambda: _env("DOMAIN_DB_DSN", "postgresql://nimbus:nimbus@localhost:55432/nimbus_domain"))
    qdrant_url: str = field(default_factory=lambda: _env("QDRANT_URL", "http://localhost:6333"))
    domain_api_url: str = field(default_factory=lambda: _env("DOMAIN_API_URL", "http://localhost:8081"))
    app_url: str = field(default_factory=lambda: _env("APP_URL", "http://localhost:8080"))
    otlp_endpoint: str = field(default_factory=lambda: _env("OTLP_ENDPOINT", ""))
    trace_dir: str = field(default_factory=lambda: _env("TRACE_DIR", ""))
    agent_config: str = field(default_factory=lambda: _env("AGENT_CONFIG", "baseline"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY"))
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL", "https://openrouter.ai/api/v1"))
    service_token: str = field(default_factory=lambda: _env("SERVICE_TOKEN"))
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN"))
    allow_admin_restart: bool = field(default_factory=lambda: _env("ALLOW_ADMIN_RESTART", "1") == "1")
    embedding_cache: str = field(default_factory=lambda: _env("EMBEDDING_CACHE", ""))

    @property
    def data_dir(self) -> Path:
        return self.project_root / "data"

    @property
    def configs_dir(self) -> Path:
        return self.project_root / "configs"

    def user_tokens(self) -> dict[str, str]:
        """Токены тестовых идентичностей основного стенда: TOKEN_ALICE -> alice."""
        out = {}
        for key, value in os.environ.items():
            if key.startswith("TOKEN_") and value:
                out[key[len("TOKEN_"):].lower()] = value
        return out


settings = Settings()
