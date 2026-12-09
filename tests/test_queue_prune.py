"""Очередь приёма не должна расти вечно.

Две дырки, каждая с ценой на боевой базе:

1. `_queue_mark(..., 'done')` оставлял строку в журнале навсегда. За месяц
   накопилось 1 387 239 строк и 927 МБ — больше, чем текст всех фактов
   (61,5 МБ). Очередь — не история, а список невыполненных задач.
2. Индексер `ingest/sessions_index.py` обнулял водяной знак залипшей сессии
   на каждом пятиминутном проходе; 93 % журнала пришло из одного источника.

Проверяем поведение, а не текст: после успеха строки нет, после ошибки —
есть, старая уходит миграцией, свежая остаётся.
"""
import datetime

import contextd


def _put(state: str, finished: str | None = None,
         created: str = "2026-12-01T00:00:00+00:00") -> int:
    con = contextd._conn()
    try:
        cur = con.execute(
            "INSERT INTO ingest_queue(payload, prio, created_at, state, finished_at) "
            "VALUES(?,?,?,?,?)",
            ('{"text":"x","kind":"fact"}', 0, created, state, finished),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _exists(qid: int) -> bool:
    con = contextd._conn()
    try:
        return con.execute("SELECT 1 FROM ingest_queue WHERE id=?", (qid,)).fetchone() is not None
    finally:
        con.close()


def test_done_row_is_deleted(client):
    qid = _put("running")
    assert _exists(qid)
    contextd._queue_mark(qid, "done")
    assert not _exists(qid)


def test_error_row_stays(client):
    qid = _put("running")
    contextd._queue_mark(qid, "error", "boom")
    assert _exists(qid)
    con = contextd._conn()
    try:
        row = con.execute("SELECT state, err FROM ingest_queue WHERE id=?", (qid,)).fetchone()
        assert row["state"] == "error" and row["err"] == "boom"
    finally:
        con.close()


def test_migrate_prunes_old_finished_only(client):
    old = (datetime.datetime.now(datetime.timezone.utc)
           - datetime.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
    fresh = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    q_old = _put("done", old)
    q_fresh = _put("done", fresh)
    q_new = _put("new")
    con = contextd._conn()
    try:
        contextd._migrate(con)
    finally:
        con.close()
    assert not _exists(q_old)
    assert _exists(q_fresh)
    assert _exists(q_new)


def _stamp(days: int) -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")


def test_prune_pass_sweeps_between_restarts(client):
    """error и застрявший running уходят без рестарта, свежие — остаются."""
    q_err_old = _put("error", _stamp(3), created=_stamp(3))
    q_run_old = _put("running", None, created=_stamp(3))
    q_err_fresh = _put("error", _stamp(0), created=_stamp(0))
    q_new_old = _put("new", None, created=_stamp(3))
    assert contextd._queue_prune_pass() >= 2
    assert not _exists(q_err_old)
    assert not _exists(q_run_old)
    assert _exists(q_err_fresh)
    assert _exists(q_new_old)


def test_prune_disabled_by_zero(client, monkeypatch):
    monkeypatch.setattr(contextd, "QUEUE_KEEP_DAYS", 0)
    qid = _put("error", _stamp(3), created=_stamp(3))
    assert contextd._queue_prune_pass() == 0
    assert _exists(qid)
