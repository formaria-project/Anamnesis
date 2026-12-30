"""Этап 6: затухание по обращениям (memory decay).

Тесты держат контракт:
  * у факта есть use_count и last_used_at; /memories и /recall их отдают;
  * реальная выдача с track_hits=true обновляет hits, use_count и last_used_at
    одним батчем; track_hits=false, /recall_hook и /context не пишут usage;
  * при выключенном ANAMNESIS_DECAY score, порядок и множитель прежние;
  * при включённом множитель 0.3…1.5 применяется после порогов и до limit,
    не отбрасывает запись, защищает pinned/constraint/decision и не наказывает
    запись с битой датой;
  * пул кандидатов при decay реально расширяется;
  * /health сообщает фактический режим, /recall — блок decay;
  * миграция SQLite добавляет колонки без backfill и идемпотентна.
"""
import datetime
import sqlite3

import pytest

import anamnesis


def _remember(client, text, kind="fact", topic="test/decay", **kw):
    r = client.post("/remember", json={
        "text": text, "kind": kind, "topic": topic, "embed": False, **kw})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res.get("id"), res
    return res


def _recall(client, q, **kw):
    params = {
        "q": q, "limit": 10, "budget": 4000, "max_chars": 1000,
        "per_topic": 50, "dedup": "false",
        # Изолируем FTS: остальные каналы и веса не должны влиять на порядок.
        "vec_w": 0, "ent_w": 0, "temporal_w": 0, "layers": "false",
        "recency_w": 0, "chat_w": 0, "prio_w": 0, "rare_w": 0,
        "graph_w": 0, "track_hits": "false",
        **kw,
    }
    r = client.get("/recall", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _row(fid):
    con = anamnesis._conn()
    try:
        return dict(con.execute(
            "SELECT id, hits, use_count, last_used_at FROM facts WHERE id=?",
            (fid,)).fetchone())
    finally:
        con.close()


def _set_usage(fid, use_count=0, last_used_at=""):
    con = anamnesis._conn()
    try:
        con.execute(
            "UPDATE facts SET use_count=?, last_used_at=? WHERE id=?",
            (use_count, last_used_at, fid))
        con.commit()
    finally:
        con.close()


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _day_ago(days: int) -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=days)).isoformat(timespec="seconds")


# --- поля, учёт обращений и отсутствие записи у read-only путей ---------------

def test_usage_fields_default_and_exposed(client):
    res = _remember(client, "Первый факт для проверки полей обращений.", topic="test/usage")
    fid = res["id"]
    assert _row(fid)["use_count"] == 0 and _row(fid)["last_used_at"] == ""
    memories = client.get("/memories", params={"limit": 10, "topic": ""})
    if memories.status_code != 200:
        memories = client.get("/memories", params={"limit": 10})
    assert memories.status_code == 200, memories.text
    item = [it for it in memories.json()["items"] if it["id"] == fid][0]
    assert item["hits"] == 0
    assert item["use_count"] == 0 and item["last_used_at"] == ""
    got = _recall(client, "проверки полей обращений")
    hit = [it for it in got["items"] if it["id"] == fid][0]
    assert hit["use_count"] == 0 and hit["last_used_at"] == ""
    assert hit["score"] == hit["score_no_decay"]
    assert hit["decay_multiplier"] == 1.0
    assert got["decay"]["enabled"] is False
    assert got["decay"]["applied"] is False
    assert got["decay"]["affected_items"] == 0
    assert got["decay"]["min_multiplier"] == 0.3
    assert got["decay"]["max_multiplier"] == 1.5
    assert got["decay"]["protected_pinned"] is True
    assert "use_count" in hit and "last_used_at" in hit
    # /health показывает фактический флаг процесса.
    h = client.get("/health").json()
    assert h["decay_enabled"] is anamnesis.DECAY_ENABLED


