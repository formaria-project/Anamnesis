"""LLM-консолидация: валидация решений, очередь/retry, Dream и аудит.

Сеть не используется: _llm_chat подменяется предсказуемым клиентом, который
возвращает уже разобранный JSON-объект. Проверяем именно то, что код не
доверяет модели: id, confidence, операции и запрет физического удаления.
"""
import asyncio

import anamnesis
from llm_consolidator import LLMError


class FakeLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def chat_json(self, messages, max_tokens=1200):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        if not self.responses:
            raise AssertionError("неожиданный лишний вызов LLM")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _enable(monkeypatch, *responses):
    fake = FakeLLM(*responses)
    monkeypatch.setattr(anamnesis, "LLM_ENABLED", True)
    monkeypatch.setattr(anamnesis, "LLM_AUTO", False)
    monkeypatch.setattr(anamnesis, "_llm_chat", lambda: fake)
    return fake


def _remember(text, topic, kind="fact"):
    item = anamnesis.RememberIn(text=text, topic=topic, kind=kind, embed=False)
    return asyncio.run(anamnesis._remember_one(item, strict=False, embed=False))


def test_llm_update_supersedes_only_a_live_candidate(client, monkeypatch):
    old = _remember("Сервис Nova UpdateCheck работает на порту 8080", "llm/update")
    new = _remember("Сервис Nova UpdateCheck работает на порту 9090", "llm/update")
    assert old["action"] == "inserted" and new["action"] == "inserted"
    fake = _enable(monkeypatch, {
        "operation": "UPDATE", "target_ids": [old["id"]], "keep_ids": [],
        "confidence": 0.95, "reason": "новая версия порта",
        "relations": [{"target_id": old["id"], "kind": "supersedes",
                       "confidence": 0.9, "note": "порт изменился"}]})
    r = client.post("/llm/consolidate", params={"fact_id": new["id"]})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["applied"] is True and res["effective_operation"] == "UPDATE", res
    assert res["target_ids"] == [old["id"]] and len(fake.calls) == 1
    con = anamnesis._conn()
    try:
        a = con.execute("SELECT * FROM facts WHERE id=?", (old["id"],)).fetchone()
        b = con.execute("SELECT * FROM facts WHERE id=?", (new["id"],)).fetchone()
        link = con.execute(
            "SELECT * FROM fact_link WHERE src_id=? AND dst_id=? AND kind='supersedes' "
            "AND invalid_at IS NULL", (new["id"], old["id"])).fetchone()
        job = con.execute("SELECT * FROM llm_job WHERE id=?", (res["job_id"],)).fetchone()
        assert a["text"] in con.execute("SELECT text FROM facts WHERE id=?",
                                        (old["id"],)).fetchone()["text"]
    finally:
        con.close()
    assert a["invalid_at"] and a["superseded_by"] == new["id"]
    assert b["invalid_at"] is None and b["revision_count"] >= 1
    assert link is not None
    assert job["state"] == "done"
    assert any(row["action"] == "llm-update" for row in
               client.get("/consolidation", params={"action": "llm-update"}).json()["items"])
    jobs = client.get("/llm/jobs").json()["items"]
    assert jobs[0]["id"] == res["job_id"] and jobs[0]["result"]["operation"] == "UPDATE"


def test_llm_add_can_create_typed_contradiction_and_conflict(client, monkeypatch):
    old = _remember("Сервис NovaDeploy использует порт развёртывания 8100", "llm/add")
    new = _remember("Сервис NovaDeploy использует порт развёртывания 8200", "llm/add")
    assert old["action"] == "inserted" and new["action"] == "inserted"
    _enable(monkeypatch, {
        "operation": "ADD", "target_ids": [], "keep_ids": [], "confidence": 0.93,
        "reason": "новое наблюдение",
        "relations": [{"target_id": old["id"], "kind": "contradicts",
                       "confidence": 0.88, "note": "разные порты одного сервиса"}]})
    res = client.post("/llm/consolidate", params={"fact_id": new["id"]}).json()
    assert res["applied"] is True and res["effective_operation"] == "ADD", res
    assert len(res["relations"]) == 1
    con = anamnesis._conn()
    try:
        assert con.execute("SELECT invalid_at FROM facts WHERE id=?",
                           (old["id"],)).fetchone()["invalid_at"] is None
        assert con.execute("SELECT invalid_at FROM facts WHERE id=?",
                           (new["id"],)).fetchone()["invalid_at"] is None
        link = con.execute(
            "SELECT * FROM fact_link WHERE kind='contradicts' AND src_id=? AND dst_id=?",
            (new["id"], old["id"])).fetchone()
        card = con.execute("SELECT * FROM fact_conflict WHERE fact_a=? AND fact_b=?",
                           (min(old["id"], new["id"]), max(old["id"], new["id"]))).fetchone()
    finally:
        con.close()
    assert link is not None and card is not None and card["source"] == "llm"
    assert card["status"] == "open"
    cards = client.get("/conflicts").json()["items"]
    assert any({i["a"]["id"], i["b"]["id"]} == {old["id"], new["id"]} for i in cards)


