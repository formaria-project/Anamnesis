"""as_of — дата наблюдения для TTL, а не только для valid_from/invalid_at.

Решение, действовавшее на прошлую дату, не должно исчезать из исторического
среза только потому, что срок истёк сегодня. Текущий запрос без as_of
продолжает скрывать протухшее.
"""


def _remember(client, text, **extra):
    body = {"text": text, "topic": "test/asof", "kind": "decision"}
    body.update(extra)
    r = client.post("/remember", json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _age_ttl(mod, fid):
    con = mod._conn()
    try:
        con.execute(
            "UPDATE facts SET valid_from=?, created_at=? WHERE id=?",
            ("2025-12-01T00:00:00+00:00", "2025-12-01T00:00:00+00:00", fid),
        )
        con.commit()
    finally:
        con.close()


def _ids(client, **params):
    base = {"q": "заявки очередь повторы", "limit": 5, "track_hits": "false",
            "fts_w": 1, "vec_w": 0, "ent_w": 0}
    base.update(params)
    r = client.get("/recall", params=base)
    assert r.status_code == 200, r.text
    return {i["id"] for i in r.json()["items"]}


def test_as_of_uses_snapshot_date_for_ttl(client, mod):
    fid = _remember(
        client,
        "Решение: заявки обрабатываются через очередь с повторами до трёх раз",
        expires_at="2026-01-02T00:00:00+00:00",
    )
    _age_ttl(mod, fid)

    assert fid not in _ids(client), "сейчас срок уже истёк — скрыто"
    assert fid in _ids(client, as_of="2026-01-01T00:00:00+00:00"), \
        "на дату среза решение ещё действовало"
    assert fid not in _ids(client, as_of="2026-01-02T00:00:00+00:00"), \
        "на границе expires_at запись уже не действует"
    assert fid in _ids(client, as_of="2026-01-01T00:00:00+00:00",
                       include_expired="true")


def test_as_of_still_hides_before_valid_from(client, mod):
    fid = _remember(client, "Решение: заявки обрабатываются через очередь с повторами до трёх раз")
    _age_ttl(mod, fid)
    assert fid not in _ids(client, as_of="2025-11-30T23:59:59+00:00")


def test_fact_without_expiry_is_unchanged_in_as_of(client, mod):
    fid = _remember(client, "Правило: заявки обрабатываются через очередь с повторами до трёх раз",
                    kind="fact", expires_at="")
    con = mod._conn()
    try:
        con.execute("UPDATE facts SET valid_from=? WHERE id=?",
                    ("2025-12-01T00:00:00+00:00", fid))
        con.commit()
    finally:
        con.close()
    assert fid in _ids(client, as_of="2026-01-01T00:00:00+00:00")