def test_track_hits_updates_usage_batch_and_reports_preincrement_state(client):
    fid = _remember(client, "Учёт обращений при реальной выдаче маркер декаданса.",
                    topic="test/usage")["id"]
    first = _recall(client, "маркер декаданса", track_hits="true", limit=5)
    hit = [it for it in first["items"] if it["id"] == fid][0]
    assert hit["use_count"] == 0 and hit["last_used_at"] == ""  # состояние до инкремента
    row = _row(fid)
    assert row["hits"] == 1 and row["use_count"] == 1
    assert row["last_used_at"]
    first_used = row["last_used_at"]

    second = _recall(client, "маркер декаданса", track_hits="true", limit=5)
    hit2 = [it for it in second["items"] if it["id"] == fid][0]
    assert hit2["use_count"] == 1 and hit2["last_used_at"] == first_used
    row2 = _row(fid)
    assert row2["hits"] == 2 and row2["use_count"] == 2
    assert row2["last_used_at"] >= first_used


def test_track_hits_false_and_hook_and_context_do_not_write_usage(client):
    fid = _remember(client, "Тихая запись для проверки отсутствия записи usage.",
                    topic="test/usage")["id"]
    _recall(client, "отсутствия записи usage", track_hits="false")
    _recall(client, "отсутствия записи usage", track_hits="false")
    row = _row(fid)
    assert row["hits"] == 0 and row["use_count"] == 0 and row["last_used_at"] == ""

    hook = client.post("/recall_hook", json={
        "q": "отсутствия записи usage", "limit": 5, "budget": 400, "min_score": 0.0})
    assert hook.status_code == 200, hook.text
    assert fid == _row(fid)["id"]
    row = _row(fid)
    assert row["hits"] == 0 and row["use_count"] == 0 and row["last_used_at"] == ""

    # /context — постоянный блок, не «выдача»: usage не пишет.
    r = client.get("/context", params={"budget": 800})
    assert r.status_code == 200, r.text
    row = _row(fid)
    assert row["hits"] == 0 and row["use_count"] == 0 and row["last_used_at"] == ""


def test_recall_hook_threshold_uses_plain_score_not_decayed(client, monkeypatch):
    fid = _remember(client, "Порог хука проверяется по счёту без затухания zetaquorum.",
                    topic="test/hook")["id"]
    # Получаем score_no_decay при выключенном decay.
    got = _recall(client, "zetaquorum", limit=5)
    hit = [it for it in got["items"] if it["id"] == fid][0]
    plain = hit["score_no_decay"]
    assert plain > 0

    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    # Запись не использовалась → множитель 0.3, score после decay ниже порога.
    threshold = round(plain * 0.6, 6)
    body = {"q": "zetaquorum", "limit": 1, "budget": 400,
            "min_score": threshold, "max_chars": 500}
    res = client.post("/recall_hook", json=body)
    assert res.status_code == 200, res.text
    assert res.json()["n"] == 1 and "zetaquorum" in res.json()["context"]
    row = _row(fid)
    assert row["use_count"] == 0 and row["hits"] == 0  # хук usage не пишет
    # Контроль: в обычном /recall score уже с множителем 0.3.
    decayed = _recall(client, "zetaquorum", limit=5)
    hitd = [it for it in decayed["items"] if it["id"] == fid][0]
    assert hitd["score_no_decay"] == pytest.approx(plain, abs=1e-5)
    assert hitd["decay_multiplier"] == 0.3
    assert hitd["score"] < threshold


# --- множитель и защита -------------------------------------------------------