def test_llm_delete_soft_invalidates_new_fact(client, monkeypatch):
    old = _remember("Аккаунт formaria-project является владельцем репозитория Anamnesis",
                    "llm/delete")
    new = _remember("Репозиторий Anamnesis принадлежит организации formaria-project",
                    "llm/delete")
    assert old["action"] == "inserted" and new["action"] == "inserted"
    _enable(monkeypatch, {
        "operation": "DELETE", "target_ids": [], "keep_ids": [old["id"]],
        "confidence": 0.9, "reason": "дубликат существующего знания", "relations": []})
    res = client.post("/llm/consolidate", params={"fact_id": new["id"]}).json()
    assert res["applied"] is True and res["effective_operation"] == "DELETE", res
    con = anamnesis._conn()
    try:
        lost = con.execute("SELECT invalid_at,superseded_by FROM facts WHERE id=?",
                           (new["id"],)).fetchone()
        keep = con.execute("SELECT invalid_at FROM facts WHERE id=?",
                           (old["id"],)).fetchone()
        link = con.execute(
            "SELECT kind FROM fact_link WHERE src_id=? AND dst_id=? AND kind='duplicate_of'",
            (new["id"], old["id"])).fetchone()
        assert con.execute("SELECT count(*) c FROM facts WHERE id=?",
                           (new["id"],)).fetchone()["c"] == 1
    finally:
        con.close()
    assert lost["invalid_at"] and lost["superseded_by"] == old["id"]
    assert keep["invalid_at"] is None and link is not None
    assert any(row["action"] == "llm-delete" for row in
               client.get("/consolidation", params={"action": "llm-delete"}).json()["items"])


def test_llm_rejects_foreign_ids_and_low_confidence(client, monkeypatch):
    old = _remember("Сервис Orion Guard проверяет подписи пакетов ключом Ed25519",
                    "llm/guard")
    new = _remember("Сервис Orion Guard подписывает пакеты ключом Ed25519 в CI",
                    "llm/guard")
    assert old["action"] == "inserted" and new["action"] == "inserted"
    fake = _enable(monkeypatch,
        {"operation": "UPDATE", "target_ids": [999999], "keep_ids": [],
         "confidence": 0.99, "reason": "выдуманная цель", "relations": []},
        {"operation": "UPDATE", "target_ids": [old["id"]], "keep_ids": [],
         "confidence": 0.2, "reason": "слишком неуверенно", "relations": []})
    first = client.post("/llm/consolidate", params={"fact_id": new["id"]}).json()
    assert first["applied"] is False and first["effective_operation"] == "NOOP"
    assert first["status"] == "rejected" and first["target_ids"] == []
    second = client.post("/llm/consolidate", params={"fact_id": new["id"]}).json()
    assert second["applied"] is False and second["downgraded"] is True
    assert second["effective_operation"] == "NOOP" and len(fake.calls) == 2
    con = anamnesis._conn()
    try:
        for fid in (old["id"], new["id"]):
            assert con.execute("SELECT invalid_at FROM facts WHERE id=?",
                               (fid,)).fetchone()["invalid_at"] is None
        assert con.execute(
            "SELECT count(*) c FROM fact_link WHERE kind='supersedes' AND "
            "src_id=? AND dst_id=?", (new["id"], old["id"])).fetchone()["c"] == 0
    finally:
        con.close()


