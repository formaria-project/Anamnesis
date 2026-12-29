"""Консолидация на входе: решение по смыслу, а не по точному тексту.

Точный дедуп уже есть (sha, nkey, почти-дубль по основам). Не хватает решения
«это то же утверждение другими словами» и «это новая версия прежнего» по
векторам: у двух формулировок может не быть общих основ, но смысл тот же.
Пороги — env, действия логируются в consolidation_log, чтобы можно было
потом проверить, не съело ли что-то лишнее.
"""
import asyncio
import math

import anamnesis


def _vec(*main: float) -> list[float]:
    """Ненормированный вектор: схожесть считается косинусом, нормализуем сами."""
    vec = list(main) + [0.0] * (anamnesis.EMBED_DIM - len(main))
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _remember(text, kind="fact", topic="test/consolidate", **kw):
    item = anamnesis.RememberIn(text=text, kind=kind, topic=topic, **kw)
    return asyncio.run(anamnesis._remember_one(item, strict=False, embed=True))


def _live(kind=None):
    con = anamnesis._conn()
    try:
        sql = "SELECT id, text, invalid_at, duplicate_count FROM facts WHERE invalid_at IS NULL"
        params = []
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        return [dict(r) for r in con.execute(sql, params)]
    finally:
        con.close()


def _log():
    con = anamnesis._conn()
    try:
        return [dict(r) for r in con.execute(
            "SELECT action, fact_id, other_id, score FROM consolidation_log "
            "ORDER BY id")]
    finally:
        con.close()


def test_semantic_duplicate_merges(client, monkeypatch):
    """Две формулировки одного утверждения → одна живая запись, действие в лог."""
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    a = _vec(1.0, 0.0, 0.0)
    b = _vec(0.99, 0.01, 0.0)  # cos ≈ 0.9999
    answers = {"Порог поддержек 45 градусов для PLA": a,
               "Для PLA угол поддержек — 45 градусов": b}

    async def fake_embed(text):
        for key, vec in answers.items():
            if text.startswith(key[:12]):
                return vec
        return a

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    first = _remember("Порог поддержек 45 градусов для PLA")
    second = _remember("Для PLA угол поддержек — 45 градусов")
    assert second["action"] == "semantic-duplicate", second
    assert second["id"] == first["id"], (second, first)
    live = _live("fact")
    assert len([f for f in live if "45 градусов" in f["text"]]) == 1, live
    assert any(entry["action"] == "semantic-duplicate" for entry in _log()), _log()


def test_semantic_supersede_changes_value(client, monkeypatch):
    """Смысл тот же, но значение другое → новая версия, старая гаснет."""
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    a = _vec(1.0, 0.0, 0.0)
    b = _vec(0.97, 0.05, 0.0)
    answers = ["Порог поддержек 45 градусов", "Порог поддержек 50 градусов"]

    async def fake_embed(text):
        return a if "45" in text else b

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    first = _remember(answers[0], kind="settings")
    second = _remember(answers[1], kind="settings")
    assert second["action"] in ("semantic-supersede", "semantic-update"), second
    con = anamnesis._conn()
    try:
        old = con.execute("SELECT invalid_at, superseded_by FROM facts WHERE id=?",
                          (first["id"],)).fetchone()
        links = con.execute(
            "SELECT kind FROM fact_link WHERE src_id=? OR dst_id=?",
            (second["id"], second["id"])).fetchall()
    finally:
        con.close()
    assert old["invalid_at"], old
    assert old["superseded_by"] == second["id"], old
    assert any(row["kind"] == "supersedes" for row in links), links


def test_fact_update_with_number_does_not_supersede(client, monkeypatch):
    """У фактов «похоже, но число другое» — живые состояния, а не версия."""
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    a = _vec(1.0, 0.0, 0.0)
    b = _vec(0.98, 0.03, 0.0)

    async def fake_embed(text):
        return a if "450" in text else b

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    first = _remember("Блок питания PSU-450 в сборке example-host", kind="fact")
    second = _remember("Блок питания PSU-750 в сборке печати", kind="fact")
    assert second["action"] == "inserted", second
    assert first["id"] != second["id"], (first, second)
    con = anamnesis._conn()
    try:
        invalidated = con.execute(
            "SELECT count(*) c FROM facts WHERE id=? AND invalid_at IS NOT NULL",
            (first["id"],)).fetchone()["c"]
    finally:
        con.close()
    assert invalidated == 0, "факт не должен гаситься как устаревшая версия"


def test_consolidation_endpoint_lists_log(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_vec_ready", True)
    a = _vec(1.0, 0.0, 0.0)

    async def fake_embed(text):
        return a

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    _remember("Настройка ретраев SSH: три попытки", kind="settings")
    _remember("Ретраи SSH — три попытки", kind="settings")
    r = client.get("/consolidation", params={"limit": 10})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] >= 1, body
