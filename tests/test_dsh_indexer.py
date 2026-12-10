"""Чистка DSH-индексатора: repr-обёртки, машинные логи, месяц события."""
import os
import sys

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ingest")
sys.path.insert(0, os.path.abspath(BASE))
sys.path.insert(0, os.path.join(os.path.abspath(BASE), "..", "server"))

import dsh_sessions as dsh  # noqa: E402


def test_unwrap_tuple_repr():
    raw = "('Стандартный формат ATX — 305 мм, 9 отверстий.\\nВторая строка', 203)"
    assert dsh.unwrap_serialized(raw) == (
        "Стандартный формат ATX — 305 мм, 9 отверстий.\nВторая строка")


def test_text_of_unwraps_each_block():
    """В сообщении несколько блоков: склеенный текст не совпадёт с шаблоном."""
    msg = {"content": [
        {"type": "text", "text": "('первый блок, продолжение', 7)"},
        {"type": "text", "text": "обычный второй блок"},
    ]}
    assert dsh.text_of(msg) == "первый блок, продолжение\nобычный второй блок"


def test_unwrap_double_quotes():
    assert dsh.unwrap_serialized('("текст без цифры")') == "текст без цифры"


def test_plain_text_untouched():
    text = "обычная реплика без обёртки, (скобки) внутри остаются"
    assert dsh.unwrap_serialized(text) == text


def test_tool_transcript_detected():
    assert dsh.is_tool_transcript("Начал читать. [tool_call] execute_code {…}")
    assert dsh.is_tool_transcript("[tool_result] terminal output here")
    assert not dsh.is_tool_transcript("нормальный ответ без логов")


def test_month_from_event_and_header():
    assert dsh.month_of({"time": 1796719902861}) == "2026-12"
    assert dsh.month_of({"createdAt": 1796719902861}) == "2026-12"
    assert dsh.month_of({}, 1796719902861) == "2026-12"
    assert dsh.month_of({}) == "unknown"


def test_session_items_do_not_leak_chunk_tuple():
    """chunk_text возвращает (текст, строка); кортеж не должен попасть в память."""
    text = ("Очень длинная реплика пользователя, которой хватит на один чанк и ещё "
            "немного запаса, чтобы проверка прошла целиком и без обёрток.") * 2
    events = [
        {"type": "session", "id": "session-test", "createdAt": 1796719902861},
        {"type": "user/message", "time": 1796719902861,
         "data": {"role": "user", "content": [{"type": "text", "text": text}]}},
    ]
    items, _ = dsh.session_items(events, 0, traces=False)
    assert items, "длинная реплика должна дать чанк"
    for item in items:
        assert item["text"].startswith("U: "), item["text"][:40]
        assert "('" not in item["text"], item["text"][:60]
        assert item["source_line"] >= 1
