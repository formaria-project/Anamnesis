"""DSH-индексатор: occurred_at из собственного времени события.

`ingest/dsh_sessions.py` — отдельный клиентский скрипт (зависимость zstandard),
поэтому модуль загружается по пути. Даты события нет — поле не передаётся.
"""
import importlib.util
import pathlib

import pytest

_P = (pathlib.Path(__file__).resolve().parents[1] / "clients" / "dsh"
      / "ctxagent-auto-ingest" / "ingest" / "dsh_sessions.py")
_SPEC = importlib.util.spec_from_file_location("dsh_sessions_under_test", _P)
ds = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ds)


def _epoch_ms(iso: str) -> int:
    from datetime import datetime
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


@pytest.mark.parametrize("iso", [
    "2026-03-14T09:30:00+00:00",
    "2026-03-14T09:30:00.250000+00:00",
    "2025-12-31T23:59:59.999000+00:00",
])
def test_occurred_at_of_event_time_roundtrip(iso):
    ms = _epoch_ms(iso)
    assert ds.occurred_at_of({"type": "user/message", "time": ms}) == iso


def test_occurred_at_of_uses_events_own_created_at():
    ms = _epoch_ms("2026-03-14T09:30:00+00:00")
    assert ds.occurred_at_of({"createdAt": ms}) == "2026-03-14T09:30:00+00:00"
    # time важнее createdAt
    assert ds.occurred_at_of({"time": ms, "createdAt": 1}) == "2026-03-14T09:30:00+00:00"


@pytest.mark.parametrize("event", [
    {}, {"time": None}, {"time": 0}, {"time": -1}, {"time": True},
    {"time": "вчера"}, {"time": 1e30},
    {"time": []}, {"createdAt": None}, {"time": None, "createdAt": 0},
])
def test_occurred_at_of_missing_or_bad_is_none(event):
    assert ds.occurred_at_of(event) is None


def _long(seed: str, times: int = 5) -> str:
    # >= MIN_MSG (40) и < CHUNK (700): сообщение целиком в одном чанке
    return (seed + " ") * times


def _events():
    header = {"type": "session", "id": "session-abc", "createdAt": 1770000000000}
    t_msg = 1773480600000  # 2026-03-14T09:30:00Z
    user = {"type": "user/message", "time": t_msg, "data": {
        "role": "user", "content": [{"type": "text", "text": _long("вопрос пользователя", 5)}]}}
    assistant_no_time = {"type": "assistant/message", "data": {"message": {
        "role": "assistant",
        "content": [{"type": "text", "text": _long("ответ без отметки времени", 4)}]}}}
    assistant_own = {"type": "assistant/message", "time": t_msg + 5000,
                     "data": {"message": {
                         "role": "assistant",
                         "content": [{"type": "text", "text": _long("ответ с отметкой", 6)}]}}}
    short = {"type": "user/message", "time": t_msg, "data": {
        "role": "user", "content": [{"type": "text", "text": "коротко"}]}}
    return [header, user, assistant_no_time, assistant_own, short]


def test_session_items_only_own_event_time_present():
    items, end = ds.session_items(_events(), 1)
    assert end == 5
    user_items = [it for it in items if "вопрос пользователя" in it["text"]]
    no_time_items = [it for it in items if "ответ без отметки времени" in it["text"]]
    own_time_items = [it for it in items if "ответ с отметкой" in it["text"]]
    assert user_items and no_time_items and own_time_items
    assert {it["occurred_at"] for it in user_items} == {"2026-03-14T09:30:00+00:00"}
    # ответ без времени события: поля occurred_at нет вовсе, сессионный createdAt
    # заголовка на сообщения не переносится
    assert all("occurred_at" not in it for it in no_time_items)
    assert {it["occurred_at"] for it in own_time_items} == {"2026-03-14T09:30:05+00:00"}


def test_session_items_without_any_time_has_no_occurred_at():
    header = {"type": "session", "id": "s1", "createdAt": 1770000000000}
    msg = {"type": "user/message", "data": {
        "role": "user", "content": [{"type": "text", "text": _long("сообщение без времени", 5)}]}}
    items, _ = ds.session_items([header, msg], 1)
    assert items
    assert all("occurred_at" not in it for it in items)