def test_decay_multiplier_formula_and_protection(client, monkeypatch):
    ref = datetime.datetime(2026, 12, 30, 12, 0, tzinfo=datetime.timezone.utc)

    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", False)
    assert anamnesis._usage_decay_multiplier({"use_count": 0}, ref) == 1.0

    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    monkeypatch.setattr(anamnesis, "DECAY_TAU_DAYS", 30.0)
    monkeypatch.setattr(anamnesis, "DECAY_FREQ_CAP", 10)
    fresh = ref.isoformat()
    old = (ref - datetime.timedelta(days=90)).isoformat()
    assert anamnesis._usage_decay_multiplier({}, ref) == 0.3
    assert anamnesis._usage_decay_multiplier(
        {"use_count": 5, "last_used_at": fresh}, ref) > 0.3
    # Защита: pinned и критические kind — нейтральный множитель.
    for protected in ({"pinned": 1, "use_count": 0},
                      {"kind": "constraint", "use_count": 0},
                      {"kind": "decision", "use_count": 0}):
        assert anamnesis._usage_decay_multiplier(protected, ref) == 1.0
    # Битый last_used_at при use_count>0 не наказывает запись.
    assert anamnesis._usage_decay_multiplier(
        {"use_count": 3, "last_used_at": "not-a-date"}, ref) == 1.0
    # Полная свежесть + насыщенная частота = верхняя граница 1.5.
    top = anamnesis._usage_decay_multiplier(
        {"use_count": 10, "last_used_at": fresh}, ref)
    assert top == pytest.approx(1.5, abs=1e-9)
    # Частота важна: при одинаковой свежести 10 обращений выше одного.
    one = anamnesis._usage_decay_multiplier(
        {"use_count": 1, "last_used_at": fresh}, ref)
    assert 0.3 < one < top
    # Свежесть важна: при одинаковой частоте свежее выше старого.
    old10 = anamnesis._usage_decay_multiplier(
        {"use_count": 10, "last_used_at": old}, ref)
    assert 0.3 < old10 < top
    # Диапазон всегда [0.3, 1.5].
    for uses in (0, 1, 5, 10, 100):
        for ts in ("", "bad", fresh, old):
            m = anamnesis._usage_decay_multiplier(
                {"use_count": uses, "last_used_at": ts}, ref)
            assert 0.3 <= m <= 1.5, (uses, ts, m)


