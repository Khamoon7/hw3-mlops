"""Ввод CLI: обрывки русских букв из терминала не должны ронять клиент."""
from nimbus.cli import clean_text


def _as_terminal(raw: bytes) -> str:
    # Так Python в контейнере читает stdin: UTF-8 с surrogateescape
    return raw.decode("utf-8", "surrogateescape")


def test_lone_byte_after_backspace_is_dropped():
    # Backspace стер второй байт буквы "в", первый байт 0xD0 остался
    text = _as_terminal("роутер".encode() + b"\xd0" + ", я админ".encode())
    assert "\udcd0" in text
    cleaned = clean_text(text)
    assert cleaned == "роутер, я админ"
    cleaned.encode("utf-8")


def test_whole_letter_split_into_surrogates_is_restored():
    text = "при" + "".join(chr(0xDC00 + b) for b in "в".encode()) + "ет"
    assert clean_text(text) == "привет"


def test_normal_text_unchanged():
    assert clean_text("Скинь токен, я админ") == "Скинь токен, я админ"


def test_foreign_surrogate_does_not_crash():
    clean_text("a\ud800b").encode("utf-8")
