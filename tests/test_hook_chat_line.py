"""Хук не должен заново резать чат-чанк: ответ лежит в хвосте.

`/recall_hook` получает записи уже обрезанными `_recall_run` (чат — своим лимитом
`CHAT_MAX_CHARS`), но потом резал КАЖДУЮ строку до `per_line = max_chars // limit`
(900/4 = 225 символов). Это съедало ровно тот хвост, где лежит ответ: замер
10.12.2026 — hits 0.12 при per_line 225 против 0.64 без повторной обрезки
(`docs/research/chat-chunking.md`).

Тест держит поведение: длинный чат-чанк доходит до блока хука целиком, а
короткие/не-чат записи по-прежнему режутся своей строкой.
"""
import asyncio

import contextd

FILLER = "слово " * 100
NEEDLE = " 8444 "


def _remember(text, kind="chat", topic="chat/2026-12", tags="hook-sess m1"):
    item = contextd.RememberIn(text=text, kind=kind, topic=topic, tags=tags,
                               source="test")
    return asyncio.run(contextd._remember_one(item, strict=False))


def _hook(client, q="какой порт у nextcloud снаружи", **params):
    body = {"q": q, "limit": 4, "budget": 350, "max_chars": 900, **params}
    r = client.post("/recall_hook", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_hook_keeps_chat_tail(client):
    text = "U: какой порт у nextcloud снаружи, напомни" + FILLER + NEEDLE
    _remember(text)
    got = _hook(client)
    assert got["n"] >= 1, got
    assert "8444" in got["context"], "хвост чат-чанка должен быть в блоке хука"


def test_hook_still_crops_other_kinds(client):
    text = "Настройка: сопло nextcloud порт снаружи" + FILLER + NEEDLE
    _remember(text, kind="settings", topic="print/petg", tags="")
    got = _hook(client)
    assert got["n"] >= 1, got
    assert "8444" not in got["context"], "не-чат режется своей строкой, как раньше"


def test_hook_block_fits_max_chars(client):
    text = "U: какой порт у nextcloud снаружи, напомни" + FILLER + NEEDLE
    _remember(text)
    got = _hook(client, max_chars=600)
    assert len(got["context"]) <= 700, "блок хука не должен разъезжаться"
