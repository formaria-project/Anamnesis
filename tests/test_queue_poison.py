"""Битый payload не должен навсегда вешать строку очереди.

Регрессия: `_claim` коммитил `state='running'` для всей пачки и только потом
делал `json.loads`. Один испорченный payload ронял разбор всей пачки: до 16
строк оставались в `running` до рестарта, `_migrate` возвращал их в `new`, и
цикл повторялся на каждом старте — очередь не могла разобрать эти строки
никогда, а место в пачке занимала отравленная строка.

Тест держит поведение: битая строка уходит в `error` с причиной, живая — в
`running`, и `_claim` не бросает исключения.
"""
import anamnesis


def _put_raw(payload: str, prio: int = 0) -> int:
    con = anamnesis._conn()
    try:
        cur = con.execute(
            "INSERT INTO ingest_queue(payload, prio, created_at) VALUES(?,?,?)",
            (payload, prio, "2026-12-01T00:00:00+00:00"))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def _row(qid: int):
    con = anamnesis._conn()
    try:
        r = con.execute(
            "SELECT state, err FROM ingest_queue WHERE id=?", (qid,)).fetchone()
        if not r:
            return None
        return (r["state"], r["err"] or "")
    finally:
        con.close()


def test_claim_rejects_malformed_payload(client):
    bad = _put_raw("{not json")
    good = _put_raw('{"text": "живой payload", "kind": "fact"}')

    claimed = anamnesis._claim(5)

    assert [qid for qid, _ in claimed] == [good], claimed
    assert _row(bad)[0] == "error", _row(bad)
    assert "json" in _row(bad)[1].lower(), "причина должна попасть в err"
    assert _row(good)[0] == "running", _row(good)


def test_claim_rejects_non_object_payload(client):
    """Валидный JSON, но не объект: worker ждёт dict и падал на .get()."""
    bad = _put_raw("[1, 2, 3]")
    good = _put_raw('{"text": "второй живой", "kind": "fact"}')

    claimed = anamnesis._claim(5)

    assert [qid for qid, _ in claimed] == [good], claimed
    assert _row(bad)[0] == "error", _row(bad)


def test_claim_returns_parsed_payload(client):
    qid = _put_raw('{"text": "третья", "kind": "fact", "topic": "t"}')
    claimed = anamnesis._claim(5)
    assert len(claimed) == 1
    got_id, payload = claimed[0]
    assert got_id == qid and payload["text"] == "третья"
