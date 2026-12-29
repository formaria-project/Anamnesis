"""/recall при включённом эмбеддере: тесты без EMBED_URL этот путь не видели.

Живой прогон поймал NameError: в ответе `/recall` осталась ссылка на удалённую
переменную Qdrant, и она вычислялась только когда `EMBED_URL` задан (в тестах он
пуст, поэтому короткое замыкание скрывало ошибку). Такой тест должен был быть
ещё при выпиливании Qdrant: векторный путь надо проверять с эмбеддером.
"""
import asyncio

import anamnesis


def test_recall_with_embedder_returns_200(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "EMBED_URL", "http://embed.test/v1/embeddings")
    monkeypatch.setattr(anamnesis, "_vec_ready", True)

    async def fake_embed(text):
        return [0.01] * anamnesis.EMBED_DIM

    monkeypatch.setattr(anamnesis, "_embed", fake_embed)
    item = anamnesis.RememberIn(text="Факт для проверки векторного пути запроса",
                               kind="fact", topic="test/vectors")
    asyncio.run(anamnesis._remember_one(item, strict=True, embed=False))

    r = client.get("/recall", params={"q": "факт векторного пути", "limit": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["vectors"] is True, body
    assert "items" in body
