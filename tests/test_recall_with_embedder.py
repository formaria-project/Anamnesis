"""/recall при включённом эмбеддере: тесты без EMBED_URL этот путь не видели.

Живой прогон поймал NameError: в ответе `/recall` осталась ссылка на удалённую
переменную Qdrant, и она вычислялась только когда `EMBED_URL` задан (в тестах он
пуст, поэтому короткое замыкание скрывало ошибку). Такой тест должен был быть
ещё при выпиливании Qdrant: векторный путь надо проверять с эмбеддером.
"""
import asyncio

import contextd


def test_recall_with_embedder_returns_200(client, monkeypatch):
    monkeypatch.setattr(contextd, "EMBED_URL", "http://embed.test/v1/embeddings")
    monkeypatch.setattr(contextd, "_vec_ready", True)

    async def fake_embed(text):
        return [0.01] * contextd.EMBED_DIM

    monkeypatch.setattr(contextd, "_embed", fake_embed)
    item = contextd.RememberIn(text="Факт для проверки векторного пути запроса",
                               kind="fact", topic="test/vectors")
    asyncio.run(contextd._remember_one(item, strict=True, embed=False))

    r = client.get("/recall", params={"q": "факт векторного пути", "limit": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["vectors"] is True, body
    assert "items" in body