def test_llm_dry_run_returns_plan_without_changes_or_job(client, monkeypatch):
    old = _remember("Сервис Vega Portal держит сессии в Redis кластере", "llm/dry")
    new = _remember("Сервис Vega Portal держит сессии в Redis кластере версии 7",
                    "llm/dry")
    assert old["action"] == "inserted" and new["action"] == "inserted"
    _enable(monkeypatch, {
        "operation": "UPDATE", "target_ids": [old["id"]], "keep_ids": [],
        "confidence": 0.97, "reason": "уточнение версии", "relations": []})
    res = client.post("/llm/consolidate", params={
        "fact_id": new["id"], "dry_run": "true"}).json()
    assert res["dry_run"] is True and res["planned"] is True
    assert res["applied"] is False and res["effective_operation"] == "UPDATE"
    con = anamnesis._conn()
    try:
        assert con.execute("SELECT invalid_at FROM facts WHERE id=?",
                           (old["id"],)).fetchone()["invalid_at"] is None
        assert con.execute("SELECT count(*) c FROM llm_job").fetchone()["c"] == 0
        assert con.execute("SELECT count(*) c FROM fact_link WHERE kind='supersedes' "
                           "AND src_id=? AND dst_id=?", (new["id"], old["id"])).fetchone()["c"] == 0
    finally:
        con.close()


def test_dream_synthesizes_insight_with_evidence_links_and_conflict(client, monkeypatch):
    one = _remember("Сервис Meridian DreamNova пишет журнал в PostgreSQL 16",
                    "llm/dream")
    two = _remember("PostgreSQL 16 для Meridian DreamNova хранит журнал в сжатом виде",
                    "llm/dream")
    assert one["action"] == "inserted" and two["action"] == "inserted"
    insight_text = ("Сервис Meridian DreamNova использует PostgreSQL 16 и хранит журнал "
                    "в сжатом виде, что снижает объём хранения")
    _enable(monkeypatch, {
        "insights": [{"text": insight_text, "kind": "pattern", "tags": "dream storage",
                      "confidence": 0.91, "evidence_ids": [one["id"], two["id"]],
                      "reason": "вывод из двух фактов"}],
        "relations": [{"src_id": one["id"], "dst_id": two["id"], "kind": "related",
                       "confidence": 0.82, "note": "общий контур хранения"}],
        "conflicts": [{"a_id": one["id"], "b_id": two["id"], "confidence": 0.86,
                       "reason": "разные детали сжатия требуют проверки"}]})
    r = client.post("/llm/dream")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["applied"] is True and len(res["insights"]) == 1, res
    made = res["insights"][0]
    assert made["fact_id"] and made["action"] in {"inserted", "updated"}
    assert res["relations"] and res["conflicts"]
    con = anamnesis._conn()
    try:
        newf = con.execute("SELECT * FROM facts WHERE id=?", (made["fact_id"],)).fetchone()
        assert newf["source"] == "llm-dream" and newf["kind"] == "pattern"
        assert newf["topic"] == "llm/dream" and newf["invalid_at"] is None
        links = [dict(x) for x in con.execute(
            "SELECT * FROM fact_link WHERE src_id=? AND kind='derived_from' "
            "AND invalid_at IS NULL", (made["fact_id"],))]
        assert {x["dst_id"] for x in links} == {one["id"], two["id"]}
        for fid in (one["id"], two["id"]):
            assert con.execute("SELECT invalid_at FROM facts WHERE id=?",
                               (fid,)).fetchone()["invalid_at"] is None
        job = con.execute("SELECT * FROM llm_job WHERE id=?", (res["job_id"],)).fetchone()
        assert job["state"] == "done" and job["kind"] == "dream"
        assert con.execute("SELECT value FROM meta WHERE key='llm_dream_topic_cursor'"
                           ).fetchone()["value"] == "llm/dream"
    finally:
        con.close()
    cards = client.get("/conflicts").json()["items"]
    assert any({i["a"]["id"], i["b"]["id"]} == {one["id"], two["id"]} for i in cards)


