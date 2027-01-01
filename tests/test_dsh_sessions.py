"""DSH-индексатор: occurred_at из собственного времени события.

`ingest/dsh_sessions.py` — отдельный клиентский скрипт (зависимость zstandard),
поэтому модуль загружается по пути. Даты события нет — поле не передаётся.
"""
import importlib.util
import json
import pathlib

import pytest

# zstandard — зависимость клиентского индексатора, а не сервера. В окружении
# без неё модуль не импортируется; остальной набор тестов это не должно ломать.
pytest.importorskip("zstandard", reason="DSH session tests need optional zstandard")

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


# --- область памяти: agent_id, episode_id, metadata ---------------------------


def test_parse_metadata_and_session_items_scope():
    assert ds.parse_metadata(None) is None and ds.parse_metadata("") is None
    assert ds.parse_metadata('{"env": "prod", "n": 5}') == {"env": "prod", "n": 5}
    for bad in ("[1]", '"x"', "5", "не json"):
        with pytest.raises(ValueError):
            ds.parse_metadata(bad)

    items, _ = ds.session_items(_events(), 1)
    # Без явной настройки область не выдумывается; episode_id был и раньше.
    assert all("agent_id" not in it and "metadata" not in it for it in items)
    assert all(it["episode_id"] == "session-abc" for it in items)

    scoped, _ = ds.session_items(_events(), 1, agent_id="dsh-agent",
                                 metadata={"env": "prod", "n": 5})
    assert scoped
    assert all(it["agent_id"] == "dsh-agent" for it in scoped)
    assert all(it["metadata"] == {"env": "prod", "n": 5} for it in scoped)
    assert all(it["episode_id"] == "session-abc" for it in scoped)
    # metadata — копия на запись, а не общий изменяемый словарь.
    scoped[0]["metadata"]["mutated"] = True
    assert "mutated" not in scoped[1]["metadata"]


def test_main_forwards_cli_and_env_scope_to_session_items(monkeypatch, tmp_path):
    import sys

    events = _events()
    path = tmp_path / "session.v4.jsonl.zstd"
    path.write_text("dummy", encoding="utf-8")
    monkeypatch.setattr(ds, "session_files", lambda: [path])
    monkeypatch.setattr(ds, "read_events", lambda p: events)
    monkeypatch.setattr(ds, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ds, "DATA", tmp_path)
    seen = {}
    real = ds.session_items

    def spy(ev, start, **kw):
        seen.clear()
        seen.update(kw)
        return real(ev, start, **kw)

    monkeypatch.setattr(ds, "session_items", spy)

    monkeypatch.setattr(sys, "argv",
                        ["dsh_sessions.py", "--dry", "--agent-id", "alpha",
                         "--metadata", '{"env": "prod", "n": 5}'])
    assert ds.main() == 0
    assert seen["agent_id"] == "alpha"
    assert seen["metadata"] == {"env": "prod", "n": 5}

    monkeypatch.setattr(ds, "AGENT_ID", "env-agent")
    monkeypatch.setattr(ds, "METADATA", {"env": "env"})
    monkeypatch.setattr(sys, "argv", ["dsh_sessions.py", "--dry"])
    assert ds.main() == 0
    assert seen["agent_id"] == "env-agent"
    assert seen["metadata"] == {"env": "env"}