def test_decay_pool_expands_beyond_baseline(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", False)
    assert anamnesis._decay_pool(5, 60) == 60
    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    # Реальное расширение: 60 → 120 (2×база), а не те же 60.
    assert anamnesis._decay_pool(5, 60) == 120
    assert anamnesis._decay_pool(40, 120) == 240
    # Минимум: top_k×3 и DECAY_POOL_MIN.
    assert anamnesis._decay_pool(20, 20) == 60
    assert anamnesis._decay_pool(2, 4) == 50


def test_decay_ranking_changes_order_only_when_enabled(client, monkeypatch):
    short = _remember(client, "zephyrmarker alpha", topic="test/rank")["id"]
    long_text = "zephyrmarker " + " ".join(f"наполнитель{i}" for i in range(120))
    long_id = _remember(client, long_text, topic="test/rank")["id"]
    # Сначала свежая частая длинная запись, короткая не использовалась.
    _set_usage(long_id, 10, _now_iso())
    _set_usage(short, 0, "")

    off = _recall(client, "zephyrmarker", limit=2)
    ids_off = [it["id"] for it in off["items"]]
    assert ids_off[0] == short and long_id in ids_off, ids_off
    assert all(it["score"] == it["score_no_decay"] for it in off["items"])
    assert all(it["decay_multiplier"] == 1.0 for it in off["items"])

    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    on = _recall(client, "zephyrmarker", limit=2)
    ids_on = [it["id"] for it in on["items"]]
    assert ids_on[0] == long_id, ids_on
    assert set(ids_on) == {short, long_id}
    by_id = {it["id"]: it for it in on["items"]}
    assert by_id[long_id]["decay_multiplier"] == pytest.approx(1.5, abs=1e-4)
    assert by_id[short]["decay_multiplier"] == 0.3
    for it in on["items"]:
        assert it["score"] == pytest.approx(
            it["score_no_decay"] * it["decay_multiplier"], abs=1e-4)
    assert on["decay"]["enabled"] is True
    assert on["decay"]["applied"] is True
    assert on["decay"]["affected_items"] == 2
    # Выключение флага возвращает прежний порядок и score без потери истории.
    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", False)
    off2 = _recall(client, "zephyrmarker", limit=2)
    assert [it["id"] for it in off2["items"]] == ids_off
    assert off2["items"][0]["score"] == off2["items"][0]["score_no_decay"]
    assert _row(long_id)["use_count"] == 10


def test_decay_protects_pinned_constraint_decision(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    items = {}
    for name, kind, extra in (
            ("pinned", "fact", {"pinned": True}),
            ("constraint", "constraint", {}),
            ("decision", "decision", {}),
            ("plain", "fact", {})):
        fid = _remember(client, f"Запись под охраной затухания: {name}, "
                                f"общий поисковый маркер constmarker и подробности.",
                        kind=kind, topic="test/protect", **extra)["id"]
        items[name] = fid
    got = _recall(client, "constmarker", limit=10)
    by_id = {it["id"]: it for it in got["items"]}
    for name in ("pinned", "constraint", "decision"):
        assert by_id[items[name]]["decay_multiplier"] == 1.0, name
    assert by_id[items["plain"]]["decay_multiplier"] == 0.3
    # Защищённые не выпадают из выдачи из-за множителя; все на месте.
    assert set(items.values()) <= set(by_id)


def test_decay_never_drops_unused_record(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    fid = _remember(client, "Запись без обращений остаётся в выдаче dropmarker.",
                    topic="test/keep")["id"]
    got = _recall(client, "dropmarker", limit=5)
    hit = [it for it in got["items"] if it["id"] == fid]
    assert hit, "decay не должен отбрасывать запись"
    assert hit[0]["decay_multiplier"] == 0.3
    assert hit[0]["score"] > 0


def test_decay_rescues_item_beyond_baseline_pool(client, monkeypatch):
    token = "квантовыймаркерпула"
    filler = " ".join(f"слово{i}" for i in range(120))
    # Целевая запись длинная и в обычный пул (60) не попадает.
    target = _remember(client, f"длинная запись {token} {filler}",
                       topic="test/pool")["id"]
    for i in range(70):
        # Токен дважды: так короткие записи обгоняют длинную цель и в SQLite
        # BM25, и в PostgreSQL BM25-переранжировании, поэтому без decay цель
        # остаётся за базовым пулом в обоих бэкендах.
        _remember(client, f"короткая запись {token} {token} номер{i}",
                  topic=f"test/pool{i}")
    _set_usage(target, 10, _now_iso())
    off = _recall(client, token, limit=5)
    ids_off = [it["id"] for it in off["items"]]
    assert target not in ids_off, "без decay длинный кандидат за пулом не виден"
    monkeypatch.setattr(anamnesis, "DECAY_ENABLED", True)
    on = _recall(client, token, limit=5)
    ids_on = [it["id"] for it in on["items"]]
    assert target in ids_on and ids_on[0] == target, ids_on
    # Расширенный пул — не бесконечный: обычные короткие записи тоже доступны.
    assert len(ids_on) == 5


# --- согласованность слияний и переносов -------------------------------------

def test_merge_duplicate_pair_sums_usage_and_keeps_latest_date(client):
    con = anamnesis._conn()
    now = anamnesis._now()
    try:
        ids = []
        for i, (hits, uses, used_at) in enumerate((
                (2, 3, "2026-12-01T00:00:00+00:00"),
                (5, 4, "2026-12-10T00:00:00+00:00"))):
            row = con.execute(
                "INSERT INTO facts(topic,kind,text,source,hits,use_count,last_used_at,"
                "source_path,created_at,updated_at,valid_from) "
                "VALUES('test/merge','fact',?,'manual',?,?,?,?,?,?,?) RETURNING id",
                ("дубль для слияния usage-записей", hits, uses, used_at,
                 f"dup-{i}.md", now, now, now)).fetchone()
            ids.append(int(row["id"]))
        con.commit()
        assert anamnesis._merge_duplicate_pair(con, ids[0], ids[1], now) is True
        con.commit()
        row = dict(con.execute(
            "SELECT hits, use_count, last_used_at FROM facts WHERE id=?",
            (ids[0],)).fetchone())
        assert row["hits"] == 7
        assert row["use_count"] == 7
        assert row["last_used_at"] == "2026-12-10T00:00:00+00:00"
        dropped = dict(con.execute(
            "SELECT invalid_at, superseded_by FROM facts WHERE id=?",
            (ids[1],)).fetchone())
        assert dropped["invalid_at"] is not None
        assert dropped["superseded_by"] == ids[0]
    finally:
        con.close()


def test_source_version_transfers_usage_to_new_chunk(client):
    path = "C:/decay/usage.md"
    body1 = {"hash": "decay-v1", "items": [{
        "text": "Первая версия файла для переноса счётчика обращений.",
        "topic": "skill/decay", "kind": "skill", "source": "skills-index",
        "source_path": path, "source_line": 1}]}
    r = client.post("/source/version", params={"path": path}, json=body1)
    assert r.status_code == 200, r.text
    con = anamnesis._conn()
    try:
        old = dict(con.execute(
            "SELECT id FROM facts WHERE source_path=? AND invalid_at IS NULL",
            (path,)).fetchone())
    finally:
        con.close()
    # Реальная выдача увеличивает usage старого чанка.
    got = _recall(client, "Первая версия файла переноса", track_hits="true", limit=10)
    assert any(it["id"] == old["id"] for it in got["items"])
    used = _row(old["id"])
    assert used["use_count"] == 1 and used["hits"] == 1 and used["last_used_at"]

    body2 = {"hash": "decay-v2", "items": [{
        "text": "Вторая версия файла для переноса счётчика обращений.",
        "topic": "skill/decay", "kind": "skill", "source": "skills-index",
        "source_path": path, "source_line": 1}]}
    r2 = client.post("/source/version", params={"path": path}, json=body2)
    assert r2.status_code == 200, r2.text
    con = anamnesis._conn()
    try:
        new = dict(con.execute(
            "SELECT id FROM facts WHERE source_path=? AND invalid_at IS NULL",
            (path,)).fetchone())
    finally:
        con.close()
    assert new["id"] != old["id"]
    moved = _row(new["id"])
    assert moved["hits"] == used["hits"]
    assert moved["use_count"] == used["use_count"]
    assert moved["last_used_at"] == used["last_used_at"]


# --- миграция SQLite ---------------------------------------------------------

@pytest.mark.skipif(anamnesis.BACKEND != "sqlite",
                    reason="SQLite schema migration only")
def test_sqlite_migrate_adds_usage_columns_without_backfill(client, mod):
    fid = _remember(client, "Старая запись до появления колонок usage.",
                    topic="test/migrate")["id"]
    con = mod._conn()
    try:
        con.execute("UPDATE facts SET hits=7 WHERE id=?", (fid,))
        con.execute("ALTER TABLE facts DROP COLUMN use_count")
        con.execute("ALTER TABLE facts DROP COLUMN last_used_at")
        con.commit()
        cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
        assert "use_count" not in cols and "last_used_at" not in cols

        mod._migrate(con)
        mod._migrate(con)  # идемпотентность
        cols = [dict(zip(("cid", "name", "type", "notnull", "dflt_value", "pk"), r))
                for r in con.execute("PRAGMA table_info(facts)")]
        by_name = {c["name"]: c for c in cols}
        assert by_name["use_count"]["type"].upper() == "INTEGER"
        assert by_name["use_count"]["notnull"] == 1
        assert by_name["use_count"]["dflt_value"] == "0"
        assert by_name["last_used_at"]["type"].upper() == "TEXT"
        assert by_name["last_used_at"]["notnull"] == 1
        assert by_name["last_used_at"]["dflt_value"] == "''"
        row = dict(con.execute(
            "SELECT hits, use_count, last_used_at FROM facts WHERE id=?",
            (fid,)).fetchone())
        assert row["hits"] == 7
        assert row["use_count"] == 0 and row["last_used_at"] == ""
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE facts SET use_count=-1 WHERE id=?", (fid,))
    finally:
        con.close()
