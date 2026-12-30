"""Лимиты размера текста и пачки на входе API фактов."""
import asyncio

import pytest
from fastapi import HTTPException

import anamnesis


def test_remember_text_over_limit_is_422(client):
    r = client.post("/remember", json={"text": "x" * (anamnesis.MAX_TEXT_CHARS + 1)})
    assert r.status_code == 422
    assert "20000" in r.text or str(anamnesis.MAX_TEXT_CHARS) in r.text


def test_internal_remember_rejects_over_limit_with_413():
    item = anamnesis.RememberIn.model_construct(
        text="x" * (anamnesis.MAX_TEXT_CHARS + 1),
        topic="general", kind="fact", tags="", source="manual",
        pinned=False, priority=None, embed=False, ttl_days=None,
        expires_at="", review_after="", source_path="", source_line=0,
        episode_id="", source_hash="")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(anamnesis._remember_one(item, strict=False))
    assert exc.value.status_code == 413
    assert str(anamnesis.MAX_TEXT_CHARS) in exc.value.detail


def test_remember_bulk_item_limit_is_422(client):
    items = [{"text": "x"}] * (anamnesis.MAX_BATCH_ITEMS + 1)
    r = client.post("/remember_bulk", json={"items": items})
    assert r.status_code == 422


def test_ingest_item_limit_is_422(client):
    items = [{"text": "x"}] * (anamnesis.MAX_BATCH_ITEMS + 1)
    r = client.post("/ingest", json={"items": items})
    assert r.status_code == 422


def test_ingest_item_text_limit_is_422(client):
    r = client.post("/ingest", json={
        "items": [{"text": "x" * (anamnesis.MAX_TEXT_CHARS + 1)}]})
    assert r.status_code == 422
