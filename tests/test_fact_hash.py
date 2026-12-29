"""fact_hash (sha-дедуп) не должен переживать удалённый факт.

Регрессия: `/forget`, `/purge` (`_purge_facts`) и `/dedupe` сносили факт и его
следы в `fact_vec`/`fact_keys`/`fact_entity`, но не в `fact_hash`. Строка sha
оставалась указывать на несуществующий id, и дальше:

- повторная запись того же текста с тем же sha создавала новый факт, но
  `INSERT OR IGNORE INTO fact_hash` молча пропускался — sha-дедуп для этого
  текста ломался навсегда;
- таблица копила строки-сироты, которые никто не убирал.

Тест держит поведение, а не текст: после удаления sha-строки нет, а повторная
запись привязывает sha к новому id.
"""
import asyncio

import anamnesis

TEXT = (
    "def main(step_file, golden):\n"
    "    model = load(step_file)\n"
    "    rows = compare(model, golden)\n"
    "    for row in rows:\n"
    "        print(row['field'], row['expected'], row['actual'])\n"
    "    return 0 if all(r['ok'] for r in rows) else 1\n"
)
SHA = "a" * 64


def _remember(text: str = TEXT, sha: str = SHA, path: str = ""):
    item = anamnesis.RememberIn(text=text, topic="test/hash", kind="code",
                               source_path=path)
    return asyncio.run(anamnesis._remember_one(item, strict=True, sha=sha))


def _hash_fact_ids(sha: str = SHA) -> list[int]:
    con = anamnesis._conn()
    try:
        return [int(r["fact_id"]) for r in con.execute(
            "SELECT fact_id FROM fact_hash WHERE sha=?", (sha,))]
    finally:
        con.close()


def test_forget_drops_hash_row(client):
    res = _remember()
    assert _hash_fact_ids() == [res["id"]], "sha должна указывать на живой факт"

    assert client.delete("/forget", params={"id": res["id"]}).json()["deleted"] == 1
    assert _hash_fact_ids() == [], "после /forget sha-строка не должна указывать на труп"


def test_remember_after_forget_rebinds_hash(client):
    first = _remember()
    client.delete("/forget", params={"id": first["id"]})

    second = _remember()
    # id может совпасть: SQLite переиспользует rowid после удаления. Проверяем
    # не номер, а то, что запись живая и sha привязана именно к живой записи.
    assert second.get("id") is not None, second
    con = anamnesis._conn()
    try:
        live = con.execute("SELECT 1 FROM facts WHERE id=?", (second["id"],)).fetchone()
    finally:
        con.close()
    assert live, "повторная запись должна создать живой факт"
    assert _hash_fact_ids() == [second["id"]], "sha должна привязаться к живой записи"


def test_source_forget_drops_hash_rows(client):
    path = "C:/skills/gone/run.py"
    res = _remember(path=path)
    assert _hash_fact_ids() == [res["id"]]

    client.post("/source/forget", params={"path": path})
    assert _hash_fact_ids() == []


def test_migrate_cleans_orphan_hash_rows(client):
    con = anamnesis._conn()
    try:
        con.execute(
            "INSERT INTO fact_hash(sha, fact_id, kind, created_at) VALUES(?,?,?,?)",
            ("b" * 64, 999999, "code", "2026-12-01T00:00:00+00:00"))
        con.commit()
        anamnesis._migrate(con)
        left = con.execute(
            "SELECT count(*) FROM fact_hash WHERE fact_id=999999").fetchone()[0]
    finally:
        con.close()
    assert left == 0, "миграция должна сносить sha-строки удалённых фактов"
