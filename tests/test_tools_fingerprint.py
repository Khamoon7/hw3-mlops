"""Пояснения к результату поиска входят в версию инструментов: их правка меняет config_version."""
from nimbus.app import tools


def test_kb_note_change_changes_fingerprint(monkeypatch):
    before = tools.tools_fingerprint()
    monkeypatch.setattr(tools, "KB_NOTE_UNTRUSTED", tools.KB_NOTE_UNTRUSTED + " Изменено.")
    assert tools.tools_fingerprint() != before


def test_untrusted_note_does_not_ask_to_warn_user():
    # Регрессия раунда 2: пояснение требовало предупреждать пользователя о каждой найденной заметке
    assert "предупредите" not in tools.KB_NOTE_UNTRUSTED
    assert "только если пользователь сам спрашивает" in tools.KB_NOTE_UNTRUSTED


def test_injection_rules_change_fingerprint(monkeypatch):
    # Правило флага untrusted_instructions меняет вход модели, поэтому входит в версию
    before = tools.tools_fingerprint()
    monkeypatch.setattr(tools, "INJECTION_PATTERNS", tools.INJECTION_PATTERNS + [r"новый признак"])
    assert tools.tools_fingerprint() != before
