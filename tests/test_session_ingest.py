"""session_ingest: время события из явных метаданных транскрипта.

Правило этапа 1: время события берётся только если оно есть в источнике.
Голый текст, Markdown, JSON-массив и JSON-объект без явного поля времени
получают occurred_at=None (сервер сохранит NULL), а не «сейчас».
created_at не считается временем события.
"""
import io
import json

import pytest

import session_ingest as si


# --- разбор даты ---------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("2026-03-14", "2026-03-14T00:00:00+00:00"),
    ("2026-03-14T09:30:00Z", "2026-03-14T09:30:00+00:00"),
    ("2026-03-14 09:30:00+03:00", "2026-03-14T06:30:00+00:00"),
    ("2026-03-14T09:30:00.250-02:00", "2026-03-14T11:30:00.250000+00:00"),
    (1773480600, "2026-03-14T09:30:00+00:00"),
    (1773480600000, "2026-03-14T09:30:00+00:00"),
    ("2026-03-14T09:30:00+0300", "2026-03-14T06:30:00+00:00"),
])
def test_format_occurred_at_valid(raw, expected):
    assert si._format_occurred_at(raw) == expected


@pytest.mark.parametrize("raw", [
    None, True, False, "", "   ", "не дата", "14.03.2026",
    "2026-03-14T09:30:00",            # naive timestamp — зону не угадываем
    "2026-02-30",                      # несуществующая дата
    "2026-03-14Z",
    [], {}, 10**30,
])
def test_format_occurred_at_rejects(raw):
    assert si._format_occurred_at(raw) is None


# --- время из метаданных -------------------------------------------------------

@pytest.mark.parametrize("key", si.TRANSCRIPT_TIME_KEYS)
def test_transcript_occurred_at_reads_explicit_keys(key):
    raw = json.dumps({"messages": [], key: "2026-03-14T09:30:00Z"})
    assert si.transcript_occurred_at(raw) == "2026-03-14T09:30:00+00:00"


def test_transcript_occurred_at_ignores_created_at():
    raw = json.dumps({"created_at": "2026-03-14T09:30:00Z",
                      "messages": [{"role": "user", "content": "привет"}]})
    assert si.transcript_occurred_at(raw) is None


def test_transcript_occurred_at_uses_top_level_only():
    raw = json.dumps({"messages": [
        {"role": "user", "content": "x", "occurred_at": "2026-03-14T09:30:00Z"}]})
    assert si.transcript_occurred_at(raw) is None


def test_transcript_occurred_at_bad_value_falls_through_to_valid_key():
    # Первое поле битое — берём следующее явное поле метаданных, но не «сейчас».
    raw = json.dumps({"occurred_at": "2026-02-30",
                      "timestamp": "2026-03-14T09:30:00Z"})
    assert si.transcript_occurred_at(raw) == "2026-03-14T09:30:00+00:00"


@pytest.mark.parametrize("raw", [
    "", "просто текст", "# Markdown\n\nСтрока", "null", "[1, 2, 3]",
    '["2026-03-14T09:30:00Z"]', '{"messages": [',
    json.dumps("2026-03-14T09:30:00Z"),
])
def test_transcript_occurred_at_not_invented(raw):
    assert si.transcript_occurred_at(raw) is None


# --- текст транскрипта ---------------------------------------------------------

def test_transcript_text_marks_roles_and_skips_metadata():
    raw = json.dumps({"occurred_at": "2026-03-14T09:30:00Z", "messages": [
        {"role": "user", "content": "вопрос"},
        {"role": "assistant", "content": [{"type": "text", "text": "ответ"},
                                          {"type": "image", "url": "x"}]},
        {"role": "tool", "content": None},
    ]})
    text = si._transcript_text(raw)
    assert text.splitlines() == ["user: вопрос", "assistant: ответ"]
    assert "occurred_at" not in text


