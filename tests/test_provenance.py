"""Провенанс до чанка: путь, строка, эпизод.

Проверяем не «колонка появилась», а поведение: запись, у которой известен
источник, отдаёт его в выдаче; повторная запись без провенанса не затирает
известный путь; база, созданная старым кодом, мигрирует без потери данных.
"""
import anamnesis


def _remember(client, text, **extra):
    r = client.post("/remember", json={"text": text, "topic": "prov", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _recall(client, q):
    r = client.get("/recall", params={"q": q, "limit": 5, "budget": 800})
    assert r.status_code == 200, r.text
    return r.json()


def test_provenance_roundtrip(client):
    _remember(
        client,
        "чанк скила fdm-design-engineer про зазоры под FDM",
        kind="skill",
        source="skills-index",
        source_path="C:/skills/fdm-design-engineer/SKILL.md",
        source_line=42,
        episode_id="skill:fdm-design-engineer",
    )
    got = _recall(client, "зазоры под FDM")
    assert got["matched"] is True
    item = got["items"][0]
    assert item["source"] == "skills-index"
    assert item["source_path"] == "C:/skills/fdm-design-engineer/SKILL.md"
    assert item["source_line"] == 42
    assert item["episode_id"] == "skill:fdm-design-engineer"


def test_repeat_without_provenance_keeps_source(client):
    """Повторная запись того же текста без пути не должна обнулять источник."""
    text = "пресет Orca PETG 0.6 для PRN1: температура 240, стол 80, поток 0.95"
    _remember(client, text, kind="settings",
              source_path="D:/docs/orca.md", source_line=17,
              episode_id="doc:orca")
    _remember(client, text, kind="settings", source="chat-index")  # без провенанса
    item = _recall(client, "пресет Orca PETG")["items"][0]
    assert item["source_path"] == "D:/docs/orca.md"
    assert item["source_line"] == 17
    assert item["episode_id"] == "doc:orca"
    # «кто прислал» при слиянии остаётся от первого прихода: повтор того же
    # текста не переписывает запись, а только подтверждает её (action=merged).
    assert item["source"] == "manual"


def test_manual_note_has_empty_provenance(client):
    _remember(client, "заметка без источника: зазор под FDM 0.25 мм на сторону")
    item = _recall(client, "заметка без источника")["items"][0]
    assert item["source_path"] == ""
    assert item["source_line"] == 0
    assert item["episode_id"] == ""


def test_negative_line_rejected(client):
    r = client.post("/remember", json={"text": "плохая строка", "source_line": -1})
    assert r.status_code == 422


def test_migration_adds_columns_to_old_db(tmp_path, mod):
    """База без провенанса получает колонки и не теряет записи.

    Схему берём текущую и вырезаем из неё три колонки — так выглядела старая
    схема до появления провенанса.
    """
    import sqlite3

    # Откатываем схему к состоянию «до провенанса». Строки берём из SCHEMA
    # по границам блока, чтобы не ловить висящую запятую после ent_at.
    nl = "\r\n" if "\r\n" in mod.SCHEMA else "\n"
    old_schema = mod.SCHEMA
    i = old_schema.index("  ent_at TEXT,")
    j = old_schema.index(");", i)
    old_schema = old_schema[:i] + "  ent_at TEXT" + nl + old_schema[j:]
    # Индекс уникальности в текущей схеме уже учитывает source_path — в «старой»
    # его быть не может, иначе executescript упадёт на отсутствующей колонке.
    # Архивного признака (archived_at и предиката частичного индекса) в старой
    # схеме тоже нет — вырезаем и его, иначе индекс ссылается на удалённую
    # колонку ещё до вызова _migrate.
    old_schema = old_schema.replace(
        "ON facts(topic, kind, text, source_path) WHERE archived_at = ''",
        "ON facts(topic, kind, text)"
    ).replace(
        "ON facts(topic, kind, text, source_path)", "ON facts(topic, kind, text)"
    )
    # Этап 2 добавил колонки agent_id/metadata, таблицу fact_meta, индексы по
    # ним и триггеры объекта metadata — в «старой» схеме их ещё нет. Вырезаем
    # эти операторы целиком, иначе executescript упадёт на отсутствующих
    # колонках ещё до вызова _migrate.
    import re
    for _name in ("ix_facts_agent", "ix_facts_episode_scope", "ix_facts_created",
                  "ix_fact_meta_lookup"):
        old_schema = re.sub(
            r"CREATE INDEX IF NOT EXISTS " + _name + r".*?;", "",
            old_schema, flags=re.S)
    old_schema = re.sub(
        r"CREATE TABLE IF NOT EXISTS fact_meta\(.*?WITHOUT ROWID;", "",
        old_schema, flags=re.S)
    for _name in ("facts_meta_obj_ai", "facts_meta_obj_au"):
        old_schema = re.sub(
            r"CREATE TRIGGER IF NOT EXISTS " + _name + r".*?END;", "",
            old_schema, flags=re.S)

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row  # _migrate читает строки по именам
    con.executescript(old_schema)
    con.execute(
        "INSERT INTO facts(topic,kind,text,created_at,updated_at)"
        " VALUES('t','fact','старая запись','2026-01-01','2026-01-01')"
    )
    con.commit()
    before = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    assert "source_path" not in before

    mod._migrate(con)
    mod._migrate(con)  # идемпотентно

    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    assert {"source_path", "source_line", "episode_id"} <= cols
    row = con.execute("SELECT text, source_path, source_line, episode_id FROM facts").fetchone()
    assert tuple(row) == ("старая запись", "", 0, "")
    con.close()


def test_migrate_is_idempotent_on_current_schema(tmp_path, mod):
    import sqlite3

    path = tmp_path / "cur.db"
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(mod.SCHEMA)
    mod._migrate(con)
    mod._migrate(con)
    cols = [r[1] for r in con.execute("PRAGMA table_info(facts)")]
    assert cols.count("source_path") == 1
    con.close()


def test_resend_with_same_sha_fills_provenance(client):
    """Индексатор перезаливает тот же чанк — путь должен дозаполниться.

    sha-дубль выходит раньше основного INSERT, поэтому без отдельной ветки
    провенанс у уже лежащих записей не появился бы никогда: переиндексация
    «ничего не меняет» и молча оставляет source_path пустым.
    """
    import hashlib

    text = "чанк без источника при первой заливке, с путём при второй"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    _remember(client, text, kind="skill")
    first = _recall(client, "чанк без источника при первой заливке")["items"][0]
    assert first["source_path"] == ""

    r = client.post("/ingest", json={"items": [{
        "text": text, "topic": "prov", "kind": "skill", "sha": digest,
        "source": "skills-index", "source_path": "C:/skills/x/SKILL.md",
        "source_line": 3, "episode_id": "skill:x"}]})
    assert r.status_code == 200, r.text
    import time
    for _ in range(60):
        got = _recall(client, "чанк без источника при первой заливке")["items"][0]
        if got["source_path"]:
            break
        time.sleep(0.1)
    assert got["source_path"] == "C:/skills/x/SKILL.md"
    assert got["source_line"] == 3
    assert got["episode_id"] == "skill:x"
