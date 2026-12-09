"""`/context` — это «всегда-включённый блок», и он не должен врать.

Инцидент из разбора репозитория: `/context` делал `SELECT * FROM facts` без
единого фильтра. В блок попадали погашенные утверждения (устаревшие решения),
протухшие по TTL записи и следы хода (`reasoning`/`tool`), которые `/recall`
сознательно не выдаёт. То есть «постоянный контекст» мог утверждать то, что
уже перестало быть правдой.

Тест держит поведение: по умолчанию только живое и содержательное; история и
следы — явными флагами.
"""
import contextd


def _remember(text, kind="fact", topic="test/ctx", **kw):
    import asyncio
    item = contextd.RememberIn(text=text, kind=kind, topic=topic, **kw)
    return asyncio.run(contextd._remember_one(item, strict=True))


OLD = "Порог дедупликации в поиске по основам слов решили держать на уровне 0.72"
NEW = "Порог дедупликации в поиске по основам слов решили держать на уровне 0.85"
TRACE = ("Агент подумал: надо бы проверить порт сервиса и потом уже идти дальше, "
         "потому что в прошлый раз мы на этом обожглись и потеряли время")


def _block(client, **params):
    r = client.get("/context", params=params)
    assert r.status_code == 200, r.text
    return r.json()["context"]


def test_superseded_is_hidden(client):
    first = _remember(OLD, kind="settings")
    second = _remember(NEW, kind="settings")
    assert first["id"] != second["id"], (first, second)
    block = _block(client)
    assert NEW in block, "живое утверждение должно быть в блоке"
    assert OLD not in block, "погашенное утверждение не должно выдаваться как живое"


def test_hidden_until_include_superseded(client):
    _remember(OLD, kind="settings")
    _remember(NEW, kind="settings")
    block = _block(client, include_superseded="true")
    assert OLD in block and NEW in block, "историю отдают только по явному флагу"


def test_expired_is_hidden(client):
    text = "Старый адрес сервера памяти 192.168.88.10 больше не используется нами"
    _remember(text, expires_at="2026-01-01T00:00:00+00:00")
    assert text not in _block(client)
    assert text in _block(client, include_expired="true")


def test_traces_are_hidden(client):
    _remember(TRACE, kind="reasoning")
    assert TRACE[:40] not in _block(client)
    assert TRACE[:40] in _block(client, traces="true")


def test_pinned_only_still_works(client):
    pinned = "Закреплённое правило: перед выкатом всегда делаем копию базы памяти"
    _remember(pinned, pinned=True)
    block = _block(client, pinned_only="true")
    assert pinned in block
