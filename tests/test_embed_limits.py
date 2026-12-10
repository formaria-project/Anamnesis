"""Длинный текст: сервис сам делит вход под лимит эмбеддера.

Пункт 1.5 бэклога. bge-m3 принимает не больше 512 токенов: на длинном чанке
эмбеддер отвечает 500 `input is too large`, и запись остаётся без вектора.
Индексаторы режут текст сами, но внешний клиент (ручной `/remember`,
`/source/version` с длинным чанком, любой скрипт) — нет. Сервис должен делить
вход сам, усреднять векторы частей и считать это в метрике, а не молча терять
вектор.
"""
import asyncio

import httpx
import pytest

import contextd


def _unit(n: int, value: float = 1.0) -> list[float]:
    return [value] * n


def test_split_text_respects_limit():
    text = " ".join(["слово"] * 500)
    parts = contextd._split_text(text, limit=200)
    assert len(parts) > 1
    assert all(len(p) <= 200 for p in parts), [len(p) for p in parts]
    assert " ".join(parts).split() == text.split(), "ни одно слово не потеряно"


def test_embed_splits_too_large_input(monkeypatch):
    monkeypatch.setattr(contextd, "EMBED_URL", "http://embed.test/v1/embeddings")
    calls = []

    async def fake_raw(client, text):
        calls.append(len(text))
        if len(text) > contextd.EMBED_MAX_CHARS:
            request = httpx.Request("POST", "http://embed.test/v1/embeddings")
            response = httpx.Response(500, request=request,
                                      text="input is too large (612 tokens)")
            raise httpx.HTTPStatusError("too large", request=request, response=response)
        return _unit(4, 0.5)

    monkeypatch.setattr(contextd, "_embed_raw", fake_raw)
    monkeypatch.setitem(contextd._metrics, "embed_split", 0)
    long_text = " ".join(["очень длинный текст"] * 200)
    vec = asyncio.run(contextd._embed(long_text))
    assert vec is not None and len(vec) == 4
    assert len(calls) >= 2, calls
    assert contextd._metrics.get("embed_split", 0) >= 1


def test_embed_retries_by_parts_on_generic_failure(monkeypatch):
    """Не только «too large»: любой отказ на длинном тексте пробуем по частям."""
    monkeypatch.setattr(contextd, "EMBED_URL", "http://embed.test/v1/embeddings")
    calls = []

    async def fake_raw(client, text):
        calls.append(len(text))
        if len(text) > contextd.EMBED_MAX_CHARS:
            raise httpx.ReadTimeout("timed out", request=httpx.Request("POST", "http://e"))
        return _unit(3, 0.4)

    monkeypatch.setattr(contextd, "_embed_raw", fake_raw)
    monkeypatch.setitem(contextd._metrics, "embed_split", 0)
    long_text = " ".join(["слово"] * 400)
    vec = asyncio.run(contextd._embed(long_text))
    assert vec is not None and len(calls) >= 2
    assert contextd._metrics.get("embed_split", 0) >= 1


def test_embed_recursively_splits_dense_text(monkeypatch):
    """Плотный текст может не влезть и после первого деления: делим ещё раз."""
    monkeypatch.setattr(contextd, "EMBED_URL", "http://embed.test/v1/embeddings")
    sizes = []

    async def fake_raw(client, text):
        sizes.append(len(text))
        if len(text) > 300:
            raise httpx.HTTPStatusError(
                "too large", request=httpx.Request("POST", "http://e"),
                response=httpx.Response(500, request=httpx.Request("POST", "http://e"),
                                        text="input is too large"))
        return _unit(2, 1.0)

    monkeypatch.setattr(contextd, "_embed_raw", fake_raw)
    monkeypatch.setitem(contextd._metrics, "embed_split", 0)
    text = "x" * 900
    vec = asyncio.run(contextd._embed(text))
    assert vec is not None
    assert min(sizes) <= 300, sizes
    assert contextd._metrics.get("embed_split", 0) >= 1


def test_embed_keeps_single_call_for_short_input(monkeypatch):
    monkeypatch.setattr(contextd, "EMBED_URL", "http://embed.test/v1/embeddings")
    calls = []

    async def fake_raw(client, text):
        calls.append(text)
        return _unit(3, 2.0)

    monkeypatch.setattr(contextd, "_embed_raw", fake_raw)
    vec = asyncio.run(contextd._embed("короткий факт"))
    assert vec == _unit(3, 2.0)
    assert len(calls) == 1


def test_embed_many_falls_back_to_single(monkeypatch):
    monkeypatch.setattr(contextd, "EMBED_URL", "http://embed.test/v1/embeddings")
    seen = []

    async def broken_batch(texts):
        raise httpx.HTTPStatusError(
            "batch failed", request=httpx.Request("POST", "http://embed.test"),
            response=httpx.Response(500, request=httpx.Request("POST", "http://embed.test")))

    async def fake_single(text):
        seen.append(text)
        return _unit(2, 1.0)

    monkeypatch.setattr(contextd, "_embed_batch", broken_batch)
    monkeypatch.setattr(contextd, "_embed", fake_single)
    got = asyncio.run(contextd._embed_many(["первый", "второй"]))
    assert got == [_unit(2, 1.0), _unit(2, 1.0)]
    assert seen == ["первый", "второй"]


def test_mean_vec_is_normalised(monkeypatch):
    vec = contextd._mean_vec([_unit(2, 1.0), _unit(2, 3.0)])
    norm = sum(x * x for x in vec) ** 0.5
    assert abs(norm - 1.0) < 1e-6, vec
