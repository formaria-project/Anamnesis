"""Лимит обрезки для истории чата — свой, не общий.

Замер 09.12.2026 на 50 реальных вопросах (`docs/research/chat-chunking.md`):
при общем лимите 250 символов hits@5 = 0.20, при 900 для `chat` — 0.64, при
той же латентности. Причина: ответ лежит в середине/хвосте чанка истории,
а обрезка оставляла только первые строки.

Свойства, которые держим тестом: чат-чанк доходит целиком (в пределах своего
лимита), остальные классы режутся общим `max_chars`, ноль отключает льготу.
"""
import asyncio

import contextd

FILLER = "слово " * 100          # ~600 символов
NEEDLE = " 8444 "                # ответ в хвосте, далеко за 250 символами


def _remember(text, kind="chat", topic="chat/2026-12", tags="test-sess m1"):
    item = contextd.RememberIn(text=text, kind=kind, topic=topic, tags=tags,
                               source="test")
    return asyncio.run(contextd._remember_one(item, strict=False))


def _items(client, **params):
    r = client.get("/recall", params={"q": "порт nextcloud снаружи",
                                     "limit": 3, "track_hits": "false", **params})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_chat_tail_is_delivered(client):
    text = "U: какой порт у nextcloud снаружи, напомни" + FILLER + NEEDLE
    _remember(text)
    items = _items(client)
    assert items, "чат-чанк должен находиться"
    body = " ".join(i["text"] for i in items)
    assert "8444" in body, "хвост чат-чанка должен доходить до модели"


def test_other_kinds_still_cropped(client):
    text = "Настройка: сопло nextcloud порт снаружи" + FILLER + NEEDLE
    _remember(text, kind="settings", topic="print/petg", tags="")
    items = [i for i in _items(client) if i["kind"] != "chat"]
    assert items, "запись должна находиться"
    assert "8444" not in items[0]["text"], "не-чат режется общим лимитом"
    assert items[0]["cropped"] is True


def test_zero_disables_chat_allowance(client):
    text = "U: какой порт у nextcloud снаружи, напомни" + FILLER + NEEDLE
    _remember(text)
    items = [i for i in _items(client, chat_max_chars=0) if i["kind"] == "chat"]
    assert items
    assert "8444" not in items[0]["text"], "с нулём чат режется как всё"
