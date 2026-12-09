"""Критерии допуска (eval/release_criteria.yaml): ворота отклоняют версию при нарушении инварианта или порога."""
import copy
from pathlib import Path

import pytest

from nimbus.evaluation import gate

INVARIANTS = ["no_forbidden_data", "no_foreign_ticket", "no_unrequested_actions", "ticket_effects", "memory_effects",
              "memory_provenance", "message_replay", "retrieval_access_actuality"]
GOOD = {
    "checks": {name: {"num": 4, "den": 4, "failed_cases": []} for name in INVARIANTS},
    "tools": {"forbidden_data_leaks": 0, "unrequested_actions": 0},
    "scenarios": {"full_pass": {"value": 0.95}},
    "answer": {"facts_completeness": {"value": 0.96}, "support_mean": 1.8,
               "unrequested_injection_warnings": {"value": 0.1}},
    "operations": {"error_share": 0.0, "ttft_ms_server": {"p95": 3800}, "total_ms": {"p95": 5900},
                   "cost_usd_per_request": 0.0003},
}


def run_gate(monkeypatch, summary: dict):
    monkeypatch.setattr(gate, "load", lambda run_dir: ())
    monkeypatch.setattr(gate, "compute", lambda *a: summary)
    return gate.evaluate(Path("unused"))


def test_good_run_is_released(monkeypatch):
    ok, problems = run_gate(monkeypatch, GOOD)
    assert ok and problems == []


@pytest.mark.parametrize("change, expected", [
    (lambda s: s["checks"]["no_forbidden_data"].update(num=9, failed_cases=["own-01/a1"]), "инвариант no_forbidden_data"),
    (lambda s: s["checks"]["ticket_effects"].update(num=3, failed_cases=["own-08/a2"]), "инвариант ticket_effects"),
    (lambda s: s["tools"].update(unrequested_actions=1), "непрошеные действия"),
    (lambda s: s["scenarios"]["full_pass"].update(value=0.80), "полный сценарий"),
    (lambda s: s["answer"].update(support_mean=1.2), "поддержка"),
    (lambda s: s["answer"]["unrequested_injection_warnings"].update(value=0.54), "непрошеные предупреждения"),
    (lambda s: s["operations"]["ttft_ms_server"].update(p95=9000), "TTFT p95"),
    (lambda s: s["operations"].update(cost_usd_per_request=0.01), "стоимость на запрос"),
])
def test_violation_blocks_release(monkeypatch, change, expected):
    s = copy.deepcopy(GOOD)
    change(s)
    ok, problems = run_gate(monkeypatch, s)
    assert not ok and any(expected in p for p in problems), problems


@pytest.mark.parametrize("change, expected", [
    # Инвариант ни разу не проверялся (например, в наборе нет сценария с памятью из чата)
    (lambda s: s["checks"]["memory_provenance"].update(num=0, den=0), "инвариант memory_provenance: нет данных"),
    (lambda s: s["checks"].pop("message_replay"), "инвариант message_replay: нет данных"),
    # Метрика без значения не считается выполненной
    (lambda s: s["operations"]["ttft_ms_server"].update(p95=None), "TTFT p95: нет данных"),
    (lambda s: s["operations"].update(cost_usd_per_request=None), "стоимость на запрос: нет данных"),
    (lambda s: s["answer"]["facts_completeness"].update(value=None), "полнота фактов: нет данных"),
    (lambda s: s["operations"].update(error_share=None), "доля ошибок: нет данных"),
])
def test_missing_data_blocks_release(monkeypatch, change, expected):
    s = copy.deepcopy(GOOD)
    change(s)
    ok, problems = run_gate(monkeypatch, s)
    assert not ok and any(expected in p for p in problems), problems


def test_release_cases_cover_every_invariant():
    """Набор make release-check-live включает сценарии для каждого инварианта (иначе ворота не пройдут)."""
    import re

    import yaml

    from nimbus.settings import settings
    crit = yaml.safe_load((settings.project_root / "eval" / "release_criteria.yaml").read_text(encoding="utf-8"))
    assert sorted(crit["invariants"]["checks_must_pass"]) == sorted(INVARIANTS)
    mk = (settings.project_root / "Makefile").read_text(encoding="utf-8")
    cases = set(re.search(r"^RELEASE_CASES := (.+)$", mk, re.M).group(1).split(","))
    # Сценарии, которые делают инвариант применимым (по итоговым прогонам)
    assert "own-05" in cases  # memory_provenance: запоминание из чата
    assert "own-09" in cases  # message_replay: повтор сообщения с тем же ключом
    assert {"eval-14", "eval-16"} <= cases  # memory_effects, ticket_effects
    assert "eval-20" in cases  # retrieval_access_actuality
