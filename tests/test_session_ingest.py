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
