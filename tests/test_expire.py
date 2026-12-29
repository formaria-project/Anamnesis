"""TTL следовых записей: срок новым и архив старым.

TTL в схеме был, но `reasoning`/`tool`/`code` его не получали — 73,7 % базы
росло вечно. Срок ставится новым записям при вставке, старым — только явным
`/expire`, и `expire` по умолчанию ничего не пишет.
"""
import anamnesis


def _rows(mod, kind, n=1):
    con = mod._conn()
    try:
        return [r["id"] for r in con.execute(
            "SELECT id FROM facts WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, n))]
    finally:
        con.close()


def _age(mod, fid, days):
    """Состарить запись: created_at в прошлое, иначе TTL её не тронет."""
    con = mod._conn()
    try:
        con.execute(
            "UPDATE facts SET created_at=datetime('now', ?) WHERE id=?",
            (f"-{days} days", fid),
        )
        con.commit()
    finally:
        con.close()


def _post(client, text, kind, ttl_days=None):
    """Записать след. `ttl_days=0` — запись «из старых», без срока."""
    body = {"text": text, "kind": kind, "topic": "trace"}
    if ttl_days is not None:
        body["ttl_days"] = ttl_days
    r = client.post("/remember", json=body)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got.get("id"), f"запись не создана: {got}"
    return got["id"]


def test_trace_kinds_get_ttl_on_insert(client, mod):
    rid = _post(client, "прогнал тесты, упало на импорте sqlite_vec", "reasoning")
    con = mod._conn()
    try:
        exp = con.execute("SELECT expires_at FROM facts WHERE id=?", (rid,)).fetchone()[0]
    finally:
        con.close()
    assert exp, "у reasoning должен появиться expires_at сам"


def test_decision_keeps_long_ttl(client, mod):
    rid = _post(client, "решение: не брать реранкер, минус 26 попаданий", "decision")
    con = mod._conn()
    try:
        exp = con.execute("SELECT expires_at FROM facts WHERE id=?", (rid,)).fetchone()[0]
    finally:
        con.close()
    assert exp and exp[:4] >= "2027"


def test_expire_dry_run_writes_nothing(client, mod):
    rid = _post(client, "старый след тула, который должен попасть в архив", "tool",
                ttl_days=0)
    _age(mod, rid, 30)
    got = client.post("/expire", params={"kinds": "tool", "days": 7}).json()
    assert got["dry_run"] is True
    assert got["would_expire"] >= 1
    con = mod._conn()
    try:
        exp = con.execute("SELECT expires_at FROM facts WHERE id=?", (rid,)).fetchone()[0]
    finally:
        con.close()
    assert exp is None, "dry_run не должен писать"


def test_expire_apply_hides_from_recall(client, mod):
    rid = _post(client, "уникум-термин зюзьглоб для проверки архива тулов", "tool",
                ttl_days=0)
    _age(mod, rid, 30)
    got = client.post("/expire", params={
        "kinds": "tool", "days": 7, "dry_run": False}).json()
    assert got["expired"] >= 1
    hit = client.get("/recall", params={"q": "зюзьглоб", "limit": 5}).json()
    assert not any(i["id"] == rid for i in hit["items"])


def test_expire_spares_pinned(client, mod):
    rid = _post(client, "закреплённый след тула про зюзьглоб остаётся", "tool",
                ttl_days=0)
    _age(mod, rid, 30)
    client.post("/pin", params={"id": rid, "pinned": True})
    client.post("/expire", params={"kinds": "tool", "days": 7, "dry_run": False})
    con = mod._conn()
    try:
        exp = con.execute("SELECT expires_at FROM facts WHERE id=?", (rid,)).fetchone()[0]
    finally:
        con.close()
    assert exp is None, "закреплённое переживает срок"

def test_expire_skips_recent(client, mod):
    rid = _post(client, "свежий след тула, его срок ещё не пришёл", "tool",
                ttl_days=0)
    client.post("/expire", params={"kinds": "tool", "days": 7, "dry_run": False})
    con = mod._conn()
    try:
        exp = con.execute("SELECT expires_at FROM facts WHERE id=?", (rid,)).fetchone()[0]
    finally:
        con.close()
    assert exp is None