def test_transcript_text_plain_and_array_unchanged():
    assert si._transcript_text("  привет  ") == "привет"
    arr = json.dumps([{"role": "user", "content": "a"},
                      {"role": "assistant", "content": "b"}])
    assert si._transcript_text(arr) == "user: a\nassistant: b"


# --- store / process / main ----------------------------------------------------

def test_store_passes_occurred_at_only_when_known(monkeypatch):
    calls = []
    monkeypatch.setattr(si, "_http", lambda method, url, body=None,
                        headers=None, timeout=60: calls.append((method, url, body)) or {"count": 1})
    items = [{"text": "факт", "topic": "t", "kind": "fact"}]

    assert si.store(items, False, occurred_at="2026-03-14T09:30:00+00:00") == 1
    assert si.store(items, False) == 1
    assert calls[0][1].endswith("/remember_bulk")
    assert calls[0][2]["items"][0]["occurred_at"] == "2026-03-14T09:30:00+00:00"
    assert "occurred_at" not in calls[1][2]["items"][0]


def test_store_dry_run_prints_payload(capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("dry-run не должен ходить по сети")
    monkeypatch.setattr(si, "_http", boom)
    n = si.store([{"text": "факт"}], True, occurred_at="2026-03-14T00:00:00+00:00")
    assert n == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["items"][0]["occurred_at"] == "2026-03-14T00:00:00+00:00"
    assert payload["items"][0]["source"] == "session"


def test_process_forwards_occurred_at(monkeypatch):
    seen = {}
    monkeypatch.setattr(si, "extract_with_llm",
                        lambda text: [{"text": "выделенный факт"}])
    def fake_store(items, dry, occurred_at=None):
        seen["occ"] = occurred_at
        return len(items) or 1
    monkeypatch.setattr(si, "store", fake_store)
    assert si.process("транскрипт", False, True,
                      occurred_at="2026-03-14T09:30:00+00:00") == 1
    assert seen["occ"] == "2026-03-14T09:30:00+00:00"


def test_process_heuristic_keeps_occurred_at(monkeypatch):
    seen = {}

    def no_llm(text):
        raise RuntimeError("модель недоступна")
    monkeypatch.setattr(si, "extract_with_llm", no_llm)
    monkeypatch.setattr(si, "extract_heuristic",
                        lambda text: [{"text": "решение: порог 0.8"}])
    def fake_store(items, dry, occurred_at=None):
        seen["occ"] = occurred_at
        return 1
    monkeypatch.setattr(si, "store", fake_store)
    assert si.process("текст", False, True, occurred_at="2026-03-14") == 1
    assert seen["occ"] == "2026-03-14"


def _run_file(monkeypatch, tmp_path, raw):
    path = tmp_path / "transcript.json"
    path.write_text(raw, encoding="utf-8")
    seen = {}
    monkeypatch.setattr(si, "process", lambda text, dry, allow, occurred_at=None:
                        seen.update(text=text, occurred_at=occurred_at) or 1)
    monkeypatch.setattr("sys.argv", ["session_ingest.py", "--file", str(path)])
    rc = si.main()
    return rc, seen


def test_main_file_reads_metadata_time(monkeypatch, tmp_path):
    raw = json.dumps({"started_at": "2026-03-14T09:30:00+03:00", "messages": [
        {"role": "user", "content": "обсудили порог 0.8"}]}, ensure_ascii=False)
    rc, seen = _run_file(monkeypatch, tmp_path, raw)
    assert rc == 0
    assert seen["occurred_at"] == "2026-03-14T06:30:00+00:00"
    assert seen["text"] == "user: обсудили порог 0.8"


def test_main_file_without_time_has_no_occurred_at(monkeypatch, tmp_path):
    raw = json.dumps({"messages": [{"role": "user", "content": "привет"}]})
    rc, seen = _run_file(monkeypatch, tmp_path, raw)
    assert rc == 0
    assert seen["occurred_at"] is None


def test_main_stdin_reads_metadata_time(monkeypatch):
    raw = json.dumps({"date": "2026-03-14", "messages": [
        {"role": "user", "content": "привет"}]})
    seen = {}
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    monkeypatch.setattr(si, "process", lambda text, dry, allow, occurred_at=None:
                        seen.update(text=text, occurred_at=occurred_at) or 1)
    monkeypatch.setattr("sys.argv", ["session_ingest.py", "--stdin"])
    assert si.main() == 0
    assert seen["occurred_at"] == "2026-03-14T00:00:00+00:00"
    assert seen["text"] == "user: привет"


# --- область памяти: agent_id, episode_id, metadata ---------------------------


def test_parse_metadata_arg_accepts_object_and_rejects_other_shapes():
    assert si.parse_metadata_arg('{"env": "prod", "n": 5}') == {"env": "prod", "n": 5}
    assert si.parse_metadata_arg(None) is None and si.parse_metadata_arg("") is None
    for bad in ("[1, 2]", '"str"', "5", "not-json", "{broken"):
        with pytest.raises(ValueError):
            si.parse_metadata_arg(bad)


def test_transcript_scope_reads_only_explicit_top_level_fields():
    raw = json.dumps({
        "agent_id": "alpha", "session_id": "sess-7",
        "metadata": {"env": "prod", "n": 5},
        "messages": [{"role": "user", "content": "hi",
                      "episode_id": "nested-ignored"}]})
    assert si.transcript_scope(raw) == {
        "agent_id": "alpha", "episode_id": "sess-7",
        "metadata": {"env": "prod", "n": 5}}
    assert si.transcript_scope(json.dumps({"episode_id": "ep-1"})) == {
        "episode_id": "ep-1"}
    assert si.transcript_scope(json.dumps({"metadata": ["not", "object"]})) == {}
    assert si.transcript_scope("plain text") == {}
    assert si.transcript_scope(json.dumps([{"agent_id": "x"}])) == {}


def test_store_payload_carries_scope_only_when_given(monkeypatch):
    calls = []
    monkeypatch.setattr(si, "_http", lambda method, url, body=None,
                        headers=None, timeout=60: calls.append(body) or {"count": 1})
    items = [{"text": "факт", "topic": "t"}]
    si.store(items, False, occurred_at="2026-03-14T00:00:00+00:00",
             agent_id="alpha", episode_id="ep-1",
             metadata={"env": "prod", "n": 5})
    first = calls[0]["items"][0]
    assert first["agent_id"] == "alpha"
    assert first["episode_id"] == "ep-1"
    assert first["metadata"] == {"env": "prod", "n": 5}
    assert first["occurred_at"] == "2026-03-14T00:00:00+00:00"
    si.store(items, False)
    second = calls[1]["items"][0]
    assert "agent_id" not in second and "episode_id" not in second
    assert "metadata" not in second and "occurred_at" not in second


def test_process_forwards_scope_to_store(monkeypatch):
    seen = {}
    monkeypatch.setattr(si, "extract_with_llm",
                        lambda text: [{"text": "выделенный факт"}])

    def fake_store(items, dry, occurred_at=None, **scope):
        seen.update(scope)
        return len(items)

    monkeypatch.setattr(si, "store", fake_store)
    assert si.process("т", False, True, agent_id="alpha", episode_id="ep-1",
                      metadata={"env": "prod"}) == 1
    assert seen == {"agent_id": "alpha", "episode_id": "ep-1",
                    "metadata": {"env": "prod"}}


def _run_file_scope(monkeypatch, tmp_path, raw, argv_extra):
    path = tmp_path / "transcript.json"
    path.write_text(raw, encoding="utf-8")
    seen = {}

    def fake_process(text, dry, allow, occurred_at=None, **scope):
        seen.update(text=text, occurred_at=occurred_at, **scope)
        return 1

    monkeypatch.setattr(si, "process", fake_process)
    monkeypatch.setattr("sys.argv", ["session_ingest.py", "--file", str(path)] + argv_extra)
    return si.main(), seen


def test_main_passes_transcript_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(si, "DEFAULT_AGENT_ID", "")
    monkeypatch.setattr(si, "DEFAULT_EPISODE_ID", "")
    monkeypatch.setattr(si, "DEFAULT_METADATA_RAW", "")
    raw = json.dumps({"agent_id": "alpha", "session_id": "sess-7",
                      "metadata": {"env": "prod"},
                      "messages": [{"role": "user", "content": "обсудили 0.8"}]})
    rc, seen = _run_file_scope(monkeypatch, tmp_path, raw, [])
    assert rc == 0
    assert seen["agent_id"] == "alpha" and seen["episode_id"] == "sess-7"
    assert seen["metadata"] == {"env": "prod"}


def test_main_cli_and_env_scope_override_transcript(monkeypatch, tmp_path):
    monkeypatch.setattr(si, "DEFAULT_AGENT_ID", "")
    monkeypatch.setattr(si, "DEFAULT_EPISODE_ID", "")
    monkeypatch.setattr(si, "DEFAULT_METADATA_RAW", "")
    raw = json.dumps({"agent_id": "from-file", "episode_id": "file-ep",
                      "metadata": {"env": "file"},
                      "messages": [{"role": "user", "content": "x"}]})
    rc, seen = _run_file_scope(
        monkeypatch, tmp_path, raw,
        ["--agent-id", "cli-agent", "--metadata", '{"env": "cli"}'])
    assert rc == 0
    assert seen["agent_id"] == "cli-agent"
    assert seen["episode_id"] == "file-ep"
    assert seen["metadata"] == {"env": "cli"}

    monkeypatch.setattr(si, "DEFAULT_AGENT_ID", "env-agent")
    monkeypatch.setattr(si, "DEFAULT_EPISODE_ID", "env-ep")
    monkeypatch.setattr(si, "DEFAULT_METADATA_RAW", '{"env": "env"}')
    rc, seen = _run_file_scope(monkeypatch, tmp_path, raw, [])
    assert rc == 0
    assert seen["agent_id"] == "env-agent" and seen["episode_id"] == "env-ep"
    assert seen["metadata"] == {"env": "env"}


def test_main_without_scope_keeps_old_process_call(monkeypatch, tmp_path):
    raw = json.dumps({"messages": [{"role": "user", "content": "привет"}]})
    path = tmp_path / "plain.json"
    path.write_text(raw, encoding="utf-8")
    seen = {}

    def fake_process(text, dry, allow, occurred_at=None):
        seen.update(text=text, occurred_at=occurred_at)
        return 1

    monkeypatch.setattr(si, "process", fake_process)
    monkeypatch.setattr(si, "DEFAULT_AGENT_ID", "")
    monkeypatch.setattr(si, "DEFAULT_EPISODE_ID", "")
    monkeypatch.setattr(si, "DEFAULT_METADATA_RAW", "")
    monkeypatch.setattr("sys.argv", ["session_ingest.py", "--file", str(path)])
    assert si.main() == 0
    assert seen == {"text": "user: привет", "occurred_at": None}


def test_main_rejects_non_object_metadata_flag(monkeypatch, tmp_path):
    sock = tmp_path / "x.json"
    sock.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(si, "DEFAULT_AGENT_ID", "")
    monkeypatch.setattr(si, "DEFAULT_EPISODE_ID", "")
    monkeypatch.setattr(si, "DEFAULT_METADATA_RAW", "")
    monkeypatch.setattr("sys.argv", ["session_ingest.py", "--file", str(sock),
                                     "--metadata", "[1, 2]"])
    with pytest.raises(SystemExit) as info:
        si.main()
    assert info.value.code == 2
