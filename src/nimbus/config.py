"""Загрузка версионируемой конфигурации агента и вычисление config_version."""
import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from nimbus.settings import settings


@dataclass(frozen=True)
class AgentConfig:
    name: str
    raw: dict[str, Any]
    system_prompt: str
    prompt_version: str
    version: str

    def section(self, key: str) -> dict[str, Any]:
        return self.raw.get(key, {})

    @property
    def model(self) -> dict[str, Any]:
        return self.raw["model"]

    @property
    def retrieval(self) -> dict[str, Any]:
        return self.raw["retrieval"]

    @property
    def memory(self) -> dict[str, Any]:
        return self.raw["memory"]

    @property
    def context(self) -> dict[str, Any]:
        return self.raw["context"]

    @property
    def budgets(self) -> dict[str, Any]:
        return self.raw["budgets"]

    @property
    def timeouts(self) -> dict[str, Any]:
        return self.raw["timeouts"]

    @property
    def retries(self) -> dict[str, Any]:
        return self.raw["retries"]


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def load_config(name: str | None = None, configs_dir: Path | None = None, extra_fingerprint: str = "") -> AgentConfig:
    configs_dir = configs_dir or settings.configs_dir
    name = name or settings.agent_config
    path = configs_dir / f"{name}.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw.get("name") != name:
        raise ValueError(f"{path}: поле name={raw.get('name')!r} не совпадает с именем файла")
    prompt_path = configs_dir / raw["prompts"]["system"]
    system_prompt = prompt_path.read_text(encoding="utf-8")
    prompt_version = f"{prompt_path.stem}-{_sha(system_prompt)[:8]}"
    # Версия = хэш конфигурации + подсказки + схемы инструментов (передается снаружи)
    fingerprint = json.dumps(raw, sort_keys=True, ensure_ascii=False) + system_prompt + extra_fingerprint
    version = f"{name}-{_sha(fingerprint)[:10]}"
    return AgentConfig(name=name, raw=raw, system_prompt=system_prompt, prompt_version=prompt_version, version=version)


@lru_cache(maxsize=8)
def cached_config(name: str, extra_fingerprint: str = "") -> AgentConfig:
    return load_config(name, extra_fingerprint=extra_fingerprint)