def test_dream_rejects_hallucinated_evidence_and_ids(client, monkeypatch):
    one = _remember("Сервис Meridian DreamReject пишет журнал в PostgreSQL 16",
                    "llm/dreamreject")
    two = _remember("PostgreSQL 16 для Meridian DreamReject хранит журнал в сжатом виде",
                    "llm/dreamreject")
    assert one["action"] == "inserted" and two["action"] == "inserted"
    _enable(monkeypatch, {
        "insights": [{"text": "Вывод, которого нет в свидетельствах, но текст достаточно длинный",
                      "kind": "pattern", "confidence": 0.99,
                      "evidence_ids": [one["id"], 987654], "reason": "выдумка"}],
        "relations": [{"src_id": one["id"], "dst_id": 987654, "kind": "supports",
                       "confidence": 0.99, "note": "нет такого id"}],
        "conflicts": [{"a_id": 987654, "b_id": two["id"], "confidence": 0.99,
                       "reason": "нет такого id"}]})
    res = client.post("/llm/dream").json()
    assert res["applied"] is True and res["insights"] == []
    assert res["relations"] == [] and res["conflicts"] == []
    con = anamnesis._conn()
    try:
        assert con.execute("SELECT count(*) c FROM facts").fetchone()["c"] == 2
        assert con.execute("SELECT count(*) c FROM fact_link").fetchone()["c"] == 0
        assert con.execute("SELECT count(*) c FROM fact_conflict").fetchone()["c"] == 0
    finally:
        con.close()


def test_auto_enqueue_and_retry_backoff(client, monkeypatch):
    old = _remember("Сервис Nova LLMRetry использует PostgreSQL для очереди",
                    "llm/retry")
    assert old["action"] == "inserted"
    fake = _enable(monkeypatch, LLMError("временный сбой"))
    monkeypatch.setattr(anamnesis, "LLM_AUTO", True)
    # _remember_one не ставит задачу сам (её зовут внутренние пути), а /remember —
    # ставит: так авто-консолидация не рекурсирует на вставках самого LLM.
    r = client.post("/remember", json={
        "text": "Сервис Nova LLMRetry хранит очередь задач в PostgreSQL",
        "topic": "llm/retry", "kind": "fact", "embed": False})
    assert r.status_code == 200 and r.json()["action"] == "inserted", r.text
    con = anamnesis._conn()
    try:
        job = con.execute("SELECT * FROM llm_job WHERE kind='consolidate'").fetchone()
        assert job is not None and job["state"] == "new" and job["fact_id"] == r.json()["id"]
        jid = int(job["id"])
    finally:
        con.close()
    claimed = anamnesis._llm_claim_job()
    assert claimed["id"] == jid and claimed["tries"] == 1

    async def run_job(job):
        try:
            await anamnesis._llm_execute_job(job)
            return None
        except Exception as exc:
            return str(exc)

    err = asyncio.run(run_job(claimed))
    assert err and "временный сбой" in err
    anamnesis._llm_finish_job(jid, None, err, True)
    con = anamnesis._conn()
    try:
        retry = con.execute("SELECT * FROM llm_job WHERE id=?", (jid,)).fetchone()
        assert retry["state"] == "new" and retry["tries"] == 1 and retry["next_try_at"]
        assert retry["finished_at"] is None
        assert anamnesis._llm_claim_job() is None, "backoff должен отложить повтор"
        con.execute("UPDATE llm_job SET next_try_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                    (jid,))
        con.commit()
    finally:
        con.close()
    fake.responses.append({"operation": "ADD", "target_ids": [], "keep_ids": [],
                           "confidence": 0.9, "reason": "новая запись", "relations": []})
    claimed2 = anamnesis._llm_claim_job()
    assert claimed2["id"] == jid and claimed2["tries"] == 2
    result = asyncio.run(anamnesis._llm_execute_job(claimed2))
    assert result["applied"] is True and result["effective_operation"] == "ADD"
    anamnesis._llm_finish_job(jid, result, "", True)
    con = anamnesis._conn()
    try:
        done = con.execute("SELECT * FROM llm_job WHERE id=?", (jid,)).fetchone()
        assert done["state"] == "done" and done["err"] == "" and done["finished_at"]
    finally:
        con.close()


def test_disabled_llm_returns_503_and_status_hides_secret(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "LLM_ENABLED", False)
    monkeypatch.setattr(anamnesis, "LLM_API_KEY", "unit-secret-should-not-leak")
    status = client.get("/llm/status")
    assert status.status_code == 200
    assert status.json()["enabled"] is False
    assert "unit-secret-should-not-leak" not in status.text
    assert client.post("/llm/consolidate", params={"fact_id": 1}).status_code == 503
    assert client.post("/llm/dream").status_code == 503
