"""Секреты не должны оседать в фактах, очереди и выдаче."""
import hashlib
import json

import anamnesis

SECRET = "ghp_" + "a" * 36


def test_remember_redacts_before_storing_and_hashes_masked(client):
    masked_src = f"deploy token [REDACTED] to prod"
    r = client.post("/remember", json={
        "text": f"deploy token {SECRET} to prod",
        "topic": "secrets", "kind": "fact"})
    assert r.status_code == 200, r.text
    fid = r.json()["id"]
    con = anamnesis._conn()
    try:
        fact = con.execute("SELECT text FROM facts WHERE id=?", (fid,)).fetchone()
        h = con.execute(
            "SELECT sha FROM fact_hash WHERE fact_id=?", (fid,)).fetchone()
    finally:
        con.close()
    assert SECRET not in fact["text"]
    assert fact["text"] == masked_src
    assert h and h["sha"] == hashlib.sha256(masked_src.encode()).hexdigest()


def test_remember_same_masked_text_deduplicates(client):
    other = "ghp_" + "b" * 36
    first = client.post("/remember", json={
        "text": f"api key {SECRET} configured", "topic": "dedup"})
    second = client.post("/remember", json={
        "text": f"api key {other} configured", "topic": "dedup"})
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert second.json()["action"] in ("sha-duplicate", "duplicate")


def test_remember_and_recall_do_not_return_secret(client):
    client.post("/remember", json={
        "text": f"production secret {SECRET} for deployment",
        "topic": "recall-secret", "pinned": True})
    r = client.get("/recall", params={
        "q": "production deployment", "limit": 5, "budget": 500})
    assert r.status_code == 200
    assert SECRET not in r.text
    assert "[REDACTED]" in r.text


def test_ingest_redacts_before_queueing_and_recomputes_sha(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "_claim", lambda n: [])
    r = client.post("/ingest", json={"items": [{
        "text": f"queued credential {SECRET}",
        "topic": "queue-secret", "sha": "client-supplied-sha"}]})
    assert r.status_code == 200, r.text
    con = anamnesis._conn()
    try:
        row = con.execute(
            "SELECT payload FROM ingest_queue ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        con.close()
    payload = json.loads(row["payload"])
    assert SECRET not in payload["text"]
    masked = payload["text"]
    assert payload["sha"] == hashlib.sha256(masked.encode()).hexdigest()
