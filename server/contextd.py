#!/usr/bin/env python3
"""Anamnesis - local memory service for limited-context LLMs.

Module name ``contextd`` and environment prefix ``CONTEXTD_`` are kept for
backward compatibility. Production storage is PostgreSQL + pgvector; SQLite
with FTS5 + sqlite-vec remains the self-contained fallback mode.
"""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import sys
import time
import threading
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("CONTEXTD_DB", "/srv/contextd/context.db")
BACKEND = os.environ.get("CONTEXTD_BACKEND", "sqlite").strip().lower() or "sqlite"
PG_DSN = os.environ.get("CONTEXTD_PG_DSN", "").strip()
if BACKEND not in ("sqlite", "postgres"):
    raise RuntimeError(f"contextd: неизвестный CONTEXTD_BACKEND={BACKEND!r}")
if BACKEND == "postgres":
    import psycopg
    from pg_store import (PgConnection, init_pg, rebuild_pg_search,  # noqa: F401
                          pg_vec_literal, pg_tsquery, PG_TEXT_CONFIG)
    DB_ERRORS = (sqlite3.Error, psycopg.Error)
else:
    DB_ERRORS = sqlite3.Error
TOKEN = os.environ.get("CONTEXTD_TOKEN", "").strip()
EMBED_URL = os.environ.get("CONTEXTD_EMBED_URL", "").strip()
EMBED_MODEL = os.environ.get("CONTEXTD_EMBED_MODEL", "bge-m3")
EMBED_DIM = int(os.environ.get("CONTEXTD_EMBED_DIM", "1024"))
DEFAULT_BUDGET = int(os.environ.get("CONTEXTD_BUDGET", "800"))

# Моделью, которой считаны векторы, нельзя управлять «на глаз»: у bge-m3 и
# другой модели пространства несовместимы. Что записано в базе, а что в env —
# сверяется на старте (`_sync_embed_meta`), и расхождение блокирует
# инкрементальный `/reindex`, пока векторы не пересчитаны (`force=true`).
EMBED_MODEL_STORED = ""
EMBED_DIM_STORED = 0
EMBED_MISMATCH = False

# Следы хода (поток мыслей, вывод инструментов) — не факты: длинные простыни
# вытесняют из /recall настоящие записи, поэтому в обычную выдачу они не идут.
TRACE_KINDS = {"reasoning", "tool", "trace"}
TRACES_IN_RECALL = os.environ.get("CONTEXTD_TRACES_IN_RECALL", "0") == "1"

_lock = threading.Lock()
_wake = None
_vec_ready = False
_vec_error = ""
_metrics: dict[str, int] = {}


def _bump(name: str, n: int = 1) -> None:
    """Счётчик тихих отказов: пропущенный вектор, упавший эмбеддинг, рерэнк.

    Без него «векторный поиск не работает» не отличить от «векторов нет»:
    обе ситуации выглядели как пустая выдача.
    """
    _metrics[name] = _metrics.get(name, 0) + n

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts(
  id INTEGER PRIMARY KEY,
  topic TEXT NOT NULL DEFAULT 'general',
  kind TEXT NOT NULL DEFAULT 'fact',
  text TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'manual',
  pinned INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 50,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  hits INTEGER NOT NULL DEFAULT 0,
  valid_from TEXT NOT NULL DEFAULT '',
  invalid_at TEXT,
  superseded_by INTEGER,
  expires_at TEXT,
  review_after TEXT,
  -- Последнее подтверждение актуальности: review_after = verified_at + срок
  -- по типу записи. Просроченная запись не удаляется — помечается stale.
  verified_at TEXT NOT NULL DEFAULT '',
  duplicate_count INTEGER NOT NULL DEFAULT 0,
  revision_count INTEGER NOT NULL DEFAULT 0,
  ent_at TEXT,
  -- Провенанс до чанка. source говорит «кто прислал» (skills-index, chat),
  -- а эти три — откуда буквально: файл, строка начала чанка и эпизод
  -- (сессия, документ), чтобы из выдачи можно было открыть источник, а не
  -- поверить на слово. Пустые значения = источник не записан.
  source_path TEXT NOT NULL DEFAULT '',
  source_line INTEGER NOT NULL DEFAULT 0,
  episode_id TEXT NOT NULL DEFAULT '',
  -- Хеш версии источника: правка файла приносит новый, старые чанки гаснут,
  -- а не удаляются. Пусто — версия источника неизвестна (ручная запись, чат).
  source_hash TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_facts
  ON facts(topic, kind, text, source_path);
CREATE INDEX IF NOT EXISTS ix_facts_topic ON facts(topic);
CREATE TABLE IF NOT EXISTS fact_keys(
  fact_id INTEGER PRIMARY KEY,
  nkey TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_fact_keys ON fact_keys(nkey);
-- Связь факт → сущность: одна строка на (факт, ключ). Ключ нормализован
-- (_enorm: NFKC + casefold), потому что «AD5X», «ad5x» и «ＰＦ４５０» —
-- одна и та же модель, а unicode61 в FTS делит по дефису и точкам и
-- «PF450» в запросе не находит «PF-450» в тексте.
CREATE TABLE IF NOT EXISTS fact_entity(
  fact_id INTEGER NOT NULL,
  entity  TEXT NOT NULL,
  etype   TEXT NOT NULL DEFAULT '',
  weight  REAL NOT NULL DEFAULT 1.0,
  PRIMARY KEY (fact_id, entity)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_fact_entity ON fact_entity(entity);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
  text, topic, tags,
  content='facts', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2"
);
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, text, topic, tags) VALUES (new.id, new.text, new.topic, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, text, topic, tags) VALUES ('delete', old.id, old.text, old.topic, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE OF text, topic, tags ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, text, topic, tags) VALUES ('delete', old.id, old.text, old.topic, old.tags);
  INSERT INTO facts_fts(rowid, text, topic, tags) VALUES (new.id, new.text, new.topic, new.tags);
END;
CREATE TABLE IF NOT EXISTS ingest_queue(
  id INTEGER PRIMARY KEY,
  payload TEXT NOT NULL,
  prio INTEGER NOT NULL DEFAULT 50,
  state TEXT NOT NULL DEFAULT 'new',
  tries INTEGER NOT NULL DEFAULT 0,
  err TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_iq_state ON ingest_queue(state, prio DESC, id);
CREATE TABLE IF NOT EXISTS fact_hash(
  sha TEXT PRIMARY KEY,
  fact_id INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
-- Служебные метаданные базы: какой моделью считаны векторы, схема, версия.
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- Реестр версий файлов-источников: одна строка на опубликованную версию.
-- Живые чанки версии лежат в facts по (source_path, source_hash); строка здесь
-- отвечает «когда», «какая предыдущая» и «что с ней стало». Без реестра историю
-- приходилось бы восстанавливать по датам чанков — а они не говорят, была ли
-- версия откатом и с какой версией её сравнивать.
CREATE TABLE IF NOT EXISTS source_version(
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL,
  hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  n_chunks INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'live',
  prev_id INTEGER,
  note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_source_version_path ON source_version(path, created_at);
-- Состав версии: какие чанки в неё входили. Без него нельзя ни диффить, ни
-- откатывать: неизменившийся чанк переезжает в новую версию и его
-- source_hash меняется, так что «версия по хешу» теряет общие куски.
CREATE TABLE IF NOT EXISTS version_chunk(
  version_id INTEGER NOT NULL,
  fact_id INTEGER NOT NULL,
  PRIMARY KEY (version_id, fact_id)
);
CREATE INDEX IF NOT EXISTS ix_version_chunk_fact ON version_chunk(fact_id);
-- Журнал решений консолидации: почему запись слилась/погасла. Без него
-- «память сама себя убрала» невозможно ни проверить, ни отладить.
CREATE TABLE IF NOT EXISTS consolidation_log(
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  action TEXT NOT NULL,
  fact_id INTEGER,
  other_id INTEGER,
  score REAL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_consolidation_created ON consolidation_log(created_at);
-- Типизированные связи между фактами: через что связано и что противоречит.
CREATE TABLE IF NOT EXISTS fact_link(
  id INTEGER PRIMARY KEY,
  src_id INTEGER NOT NULL,
  dst_id INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT 'related',
  confidence REAL NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  invalid_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_fact_link ON fact_link(src_id, dst_id, kind);
CREATE INDEX IF NOT EXISTS ix_fact_link_src ON fact_link(src_id);
CREATE INDEX IF NOT EXISTS ix_fact_link_dst ON fact_link(dst_id);
-- Журнал фоновых проходов: когда, сколько и чего сделал (dry_run тоже).
CREATE TABLE IF NOT EXISTS maintenance_log(
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  dry_run INTEGER NOT NULL DEFAULT 0,
  actions TEXT NOT NULL DEFAULT '{}',
  ok INTEGER NOT NULL DEFAULT 1,
  error TEXT NOT NULL DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _meta_get(con: sqlite3.Connection, key: str) -> str:
    try:
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except DB_ERRORS:
        return ""
    return str(row["value"]) if row else ""


def _meta_set(con: sqlite3.Connection, key: str, value: object) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def _sync_embed_meta(con: sqlite3.Connection) -> None:
    """Сверить модель эмбеддера из env с записанной в базе.

    На первом старте фиксирует модель и размерность. Если в env другая модель
    или размерность — поднимает `EMBED_MISMATCH`: инкрементальный `/reindex`
    в таком состоянии запрещён, иначе в одной таблице окажутся векторы из двух
    несовместимых пространств.
    """
    global EMBED_MODEL_STORED, EMBED_DIM_STORED, EMBED_MISMATCH
    stored_model = _meta_get(con, "embed_model")
    stored_dim = _meta_get(con, "embed_dim")
    if not stored_model:
        _meta_set(con, "embed_model", EMBED_MODEL)
        _meta_set(con, "embed_dim", EMBED_DIM)
        con.commit()
        EMBED_MODEL_STORED = EMBED_MODEL
        EMBED_DIM_STORED = EMBED_DIM
        EMBED_MISMATCH = False
        return
    EMBED_MODEL_STORED = stored_model
    EMBED_DIM_STORED = int(stored_dim) if stored_dim.isdigit() else 0
    dim_changed = bool(EMBED_DIM_STORED) and EMBED_DIM_STORED != EMBED_DIM
    EMBED_MISMATCH = stored_model != EMBED_MODEL or dim_changed
    if EMBED_MISMATCH:
        print(f"contextd: эмбеддер сменился ({stored_model}/{stored_dim or '?'} -> "
              f"{EMBED_MODEL}/{EMBED_DIM}); /reindex без force запрещён, векторы "
              f"пересчитать через POST /reindex?force=true", flush=True)


def _conn():
    if BACKEND == "postgres":
        if not PG_DSN:
            raise RuntimeError("contextd: CONTEXTD_BACKEND=postgres, но CONTEXTD_PG_DSN пуст")
        return PgConnection(PG_DSN)
    con = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    try:
        import sqlite_vec

        # CPython по умолчанию запрещает загрузку расширений: без этого
        # sqlite_vec.load() падает с "not authorized", а try/except ниже
        # превращал это в тихую работу без векторов.
        con.enable_load_extension(True)
        try:
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)
    except Exception as exc:
        global _vec_error
        _vec_error = f"{type(exc).__name__}: {exc}"
    return con


# --- дедупликация и приоритеты при записи ------------------------------------

# Пороги из TencentDB, переложенные на наши kind. constraint — «жёсткий приказ»:
# его нельзя вытеснить из бюджета болтовнёй. chat всегда внизу.
PRIORITY_BY_KIND = {
    "constraint": 75,
    "decision": 70,
    "settings": 65,
    "fact": 60,
    "skill": 40,
    "chat": 30,
    "code": 55,
    "reasoning": 20,
    "tool": 15,
    "trace": 15,
}
PRIORITY_DEFAULT = 50
PRIORITY_MIN, PRIORITY_MAX = 1, 100

# Срок жизни памяти по kind — идея engram: разные утверждения стареют с разной
# скоростью. Настройка — env, потому что «сколько живёт decision» зависит от
# проекта, а не от кода. Для fact/constraint TTL по умолчанию НЕ ставится:
# «сопло 0.6» не протухает оттого, что прошёл год.
TTL_DAYS_BY_KIND = {
    "config": int(os.environ.get("CONTEXTD_TTL_CONFIG", "90")),
    "preference": int(os.environ.get("CONTEXTD_TTL_PREFERENCE", "90")),
    "discovery": int(os.environ.get("CONTEXTD_TTL_DISCOVERY", "180")),
    "pattern": int(os.environ.get("CONTEXTD_TTL_PATTERN", "180")),
    "decision": int(os.environ.get("CONTEXTD_TTL_DECISION", "180")),
    "architecture": int(os.environ.get("CONTEXTD_TTL_ARCHITECTURE", "365")),
    "bugfix": int(os.environ.get("CONTEXTD_TTL_BUGFIX", "365")),
    "policy": int(os.environ.get("CONTEXTD_TTL_POLICY", "365")),
    # Следовые классы. Это не знания, а шум хода: «прогнал тест, упало»,
    # «вызвал тул». Замер состава памяти: 73,7 % базы — ровно они, у всех
    # hits=0 и из выдачи они исключены. Держать их дольше недели незачем, но
    # и стирать сразу нельзя: по свежим следам разбирают, что было.
    "reasoning": int(os.environ.get("CONTEXTD_TTL_REASONING", "7")),
    "tool": int(os.environ.get("CONTEXTD_TTL_TOOL", "7")),
    "code": int(os.environ.get("CONTEXTD_TTL_CODE", "7")),
}
# Когда показать факт человеку на ревью. Всегда меньше TTL: просроченный
# review — это «посмотри, ещё верно?», а не «удаляю».
REVIEW_DAYS_BY_KIND = {
    ("config", "preference", "settings"): int(os.environ.get("CONTEXTD_REVIEW_FAST", "30")),
    ("discovery", "pattern", "decision", "fact"): int(os.environ.get("CONTEXTD_REVIEW_MID", "60")),
    ("architecture", "bugfix", "policy", "skill", "chat"):
        int(os.environ.get("CONTEXTD_REVIEW_SLOW", "180")),
}
# Неизвестный тип считается средним: лучше напомнить проверить, чем забыть.
REVIEW_DAYS_DEFAULT = int(os.environ.get("CONTEXTD_REVIEW_MID", "60"))


def _review_days_for(kind: str) -> int | None:
    """Срок до перепроверки по типу записи. None — у следа хода срока нет."""
    if kind in TRACE_KINDS:
        return None
    for kinds, days in REVIEW_DAYS_BY_KIND.items():
        if kind in kinds:
            return days
    return REVIEW_DAYS_DEFAULT


def _iso_plus(ts: str, days: int) -> str:
    """Прибавить дни к ISO-метке. Пустая/битая метка — не повод падать."""
    try:
        return (datetime.fromisoformat(ts) + timedelta(days=days)).isoformat(timespec="seconds")
    except (ValueError, TypeError):
        return ""


def _review_reset(kind: str, ts: str) -> str:
    """Новый review_after от момента подтверждения. Пусто — срок не нужен."""
    days = _review_days_for(kind)
    return _iso_plus(ts, days) if days else ""


# --- история памяти: реестр версий файлов-источников --------------------------

def _version_live(con: sqlite3.Connection, path: str) -> dict | None:
    """Текущая живая версия файла (или None, если файла в памяти нет)."""
    row = con.execute(
        "SELECT * FROM source_version WHERE path=? AND status='live' "
        "ORDER BY created_at DESC, id DESC LIMIT 1", (path,)).fetchone()
    return dict(row) if row else None


def _version_publish(con: sqlite3.Connection, path: str, digest: str,
                     n_chunks: int, note: str = "",
                     chunk_ids: list[int] | None = None) -> dict:
    """Записать версию в реестр, погасив предыдущую живую.

    Идемпотентно: повтор той же версии не создаёт строку и не двигает даты —
    иначе история врала бы «версия менялась», когда файл просто переслали.
    """
    prev = _version_live(con, path)
    if prev and (prev["hash"] or "") == digest and not note:
        return {"id": prev["id"], "action": "republish",
                "prev_id": prev["prev_id"]}
    if prev:
        con.execute("UPDATE source_version SET status='superseded' WHERE id=?",
                    (prev["id"],))
    cur = con.execute(
        "INSERT INTO source_version(path,hash,created_at,n_chunks,status,prev_id,note) "
        "VALUES(?,?,?,?, 'live', ?, ?) RETURNING id",
        (path, digest, _now(), n_chunks, prev["id"] if prev else None, note))
    version_id = int(cur.fetchone()["id"])
    if chunk_ids:
        con.executemany(
            "INSERT INTO version_chunk(version_id,fact_id) VALUES(?,?) ON CONFLICT DO NOTHING",
            [(version_id, int(fid)) for fid in chunk_ids])
    return {"id": version_id, "action": "published",
            "prev_id": prev["id"] if prev else None}


def _version_at(con: sqlite3.Connection, path: str, as_of: str) -> dict | None:
    """Версия, которая была живой на дату (последняя созданная до неё)."""
    row = con.execute(
        "SELECT * FROM source_version WHERE path=? AND created_at<=? "
        "ORDER BY created_at DESC, id DESC LIMIT 1", (path, as_of.strip())).fetchone()
    return dict(row) if row else None


def _version_chunks(con: sqlite3.Connection, version_id: int) -> list[dict]:
    """Чанки версии (включая погашенные) в порядке строк файла."""
    return [dict(r) for r in con.execute(
        "SELECT f.id, f.source_line, f.text, f.invalid_at, f.valid_from, f.kind "
        "FROM version_chunk vc JOIN facts f ON f.id=vc.fact_id "
        "WHERE vc.version_id=? ORDER BY f.source_line, f.id", (int(version_id),))]


def _version_text(con: sqlite3.Connection, version_id: int) -> str:
    return "\n".join(c["text"] for c in _version_chunks(con, version_id))


ROLLBACK_KEY = "rollback:"


def _rollback_marker(con: sqlite3.Connection, path: str) -> str:
    return _meta_get(con, ROLLBACK_KEY + path) or ""


def _rollback_mark(con: sqlite3.Connection, path: str, digest: str) -> None:
    _meta_set(con, ROLLBACK_KEY + path, digest)


def _rollback_clear(con: sqlite3.Connection, path: str) -> None:
    con.execute("DELETE FROM meta WHERE key=?", (ROLLBACK_KEY + path,))


# Семантический merge включаем только там, где запись — отдельный факт.
# У skill и chat «похожий текст» чаще означает нарезку одного файла на чанки
# или перекрытие окон индексатора: склеивать их — терять содержимое.
NEAR_DUP_KINDS = {"fact", "decision", "constraint", "settings"}
# Смысловая консолидация: там, где запись — отдельное утверждение. Для skill и
# chat она запрещена: там «похожий по смыслу» = соседние чанки одного файла.
CONSOLIDATE_KINDS = {"fact", "decision", "constraint", "settings"}
CONTEXTD_SEM_DUP = float(os.environ.get("CONTEXTD_SEM_DUP", "0.93"))
CONTEXTD_SEM_NEAR = float(os.environ.get("CONTEXTD_SEM_NEAR", "0.78"))
CONTEXTD_LINK_DF_MAX = int(os.environ.get("CONTEXTD_LINK_DF_MAX", "5000"))
CONTEXTD_MAINTENANCE_EVERY = int(os.environ.get("CONTEXTD_MAINTENANCE_EVERY", "21600"))
CONTEXTD_MAINT_PAIRS = int(os.environ.get("CONTEXTD_MAINT_PAIRS", "500"))
# Гасить старую запись можно только там, где новая версия её правда отменяет.
# Для kind=fact «похожий текст в той же теме» ≠ «устарело»: два разных
# устройства с почти одинаковым описанием (БП 450 Вт и БП 1200 Вт) дают
# jaccard 0.9+, и гашение съело бы верный факт. Замер 2026-11-26: все 20 пар
# с cos≥0.90 — отчёты net-watchdog с разными числами, то есть живые состояния.
SUPERSEDE_KINDS = {"decision", "constraint", "settings"}

_TOOL_RX = re.compile(r"\[ran tool:[^\]]*\]")
_ROLE_RX = re.compile(r"^\s*(?:[UuАаA]:|>|<)\s*")
_NONWORD = re.compile(r"[^\w]+", re.UNICODE)
_WS = re.compile(r"\s+")
_INCOMPLETE = ("did not complete", "this turn did not complete", "обрезано")


def _nkey(text: str) -> str:
    """Ключ «того же самого факта» независимо от обёртки.

    Один и тот же диалог приходит как «U: текст», «> текст» и с вкраплениями
    «[ran tool: ...]» — без нормализации это три разных записи. Если после
    чистки не осталось ни слова, ключ делается уникальным, иначе весь мусор
    схлопнется в одну группу.

    Источник в ключ не входит: одинаковый текст — один ключ. Различие файлов
    решает вызывающий код, который видит `source_path` кандидатов: скрипт,
    скопированный в два скила, получает две записи, а не одну на первый
    пришедший (иначе `/source` по второму файлу пуст).
    """
    t = _TOOL_RX.sub(" ", text or "")
    t = _ROLE_RX.sub("", t).lower().replace("ё", "е")
    bare = _NONWORD.sub("", t)
    if not bare:
        return "e" + hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:23]
    return hashlib.sha1(bare.encode("utf-8")).hexdigest()[:24]


def _residue(text: str) -> str:
    return _WS.sub(" ", _TOOL_RX.sub(" ", text or "")).strip()


def _garbage(text: str, kind: str) -> str:
    """Причина не сохранять запись. Пустая строка — запись годная."""
    resid = _residue(text)
    low = resid.lower()
    if not resid:
        return "пусто"
    if len(resid) < 80 and _TOOL_RX.search(text or ""):
        return "только вызовы тулов"
    if len(resid) < 40 and kind not in ("fact", "constraint"):
        return "слишком коротко"
    if len(resid) < 300 and any(m in low for m in _INCOMPLETE):
        return "оборванный ход"
    return ""


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


RERANK_URL = os.environ.get("CONTEXTD_RERANK_URL", "http://127.0.0.1:8083/rerank")
FTS_W = float(os.environ.get("CONTEXTD_FTS_W", "1.0"))
VEC_W = float(os.environ.get("CONTEXTD_VEC_W", "0.5"))
RECENCY_W = float(os.environ.get("CONTEXTD_RECENCY_W", "0.0"))
# Амплитуда веса по kind — см. _final_score. 1.0 = исторические 0.5–1.5,
# 0 = приоритет не влияет на порядок.
PRIO_W = float(os.environ.get("CONTEXTD_PRIO_W", "1.0"))
# Канал редких термов: вес и порог «редкости» (в записях базы).
RARE_W = float(os.environ.get("CONTEXTD_RARE_W", "1.0"))
RARE_DF = int(os.environ.get("CONTEXTD_RARE_DF", "20"))
# FTS-скоринг PostgreSQL: термы чаще этого df не участвуют в IDF-сумме.
# 2000 подобрано на gold-200: частые «какой/про/что» иначе топят редкий терм.
PG_RANK_DF = int(os.environ.get("CONTEXTD_PG_RANK_DF", "2000"))
# BM25-переранжирование top60 PostgreSQL FTS.  ts_rank_cd*IDF даёт мало
# уровней скора (десятки документов с одинаковым score), к тому же norm=4
# наказывает повторения термов.  Здесь считается формула FTS5 bm25() по тем же
# позициям tsvector; проверено на gold-200, отключается CONTEXTD_PG_BM25_RERANK=0.
PG_BM25_RERANK = os.environ.get("CONTEXTD_PG_BM25_RERANK", "1") not in ("0", "false", "no", "")
PG_BM25_CANDIDATES = int(os.environ.get("CONTEXTD_PG_BM25_CANDIDATES", "200"))
PG_BM25_AVGDL = float(os.environ.get("CONTEXTD_PG_BM25_AVGDL", "93.29330631964467"))
PG_BM25_K1 = float(os.environ.get("CONTEXTD_PG_BM25_K1", "1.2"))
PG_BM25_B = float(os.environ.get("CONTEXTD_PG_BM25_B", "0.75"))
# Доля старого IDF-скора в нормализованной смеси с BM25 (0 — чистый BM25).
# Смесь включается только в лексическом режиме (vec_w=0): на gold-200 она
# улучшает pure FTS и FTS+rare/entity, но в полном гибриде с вектором
# снижает hits@5; там остаётся чистый BM25.
PG_BM25_BLEND = float(os.environ.get("CONTEXTD_PG_BM25_BLEND", "0.1"))
_PG_BM25_INFO: dict[tuple[str, str, bool], tuple[float, list[str], float]] = {}
RECENCY_DAYS = float(os.environ.get("CONTEXTD_RECENCY_DAYS", "14"))
CHAT_W = float(os.environ.get("CONTEXTD_CHAT_W", "1.0"))
# Лимит обрезки для чанков истории чата. Замер 09.12.2026 на 50 реальных
# вопросах: при общем лимите 250 символов hits@5 = 0.20, при 900 для chat —
# 0.64 при той же латентности; ответ лежит в середине чанка, а не в первых
# строках (docs/research/chat-chunking.md). 0 — обрезать как всё остальное.
CHAT_MAX_CHARS = int(os.environ.get("CONTEXTD_CHAT_MAX_CHARS", "900"))
ENT_W = float(os.environ.get("CONTEXTD_ENT_W", "0.8"))
# Порог «хаба»: сущность, встречающаяся в базе чаще, чем в 1% фактов, ничего
# не различает (sqlite, contextd, jaccard). Считается вживую от размера базы
# только в /health; в канале — жёсткое число, чтобы SQL был одним запросом.
ENT_MAX_DF = int(os.environ.get("CONTEXTD_ENT_MAX_DF", "92"))
# Выдача без запроса: доля одного kind в пуле. В копии боевой базы свежие code
# занимали 30 мест из 50, при порядке по priority — 48 из 50 constraint; кэп
# держит разнообразие, не отдавая предпочтения ни тем, ни другим.
EMPTY_KIND_CAP = float(os.environ.get("CONTEXTD_EMPTY_KIND_CAP", "0.35"))

# --- temporal ---
# Свежесть — надбавка внутри взвешенного RRF, а не четвёртый список каналов.
# TEMPORAL_W — доля лучшего совпадения: 0.03 значит, что самая старая запись
# может отстать от самой новой на 3 % base, то есть ~2,3 позиции векторного
# ранга. Нормировка на max_rrf обязательна: сырые веса каналов берутся из env,
# и правка CONTEXTD_FTS_W молча меняла бы силу свежести.
# Кламп обязателен: env не проходит через валидацию FastAPI, и CONTEXTD_TEMPORAL_W=0.5
# даёт 50 % надбавки — свежесть переворачивает выдачу, а в ответе это не видно.
TEMPORAL_W = max(0.0, min(0.08, float(os.environ.get("CONTEXTD_TEMPORAL_W", "0.03"))))
TEMPORAL_BUCKET = 0.05         # шаг по (1 - exp(-age/tau)); 20 бакетов = весь диапазон
TEMPORAL_BUCKETS = 20
# tau = TTL/2: к моменту истечения срока запись стоит внизу временной шкалы.
# У fact/constraint TTL нет — стареют в 10 раз медленнее, но не вечно.
TEMPORAL_TAU_BY_KIND = {
    "constraint": 3650, "fact": 3650,
    "settings": 90, "config": 45, "preference": 45,
    "decision": 90, "discovery": 90, "pattern": 90,
    "architecture": 182, "bugfix": 182, "policy": 182,
    "code": 90, "skill": 90, "chat": 90,
}
TEMPORAL_TAU_DEFAULT = 90

# Пул кандидатов на канал. 200 задумывалось ради recall@10, но замер на gold-200
# (docs/research/pool-and-channels.md) показал: 15/60/200 дают 144/138/139 попаданий
# — это шум, — а p90 растёт с 4010 до 4686 мс. Поэтому 60: время лучше, полнота та же.
POOL_MIN = int(os.environ.get("CONTEXTD_POOL_MIN", "60"))

# Отсев частых термов в FTS-запросе: доля базы, выше которой слово считается
# шумом и в MATCH не попадает. 0 — выключить фильтр. Обоснование и замеры —
# в docstring `_fts_match`.
DF_MAX = float(os.environ.get("CONTEXTD_DF_MAX", "0.0"))
DF_MIN = 500  # абсолютный порог: на маленькой базе фильтр не включается
_DF_TTL = 300.0
_DF_CACHE: dict[tuple[str, str], tuple[float, int]] = {}
_DF_TOTAL: dict[str, list] = {}
_DF_CACHE_MAX = 50_000

# Префиксное совпадение в FTS (`"слово"*` + усечённая основа). Добирает падежи
# и держит MRR выше: на gold-200 с пулом 200 и точных формах 140 попаданий при
# MRR 0.299, с префиксом 140 при 0.341 (медленнее вдвое: p90 714 против 338 мс).
# То есть по попаданиям ничья, по порядку выдачи префикс лучше, по скорости —
# ровно наоборот. Флаг даёт вторую половину выбора: `CONTEXTD_FTS_PREFIX=0` —
# точные словоформы для слабого железа. Замер: docs/research/measurement-traps.md.
FTS_PREFIX = os.environ.get("CONTEXTD_FTS_PREFIX", "1") not in ("0", "false", "no", "")

# --- слои выдачи L0–L3 ---
# Кэп слоя ограничивает токены, а не записи: тема чата не должна вытеснять
# правила только потому, что её в базе 25 %.
LAYER_ORDER = ("L0", "L1", "L2", "L3")
LAYER_SHARE = {"L0": 0.3375, "L1": 0.4125, "L2": 0.175, "L3": 0.075}
LAYER_MIN = {"L0": 90, "L1": 80, "L2": 0, "L3": 0}
LAYER_CHARS = {"L0": 250, "L1": 220, "L2": 180, "L3": 120}
# Три ограничения одной темы — это разные правила, а не дубли; decision в одной
# теме бывает до 27, поэтому 3, а не больше.
LAYER_PER_TOPIC = {"L0": 3}
# Сколько записей слой отдаёт максимум. Токены — про размер, штуки — про то,
# что «правила» это три строки, а не двадцать коротких: двадцать правил в
# ответе читаются как стена, и ни одно не запоминается.
LAYER_MAX_N = {"L0": 3, "L1": 4, "L2": 2, "L3": 1}
LAYER_FRESH_DAYS = 14.0
# Слои — режим «дай контекст», а не «найди это». Квоты по слоям гарантируют,
# что в фиксированном бюджете будут и правила, и рабочая память, и архив, —
# но платят за это порядком: запись, идеально совпавшая с запросом, уезжает
# вниз, потому что её слой исчерпал квоту. Замер на gold-200 (fts-only,
# budget=400, limit=5): квоты дали hits 105/220 против 148/220 без них.
# Поэтому по умолчанию — поиск по score (слой остаётся меткой и границей
# обрезки), а квоты включаются явно: layers=true или CONTEXTD_LAYERS=1.
LAYER_MODE_DEFAULT = os.environ.get("CONTEXTD_LAYERS", "0") == "1"


def _layer_shares(budget: int) -> dict[str, int]:
    """Номинальные доли слоёв до слияний — поле `base` в ответе.

    `cap` показывает, сколько слой получил с перетоком, `base` — сколько ему
    положено по таблице. Без этого нельзя отличить «L1 раздулся за счёт пустого
    L3» от «L1 такой по бюджету».
    """
    return {L: max(LAYER_MIN[L], int(round(budget * LAYER_SHARE[L]))) for L in LAYER_ORDER}


def _layer_caps(budget: int, has_l3: bool = True) -> dict[str, int]:
    """Бюджет по слоям с перетоком долей отключённых слоёв в L1.

    Правила из §2.3: на 800 работают все четыре; на 240–600 L3 отключён и его
    доля уходит в L1 (рабочая память важнее архива); ниже 240 остаются L0/L1,
    L2 и L3 вливаются в L1. Пустой L3 отдаёт свои 60 в L1 всегда.
    """
    caps = _layer_shares(budget)
    if budget < 240:
        caps["L1"] += caps["L2"] + caps["L3"]
        caps["L2"] = caps["L3"] = 0
    elif budget < 600:
        caps["L1"] += caps["L3"]
        caps["L3"] = 0
    if not has_l3:
        caps["L1"] += caps["L3"]
        caps["L3"] = 0
    # Минимумы L0/L1 могут не влезть в маленький бюджет (90+133 при 200).
    # Режем L1, а не L0: правила важнее рабочей памяти, но ниже своего
    # минимума L1 не опускается — тогда бюджет честно переполнен, и это видно.
    over = sum(caps.values()) - budget
    if over > 0:
        caps["L1"] = max(LAYER_MIN["L1"], caps["L1"] - over)
    return caps

# --- сущности факта: регулярки, без моделей и зависимостей ----------------------
# Порядок применения важен: длинные span'ы (ip:port, ip, пути, кавычки)
# вырезаются маской, иначе код внутри пути (C:\Users\boot8\...) распадается
# на лишние «модели» boot8 и users.
RX_IPPORT = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}"
                       r"(?:25[0-5]|2[0-4]\d|1?\d?\d):(\d{2,5})(?!\d)")
RX_IP = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}"
                   r"(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
RX_PORT = re.compile(r"(?i)\b(?:порт\w*|port)\s*[:=№]?\s*(\d{2,5})\b")
RX_WIN = re.compile(r"\b[A-Za-z]:(?:\\[^\s\\/:*?\"<>|]+)+")
RX_UNIX = re.compile(r"(?<![\w/])/(?:[\w.@+-]+/)+[\w.@+-]*")
RX_HEX = re.compile(r"\b(?:0x[0-9a-fA-F]{4,}|(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40})\b")
RX_CODE = re.compile(r"(?<![\w.-])(?=[A-Za-z0-9_.-]{3,24}(?![\w.-]))(?=[^\s]{0,24}\d)"
                     r"[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*")
RX_QUOTED = re.compile(r"[«\"“]([^«»\"”“\n]{3,60})[»\"”]")
RX_NAME = re.compile(r"\b[А-ЯЁA-Z][а-яёa-z]{2,}(?:\s+[А-ЯЁA-Z][а-яёa-z]{2,}){0,2}\b")
STOP_ENT = {"utf8", "utf-8", "base64", "sha256", "md5", "http", "https",
            "json", "sqlite3", "sql", "top-12", "p2p", "x4", "x8", "x16",
            "ipv4", "ipv6", "fe80", "localhost"}
ENT_WEIGHT = {"code": 1.0, "ip": 1.0, "path": 1.0, "hex": 1.0,
              "quoted": 1.0, "port": 0.5, "name": 0.0}


def _enorm(s: str) -> str:
    """Ключ сущности: NFKC + casefold, пробелы к одному.

    lower() не годится — ß/İ разъезжаются; NFKC нужен, чтобы полноширинные
    「ＡＤ５Ｘ」 и обычные латинские буквы дали один ключ.
    """
    s = unicodedata.normalize("NFKC", s).casefold()
    return " ".join(s.split())


def _entities(text: str) -> list[tuple[str, str]]:
    """Сущности факта: [(etype, key)]. Без моделей, ~0.3 мс на 400 символов.

    Голые числа не извлекаются никогда — это главный фильтр шума: в памяти
    десятки тысяч «60», «24», «0.72», а портов из них единицы.
    """
    out: list[tuple[str, str]] = []
    mask = list(text)

    def blank(a: int, b: int) -> None:
        for i in range(a, b):
            mask[i] = " "

    for m in RX_IPPORT.finditer(text):
        out.append(("ip", _enorm(m.group(0).rsplit(":", 1)[0])))
        out.append(("port", "port:" + m.group(1)))
        blank(m.start(), m.end())
    for rx, et in ((RX_IP, "ip"), (RX_WIN, "path"), (RX_UNIX, "path")):
        for m in rx.finditer(text):
            if mask[m.start()] == " " and mask[m.end() - 1] == " ":
                continue
            out.append((et, _enorm(m.group(0))))
            blank(m.start(), m.end())
    for m in RX_PORT.finditer(text):
        out.append(("port", "port:" + m.group(1)))
        blank(m.start(), m.end())
    for m in RX_QUOTED.finditer(text):
        s = m.group(1).strip()
        # одиночное слово в кавычках — имя колонки ("with_ttl"), не сущность
        if any(c in s for c in "'\"(){}[]=+<>|`\\") or " " not in s:
            continue
        if not re.match(r"^[\wА-Яа-яЁё][\wА-Яа-яЁё .:/_-]{2,59}$", s):
            continue
        out.append(("quoted", _enorm(s)))
        blank(m.start(), m.end())
    rest = "".join(mask)
    for m in RX_HEX.finditer(rest):
        out.append(("hex", _enorm(m.group(0))))
    for m in RX_CODE.finditer(rest):
        s = _enorm(m.group(0))
        if s in STOP_ENT or not re.search(r"\d", s):
            continue
        # Канон кода — скелет: буквы и цифры без -_. . Это ровно то, что FTS
        # ломает: unicode61 делит «PF-450» по дефису, и запрос «PF450» его не
        # находит. Склеиваем только коды; пути не трогаем — /remember_bulk и
        # /remember-bulk разные адреса.
        out.append(("code", re.sub(r"[-_.]", "", s)))
    for m in RX_NAME.finditer(rest):
        if m.start() < 3:            # начало строки/предложения — не имя
            continue
        out.append(("name", _enorm(m.group(0))))
    seen, res = set(), []
    for t, k in out:
        if (t, k) in seen:
            continue
        seen.add((t, k))
        res.append((t, k))
    return res


def _index_entities(con: sqlite3.Connection, fact_id: int, text: str) -> int:
    """Пересчитывает сущности факта. Вызывается при записи и из бэкфилла.

    ent_at ставится всегда, даже когда сущностей ноль: у факта «петг сушится
    при 60 градусах» их и не будет, и без отметки бэкфилл каждый запуск
    сканировал бы его заново.
    """
    con.execute("DELETE FROM fact_entity WHERE fact_id=?", (fact_id,))
    rows = [(fact_id, k, t, ENT_WEIGHT[t]) for t, k in _entities(text or "")
            if ENT_WEIGHT[t] > 0]
    if rows:
        con.executemany(
        "INSERT INTO fact_entity(fact_id,entity,etype,weight) VALUES(?,?,?,?) "
        "ON CONFLICT(fact_id,entity) DO UPDATE SET "
        "weight=CASE WHEN excluded.weight > fact_entity.weight "
        "THEN excluded.weight ELSE fact_entity.weight END",
            rows)
    con.execute("UPDATE facts SET ent_at=? WHERE id=?", (_now(), fact_id))
    return len(rows)


def backfill_entities(batch: int = 500, max_batches: int = 0) -> dict:
    """Идемпотентно индексирует факты с ent_at IS NULL.

    База в WAL: читатели видят старый снимок и не ждут. Одна транзакция на
    батч — рванья между сущностями и отметкой ent_at быть не может.
    """
    n = batches = 0
    left = -1
    con = _conn()
    try:
        while True:
            rows = con.execute(
                "SELECT id, text FROM facts WHERE ent_at IS NULL ORDER BY id LIMIT ?",
                (batch,)).fetchall()
            if not rows:
                break
            with _lock:
                for r in rows:
                    n += _index_entities(con, int(r["id"]), r["text"])
                con.commit()
            batches += 1
            if max_batches and batches >= max_batches:
                break
        left = con.execute("SELECT count(*) FROM facts WHERE ent_at IS NULL").fetchone()[0]
    finally:
        con.close()
    return {"indexed": n, "batches": batches, "left": left}


def _age_days(fact: dict) -> float:
    """Возраст записи в днях по `valid_from` — когда факт стал правдой.

    `created_at` — когда он попал в память; это разные вещи: перенесённый из
    старой базы факт 2020 года сегодня имеет created_at сегодняшний, и по нему
    он попадал в L1 «свежая рабочая память». Битые даты считаем свежими.
    """
    ts = fact.get("valid_from") or fact.get("created_at") or fact.get("updated_at") or ""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    except Exception:
        return 0.0


def _temporal_ts(fact: dict) -> float:
    """Свежесть записи в нормированных единицах: 1.00 новая → 0.05 самая старая.

    Возраст считается от `valid_from` (когда это стало правдой), а не от
    `updated_at`: последний сдвигается от /pin и от повторного приезда той же
    записи, то есть означает «последнее касание». Битые даты считаем новыми.

    Бакеты по 0.05, а не непрерывная функция: разница «на час свежее» не должна
    двигать выдачу. Шаг бакета = 0.15 % base = 0.12 позиции ранга.
    """
    ts = fact.get("valid_from") or fact.get("created_at") or ""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    except Exception:
        age = 0.0
    tau = TEMPORAL_TAU_BY_KIND.get(str(fact.get("kind") or ""), TEMPORAL_TAU_DEFAULT)
    s = math.exp(-age / max(1.0, float(tau)))
    bucket = min(TEMPORAL_BUCKETS - 1, int((1.0 - s) / TEMPORAL_BUCKET))
    # Округление обязательно: 1.0 - 0.05*19 = 0.050000000000000044, и тест на
    # «нижнюю границу 0.05» падал бы на float, а не на логике.
    return round(1.0 - TEMPORAL_BUCKET * bucket, 2)


def _final_score(pair: tuple[dict, float], recency_w: float | None = None,
                 days: float | None = None, chat_w: float = 1.0,
                 temporal_w: float = 0.0, max_rrf: float = 0.0,
                 prio_w: float = 1.0) -> float:
    """RRF, взвешенный приоритетом.

    `prio_w` — амплитуда веса по kind: 1.0 даёт привычные 0.5–1.5, 0 — выключает
    совсем, 0.1 — ±5 %. Амплитуду нельзя держать большой: соседние позиции RRF
    отличаются на 1/(60+r) − 1/(61+r), то есть на 1.6 % при r=2, а вид записи
    (`skill` 40 → 0.90 против `code` 55 → 1.05) менял вес на 17 % и уверенно
    переворачивал порядок. Приоритет должен сдвигать на шаг-два, а не решать.

    Свежесть — множитель до 1+recency_w с экспоненциальным спадом: запись
    недельной давности получает почти полный буст, месячной — около трети.
    По умолчанию выключена (recency_w=0), включается параметром recall.

    temporal_w — надбавка внутри скобки, приоритет снаружи: свежий `chat`
    не обгонит старый `constraint`. Масштаб score не меняется (см. ниже),
    поэтому порог min_score в хуке продолжает работать как раньше.
    """
    fact, rrf = pair
    prio = fact.get("priority")
    if prio is None:
        prio = PRIORITY_DEFAULT
    raw = 0.5 + max(0, min(100, int(prio))) / 100.0
    weight = 1.0 + max(0.0, min(1.0, prio_w)) * (raw - 1.0)
    if str(fact.get("kind", "")) == "chat" and chat_w != 1.0:
        weight *= chat_w
    w = RECENCY_W if recency_w is None else recency_w
    if w > 0:
        hl = RECENCY_DAYS if days is None else days
        weight *= 1.0 + w * math.exp(-_age_days(fact) / max(1.0, hl))
    if temporal_w > 0 and max_rrf > 0:
        # Спека требует base = rrf/max_rrf и final = w*(base + TW*ts). Умножать
        # score на 1/max_rrf нельзя: min_score=0.015 в хуке и все пороги выдачи
        # заданы в сырых единицах RRF. Поэтому надбавка переводится обратно в
        # сырые: TW*max_rrf*ts — те же 3 % от лучшего совпадения, тот же порядок.
        rrf = rrf + temporal_w * max_rrf * _temporal_ts(fact)
    return rrf * weight


def _priority_for(kind: str, pinned: bool) -> int:
    if pinned:
        return PRIORITY_MAX
    return PRIORITY_BY_KIND.get(kind, PRIORITY_DEFAULT)


QUEUE_KEEP_DAYS = int(os.environ.get("CONTEXTD_QUEUE_KEEP_DAYS", "1"))


def _queue_prune(con: sqlite3.Connection, days: int | None = None) -> int:
    """Убрать из очереди строки, которые уже никто не разберёт.

    Успешная строка удаляется сразу в `_queue_mark`, поэтому копятся только
    `error` и застрявшие `running` (воркер упал посреди пачки). До этой правки
    их подбирала лишь миграция на старте: между рестартами журнал рос, а на
    боевой базе он дорос до 1,39 млн строк и 927 МБ против 61 МБ текста фактов.
    `CONTEXTD_QUEUE_KEEP_DAYS=0` отключает снос.
    """
    keep = QUEUE_KEEP_DAYS if days is None else int(days)
    if keep <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep)).strftime("%Y-%m-%dT%H:%M:%S")
    cur = con.execute(
        "DELETE FROM ingest_queue WHERE state IN ('done','error','running') "
        "AND coalesce(finished_at, started_at, created_at) < ?", (cutoff,))
    return int(cur.rowcount or 0)


def _migrate(con: sqlite3.Connection) -> None:
    """Доводит рабочую базу до текущей схемы. Идемпотентно, на каждом старте."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    if "priority" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN priority INTEGER NOT NULL DEFAULT 50")
        for kind, prio in PRIORITY_BY_KIND.items():
            con.execute("UPDATE facts SET priority=? WHERE kind=?", (prio, kind))
        con.commit()
        print("contextd: миграция — добавлен priority", flush=True)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_priority ON facts(priority DESC)")
    # Окна валидности: факт не удаляется и не перезаписывается, а гаснет —
    # invalid_at ставится тому, кого вытеснило новое утверждение. Старое
    # остаётся в базе и доступно через /recall?as_of=.
    if "valid_from" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN valid_from TEXT NOT NULL DEFAULT ''")
        con.execute("UPDATE facts SET valid_from=created_at WHERE valid_from=''")
        con.commit()
        print("contextd: миграция — окна валидности (valid_from)", flush=True)
    # Каждую колонку проверяем отдельно. Проверка «по первой колонке группы»
    # ломается на частично мигрированной базе: valid_from есть, invalid_at нет —
    # ветка пропускается, и приложение падает на «no such column: invalid_at».
    for name, ddl in (("invalid_at", "TEXT"), ("superseded_by", "INTEGER")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            print(f"contextd: миграция — facts.{name}", flush=True)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_valid ON facts(invalid_at)")
    con.execute("UPDATE facts SET valid_from=created_at WHERE valid_from='' OR valid_from IS NULL")
    # Срок жизни и счётчики. Колонки добавляются пустыми: проставлять 9 тысячам
    # старых фактов expires_at задним числом — значит разом погасить часть
    # памяти, которую никто не просил трогать. TTL получают только новые записи.
    for name, ddl in (("expires_at", "TEXT"), ("review_after", "TEXT"),
                      ("verified_at", "TEXT NOT NULL DEFAULT ''"),
                      ("duplicate_count", "INTEGER NOT NULL DEFAULT 0"),
                      ("revision_count", "INTEGER NOT NULL DEFAULT 0")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            print(f"contextd: миграция — facts.{name}", flush=True)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_expires ON facts(expires_at)")
    _backfill_versions(con)
    # Ревью старых записей. Раньше срок ставился только новым записям, поэтому
    # у всей базы review_after был пустым и «старость» не работала. Разом дать
    # всем просрочку нельзя: метка stale стала бы бесполезным шумом. Размазываем
    # первые сроки на месяц детерминированно (id % 30) — нагрузка проверки
    # распределяется, ничего не теряется. Дальше таймеры живут сами. Прогон
    # идемпотентен по условию «review_after пуст», мета-флаг не нужен: так
    # подхватываются и записи, вставленные в обход основного пути.
    now_iso = _now()
    trace_marks = ",".join("?" * len(TRACE_KINDS))
    rows = con.execute(
        "SELECT id, kind, coalesce(nullif(updated_at,''), created_at) AS base "
        "FROM facts WHERE invalid_at IS NULL AND coalesce(review_after,'')='' "
        f"AND kind NOT IN ({trace_marks})", tuple(sorted(TRACE_KINDS))
    ).fetchall()
    if rows:
        touched = 0
        for row in rows:
            days = _review_days_for(row["kind"])
            if days is None:
                continue
            base = row["base"] or now_iso
            # Размазываем по сроку самого типа: быстрые (30) проверятся в
            # первый месяц, медленные (180) — в первые полгода. +1 день, чтобы
            # не отдать всё «просроченное» в день выката.
            due = _iso_plus(now_iso, int(row["id"]) % max(1, int(days)) + 1)
            con.execute("UPDATE facts SET verified_at=?, review_after=? WHERE id=?",
                        (base, due, row["id"]))
            touched += 1
        con.commit()
        if touched:
            print(f"contextd: миграция — срок ревью размазан для {touched} записей",
                  flush=True)
    # Сущности. ent_at — отметка «посчитано», а не NOT EXISTS по fact_entity:
    # у факта может быть ноль сущностей, и тогда NOT EXISTS навсегда оставил бы
    # его в очереди бэкфилла, заново сканируя всю базу на каждом запуске.
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    if "ent_at" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN ent_at TEXT")
        con.commit()
        print("contextd: миграция — facts.ent_at (сущности)", flush=True)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_ent ON facts(id) WHERE ent_at IS NULL")
    # Провенанс до чанка. Колонки добавляются пустыми: у старых записей пути
    # нет, и выдумывать его нельзя — пустая строка честно говорит «неизвестно».
    for name, ddl in (("source_path", "TEXT NOT NULL DEFAULT ''"),
                      ("source_line", "INTEGER NOT NULL DEFAULT 0"),
                      ("episode_id", "TEXT NOT NULL DEFAULT ''"),
                      ("source_hash", "TEXT NOT NULL DEFAULT ''")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            print(f"contextd: миграция — facts.{name} (провенанс)", flush=True)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_episode ON facts(episode_id) "
                "WHERE episode_id <> ''")
    # Индекс уникальности до провенанса не различал файлы: одинаковый текст из
    # двух скилов схлопывался в одну запись, и второй путь терялся. Пересобираем
    # — на старой базе это единственный способ, `CREATE IF NOT EXISTS` старый
    # индекс не тронет. Колонка source_path к этому месту уже добавлена.
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_facts'"
    ).fetchone()
    if row and "source_path" not in (row[0] or ""):
        con.execute("DROP INDEX ux_facts")
        con.execute("CREATE UNIQUE INDEX ux_facts ON facts(topic, kind, text, source_path)")
        con.commit()
        print("contextd: миграция — ux_facts учитывает source_path", flush=True)
    con.execute("CREATE TABLE IF NOT EXISTS fact_entity(fact_id INTEGER NOT NULL, "
                "entity TEXT NOT NULL, etype TEXT NOT NULL DEFAULT '', "
                "weight REAL NOT NULL DEFAULT 1.0, PRIMARY KEY(fact_id, entity)) WITHOUT ROWID")
    con.execute("CREATE INDEX IF NOT EXISTS ix_fact_entity ON fact_entity(entity)")
    # Старый триггер висел на любом UPDATE: каждый инкремент hits и каждая
    # правка priority переписывали запись в FTS целиком. Теперь только по
    # тем колонкам, которые там действительно лежат.
    con.execute("DROP TRIGGER IF EXISTS facts_au")
    con.execute(
        "CREATE TRIGGER facts_au AFTER UPDATE OF text, topic, tags ON facts BEGIN "
        "INSERT INTO facts_fts(facts_fts, rowid, text, topic, tags) "
        "VALUES ('delete', old.id, old.text, old.topic, old.tags); "
        "INSERT INTO facts_fts(rowid, text, topic, tags) "
        "VALUES (new.id, new.text, new.topic, new.tags); END"
    )
    con.commit()
    # Задачи, висевшие в работе на момент рестарта, никто не доработает — вернуть в очередь.
    con.execute("UPDATE ingest_queue SET state='new' WHERE state='running'")
    con.commit()
    missing = con.execute(
        "SELECT count(*) FROM facts f LEFT JOIN fact_keys k ON k.fact_id=f.id "
        "WHERE k.fact_id IS NULL"
    ).fetchone()[0]
    if missing:
        rows = con.execute(
            "SELECT f.id, f.text, f.kind, f.source_path FROM facts f "
            "LEFT JOIN fact_keys k ON k.fact_id=f.id WHERE k.fact_id IS NULL"
        ).fetchall()
        con.executemany(
            "INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?) "
            "ON CONFLICT(fact_id) DO UPDATE SET nkey=excluded.nkey, kind=excluded.kind",
            [(r["id"], _nkey(r["text"]), r["kind"]) for r in rows],
        )
        con.commit()
        print(f"contextd: миграция — ключи для {missing} фактов", flush=True)
    con.execute("UPDATE facts SET priority=? WHERE pinned=1 AND priority<?", (PRIORITY_MAX, PRIORITY_MAX))
    # Сироты векторов: /forget и /dedupe удаляли их по несуществующей колонке
    # rowid, ошибка глоталась — в базе оставались векторы удалённых фактов.
    try:
        orphan_vec = con.execute(
            "SELECT count(*) FROM fact_vec WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()[0]
        if orphan_vec:
            con.execute("DELETE FROM fact_vec WHERE fact_id NOT IN (SELECT id FROM facts)")
            con.commit()
            print(f"contextd: миграция — убрано {orphan_vec} сиротских векторов", flush=True)
    except DB_ERRORS:
        pass  # vec расширение не загрузилось — таблицы нет
    orphan = con.execute(
        "SELECT count(*) FROM fact_keys WHERE fact_id NOT IN (SELECT id FROM facts)"
    ).fetchone()[0]
    if orphan:
        con.execute("DELETE FROM fact_keys WHERE fact_id NOT IN (SELECT id FROM facts)")
        print(f"contextd: миграция — убрано {orphan} ключей от удалённых фактов", flush=True)
    # Хвост для диагностики: строки старше QUEUE_KEEP_DAYS суток не нужны никому.
    stale = _queue_prune(con)
    if stale:
        con.commit()
        print(f"contextd: миграция — убрано {stale} старых строк очереди", flush=True)
    try:
        orphan_ent = con.execute(
            "SELECT count(*) FROM fact_entity WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()[0]
        if orphan_ent:
            con.execute("DELETE FROM fact_entity WHERE fact_id NOT IN (SELECT id FROM facts)")
            print(f"contextd: миграция — убрано {orphan_ent} сущностей от удалённых фактов",
                  flush=True)
    except DB_ERRORS:
        pass
    try:
        # sha-строки, оставшиеся от удалённых фактов: держат sha мёртвого id и
        # мешают новой записи занять место в fact_hash (INSERT OR IGNORE).
        orphan_hash = con.execute(
            "SELECT count(*) FROM fact_hash WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()[0]
        if orphan_hash:
            con.execute("DELETE FROM fact_hash WHERE fact_id NOT IN (SELECT id FROM facts)")
            print(f"contextd: миграция — убрано {orphan_hash} sha-строк от удалённых фактов",
                  flush=True)
    except DB_ERRORS:
        pass
    con.commit()


def _backfill_versions(con: sqlite3.Connection) -> None:
    """Построить реестр версий по уже лежащим фактам (у старых баз его нет).

    Группируем живые и погашенные чанки по (path, source_hash): каждая пара —
    версия. Порядок — по первому появлению чанка. Версия, у которой нет более
    новой, становится живой; остальным проставляем цепочку prev_id.
    Идемпотентно: уже записанные пары повторно не вставляются, поэтому можно
    звать на каждом старте и она подхватит то, что появилось в обход реестра.
    """
    # Тесты и очень старые базы могут не иметь таблиц реестра: миграция
    # не должна падать из-за отсутствия того, что создаёт SCHEMA.
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "source_version" not in tables or "version_chunk" not in tables:
        return
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    if "source_path" not in cols or "source_hash" not in cols:
        return
    new_rows = [dict(r) for r in con.execute(
        "SELECT f.source_path AS path, f.source_hash AS hash, count(*) AS n, "
        "min(coalesce(nullif(f.valid_from,''), f.created_at)) AS first_at "
        "FROM facts f LEFT JOIN source_version sv "
        "ON sv.path=f.source_path AND sv.hash=f.source_hash "
        "WHERE sv.id IS NULL AND coalesce(f.source_path,'')<>'' "
        "AND coalesce(f.source_hash,'')<>'' GROUP BY 1,2 ORDER BY 1, first_at")]
    if not new_rows:
        return
    touched = set()
    for row in new_rows:
        cur = con.execute(
            "INSERT INTO source_version(path,hash,created_at,n_chunks,status,prev_id,note) "
            "VALUES(?,?,?,?, 'superseded', NULL, 'backfill') RETURNING id",
            (row["path"], row["hash"], row["first_at"], row["n"]))
        version_id = int(cur.fetchone()["id"])
        con.executemany(
            "INSERT INTO version_chunk(version_id,fact_id) "
            "SELECT ?, id FROM facts WHERE source_path=? AND source_hash=? "
            "ON CONFLICT DO NOTHING",
            [(version_id, row["path"], row["hash"])])
        touched.add(row["path"])
    # У каждого пути должна быть ровно одна живая версия — самая свежая.
    for path in touched:
        live = con.execute(
            "SELECT id FROM source_version WHERE path=? AND status='live' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (path,)).fetchone()
        if live is None:
            newest = con.execute(
                "SELECT id FROM source_version WHERE path=? "
                "ORDER BY created_at DESC, id DESC LIMIT 1", (path,)).fetchone()
            if newest:
                con.execute("UPDATE source_version SET status='live' WHERE id=?",
                            (newest["id"],))
    # Цепочка prev_id для строк, появившихся без неё.
    for path in touched:
        rows = [dict(r) for r in con.execute(
            "SELECT id, prev_id FROM source_version WHERE path=? "
            "ORDER BY created_at, id", (path,))]
        prev = None
        for row in rows:
            if prev is not None and row["prev_id"] is None:
                con.execute("UPDATE source_version SET prev_id=? WHERE id=?",
                            (prev, row["id"]))
            prev = row["id"]
    con.commit()
    print(f"contextd: миграция — реестр версий для {len(touched)} путей "
          f"({len(new_rows)} версий)", flush=True)


def init_db() -> None:
    global _vec_ready, _vec_error
    if BACKEND == "postgres":
        con = _conn()
        try:
            init_pg(con, EMBED_DIM, with_indexes=True)
            _sync_embed_meta(con)
            con.commit()
        finally:
            con.close()
        _vec_ready = True
        _vec_error = ""
        print(f"contextd: backend={BACKEND} pgvector ready (dim={EMBED_DIM})", flush=True)
        return
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = _conn()
    con.executescript(SCHEMA)
    _migrate(con)
    _sync_embed_meta(con)
    try:
        import sqlite_vec

        con.enable_load_extension(True)
        try:
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)
        con.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fact_vec USING vec0("
            f"fact_id INTEGER PRIMARY KEY, embedding float[{EMBED_DIM}])"
        )
        _vec_ready = True
    except Exception as exc:
        _vec_error = f"{type(exc).__name__}: {exc}"
        print(f"contextd: sqlite-vec disabled ({_vec_error})", flush=True)
    con.commit()
    con.close()
    print(f"contextd: vectors sqlite_vec={_vec_ready}", flush=True)


def _tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 3.2))


_WORD = re.compile(r"[\w\.]+", re.UNICODE)


def _shorten(text: str, limit: int) -> str:
    """Обрезает длинный факт по границе слова.

    Суть записи почти всегда в первых строках, а чанки истории чата бывают по
    600–700 символов: одна такая запись съедала половину бюджета recall и
    вытесняла остальные. Обрезка — только в выдаче, в базе текст целый.

    Для истории чата лимит другой (`CHAT_MAX_CHARS`): замер 09.12.2026 показал,
    что ответ лежит в середине/хвосте чанка, и обрезка до 250 символов теряла
    его в 44 случаях из 50 при неизменной латентности.
    """
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    sp = cut.rfind(" ")
    if sp > int(limit * 0.6):
        cut = cut[:sp]
    return cut.rstrip(" ,.;:—-") + " …"


def _db_key(con: sqlite3.Connection | None) -> str:
    """Путь главной базы соединения — ключ кешей df.

    Кеш без ключа делит порог и счётчики между базами: в тестах и в bench два
    приложения в одном процессе смотрят в разные файлы, и терм, частый в одной
    базе, выбрасывается в другой (а порог считается от чужого размера).
    `pragma_database_list` стоит 0,01 мс — дешевле, чем держать это в голове.
    """
    if con is None:
        return ""
    if hasattr(con, "db_key"):
        return str(getattr(con, "db_key") or "")
    try:
        row = con.execute(
            "SELECT file FROM pragma_database_list WHERE name='main'").fetchone()
        return (row[0] or "") if row else ""
    except DB_ERRORS:
        return ""


def _vocab(con: sqlite3.Connection) -> None:
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.facts_vocab "
                "USING fts5vocab(main, 'facts_fts', 'row')")


def _pg_term_count(con, term: str, prefix: bool = False) -> int:
    """Число документов с термом (или префиксом) в PostgreSQL FTS."""
    tq = pg_tsquery([term], prefix=prefix)
    if not tq:
        return 0
    row = con.execute(
        "SELECT count(*) c FROM fact_search "
        "WHERE document @@ to_tsquery('simple', ?)", (tq,)).fetchone()
    return int(row["c"] or 0) if row else 0


def _term_df(con: sqlite3.Connection | None, term: str, stem: str | None = None) -> int:
    """Сколько документов содержит терм (по группе «слово + основа» — максимум).

    Нужен чтобы отбросить слова, которые есть почти везде: префиксный OR по ним
    матчит половину базы и топ тонет в шуме. Источник — fts5vocab, он читает
    словарь индекса, а не документы: 0,2–1 мс на терм.

    Судить только по целому слову нельзя: `locale` встречается в 0,2 % базы и
    проходит фильтр, а его основа `loca*` — в 72 %. Поэтому df группы — это
    максимум из df слова и суммы doc по диапазону основы; сумма берётся одним
    запросом по словарю, а не MATCH'ем (префиксный MATCH здесь втрое дороже и
    меряет другое — он считает документы, а не вхождения).
    """
    if con is None:
        return 0
    key = _db_key(con)
    now = time.monotonic()
    ck = (key, term)
    hit = _DF_CACHE.get(ck)
    if hit and now - hit[0] < _DF_TTL:
        return hit[1]
    if BACKEND == "postgres":
        try:
            doc = _pg_term_count(con, term)
            if stem and stem != term:
                doc = max(doc, _pg_term_count(con, stem, True))
        except DB_ERRORS as exc:
            _bump("df_fail")
            print(f"contextd: df недоступен ({type(exc).__name__}: {exc})", flush=True)
            return 0
        if len(_DF_CACHE) >= _DF_CACHE_MAX:
            _DF_CACHE.clear()
        _DF_CACHE[ck] = (now, doc)
        return doc
    doc = 0
    try:
        _vocab(con)
        row = con.execute("SELECT doc FROM temp.facts_vocab WHERE term=?",
                          (term.lower(),)).fetchone()
        doc = int(row[0]) if row else 0
        if stem and stem != term:
            sk = (key, "s:" + stem)
            sh = _DF_CACHE.get(sk)
            if sh and now - sh[0] < _DF_TTL:
                total = sh[1]
            else:
                lo = stem.lower()
                total = int(con.execute(
                    "SELECT coalesce(sum(doc), 0) FROM temp.facts_vocab "
                    "WHERE term >= ?1 AND term < ?2", (lo, lo + "\uffff"),
                ).fetchone()[0] or 0)
                if len(_DF_CACHE) < _DF_CACHE_MAX:
                    _DF_CACHE[sk] = (now, total)
            doc = max(doc, total)
    except DB_ERRORS as exc:
        # Не кешируем неудачу: иначе «словарь не скомпилирован» тихо выключает
        # фильтр на пять минут и снаружи неотличим от «фильтр не нужен».
        _bump("df_fail")
        print(f"contextd: df недоступен ({type(exc).__name__}: {exc})", flush=True)
        return 0
    if len(_DF_CACHE) >= _DF_CACHE_MAX:
        _DF_CACHE.clear()
    _DF_CACHE[ck] = (now, doc)
    return doc


def _fts_total(con: sqlite3.Connection | None) -> int:
    """Размер индекса в документах. Читается из docsize, а не из facts_fts.

    `count(*) FROM facts_fts` — это обход всего индекса, 326–481 мс на 110k:
    раз в пять минут (TTL) ровно один запрос платил полсекунды и на столько же
    вставал весь event loop, потому что recall синхронный внутри async.
    `facts_fts_docsize` — строка на документ, 94 мс; `facts` — 5 мс.
    """
    if con is None:
        return 0
    key = _db_key(con)
    now = time.monotonic()
    hit = _DF_TOTAL.get(key)
    if hit and now - hit[0] < _DF_TTL and hit[1]:
        return hit[1]
    n = 0
    for sql in ("SELECT count(*) FROM facts_fts_docsize",
                "SELECT count(*) FROM facts"):
        try:
            n = int(con.execute(sql).fetchone()[0])
            break
        except DB_ERRORS:
            continue
    if n:
        _DF_TOTAL[key] = [now, n]
    return n


_PHRASE_DF: dict[tuple[str, str], tuple[float, int]] = {}
# Предел, как у `_DF_CACHE`: без него словарь рос монотонно (истёкшие записи
# проверяются только при чтении того же ключа), и долгий процесс копил его вечно.
_PHRASE_DF_MAX = 20_000
# Слова вопроса, которые редки по df, но указателем не являются: «напомни»
# встречается в переписке реже, чем идентификатор детали, и без этого списка
# канал поднимал бы случайные реплики.
RARE_SKIP = {
    "напомни", "обстоит", "сказано", "написано", "известно", "дело", "когда",
    "какой", "какая", "какие", "каком", "почему", "зачем", "сколько", "пожалуйста",
    "the", "and", "for", "with", "from",
}


def _rare_terms(q: str, con: sqlite3.Connection, max_df: int) -> list[str]:
    """Термы запроса, встречающиеся в единицах фактов — указатели, а не шум.

    bm25 в OR-запросе суммирует вклад всех термов, поэтому «что» (df 15 205)
    и уникальный идентификатор весят сопоставимо, и на коротких чанках выигрывает
    тот, где больше служебных слов. Отдельный канал по редким термам возвращает
    лексике то, что она теряет: если в вопросе назван термин из пяти записей,
    эти записи должны быть впереди, а не на шестом месте из-за вида (`kind`).

    Частота считается у ФРАЗЫ, а не у слова: FTS5 режет `validate_model_spec`
    на три токена (`validate` 344, `model` 5 305, `spec` 1 345), и по словам
    термин выглядит обыденным, хотя целиком встречается в 6 записях. Поэтому
    для многосоставных — count по `"validate model spec"`, кешированный на
    `_DF_TTL` секунд: словарь индекса фраз не знает.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in _WORD.findall(q)[:12]:
        t = raw.strip(".")
        parts = [p for p in re.findall(r"[^\W_]+", t, re.UNICODE) if p]
        if not parts or len(t) < 4 or t.lower() in RARE_SKIP:
            continue
        phrase = " ".join(parts)
        if phrase in seen:
            continue
        seen.add(phrase)
        if BACKEND == "postgres":
            # PostgreSQL's simple parser stores dotted identifiers
            # (gosuslugi.ru, steps.append) as one lexeme; a phrase made from
            # Python-split parts would have df=0 and lose the rare channel.
            d = _term_df(con, t)
        elif len(parts) == 1:
            d = _term_df(con, parts[0])
        else:
            d = _phrase_df(con, phrase)
        if 0 < d <= max_df:
            out.append(t if BACKEND == "postgres" else phrase)
    return out


def _phrase_df(con: sqlite3.Connection, phrase: str) -> int:
    """Сколько документов содержит фразу целиком (кеш на _DF_TTL секунд)."""
    key = (_db_key(con), phrase)
    now = time.monotonic()
    hit = _PHRASE_DF.get(key)
    if hit and now - hit[0] < _DF_TTL:
        return hit[1]
    if BACKEND == "postgres":
        try:
            n = _pg_term_count(con, phrase)
        except DB_ERRORS:
            n = 0
    else:
        try:
            n = int(con.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH ?",
                                ('"' + phrase.replace('"', '""') + '"',)).fetchone()[0])
        except DB_ERRORS:
            n = 0
    if len(_PHRASE_DF) >= _PHRASE_DF_MAX:
        # Чистим целиком, как у `_DF_CACHE`: LRU на горячем пути поиска дороже,
        # чем потерять кеш и посчитать частоты заново.
        _PHRASE_DF.clear()
    _PHRASE_DF[key] = (now, n)
    return n


def _fts_match(q: str, con: sqlite3.Connection | None = None) -> str:
    """OR по словам; префиксное совпадение — только если включено.

    Без `*` FTS5 различает словоформы: «сопла» не находило «сопло». Поэтому
    исторически к каждому токену добавлялась усечённая основа с `*`. Замер на
    gold-200 (docs/research/measurement-traps.md) показал, что этот выбор —
    компромисс, а не улучшение «вообще»: префиксные формы матчат в разы больше
    строк, из-за чего одни кейсы уезжают вниз, а другие всплывают; по попаданиям
    ничья (140 против 140), по MRR префикс лучше (0.341 против 0.299), по
    латентности хуже вдвое. Поэтому префикс — флаг `CONTEXTD_FTS_PREFIX`,
    по умолчанию включённый (как в проде), и его можно снять на слабом железе.

    Термы, которые есть больше чем в DF_MAX доле базы, выбрасываются: «на»,
    «какой», «про» матчат десятки тысяч записей, и по bm25 в топ пролезают
    документы, где нужного слова нет вовсе. Сырая проба на bm25 обещала +10
    попаданий, в полном пайплайне этого нет (127 → 125 на лексическом канале,
    106 → 99 на дефолтных весах), зато MRR 0.293 → 0.317 и медиана 2308 → 1102 мс
    — замер в docs/research/pool-and-channels.md. Если после фильтра не осталось
    ни одного терма — возвращаем исходный список: пустой MATCH означает не
    «ничего не нашлось», а «поиск не выполнялся».
    """
    # Слово и его усечённая основа — одна группа. Судим по максимуму из двух
    # частот: `locale` есть в 0,2 % базы, а основа `loca*` — в 72 %, и
    # префиксный MATCH по основе матчит всё. Обратный случай тоже ловим: если
    # слова нет в словаре вовсе, основа всё равно проверяется сама.
    groups: list[tuple[str, list[str]]] = []
    for raw in _WORD.findall(q)[:12]:
        # `_WORD` тащит точку в токен («local.», «2026.»). В словаре FTS такого
        # терма нет → df=0 → фильтр молчит, и шумное слово возвращается через
        # префикс. Точка по краям — пунктуация, а не часть слова.
        t = raw.strip(".")
        if not t:
            continue
        forms = [t]
        if FTS_PREFIX:
            if len(t) >= 6:
                forms.append(t[:-2])
            elif len(t) == 5:
                forms.append(t[:-1])
        groups.append((t, forms))
    kept_groups = groups
    if con is not None and DF_MAX > 0:
        total = _fts_total(con)
        if total:
            # Порог по доле и по абсолюту: на базе в сотню записей слово с
            # df=20 — это уже 20 %, но выкидывать его нельзя, там весь корпус
            # мал. Фильтр включается, когда база достаточно большая.
            limit = max(DF_MAX * total, DF_MIN)
            kept_groups = [(b, f) for b, f in groups
                           if _term_df(con, b, f[1] if len(f) > 1 else None) <= limit]
            if not kept_groups:
                kept_groups = groups
    kept = [form for _base, forms in kept_groups for form in forms]
    if BACKEND == "postgres":
        return pg_tsquery(kept, prefix=FTS_PREFIX)
    star = "*" if FTS_PREFIX else ""
    return " OR ".join(f'"{t.replace(chr(34), chr(34) * 2)}"{star}' for t in kept)


def _pg_fts_rank_plan(con, q: str, max_df: int = 2000) -> tuple[str, list]:
    """SQL-выражение скора FTS для PostgreSQL: сумма ts_rank_cd по термам,
    взвешенная IDF-подобным весом log(1 + (N-df+.5)/(df+.5)).

    У ts_rank_cd нет IDF: частые «какой», «что», «про» весят столько же,
    сколько редкий идентификатор.  Поэтому каждый терм запроса считается
    отдельно, умножается на свой IDF, а результаты складываются.  Термы с
    df>max_df в скоре не участвуют (иначе длинный файл с шаблонами запросов
    выигрывает у точного факта).  WHERE остаётся общим OR-match, так что ни
    один кандидат не теряется; меняется только порядок.

    Нормализация 4 (средняя гармоническая дистанция) эмпирически лучше
    всего приближает bm25 FTS5: на 55 gold-кейсах 27 hits@5 против 19 у
    SQLite FTS-only; без неё редкие термы всё ещё тонут в длинных чанках.

    Возвращает (sql_expression, params); пустая строка — план недоступен.
    """
    total = _fts_total(con)
    if not total:
        return "", []
    groups: list[tuple[str, list[str]]] = []
    for raw in _WORD.findall(q)[:12]:
        t = raw.strip(".")
        if not t:
            continue
        forms = [t]
        if FTS_PREFIX:
            if len(t) >= 6:
                forms.append(t[:-2])
            elif len(t) == 5:
                forms.append(t[:-1])
        groups.append((t, forms))
    if DF_MAX > 0:
        limit = max(DF_MAX * total, DF_MIN)
        kept = [(b, f) for b, f in groups
                if _term_df(con, b, f[1] if len(f) > 1 else None) <= limit]
        if kept:
            groups = kept
    parts: list[str] = []
    params: list = []
    for base, forms in groups:
        # Для скора берём только полное слово, без усечённой основы: форма
        # с :* расширяет совпадение, но размывает IDF-вес rare-term'ов.
        df = _term_df(con, base)
        if df <= 0 or df > max_df:
            continue
        idf = math.log(1.0 + (total - df + 0.5) / (df + 0.5))
        if idf <= 0:
            continue
        tq = pg_tsquery([base], prefix=False)
        if not tq:
            continue
        parts.append("ts_rank_cd(fs.document, to_tsquery('simple', ?), 4) * ?")
        params.extend([tq, idf])
    return " + ".join(parts), params


def _pg_bm25_form_info(con, form: str, total: int, prefix: bool = True) -> tuple[list[str], float]:
    """Лексемы pref-формы запроса и её IDF по FTS5-формуле.

    Форма ``state.json`` в PostgreSQL — один lexeme, а ``NUT_DEPTH`` — фраза
    из двух.  Поэтому не угадываем разбиение, а просим PostgreSQL разобрать
    ту же самую pref-форму и сохраняем порядок лексем для фразового tf.
    """
    key = (_db_key(con), form, bool(prefix))
    now = time.monotonic()
    hit = _PG_BM25_INFO.get(key)
    if hit and now - hit[0] < _DF_TTL:
        return hit[1], hit[2]
    expr = pg_tsquery([form], prefix=prefix)
    row = con.execute(
        "SELECT to_tsquery('simple', ?)::text AS q", (expr,)).fetchone()
    qtext = str(row["q"] if row else "")
    parts = [m.replace("''", "'").lower()
             for m in re.findall(r"'((?:[^']|'')*)'", qtext)]
    parts = [p for p in parts if p]
    nhit = _pg_term_count(con, form, prefix=prefix) if parts else 0
    if nhit:
        idf = math.log((total - nhit + 0.5) / (nhit + 0.5))
        if idf <= 0:
            idf = 1e-6
    else:
        idf = 0.0
    if len(_PG_BM25_INFO) >= _DF_CACHE_MAX:
        _PG_BM25_INFO.clear()
    _PG_BM25_INFO[key] = (now, parts, idf)
    return parts, idf


def _pg_bm25_rerank(con, q: str, rows: list, avgdl: float | None = None,
                    prefix_forms: bool = True,
                    blend: float | None = None) -> list:
    """Переставить пул PostgreSQL FTS по BM25 (k1=1.2,b=0.75), как FTS5.

    Кандидаты уже выбраны прежним OR-запросом (полный GIN-пул не теряется:
    меняется только порядок внутри переданного пула).  tf и длина документа
    берутся из позиций tsvector.  Формулы запроса те же, что у FTS5: полное
    слово и усечённая основа — отдельные pref-фразы, их вклады складываются.
    """
    if not rows or not q.strip():
        return rows
    total = _fts_total(con)
    if not total:
        return rows
    forms: list[tuple[list[str], float]] = []
    for raw in _WORD.findall(q)[:12]:
        base = raw.strip(".")
        if not base:
            continue
        variants = [base]
        if prefix_forms and FTS_PREFIX:
            if len(base) >= 6:
                variants.append(base[:-2])
            elif len(base) == 5:
                variants.append(base[:-1])
        for form in variants:
            parts, idf = _pg_bm25_form_info(con, form, total, prefix=prefix_forms)
            if parts and idf > 0:
                forms.append((parts, idf))
    if not forms:
        return rows
    ids = [int(r["id"]) for r in rows]
    marks = ",".join("?" for _ in ids)
    tok_rows = con.execute(
        "SELECT fs.fact_id, u.lexeme, u.positions FROM fact_search fs, "
        "LATERAL unnest(fs.document) u WHERE fs.fact_id IN (" + marks + ")",
        tuple(ids)).fetchall()
    docs: dict[int, dict[str, list[int]]] = {}
    for tr in tok_rows:
        docs.setdefault(int(tr["fact_id"]), {})[tr["lexeme"]] = list(tr["positions"] or [])
    av = PG_BM25_AVGDL if avgdl is None else float(avgdl)
    k1, b = PG_BM25_K1, PG_BM25_B
    scored: list[tuple[float, int, dict]] = []
    for old, row in enumerate(rows):
        fid = int(row["id"])
        lexmap = docs.get(fid, {})
        dl = sum(len(v) for v in lexmap.values()) or 1
        posmap: dict[int, set[str]] = {}
        for lex, poss in lexmap.items():
            for p in poss:
                posmap.setdefault(int(p), set()).add(lex)
        score = 0.0
        for parts, idf in forms:
            if len(parts) == 1:
                pref = parts[0]
                if prefix_forms:
                    tf = sum(len(poss) for lex, poss in lexmap.items()
                             if lex.startswith(pref))
                else:
                    tf = len(lexmap.get(pref, ()))
            else:
                tf = 0
                n = len(parts)
                for st in range(1, (max(posmap) if posmap else 0) - n + 2):
                    ok = True
                    for j, part in enumerate(parts):
                        at = posmap.get(st + j)
                        if not at or not any(
                                lex.startswith(part) if prefix_forms else lex == part
                                for lex in at):
                            ok = False
                            break
                    if ok:
                        tf += 1
            if tf > 0:
                score += idf * (tf * (k1 + 1.0)) / (
                    tf + k1 * (1.0 - b + b * dl / av))
        scored.append((score, old, row))
    if blend is None:
        blend = PG_BM25_BLEND
    if blend > 0 and scored:
        max_bm = max((s for s, _o, _r in scored), default=0.0) or 1.0
        max_old = max((float(r.get("score") or 0.0) for _s, _o, r in scored),
                      default=0.0) or 1.0
        scored = [((s / max_bm) + blend * (float(r.get("score") or 0.0) / max_old),
                   old, r) for s, old, r in scored]
    # При равном BM25 сохраняем прежний порядок PostgreSQL (детерминированно).
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [row for _score, _old, row in scored]


EMBED_MANY = int(os.environ.get("CONTEXTD_EMBED_MANY", "16"))
# bge-m3 принимает ≤512 токенов; для русского это примерно 1000 символов.
# Текст длиннее делим на части и усредняем векторы, а не теряем запись.
EMBED_MAX_CHARS = int(os.environ.get("CONTEXTD_EMBED_MAX_CHARS", "800"))


def _split_text(text: str, limit: int = EMBED_MAX_CHARS) -> list[str]:
    """Разбить текст на части по словам, каждая не длиннее `limit`.

    Слово длиннее лимита (URL, base64, слипшийся код) режется жёстко: иначе
    такой текст вообще нельзя отдать эмбеддеру, а запись остаётся без вектора.
    """
    words = (text or "").split()
    if not words:
        return [text or ""]
    parts: list[str] = []
    cur = ""
    for word in words:
        while len(word) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(word[:limit])
            word = word[limit:]
        if not word:
            continue
        if cur and len(cur) + 1 + len(word) > limit:
            parts.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        parts.append(cur)
    return parts


def _mean_vec(vecs: list[list[float]]) -> list[float]:
    """Средний вектор частей, нормализованный под косинусную близость."""
    n = len(vecs)
    mean = [sum(v[i] for v in vecs) / n for i in range(len(vecs[0]))]
    norm = math.sqrt(sum(x * x for x in mean)) or 1.0
    return [x / norm for x in mean]


def _is_too_large(exc: Exception) -> bool:
    text = ""
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            text = response.text
        except Exception:
            text = ""
    text = f"{text} {exc}".lower()
    return "too large" in text or "too many tokens" in text or "context length" in text


async def _embed_raw(client: httpx.AsyncClient, text: str) -> list[float]:
    r = await client.post(EMBED_URL, json={"model": EMBED_MODEL, "input": text})
    r.raise_for_status()
    return r.json()["data"][0]["embedding"]


async def _embed_or_split(client: httpx.AsyncClient, text: str, depth: int = 0):
    """Эмбеддинг с рекурсивным делением: плотный текст (код, CJK) не влезает
    в 512 токенов даже на 800 символах, поэтому при отказе часть делится ещё
    раз, вплоть до `depth=3`; векторы усредняются.
    """
    try:
        return await _embed_raw(client, text)
    except Exception:
        if depth >= 3 or len(text) < 160:
            raise
        parts = _split_text(text, max(120, len(text) // 2 + 1))
        if len(parts) < 2:
            raise
        vecs = [await _embed_or_split(client, part, depth + 1) for part in parts]
        _bump("embed_split")
        return _mean_vec(vecs)


async def _embed(text: str):
    if not EMBED_URL:
        return None
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            return await _embed_or_split(client, text)
    except Exception as exc:
        _bump("embed_fail")
        print(f"contextd: embed failed ({type(exc).__name__}: {exc})", flush=True)
        return None


async def _embed_batch(texts: list[str]) -> list:
    """Один POST на пачку. Падает целиком, если хотя бы один текст велик."""
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(EMBED_URL, json={"model": EMBED_MODEL, "input": texts})
        r.raise_for_status()
        data = r.json().get("data") or []
    out: list = [None] * len(texts)
    for pos, row in enumerate(data):
        idx = int(row.get("index", pos))
        if 0 <= idx < len(texts):
            out[idx] = row.get("embedding")
    return out


async def _embed_many(texts: list[str]) -> list:
    """Пачка текстов одним запросом; при сбое — по одному, чтобы не терять всё.

    bge-m3 считает каждый текст независимо, вектор побитово тот же, что у
    `_embed` (проверено: cos=1.00000), но без TCP/JSON на каждый чанк:
    0,374 -> 0,300 с на текст при пачке 16. Если в пачке попался текст длиннее
    лимита модели, падает весь запрос — поэтому фолбэк по одному обязателен.
    """
    if not EMBED_URL or not texts:
        return [None] * len(texts)
    out: list = [None] * len(texts)
    for start in range(0, len(texts), EMBED_MANY):
        part = texts[start:start + EMBED_MANY]
        try:
            got = await _embed_batch(part)
        except Exception as exc:
            print(f"contextd: batch embed failed ({type(exc).__name__}), по одной",
                  flush=True)
            for i, text in enumerate(part):
                out[start + i] = await _embed(text)
            continue
        for i, vec in enumerate(got):
            out[start + i] = vec
    return out


def _payload(fact: dict) -> dict:
    return {
        "text": fact.get("text", ""),
        "topic": fact.get("topic", ""),
        "kind": fact.get("kind", ""),
        "tags": fact.get("tags", ""),
        "pinned": bool(fact.get("pinned", 0)),
    }


async def _rerank_scores(q: str, docs: list[str]) -> list[float] | None:
    """Кросс-энкодер bge-reranker-v2-m3 на GPU (llama.cpp Vulkan, порт 8083).

    Возвращает score в порядке docs либо None — тогда порядок RRF остаётся.
    Падение реранкера не должно ломать recall.
    """
    if not RERANK_URL or not docs:
        return None
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.post(RERANK_URL, json={"query": q, "documents": docs})
            r.raise_for_status()
            res = r.json().get("results") or []
        scores = [0.0] * len(docs)
        for item in res:
            idx = int(item.get("index", -1))
            if 0 <= idx < len(scores):
                scores[idx] = float(item.get("relevance_score", item.get("score", 0.0)))
        return scores
    except Exception as exc:
        print(f"contextd: rerank failed ({exc})", flush=True)
        return None


def _store_vector(fid: int, vec: list[float], payload: dict | None = None) -> None:
    if not _vec_ready:
        _bump("vec_skipped")
        return
    con = _conn()
    try:
        with _lock:
            con.execute("DELETE FROM fact_vec WHERE fact_id=?", (fid,))
            if BACKEND == "postgres":
                con.execute(
                    "INSERT INTO fact_vec(fact_id, embedding) VALUES(?, ?::vector)",
                    (fid, pg_vec_literal(vec)),
                )
            else:
                con.execute(
                    "INSERT INTO fact_vec(fact_id, embedding) VALUES(?,?)",
                    (fid, struct.pack(f"{len(vec)}f", *vec)),
                )
            con.commit()
    except Exception as exc:
        print(f"contextd: vector upsert failed ({exc})", flush=True)
    finally:
        con.close()


def _vec_stats() -> dict:
    """Единственная методика счёта векторов для /health и bench/integrity.py.

    Сирота — строка `fact_vec`, чей `fact_id` отсутствует в `facts`. Раньше
    /health и внешние отчёты считали разными запросами и цифры расходились
    (51 383 против 50 131); теперь формула в одном месте.
    """
    stats = {"facts": 0, "rows": 0, "orphans": 0}
    if not _vec_ready:
        return stats
    con = _conn()
    try:
        stats["facts"] = con.execute("SELECT count(*) c FROM facts").fetchone()["c"]
        try:
            stats["rows"] = con.execute("SELECT count(*) c FROM fact_vec").fetchone()["c"]
            stats["orphans"] = con.execute(
                "SELECT count(*) c FROM fact_vec WHERE fact_id NOT IN (SELECT id FROM facts)"
            ).fetchone()["c"]
        except DB_ERRORS:
            stats["rows"] = stats["orphans"] = None
    finally:
        con.close()
    return stats


def require_token(request: Request) -> None:
    if not TOKEN:
        return
    supplied = request.headers.get("x-context-token", "")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
    if supplied != TOKEN:
        raise HTTPException(status_code=401, detail="invalid or missing token")


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _check_exposure() -> None:
    """Не подниматься с пустым токеном на внешнем адресе.

    Пустой `CONTEXTD_TOKEN` штатно выключает проверку токена — это нужно тестам.
    В бою так нельзя: пропущенная строка в env-файле превращает службу памяти в
    открытую книгу для всей сети. Поэтому смотрим, на каком адресе слушаем:
    loopback (или запуск без `--host`, как у TestClient) — можно, любой другой
    адрес без токена — отказ на старте, с понятным сообщением в журнале.
    """
    if TOKEN:
        return
    host = ""
    argv = sys.argv[1:]
    for i, arg in enumerate(argv):
        if arg == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
        elif arg.startswith("--host="):
            host = arg.split("=", 1)[1]
    if host and host not in LOOPBACK_HOSTS:
        raise RuntimeError(
            "contextd: CONTEXTD_TOKEN пуст, а служба слушает %s — это открытая "
            "память для всей сети. Задайте токен в env-файле или слушайте "
            "127.0.0.1." % host)


class RememberIn(BaseModel):
    text: str = Field(min_length=1)
    topic: str = "general"
    kind: str = "fact"
    tags: str = ""
    source: str = "manual"
    pinned: bool = False
    priority: int | None = None
    embed: bool = True  # False — только FTS, без вектора (следы хода)
    ttl_days: int | None = None      # переопределить срок жизни
    expires_at: str = ""             # явная дата протухания (ISO)
    review_after: str = ""           # явная дата ревью (ISO)
    # Провенанс до чанка: откуда буквально пришла строка. Индексаторы обязаны
    # заполнять хотя бы source_path — иначе из выдачи нельзя открыть источник
    # и проверить, что запись не переврала файл.
    source_path: str = Field("", max_length=512)
    source_line: int = Field(0, ge=0)          # строка начала чанка, 1-based
    episode_id: str = Field("", max_length=128)  # сессия или документ целиком
    source_hash: str = Field("", max_length=128)  # версия файла-источника


class BulkIn(BaseModel):
    items: list[RememberIn]


class SourceVersionIn(BaseModel):
    """Новая версия файла-источника: чанки + хеш содержимого."""

    items: list[RememberIn]
    hash: str = Field("", max_length=128)


class LinkIn(BaseModel):
    """Ручная связь между двумя фактами."""

    src_id: int = Field(ge=1)
    dst_id: int = Field(ge=1)
    kind: str = Field("manual", max_length=32)
    note: str = Field("", max_length=300)


LINK_KINDS = {"related", "supersedes", "contradicts", "duplicate_of", "manual"}


class VerifyIn(BaseModel):
    """Итог перепроверки: confirm — актуально, outdated — больше не правда."""

    ids: list[int] = Field(min_length=1)
    action: str = Field("confirm", max_length=16)
    note: str = Field("", max_length=300)


def _expire_overdue(con: sqlite3.Connection, now_iso: str, limit: int = 2000) -> int:
    """Погасить записи, у которых срок жизни истёк (не удаляя их из базы)."""
    rows = con.execute(
        "SELECT id FROM facts WHERE invalid_at IS NULL AND pinned=0 "
        "AND coalesce(expires_at,'')<>'' AND expires_at<=? LIMIT ?",
        (now_iso, int(limit))).fetchall()
    ids = [int(r["id"]) for r in rows]
    if ids:
        marks = ",".join("?" * len(ids))
        con.execute(f"UPDATE facts SET invalid_at=? WHERE id IN ({marks})",
                    (now_iso, *ids))
    return len(ids)


def _merge_duplicate_pair(con: sqlite3.Connection, keep_id: int, drop_id: int,
                          now_iso: str) -> None:
    """Слить пару дублей: оставить одну живую запись, вторую погасить."""
    rows = {int(r["id"]): dict(r) for r in con.execute(
        "SELECT id, text, tags, hits, pinned, duplicate_count FROM facts "
        "WHERE id IN (?,?)", (int(keep_id), int(drop_id)))}
    if len(rows) != 2:
        return
    keep, drop = rows[int(keep_id)], rows[int(drop_id)]
    text = keep["text"] if len(keep["text"] or "") >= len(drop["text"] or "") \
        else drop["text"]
    tags = " ".join(dict.fromkeys(((keep["tags"] or "") + " " +
                                   (drop["tags"] or "")).split()))
    con.execute(
        "UPDATE facts SET text=?, tags=?, hits=?, pinned=?, "
        "duplicate_count=duplicate_count+?, updated_at=?, verified_at=? WHERE id=?",
        (text, tags, int(keep["hits"] or 0) + int(drop["hits"] or 0),
         1 if (keep["pinned"] or drop["pinned"]) else 0,
         int(drop["duplicate_count"] or 0) + 1, now_iso, now_iso, int(keep_id)))
    con.execute("UPDATE facts SET invalid_at=?, superseded_by=? "
                "WHERE id=? AND invalid_at IS NULL", (now_iso, int(keep_id), int(drop_id)))
    _link_upsert(con, int(keep_id), int(drop_id), "duplicate_of", 1.0,
                 "слито фоновым проходом")


def _maintenance_run(dry_run: bool = False) -> dict:
    """Один проход уборки: дубли по смыслу, протухшее, сироты, FTS."""
    started = _now()
    actions = {"merged": 0, "expired": 0, "hash_orphans_removed": 0,
               "entity_orphans_removed": 0, "links_cleaned": 0,
               "fts_rebuilt": 0, "pairs_checked": 0}
    con = _conn()
    try:
        now = _now()
        marks = ",".join("?" * len(CONSOLIDATE_KINDS))
        rows = con.execute(
            f"SELECT id, text, topic, kind FROM facts WHERE invalid_at IS NULL "
            f"AND pinned=0 AND kind IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*sorted(CONSOLIDATE_KINDS), CONTEXTD_MAINT_PAIRS)).fetchall()
        for row in rows:
            fid = int(row["id"])
            vec_row = con.execute("SELECT embedding FROM fact_vec WHERE fact_id=?",
                                  (fid,)).fetchone()
            if not vec_row or not vec_row["embedding"] or _vec_ready is False:
                continue
            try:
                if BACKEND == "postgres":
                    raw = vec_row["embedding"]
                    vec = ([float(x) for x in raw.strip("[]").split(",")]
                           if isinstance(raw, str) else list(raw))
                else:
                    vec = list(struct.unpack(f"{EMBED_DIM}f", vec_row["embedding"]))
            except (struct.error, ValueError):
                continue
            for cand in _vec_neighbors(con, vec, row["kind"], limit=3, exclude_id=fid):
                if cand["cos"] < CONTEXTD_SEM_DUP:
                    continue
                if (cand["topic"] or "") != (row["topic"] or ""):
                    continue
                if _numbers_of(cand["text"]) != _numbers_of(row["text"]):
                    continue
                keep, drop = sorted((fid, int(cand["id"])))
                if not dry_run:
                    _merge_duplicate_pair(con, keep, drop, now)
                    _log_consolidation(con, "maintenance-merge", keep, drop,
                                       cand["cos"], "дубль по смыслу и числам")
                actions["merged"] += 1
                break
        actions["pairs_checked"] = len(rows)

        overdue = con.execute(
            "SELECT count(*) c FROM facts WHERE invalid_at IS NULL AND pinned=0 "
            "AND coalesce(expires_at,'')<>'' AND expires_at<=?", (now,)).fetchone()["c"]
        if dry_run:
            actions["would_expire"] = overdue
        else:
            actions["expired"] = _expire_overdue(con, now)

        if not dry_run:
            actions["hash_orphans_removed"] = con.execute(
                "DELETE FROM fact_hash WHERE fact_id NOT IN (SELECT id FROM facts)"
            ).rowcount
            actions["entity_orphans_removed"] = con.execute(
                "DELETE FROM fact_entity WHERE fact_id NOT IN (SELECT id FROM facts)"
            ).rowcount
            actions["links_cleaned"] = con.execute(
                "UPDATE fact_link SET invalid_at=? WHERE invalid_at IS NULL AND "
                "(src_id NOT IN (SELECT id FROM facts) "
                " OR dst_id NOT IN (SELECT id FROM facts))", (now,)).rowcount
            facts = con.execute("SELECT count(*) c FROM facts").fetchone()["c"]
            if BACKEND != "postgres":
                fts = con.execute("SELECT count(*) c FROM facts_fts").fetchone()["c"]
                if facts != fts:
                    con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
                    actions["fts_rebuilt"] = 1
        con.commit()
        ok = True
        error = ""
    except Exception as exc:  # проход не должен ронять сервер
        ok, error = False, f"{type(exc).__name__}: {exc}"
        actions["error"] = error
        con.rollback()
    finally:
        con.close()
    finished = _now()
    try:
        con = _conn()
        try:
            con.execute(
                "INSERT INTO maintenance_log(started_at,finished_at,dry_run,actions,ok,error) "
                "VALUES(?,?,?,?,?,?)",
                (started, finished, 1 if dry_run else 0,
                 json.dumps(actions, ensure_ascii=False), 1 if ok else 0, error))
            con.commit()
        finally:
            con.close()
    except DB_ERRORS:
        pass
    return {"ok": ok, "dry_run": dry_run, "actions": actions,
            "started_at": started, "finished_at": finished, "error": error}


async def _maintenance_loop() -> None:
    """Регулярный проход. Первый — через минуту после старта, не на старте."""
    if CONTEXTD_MAINTENANCE_EVERY <= 0:
        print("contextd: maintenance off (CONTEXTD_MAINTENANCE_EVERY=0)", flush=True)
        return
    await asyncio.sleep(60)
    while True:
        try:
            res = await asyncio.to_thread(_maintenance_run, False)
            print(f"contextd: maintenance {json.dumps(res['actions'], ensure_ascii=False)}",
                  flush=True)
        except Exception as exc:
            print(f"contextd: maintenance failed ({exc})", flush=True)
        await asyncio.sleep(max(60, CONTEXTD_MAINTENANCE_EVERY))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _check_exposure()
    init_db()
    global _wake
    _wake = asyncio.Event()
    task = asyncio.create_task(_queue_worker())
    maint = asyncio.create_task(_maintenance_loop())
    try:
        yield
    finally:
        task.cancel()
        maint.cancel()


app = FastAPI(title="Anamnesis", version="0.2.0", lifespan=lifespan)


def _fill_provenance(con, fid: int, item: "RememberIn") -> None:
    """Дозаполнить провенанс уже существующей записи, не трогая непустые поля.

    Нужно для повторов: индексатор, перезаливая тот же чанк, приносит путь и
    строку, которых у записи не было (sha-дубль и «duplicate» выходят раньше
    основного INSERT). Затирать известный источник нельзя — только пустые.
    """
    if not (item.source_path or item.source_line or item.episode_id or item.source_hash):
        return
    con.execute(
        "UPDATE facts SET "
        "source_path=CASE WHEN source_path='' THEN ? ELSE source_path END, "
        "source_line=CASE WHEN source_line=0 THEN ? ELSE source_line END, "
        "episode_id=CASE WHEN episode_id='' THEN ? ELSE episode_id END, "
        "source_hash=CASE WHEN source_hash='' THEN ? ELSE source_hash END "
        "WHERE id=?",
        (item.source_path, item.source_line, item.episode_id, item.source_hash, fid),
    )


async def _remember_one(item: RememberIn, strict: bool = True, sha: str = "",
                        embed: bool = True, pre_vec: list | None = None) -> dict:
    text = " ".join(item.text.split())
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    topic = (item.topic or "general").strip() or "general"
    kind = (item.kind or "fact").strip() or "fact"
    tags = " ".join((item.tags or "").split())
    prio = _priority_for(kind, item.pinned)
    if item.priority is not None:
        prio = max(PRIORITY_MIN, min(PRIORITY_MAX, int(item.priority)))

    # strict=False — для следов хода: обрывок мысли и короткий вывод тула
    # для них норма, а не брак.
    if strict:
        why = _garbage(text, kind)
        if why:
            return {"id": None, "action": "skipped", "reason": why}

    ts = _now()
    # Срок жизни и дата ревью: явное значение > kind > ничего. Старые факты
    # при миграции не трогаем — expires_at остаётся NULL, и они живут как жили.
    expires_at = (item.expires_at or "").strip()
    if not expires_at:
        ttl = item.ttl_days if item.ttl_days is not None else TTL_DAYS_BY_KIND.get(kind)
        if ttl and int(ttl) > 0:
            expires_at = _iso_plus(ts, int(ttl))
    review_after = (item.review_after or "").strip()
    if not review_after:
        rdays = _review_days_for(kind)
        if rdays:
            review_after = _iso_plus(ts, rdays)
    nk = _nkey(text)
    early_vec = None
    con = _conn()
    fid = None
    action = "inserted"
    stored_text = text
    try:
        # 0. точный повтор по содержимому (sha256): один и тот же файл, команда,
        # кусок рассуждения может прийти из разных сессий.
        src = (item.source_path or "").strip()
        if sha:
            # Тот же текст из другого файла — другой факт. Скрипт, скопированный
            # в два скила, не должен получать id первого: иначе `/source` по
            # второму файлу пуст, а его путь склеен в один. Поэтому совпадение
            # по sha засчитывается, когда источник тот же или у старой записи
            # пути ещё нет (заливка до провенанса — дозаполняем).
            hit = con.execute(
                "SELECT h.fact_id, x.source_path FROM fact_hash h "
                "JOIN facts x ON x.id=h.fact_id WHERE h.sha=? AND (x.source_path='' OR x.source_path=?)",
                (sha, src),
            ).fetchone()
            if hit:
                _fill_provenance(con, hit["fact_id"], item)
                # Повторная запись — это и есть подтверждение: индексатор,
                # переславший неизменённый файл, ручается за его содержимое.
                # Без этой ветки verified_at не двигался бы никогда: перезаливка
                # того же текста уходит именно сюда (sha-duplicate).
                con.execute(
                    "UPDATE facts SET verified_at=?, "
                    "review_after=COALESCE(NULLIF(?,''), review_after) WHERE id=?",
                    (ts, review_after or _review_reset(kind, ts), hit["fact_id"]))
                con.execute(
                    "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                    "valid_from=?, revision_count=revision_count+1 "
                    "WHERE id=? AND invalid_at IS NOT NULL", (ts, hit["fact_id"]))
                con.commit()
                return {"id": hit["fact_id"], "action": "sha-duplicate"}
        # Вектор нужен до записи: по смыслу решаем, дубль это или новая
        # версия. Эмбеддинг считаем вне блокировки, чтобы не держать её на HTTP.
        if kind in CONSOLIDATE_KINDS and _vec_ready and embed:
            early_vec = pre_vec if pre_vec is not None else await _embed(text)

        with _lock:
            # 1. тот же факт в другой обёртке («U:», «>», пробелы, [ran tool: …]).
            # Кандидатов может быть несколько: одинаковый текст из разных файлов
            # живёт отдельными записями. Берём с тем же путём; если такого нет —
            # запись без пути (дозаполним); иначе это другой источник, новый факт.
            cands = con.execute(
                "SELECT k.fact_id, x.source_path FROM fact_keys k "
                "JOIN facts x ON x.id=k.fact_id WHERE k.nkey=? ORDER BY x.id", (nk,)
            ).fetchall()
            hit = None
            if cands:
                same = [c for c in cands if src and c["source_path"] == src]
                blank = [c for c in cands if not c["source_path"]]
                if same:
                    hit = same[0]
                elif not src:
                    hit = cands[0]
                elif blank:
                    hit = blank[0]
            if hit:
                fid = hit["fact_id"]
                con.execute(
                    "UPDATE facts SET updated_at=?, verified_at=?, "
                    "tags=CASE WHEN tags='' THEN ? ELSE tags END, "
                    "pinned=CASE WHEN ? > pinned THEN ? ELSE pinned END, "
                    "priority=CASE WHEN ? > priority THEN ? ELSE priority END, "
                    "duplicate_count=duplicate_count+1, "
                    "expires_at=COALESCE(NULLIF(?,''), expires_at), "
                    "review_after=COALESCE(NULLIF(?,''), review_after) WHERE id=?",
                    (ts, ts, tags, 1 if item.pinned else 0, 1 if item.pinned else 0,
                     prio, prio, expires_at, review_after, fid),
                )
                # Вернувшийся текст — снова правда: при откате версии или
                # повторной публикации того же содержимого чанк обязан стать
                # живым, иначе файл «есть», а память молчит.
                con.execute(
                    "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                    "valid_from=?, revision_count=revision_count+1 "
                    "WHERE id=? AND invalid_at IS NOT NULL", (ts, fid))

                _fill_provenance(con, fid, item)
                con.commit()
                if sha:
                    con.execute(
                        "INSERT INTO fact_hash(sha,fact_id,kind,created_at) VALUES(?,?,?,?) "
                        "ON CONFLICT DO NOTHING",
                        (sha, fid, kind, ts),
                    )
                    con.commit()
                return {"id": fid, "action": "duplicate"}

            # 1.5. Смысловая консолидация: в точном тексте общего может не быть,
            # а утверждение то же. Дубль сливаем без новой строки, версию
            # помечаем для вытеснения ниже, противоречие связываем после вставки.
            semantic = None
            if early_vec is not None:
                semantic = _semantic_decision(con, text, early_vec, kind, topic)
                if semantic and semantic["action"] == "semantic-duplicate":
                    old_id = int(semantic["old_id"])
                    con.execute(
                        "UPDATE facts SET updated_at=?, verified_at=?, "
                        "duplicate_count=duplicate_count+1, "
                        "pinned=CASE WHEN ? > pinned THEN ? ELSE pinned END, "
                        "priority=CASE WHEN ? > priority THEN ? ELSE priority END, "
                        "review_after=COALESCE(NULLIF(?,''), review_after) WHERE id=?",
                        (ts, ts, 1 if item.pinned else 0, 1 if item.pinned else 0,
                         prio, prio,
                         review_after or _review_reset(kind, ts), old_id))
                    _fill_provenance(con, old_id, item)
                    _log_consolidation(con, "semantic-duplicate", old_id, old_id,
                                       semantic["score"],
                                       "одно утверждение другими словами")
                    con.commit()
                    return {"id": old_id, "action": "semantic-duplicate"}

            # 2. почти-дубль. Разбор до записи, потому что от смысла зависит,
            #    слить это в старую строку или погасить её. «Тот же факт другими
            #    словами» (один текст — надмножество другого) сливаем. Другое
            #    утверждение в той же теме (изменилось число, адрес, вывод) —
            #    не дубль, а новая версия: старую гасим, новую пишем отдельно.
            old = _near_dup(con, text, kind) if kind in NEAR_DUP_KINDS else None
            supersede: int | None = None
            if old is not None:
                old_id, old_text, old_tags = old["id"], old["text"], old["tags"]
                # «Тот же факт, дописанный хвостом»: основы слов короткого
                # текста целиком входят в длинный. Сравниваем МНОЖЕСТВА основ,
                # а не sha-ключи: _nkey — хеш, подстрокой он не проверяется.
                a_st, b_st = _stems(old_text), _stems(text)
                small, big = (a_st, b_st) if len(a_st) <= len(b_st) else (b_st, a_st)
                # Числа _stems теряет (KCAS-1200M и KCAS-450M дают одну основу),
                # поэтому сверяем их отдельно: «6 записей» и «16 записей» — это
                # разные утверждения, а не дописанный хвост. Иначе новая версия
                # молча склеится со старой и её содержимое пропадёт.
                n_old = sorted(re.findall(r"\d+", old_text or ""))
                n_new = sorted(re.findall(r"\d+", text))
                if small and small <= big and n_old == n_new:
                    merged_tags = " ".join(dict.fromkeys((old_tags + " " + tags).split()))
                    keep = text if len(text) > len(old_text) else old_text
                    con.execute(
                        "UPDATE facts SET text=?, tags=?, updated_at=?, verified_at=?, "
                        "pinned=CASE WHEN ? > pinned THEN ? ELSE pinned END, "
                        "priority=CASE WHEN ? > priority THEN ? ELSE priority END, "
                        "duplicate_count=duplicate_count+1 WHERE id=?",
                        (keep, merged_tags, ts, ts, 1 if item.pinned else 0,
                         1 if item.pinned else 0, prio, prio, old_id),
                    )
                    con.execute(
                        "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                        "valid_from=?, revision_count=revision_count+1 "
                        "WHERE id=? AND invalid_at IS NOT NULL", (ts, old_id))
                    con.execute(
                        "INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?) "
                        "ON CONFLICT(fact_id) DO UPDATE SET nkey=excluded.nkey, kind=excluded.kind",
                        (old_id, _nkey(keep), kind),
                    )
                    con.commit()
                    fid, action, stored_text = old_id, "merged", keep
                    _index_entities(con, old_id, keep)
                elif (old["topic"] or "") == topic and kind in SUPERSEDE_KINDS:
                    supersede = old_id

            if supersede is None and semantic and \
                    semantic.get("action") == "semantic-supersede":
                supersede = int(semantic["old_id"])
            contradicts = (int(semantic["old_id"]) if semantic
                           and semantic.get("action") == "contradicts" else None)

            if fid is None:
                conflict_target = (
                    "(topic,kind,(md5(text)),source_path)"
                    if BACKEND == "postgres"
                    else "(topic,kind,text,source_path)"
                )
                cur = con.execute(
                    "INSERT INTO facts(topic,kind,text,tags,source,pinned,priority,"
                    "created_at,updated_at,valid_from,expires_at,review_after,verified_at,"
                    "source_path,source_line,episode_id,source_hash) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    f"ON CONFLICT{conflict_target} DO UPDATE SET "
                    "tags=excluded.tags, source=excluded.source, "
                    "pinned=CASE WHEN excluded.pinned > facts.pinned "
                    "THEN excluded.pinned ELSE facts.pinned END, "
                    "priority=CASE WHEN excluded.priority > facts.priority "
                    "THEN excluded.priority ELSE facts.priority END, "
                    "updated_at=excluded.updated_at, "
                    "expires_at=COALESCE(excluded.expires_at, facts.expires_at), "
                    "review_after=COALESCE(excluded.review_after, facts.review_after), "
                    # Запись пришла снова — она подтверждена заново, таймер ревью
                    # начинается с этого момента, а не с первого появления.
                    "verified_at=excluded.verified_at, "
                    # Повторная запись без провенанса не должна затирать уже
                    # известный источник: «приехало из чата» не отменяет того,
                    # что раньше запись пришла из конкретного файла.
                    "source_path=CASE WHEN excluded.source_path<>'' "
                    "THEN excluded.source_path ELSE facts.source_path END, "
                    "source_line=CASE WHEN excluded.source_line>0 "
                    "THEN excluded.source_line ELSE facts.source_line END, "
                    "episode_id=CASE WHEN excluded.episode_id<>'' "
                    "THEN excluded.episode_id ELSE facts.episode_id END, "
                    # Версия источника обновляется вместе с содержимым файла, но
                    # пришедший текст без хеша не должен стирать известную версию.
                    "source_hash=CASE WHEN excluded.source_hash<>'' "
                    "THEN excluded.source_hash ELSE facts.source_hash END "
                    "RETURNING id, (created_at = ?) AS created",
                    (topic, kind, text, tags, item.source, 1 if item.pinned else 0,
                     prio, ts, ts, ts, expires_at or None, review_after or None, ts,
                     item.source_path or "", int(item.source_line or 0),
                     item.episode_id or "", item.source_hash or "", ts),
                )
                row = cur.fetchone()
                fid = row["id"]
                action = "inserted" if row["created"] else "updated"
                con.execute(
                    "INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?) "
                    "ON CONFLICT(fact_id) DO UPDATE SET nkey=excluded.nkey, kind=excluded.kind",
                    (fid, nk, kind),
                )
                _index_entities(con, fid, text)
                if kind in CONSOLIDATE_KINDS:
                    _link_auto(con, fid, text, topic)
                if contradicts:
                    _link_upsert(con, fid, contradicts, "contradicts",
                                 confidence=float((semantic or {}).get("score") or 0),
                                 note="похожий смысл, другие числа")
                con.commit()
                if supersede is not None:
                    prev = con.execute(
                        "SELECT revision_count FROM facts WHERE id=?", (supersede,)
                    ).fetchone()
                    con.execute(
                        "UPDATE facts SET invalid_at=?, superseded_by=? "
                        "WHERE id=? AND invalid_at IS NULL",
                        (ts, fid, supersede),
                    )
                    # revision_count растёт у новой версии: 0 — исходное
                    # утверждение, 1 — первая правка, 2 — вторая. По нему
                    # видно, сколько раз факт переписывали, не открывая историю.
                    con.execute(
                        "UPDATE facts SET revision_count=? WHERE id=?",
                        ((prev["revision_count"] if prev else 0) + 1, fid),
                    )
                    _link_upsert(con, fid, supersede, "supersedes", 1.0,
                                 "новая версия утверждения")
                    if semantic and semantic.get("action") == "semantic-supersede":
                        _log_consolidation(con, "semantic-supersede", fid, supersede,
                                           semantic["score"],
                                           "смысл тот же, значение другое")
                        action = "semantic-supersede"
                    else:
                        action = "superseded"
                    con.commit()
        if sha and fid:
            con.execute(
                "INSERT INTO fact_hash(sha,fact_id,kind,created_at) VALUES(?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (sha, fid, kind, ts),
            )
            con.commit()
    finally:
        con.close()

    if embed:
        if pre_vec is not None and stored_text == text:
            vec = pre_vec
        elif early_vec is not None and stored_text == text:
            vec = early_vec
        else:
            vec = await _embed(stored_text)
        if vec is not None:
            _store_vector(
                fid,
                vec,
                {"text": stored_text, "topic": topic, "kind": kind, "tags": tags,
                 "pinned": bool(item.pinned)},
            )
    return {"id": fid, "action": action, "priority": prio}


def _near_dup(con: sqlite3.Connection, text: str, kind: str,
              threshold: float = 0.9) -> sqlite3.Row | None:
    """Самый похожий факт того же kind выше порога. Кандидаты — через FTS.

    Числа из сравнения исключены: «порог 0.72» и «порог 0.85» — это одна и та
    же фраза с новым значением, и по основам слов она совпадает на 1.0. Если
    оставить числа в жаккаре, две — единственные — различающиеся основы дают
    0.75 и порог никогда не берётся: вытеснение старой версии не срабатывает
    там, где задумано. Сверка самих чисел идёт отдельно, в _remember_one.
    """
    def _nostr(st: set[str]) -> set[str]:
        return {s for s in st if not any(ch.isdigit() for ch in s)}

    stems = _nostr(_stems(text))
    if len(stems) < 5:
        return None
    try:
        if BACKEND == "postgres":
            tq = pg_tsquery(sorted(stems)[:12], prefix=True)
            rows = con.execute(
                "SELECT f.id, f.text, f.tags, f.topic FROM fact_search fs "
                "JOIN facts f ON f.id = fs.fact_id "
                "WHERE fs.document @@ to_tsquery('simple', ?) AND f.kind = ? "
                "AND f.text <> ? AND f.invalid_at IS NULL "
                "ORDER BY ts_rank_cd(fs.document, to_tsquery('simple', ?)) DESC LIMIT 8",
                (tq, kind, text, tq),
            ).fetchall()
        else:
            query = " OR ".join(f'"{s}"*' for s in sorted(stems)[:12])
            rows = con.execute(
                "SELECT f.id, f.text, f.tags, f.topic FROM facts_fts "
                "JOIN facts f ON f.id = facts_fts.rowid "
                "WHERE facts_fts MATCH ? AND f.kind = ? AND f.text <> ? AND f.invalid_at IS NULL "
                "ORDER BY rank LIMIT 8",
                (query, kind, text),
            ).fetchall()
    except DB_ERRORS:
        return None
    best, best_score = None, threshold
    for r in rows:
        score = _jaccard(stems, _nostr(_stems(r["text"])))
        if score >= best_score:
            best, best_score = r, score
    return best


def _numbers_of(text: str) -> list[str]:
    """Числа записи в порядке возрастания: «45» и «50» — разные утверждения."""
    return sorted(re.findall(r"\d+(?:[.,]\d+)?", text or ""))


def _log_consolidation(con: sqlite3.Connection, action: str, fact_id: int | None,
                       other_id: int | None, score: float, note: str = "") -> None:
    con.execute(
        "INSERT INTO consolidation_log(created_at,action,fact_id,other_id,score,note) "
        "VALUES(?,?,?,?,?,?)",
        (_now(), action, fact_id, other_id, round(float(score), 4), note))


def _vec_neighbors(con: sqlite3.Connection, vec: list[float], kind: str,
                   limit: int = 6, exclude_id: int = 0) -> list[dict]:
    """Ближайшие по смыслу живые записи того же kind (исключая саму запись)."""
    if not _vec_ready or not vec:
        return []
    try:
        if BACKEND == "postgres":
            cur = con.execute(
                "SELECT fact_id, (embedding <-> ?::vector) AS distance FROM fact_vec "
                "ORDER BY distance LIMIT ?",
                (pg_vec_literal(vec), max(limit * 4, 12)))
        else:
            cur = con.execute(
                "SELECT fact_id, distance FROM fact_vec WHERE embedding MATCH ? AND k = ? "
                "ORDER BY distance", (struct.pack(f"{len(vec)}f", *vec), max(limit * 4, 12)))
    except DB_ERRORS:
        return []
    out: list[dict] = []
    for row in cur:
        fid = int(row["fact_id"])
        if fid == int(exclude_id):
            continue
        fact = con.execute(
            "SELECT id, text, topic, kind, invalid_at FROM facts WHERE id=?",
            (fid,)).fetchone()
        if fact is None or fact["invalid_at"] or fact["kind"] != kind:
            continue
        # vec0 без метрики — это L2; векторы эмбеддера единичные, поэтому
        # cos = 1 - d²/2. Формула `1 - d` давала заниженную близость и глушила
        # консолидацию (замер на проде: реальный cos 0.945 → 0.669).
        dist = float(row["distance"])
        out.append({"id": fid, "text": fact["text"] or "", "topic": fact["topic"] or "",
                    "cos": 1.0 - (dist * dist) / 2.0})
        if len(out) >= limit:
            break
    return out


def _semantic_decision(con: sqlite3.Connection, text: str, vec: list[float],
                       kind: str, topic: str) -> dict | None:
    """Что делать с новой записью по смыслу: слить, погасить старую или связать.

    Решение принимает только векторная близость + совпадение чисел:
    * те же числа и очень близкий смысл → это дубль, новый текст не нужен;
    * тот же смысл, другие числа, тип умеет вытеснение → новая версия;
    * тот же смысл, другие числа, обычный факт → противоречие, обе записи живы
      (два устройства с почти одинаковым описанием — не версия друг друга).
    """
    if kind not in CONSOLIDATE_KINDS or not vec:
        return None
    numbers = _numbers_of(text)
    for cand in _vec_neighbors(con, vec, kind, limit=8):
        if cand["cos"] < CONTEXTD_SEM_NEAR:
            break
        same_numbers = _numbers_of(cand["text"]) == numbers
        same_topic = (cand["topic"] or "") == (topic or "")
        if cand["cos"] >= CONTEXTD_SEM_DUP and same_numbers and same_topic:
            return {"action": "semantic-duplicate", "old_id": cand["id"],
                    "score": cand["cos"]}
        if not same_numbers and same_topic:
            if kind in SUPERSEDE_KINDS:
                return {"action": "semantic-supersede", "old_id": cand["id"],
                        "score": cand["cos"]}
            if kind == "fact":
                return {"action": "contradicts", "old_id": cand["id"],
                        "score": cand["cos"]}
    return None


def _link_upsert(con: sqlite3.Connection, src_id: int, dst_id: int, kind: str,
                 confidence: float = 0.0, note: str = "") -> int | None:
    """Создать связь (идемпотентно). related — неориентированная."""
    if int(src_id) == int(dst_id):
        return None
    if kind == "related":
        src_id, dst_id = sorted((int(src_id), int(dst_id)))
    con.execute(
        "INSERT INTO fact_link(src_id,dst_id,kind,confidence,note,created_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (int(src_id), int(dst_id), kind, round(float(confidence), 3), note, _now()))
    row = con.execute(
        "SELECT id FROM fact_link WHERE src_id=? AND dst_id=? AND kind=? "
        "AND invalid_at IS NULL", (int(src_id), int(dst_id), kind)).fetchone()
    return int(row["id"]) if row else None


def _link_auto(con: sqlite3.Connection, fid: int, text: str, topic: str = "") -> int:
    """Связать запись с соседями по общим редким сущностям (до 3 связей related).

    Вызывается только для отдельных утверждений (CONSOLIDATE_KINDS): чанки
    файлов и история чата автоматически не связываются — иначе одна переиндексация
    скилов дает десятки тысяч рёбер, в которых тонет смысл.
    """
    # _entities отдаёт (тип, значение): в связь идёт значение, не тип.
    names = [value for _etype, value in _entities(text)]
    if len(names) < 2:
        return 0
    marks = ",".join("?" * len(names))
    try:
        rows = con.execute(
            f"SELECT fe.fact_id, count(*) c FROM fact_entity fe "
            f"JOIN facts f ON f.id=fe.fact_id "
            f"WHERE fe.entity IN ({marks}) AND fe.fact_id<>? AND f.invalid_at IS NULL "
            f"AND f.kind IN (?,?,?,?) AND f.topic=? "
            f"AND (SELECT count(*) FROM fact_entity x WHERE x.entity=fe.entity) <= ? "
            f"GROUP BY fe.fact_id HAVING count(*)>=2 ORDER BY count(*) DESC LIMIT 3",
            (*names, int(fid), *sorted(CONSOLIDATE_KINDS), topic,
             CONTEXTD_LINK_DF_MAX)).fetchall()
    except DB_ERRORS:
        return 0
    made = 0
    for row in rows:
        _link_upsert(con, fid, int(row["fact_id"]), "related",
                     confidence=min(1.0, int(row["c"]) / max(2, len(names))),
                     note="общие редкие сущности")
        made += 1
    return made


@app.get("/health")
async def health():
    con = _conn()
    try:
        facts = con.execute("SELECT COUNT(*) c FROM facts").fetchone()["c"]
        pinned = con.execute("SELECT COUNT(*) c FROM facts WHERE pinned=1").fetchone()["c"]
        # Протухшее и просроченное ревью — два разных счётчика: первое уже не
        # выдаётся, второе ещё выдаётся, но просит внимания. Смешивать их нельзя,
        # иначе «память гниёт» не отличить от «память работает».
        now_iso = _now()
        expired = con.execute(
            "SELECT COUNT(*) c FROM facts "
            "WHERE expires_at IS NOT NULL AND expires_at<>'' AND expires_at <= ?",
            (now_iso,),
        ).fetchone()["c"]
        due_review = con.execute(
            "SELECT COUNT(*) c FROM facts WHERE review_after IS NOT NULL AND review_after<>'' "
            "AND review_after <= ? AND invalid_at IS NULL",
            (now_iso,),
        ).fetchone()["c"]
        with_ttl = con.execute(
            "SELECT COUNT(*) c FROM facts WHERE expires_at IS NOT NULL AND expires_at<>''"
        ).fetchone()["c"]
        # Сущности: сколько строк и сколько фактов ещё не индексировано.
        # entities_pending > 0 после деплоя — норма до первого бэкфилла.
        try:
            ent_rows = con.execute("SELECT COUNT(*) c FROM fact_entity").fetchone()["c"]
            entities_pending = con.execute(
                "SELECT COUNT(*) c FROM facts WHERE ent_at IS NULL").fetchone()["c"]
        except DB_ERRORS:
            ent_rows = entities_pending = None
    finally:
        con.close()
    vec_stats = _vec_stats()
    vec_rows = vec_stats["rows"]
    vec_orphans = vec_stats["orphans"]
    return {
        "ok": True,
        "facts": facts,
        "pinned": pinned,
        "expired": expired,
        "due_review": due_review,
        "with_ttl": with_ttl,
        "entities": ent_rows,
        "entities_pending": entities_pending,
        "vectors": bool(EMBED_URL and _vec_ready),
        "backend": BACKEND,
        "sqlite_vec": bool(_vec_ready and BACKEND == "sqlite"),
        "pgvector": bool(_vec_ready and BACKEND == "postgres"),
        "vec_error": _vec_error,
        "vec_rows": vec_rows,
        "vec_orphans": vec_orphans,
        "metrics": dict(_metrics),
        # Какой моделью считаны векторы и не разошлась ли она с env. Без этих
        # двух полей «почему выдача стала мусорной» не диагностируется.
        "embed_model": EMBED_MODEL,
        "embed_dim": EMBED_DIM,
        "embed_model_stored": EMBED_MODEL_STORED or None,
        "embed_dim_stored": EMBED_DIM_STORED or None,
        "embed_mismatch": EMBED_MISMATCH,
        "db": (PG_DSN.split("@")[-1] if BACKEND == "postgres" else DB_PATH),
    }


@app.get("/stats", dependencies=[Depends(require_token)])
def stats(topics: int | None = Query(None)):
    """Счётчики и темы для MCP-фасада: тот же контракт, что у ctxagent.stats().

    Раньше ctxagent читал эти числа из SQLite напрямую. После переезда на
    PostgreSQL источник один — этот HTTP-эндпоинт. ``topics<=0`` означает все
    темы (ctxagent отдаёт по умолчанию верхние 40, чтобы не раздувать контекст).
    """
    con = _conn()
    try:
        total = int(con.execute("SELECT count(*) c FROM facts").fetchone()["c"])
        pinned = int(con.execute(
            "SELECT count(*) c FROM facts WHERE pinned=1").fetchone()["c"])
        rows = con.execute(
            "SELECT topic, count(*) c FROM facts GROUP BY topic "
            "ORDER BY count(*) DESC").fetchall()
    finally:
        con.close()
    limit = 40 if topics is None else int(topics)
    shown = rows if limit <= 0 else rows[:limit]
    return {
        "ok": True,
        "facts": total,
        "pinned": pinned,
        "topics": [[row["topic"], int(row["c"])] for row in shown],
        "topics_total": len(rows),
        "topics_shown": len(shown),
    }


@app.post("/remember", dependencies=[Depends(require_token)])
async def remember(item: RememberIn):
    res = await _remember_one(item)
    return {"ok": True, **res}


@app.post("/remember_bulk", dependencies=[Depends(require_token)])
async def remember_bulk(body: BulkIn):
    out = []
    for item in body.items:
        out.append(await _remember_one(item))
    return {"ok": True, "count": len(out), "items": out}


# --- приём в очередь (/ingest) --------------------------------------------------
# Хук агента не должен ждать эмбеддинг: /ingest только пишет пачку в очередь и
# отвечает за миллисекунды, а тяжёлое (эмбеддинг, поиск дублей) тянет воркер
# внутри того же процесса. Очередь переживает рестарт: незавершённые задачи
# возвращаются в 'new' в _migrate(), порядок — по prio (важное раньше).

PAYLOAD_KEYS = ("text", "topic", "kind", "tags", "source", "pinned", "priority",
                "embed", "source_path", "source_line", "episode_id", "source_hash")


class IngestItem(BaseModel):
    text: str = Field(min_length=1)
    topic: str = "general"
    kind: str = "chat"
    tags: str = ""
    source: str = "chat-index"
    sha: str = ""
    priority: int | None = None
    embed: bool = True
    source_path: str = Field("", max_length=512)
    source_line: int = Field(0, ge=0)
    episode_id: str = Field("", max_length=128)
    source_hash: str = Field("", max_length=128)


class IngestIn(BaseModel):
    items: list[IngestItem]


Q_CLAIM_BATCH = int(os.environ.get("CONTEXTD_Q_BATCH", "16"))


def _claim(n: int) -> list:
    """Взять до n задач. Битую строку снимаем с разбора, а не вешаем в running.

    Раньше `state='running'` коммитился для всей пачки, и только потом шёл
    `json.loads`. Один испорченный payload ронял разбор всей пачки: строки
    висели в `running` до рестарта, `_migrate` возвращал их в `new`, и цикл
    повторялся на каждом старте. Поэтому сначала разбираем, потом помечаем:
    нечитаемое — в `error` с причиной, остальное — в работу.
    """
    con = _conn()
    try:
        with _lock:
            rows = con.execute(
                "SELECT id, payload FROM ingest_queue WHERE state='new' "
                "ORDER BY prio DESC, id LIMIT ?", (n,)
            ).fetchall()
            if not rows:
                return []
            parsed: list = []
            bad: list = []
            for r in rows:
                try:
                    payload = json.loads(r["payload"])
                except ValueError:
                    bad.append((r["id"], "bad payload: not JSON"))
                    continue
                if not isinstance(payload, dict):
                    bad.append((r["id"], "bad payload: not an object"))
                    continue
                parsed.append((int(r["id"]), payload))
            if bad:
                ts = _now()
                con.executemany(
                    "UPDATE ingest_queue SET state='error', err=?, finished_at=? WHERE id=?",
                    [(err, ts, qid) for qid, err in bad],
                )
            if parsed:
                con.executemany(
                    "UPDATE ingest_queue SET state='running', started_at=?, tries=tries+1 "
                    "WHERE id=?",
                    [(_now(), qid) for qid, _ in parsed],
                )
            con.commit()
        return parsed
    finally:
        con.close()


def _tries(qid: int) -> int:
    con = _conn()
    try:
        row = con.execute("SELECT tries FROM ingest_queue WHERE id=?", (qid,)).fetchone()
        return int(row["tries"]) if row else 0
    finally:
        con.close()


def _queue_mark(qid: int, state: str, err: str = "") -> None:
    con = _conn()
    try:
        with _lock:
            if state == "done":
                # Успешно разобранная строка больше не нужна: факт уже в facts,
                # а копия payload в очереди только раздувает базу (на боевой —
                # 927 МБ журнала против 61 МБ текста самих фактов).
                con.execute("DELETE FROM ingest_queue WHERE id=?", (qid,))
            else:
                con.execute("UPDATE ingest_queue SET state=?, err=?, finished_at=? WHERE id=?",
                            (state, err, _now(), qid))
            con.commit()
    except Exception as exc:
        print(f"contextd: queue mark failed ({exc})", flush=True)
    finally:
        con.close()


QUEUE_PRUNE_EVERY = float(os.environ.get("CONTEXTD_QUEUE_PRUNE_EVERY", "600"))


def _queue_prune_pass() -> int:
    """Снос хвоста своей короткой транзакцией — для вызова из воркера."""
    con = _conn()
    try:
        with _lock:
            n = _queue_prune(con)
            con.commit()
        return n
    finally:
        con.close()


async def _queue_worker() -> None:
    print("contextd: ingest worker up", flush=True)
    pruned_at = time.monotonic()
    while True:
        try:
            batch = _claim(Q_CLAIM_BATCH)
        except Exception as exc:
            print(f"contextd: queue claim failed ({exc})", flush=True)
            await asyncio.sleep(2)
            continue
        if not batch:
            if QUEUE_PRUNE_EVERY > 0 and time.monotonic() - pruned_at >= QUEUE_PRUNE_EVERY:
                pruned_at = time.monotonic()
                try:
                    n = _queue_prune_pass()
                    if n:
                        print(f"contextd: queue pruned {n} stale rows", flush=True)
                except Exception as exc:
                    print(f"contextd: queue prune failed ({exc})", flush=True)
            try:
                await asyncio.wait_for(_wake.wait(), timeout=2.0)
            except Exception:
                pass
            _wake.clear()
            continue
        texts = [" ".join(item.get("text", "").split())
                 if item.get("embed", True) else "" for _, item in batch]
        vecs: list = [None] * len(batch)
        need = [i for i, t in enumerate(texts) if t]
        if need:
            try:
                got = await _embed_many([texts[i] for i in need])
                for pos, i in enumerate(need):
                    vecs[i] = got[pos]
            except Exception as exc:
                print(f"contextd: batch embed failed ({exc}), по одной", flush=True)
        try:
            for pos, (qid, item) in enumerate(batch):
                try:
                    args = {k: item[k] for k in PAYLOAD_KEYS if k in item}
                    await _remember_one(
                        RememberIn(**args),
                        strict=item.get("kind") not in TRACE_KINDS and item.get("kind") != "chat",
                        sha=item.get("sha") or "",
                        embed=bool(item.get("embed", True)),
                        pre_vec=vecs[pos],
                    )
                    _queue_mark(qid, "done")
                except Exception as exc:
                    print(f"contextd: ingest failed ({exc})", flush=True)
                    _queue_mark(qid, "error" if _tries(qid) >= 3 else "new",
                                f"{type(exc).__name__}: {exc}"[:400])
        finally:
            pass


@app.post("/ingest", dependencies=[Depends(require_token)])
async def ingest(body: IngestIn):
    """Принять пачку и поставить в очередь. Тело — только запись в SQLite."""
    ts = _now()
    rows = []
    for it in body.items:
        text = " ".join(it.text.split())
        if not text:
            continue
        prio = it.priority if it.priority is not None else _priority_for(it.kind, False)
        prio = max(PRIORITY_MIN, min(PRIORITY_MAX, int(prio)))
        rows.append((json.dumps(
            {"text": text, "topic": it.topic, "kind": it.kind, "tags": it.tags,
             "source": it.source, "sha": it.sha, "priority": prio,
             "embed": bool(it.embed), "source_path": it.source_path,
             "source_line": it.source_line, "episode_id": it.episode_id,
             "source_hash": it.source_hash},
            ensure_ascii=False), prio, ts))
    con = _conn()
    try:
        with _lock:
            con.executemany("INSERT INTO ingest_queue(payload,prio,created_at) VALUES(?,?,?)", rows)
            con.commit()
            depth = con.execute(
                "SELECT COUNT(*) c FROM ingest_queue WHERE state IN ('new','running')"
            ).fetchone()["c"]
    finally:
        con.close()
    _wake.set()
    return {"ok": True, "queued": len(rows), "depth": depth}


@app.get("/ingest/stats", dependencies=[Depends(require_token)])
async def ingest_stats():
    con = _conn()
    try:
        queue = {r["state"]: r["c"] for r in con.execute(
            "SELECT state, COUNT(*) c FROM ingest_queue GROUP BY state")}
        depth = con.execute(
            "SELECT COUNT(*) c FROM ingest_queue WHERE state IN ('new','running')"
        ).fetchone()["c"]
        kinds = {r["kind"]: r["c"] for r in con.execute(
            "SELECT kind, COUNT(*) c FROM facts GROUP BY kind ORDER BY c DESC")}
        bad = con.execute(
            "SELECT id, err FROM ingest_queue WHERE state='error' ORDER BY id DESC LIMIT 5"
        ).fetchall()
    finally:
        con.close()
    return {"ok": True, "queue": queue, "depth": depth, "facts_by_kind": kinds,
            "last_errors": [dict(r) for r in bad]}


@app.post("/reindex", dependencies=[Depends(require_token)])
async def reindex(limit: int = Query(100000, ge=1, le=1000000),
                  force: bool = Query(False)):
    """Досчитать векторы. `force=true` — полный пересчёт с нуля.

    После смены модели эмбеддера старые векторы несовместимы с новыми, поэтому
    инкрементальный режим запрещён: иначе в `fact_vec` окажутся два пространства
    и выдача станет мусорной. `force` стирает векторы и считает заново, заодно
    обновляя записанную модель.
    """
    global EMBED_MISMATCH
    if EMBED_MISMATCH and not force:
        raise HTTPException(
            status_code=400,
            detail=(f"эмбеддер сменился: база считана моделью {EMBED_MODEL_STORED}, "
                    f"сейчас в env {EMBED_MODEL}. Пересчёт векторов: "
                    f"POST /reindex?force=true, либо верните прежнюю модель."))
    if force:
        con = _conn()
        try:
            with _lock:
                try:
                    con.execute("DELETE FROM fact_vec")
                except DB_ERRORS:
                    pass
                _meta_set(con, "embed_model", EMBED_MODEL)
                _meta_set(con, "embed_dim", EMBED_DIM)
                con.commit()
        finally:
            con.close()
        EMBED_MISMATCH = False
    con = _conn()
    try:
        # Повторный /reindex раньше переэмбеддил всю базу с нуля (0,3 с на
        # факт). Теперь при sqlite-vec берём только то, у чего вектора нет.
        # Следы хода (reasoning/tool/trace) пишутся с embed=False и вектора не
        # получают — их пропускаем, иначе досчёт забивает векторный канал
        # мусором и жжёт CPU на десятки тысяч лишних эмбеддингов.
        missing_only = _vec_ready and not force
        trace_marks = ",".join("?" * len(TRACE_KINDS))
        sql = ("SELECT * FROM facts WHERE id NOT IN (SELECT fact_id FROM fact_vec) "
               f"AND kind NOT IN ({trace_marks}) ORDER BY id LIMIT ?" if missing_only
               else "SELECT * FROM facts ORDER BY id LIMIT ?")
        params: tuple = ((*sorted(TRACE_KINDS), limit) if missing_only else (limit,))
        rows = [dict(r) for r in con.execute(sql, params)]
    finally:
        con.close()
    done = 0
    for fact in rows:
        vec = await _embed(fact["text"])
        if vec is None:
            continue
        _store_vector(fact["id"], vec, _payload(fact))
        done += 1
    return {"ok": True, "indexed": done, "total": len(rows), "backend": "sqlite-vec"}


@app.post("/entity_backfill", dependencies=[Depends(require_token)])
def entity_backfill(batch: int = Query(500, ge=50, le=5000),
                    max_batches: int = Query(0, ge=0, le=10000)):
    """Индексирует сущности у фактов, где их ещё не считали (ent_at IS NULL).

    Идемпотентно: повторный вызов на свежей базе вернёт indexed=0, left=0.
    """
    return backfill_entities(batch=batch, max_batches=max_batches)


def _valid_now(fact, as_of: str = "", include_superseded: bool = False,
               include_expired: bool = False, now: str = "") -> bool:
    """Действует ли факт: сейчас, на дату as_of, или вообще когда-либо."""
    if include_superseded:
        return True
    # fact приходит и Row, и dict — обращение к отсутствующей колонке бросает
    # разные исключения, поэтому ловим оба.
    try:
        exp = fact["expires_at"]
    except (IndexError, KeyError):
        exp = None
    if exp and not include_expired and exp <= (now or _now()):
        return False
    vf = fact["valid_from"] or ""
    inv = fact["invalid_at"]
    if not as_of:
        return not inv
    if vf and vf > as_of:
        return False
    return (not inv) or inv > as_of


def _ent_channel(con: sqlite3.Connection, q: str, limit: int, skip_f: str,
                 valid_f: str, exp_f: str, vpar: tuple, epar: tuple,
                 max_df: int = ENT_MAX_DF) -> tuple[dict[int, float], int]:
    """Сущности запроса → {fact_id: суммарный вес}; возвращает (хиты, ключей).

    Это третий канал рядом с FTS и вектором. Нужен ровно для того, что FTS
    ломает: unicode61 делит «PF-450» по дефису, и запрос «PF450» его не находит,
    а _stems режет основу до 4 символов и на кодах не спасает.
    """
    keys = [k for t, k in _entities(q) if ENT_WEIGHT.get(t, 0) > 0][:8]
    if not keys:
        return {}, 0
    ph = ",".join("?" * len(keys))
    # Хаб-фильтр: сущность, встречающаяся в >1% базы, не различает факты.
    df = dict(con.execute(
        f"SELECT entity, COUNT(*) FROM fact_entity WHERE entity IN ({ph}) GROUP BY entity",
        keys).fetchall())
    keys = [k for k in keys if df.get(k, 0) <= max_df]
    if not keys:
        return {}, 0
    ph = ",".join("?" * len(keys))
    cur = con.execute(
        "SELECT fe.fact_id, SUM(fe.weight) AS w FROM fact_entity fe "
        "JOIN facts f ON f.id=fe.fact_id "
        f"WHERE fe.entity IN ({ph}) AND fe.weight > 0" + skip_f + valid_f + exp_f +
        " GROUP BY fe.fact_id ORDER BY w DESC, max(f.updated_at) DESC LIMIT ?",
        (*keys, *vpar, *epar, limit * 3),
    )
    return {int(r["fact_id"]): float(r["w"]) for r in cur}, len(keys)


async def _recall_run(
    q: str = "",
    limit: int = 8,
    budget: int = DEFAULT_BUDGET,
    max_chars: int = 250,
    per_topic: int = 2,
    dedup: bool = True,
    fts_w: float = FTS_W,
    vec_w: float = VEC_W,
    ent_w: float = ENT_W,
    temporal_w: float = TEMPORAL_W,
    recency_w: float = RECENCY_W,
    recency_days: float = RECENCY_DAYS,
    rerank: bool = False,
    rerank_n: int = 12,
    chat_w: float = CHAT_W,
    prio_w: float = PRIO_W,
    rare_w: float = RARE_W,
    rare_df: int = RARE_DF,
    traces: bool = False,
    as_of: str = "",
    include_superseded: bool = False,
    include_expired: bool = False,
    track_hits: bool = True,
    layered: bool = LAYER_MODE_DEFAULT,
    chat_max_chars: int = CHAT_MAX_CHARS,
) -> dict:
    """Гибридный поиск: FTS (OR по словам) + вектор, RRF с весом priority.

    Выдача укладывается в бюджет тремя ограничителями, потому что режет её не
    матч, а размер записей: чанки истории чата по 600–700 символов съедали
    половину бюджета одной строкой и вытесняли остальные.
      max_chars  — обрезка длинного текста по границе слова (база не меняется);
      per_topic  — не больше N записей одной темы, иначе весь бюджет уходит
                   в десяток кусков одного и того же разговора;
      dedup      — почти одинаковые записи (Jaccard основ ≥0.72) отбрасываются.
    Ограничения мягкие: если с ними не набралось limit, второй проход добирает
    остаток без лимита на тему.

    Дефолты 250/2 — не на глаз: сетка 4×3 на 12 запросах с проверкой попадания
    нужного факта дала 12/12 при 250 и 11/12 при 400 и 600; per_topic 2 и 3
    равны по покрытию, у 2 разнообразие тем выше (3.2 против 3.0 на выдаче).

    Тело вынесено из эндпоинта: recall_hook и скрипты зовут его напрямую, а у
    эндпоинта дефолты — объекты Query, и в арифметике они дают TypeError.
    """

    merged: dict[int, list] = {}
    show_traces = bool(traces or TRACES_IN_RECALL)
    skip_f = "" if show_traces else " AND f.kind NOT IN ('reasoning','tool','trace')"
    skip_b = "" if show_traces else " AND kind NOT IN ('reasoning','tool','trace')"
    # Окна валидности. По умолчанию видно только действующее: погашенный факт
    # (старый адрес, отменённое решение) в выдачу не идёт, но и не
    # теряется — as_of показывает состояние на дату, include_superseded всю историю.
    as_of = (as_of or "").strip()
    vpar_f: tuple = ()
    vpar_b: tuple = ()
    if include_superseded:
        valid_f = valid_b = ""
    elif as_of:
        valid_f = " AND f.valid_from <= ? AND (f.invalid_at IS NULL OR f.invalid_at > ?)"
        valid_b = " AND valid_from <= ? AND (invalid_at IS NULL OR invalid_at > ?)"
        vpar_f = vpar_b = (as_of, as_of)
    else:
        valid_f = " AND f.invalid_at IS NULL"
        valid_b = " AND invalid_at IS NULL"
    # Протухшее не отдаётся по умолчанию. TTL — обещание «через N дней этого
    # не будет в контексте»; если фильтра нет, TTL превращается в декорацию.
    # Пустая строка трактуется как «бессрочно»: COALESCE в INSERT её не пишет,
    # но унаследованные данные могли прийти откуда угодно.
    now = _now()
    if include_expired:
        exp_f = exp_b = ""
        epar_f: tuple = ()
        epar_b: tuple = ()
    else:
        exp_f = " AND (f.expires_at IS NULL OR f.expires_at='' OR f.expires_at > ?)"
        exp_b = " AND (expires_at IS NULL OR expires_at='' OR expires_at > ?)"
        epar_f = epar_b = (now,)
    fts_hits = vec_hits = rare_hits = 0
    ent_map: dict[int, float] = {}
    con = _conn()
    try:
        match = _fts_match(q, con)
        if match:
            fts_pool = max(limit * 3, POOL_MIN)
            # BM25 переранжирует более широкий старый пул, но в RRF отдаёт
            # только те же 60 строк: интерфейс канала и его вес не меняются.
            cand_limit = (max(fts_pool, PG_BM25_CANDIDATES)
                          if BACKEND == "postgres" and PG_BM25_RERANK else fts_pool)
            if BACKEND == "postgres":
                # ts_rank_cd не знает IDF: сортируем по сумме ts_rank_cd
                # каждого терма с его IDF-весом.  WHERE идёт по общему
                # OR-match, поэтому кандидаты не теряются.
                rank_sql, rank_params = "", []
                try:
                    rank_sql, rank_params = _pg_fts_rank_plan(con, q, max(rare_df, PG_RANK_DF))
                except DB_ERRORS:
                    pass
                if rank_sql:
                    cur = con.execute(
                        f"SELECT f.*, ({rank_sql}) AS score "
                        "FROM fact_search fs JOIN facts f ON f.id=fs.fact_id "
                        "WHERE fs.document @@ to_tsquery('simple', ?)" + skip_f + valid_f + exp_f +
                        " ORDER BY score DESC, f.id LIMIT ?",
                        (*rank_params, match, *vpar_f, *epar_f, cand_limit),
                    )
                else:
                    cur = con.execute(
                        "SELECT f.*, ts_rank_cd(fs.document, to_tsquery('simple', ?)) AS score "
                        "FROM fact_search fs JOIN facts f ON f.id=fs.fact_id "
                        "WHERE fs.document @@ to_tsquery('simple', ?)" + skip_f + valid_f + exp_f +
                        " ORDER BY score DESC, f.id LIMIT ?",
                        (match, match, *vpar_f, *epar_f, cand_limit),
                    )
            else:
                cur = con.execute(
                    "SELECT f.*, bm25(facts_fts) AS score FROM facts_fts "
                    "JOIN facts f ON f.id=facts_fts.rowid "
                    "WHERE facts_fts MATCH ?" + skip_f + valid_f + exp_f + " ORDER BY score LIMIT ?",
                    (match, *vpar_f, *epar_f, max(limit * 3, POOL_MIN)),
                )
            if BACKEND == "postgres" and PG_BM25_RERANK:
                # Переранжируем только уже отобранный пул: BM25 непрерывен и
                # снимает произвольный выбор среди десятков равных ts_rank_cd.
                rows = list(cur)
                try:
                    cur = _pg_bm25_rerank(
                        con, q, rows,
                        blend=PG_BM25_BLEND if vec_w <= 0 else 0.0,
                    )[:fts_pool]
                except Exception as exc:
                    cur = rows
                    print(f"contextd: bm25 rerank fallback ({type(exc).__name__}: {exc})",
                          flush=True)
            for rank, r in enumerate(cur):
                merged[r["id"]] = [dict(r), fts_w / (60 + rank)]
        else:
            # Пустой запрос — это «дай базовый контекст», а не «последнее».
            # Раньше здесь стоял ORDER BY updated_at DESC, и свежие записи
            # класса code забирали 30 из 50 мест (замер на копии боевой базы:
            # code 30, settings 17, constraint 2). Правила и решения полезнее
            # в начале сессии, чем случайный свежий кусок кода, поэтому
            # порядок по приоритету и частоте обращений, а однотипность
            # ограничена кэпом на kind: иначе 48 мест занимают constraint.
            pool = max(limit * 3, POOL_MIN)
            cap = max(1, math.ceil(pool * EMPTY_KIND_CAP))
            cur = con.execute(
                "SELECT * FROM facts WHERE 1=1" + skip_b + valid_b + exp_b +
                " ORDER BY pinned DESC, priority DESC, hits DESC, updated_at DESC LIMIT ?",
                (*vpar_b, *epar_b, max(pool * 8, 400)),
            )
            picked: list = []
            rest: list = []
            seen: dict[str, int] = {}
            for r in cur:
                k = r["kind"]
                if seen.get(k, 0) < cap:
                    seen[k] = seen.get(k, 0) + 1
                    picked.append(r)
                else:
                    rest.append(r)
            # Чередование по kind, а не пачками. Кэп ограничивает состав пула,
            # но выдача — это первые `limit` строк, и при порядке «сначала все
            # constraint» кэп ничего не меняет: 10 из 20 мест занимали правила.
            # По кругу каждый класс даёт по одной записи, порядок внутри класса
            # сохранён (свежесть и частота обращений).
            groups: dict[str, list] = {}
            for r in picked:
                groups.setdefault(r["kind"], []).append(r)
            mixed: list = []
            while groups:
                for k in list(groups):
                    mixed.append(groups[k].pop(0))
                    if not groups[k]:
                        del groups[k]
            for rank, r in enumerate((mixed + rest)[:pool]):
                merged[r["id"]] = [dict(r), fts_w / (60 + rank)]
        fts_hits = len(merged)
    finally:
        con.close()

    if q.strip() and rare_w > 0:
        # Канал редких термов: слово из двух-тридцати записей — точный указатель,
        # который bm25 размывает в общем OR (см. _rare_terms).
        con = _conn()
        try:
            rare = _rare_terms(q, con, rare_df)
            if rare:
                if BACKEND == "postgres":
                    rmatch = pg_tsquery(rare, prefix=False)
                    cur = con.execute(
                        "SELECT f.*, ts_rank_cd(fs.document, to_tsquery('simple', ?)) AS score "
                        "FROM fact_search fs JOIN facts f ON f.id=fs.fact_id "
                        "WHERE fs.document @@ to_tsquery('simple', ?)" + skip_f + valid_f + exp_f +
                        " ORDER BY score DESC, f.id LIMIT ?",
                        (rmatch, rmatch, *vpar_f, *epar_f, max(limit * 2, POOL_MIN)),
                    )
                    if PG_BM25_RERANK:
                        # SQLite и здесь сортирует bm25(): у редких термов
                        # запрос точный (без префиксных форм).
                        rows = list(cur)
                        try:
                            cur = _pg_bm25_rerank(
                                con, " ".join(rare), rows, prefix_forms=False,
                                blend=PG_BM25_BLEND if vec_w <= 0 else 0.0,
                            )
                        except Exception as exc:
                            cur = rows
                            print("contextd: rare bm25 rerank fallback "
                                  f"({type(exc).__name__}: {exc})", flush=True)
                else:
                    rmatch = " OR ".join(f'"{t}"' for t in rare)
                    cur = con.execute(
                        "SELECT f.* FROM facts_fts JOIN facts f ON f.id=facts_fts.rowid "
                        "WHERE facts_fts MATCH ?" + skip_f + valid_f + exp_f +
                        " ORDER BY bm25(facts_fts) LIMIT ?",
                        (rmatch, *vpar_f, *epar_f, max(limit * 2, POOL_MIN)),
                    )
                for rank, r in enumerate(cur):
                    add = rare_w / (60 + rank)
                    rare_hits += 1
                    if r["id"] in merged:
                        merged[r["id"]][1] += add
                    else:
                        merged[r["id"]] = [dict(r), add]
        finally:
            con.close()

    if q.strip() and vec_w > 0:
        # vec_w=0 обязан означать «канала нет», а не «канал с нулевым вкладом»:
        # иначе найденные вектором записи вливаются в выдачу со скором 0 и молча
        # вытесняют лексические хиты (замер: 152 против 158 попаданий), а
        # эмбеддинг запроса всё равно считается — 412 мс против 157.
        vec = await _embed(q)
        if vec is not None:
            hits: list = []
            if not hits and _vec_ready:
                con = _conn()
                try:
                    if BACKEND == "postgres":
                        cur = con.execute(
                            "SELECT fact_id, (embedding <-> ?::vector) AS distance "
                            "FROM fact_vec ORDER BY distance LIMIT ?",
                            (pg_vec_literal(vec), max(limit * 2, POOL_MIN)),
                        )
                    else:
                        cur = con.execute(
                            "SELECT fact_id, distance FROM fact_vec "
                            "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                            (struct.pack(f"{len(vec)}f", *vec), max(limit * 2, POOL_MIN)),
                        )
                    hits = [(int(r["fact_id"]), 1.0 - float(r["distance"])) for r in cur]
                except Exception as exc:
                    print(f"contextd: vector search failed ({exc})", flush=True)
                finally:
                    con.close()
            vec_hits = len(hits)
            for rank, (fid, _score) in enumerate(hits):
                if fid in merged:
                    merged[fid][1] += vec_w / (60 + rank)
                else:
                    con = _conn()
                    try:
                        fr = con.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
                        if fr and (show_traces or fr["kind"] not in TRACE_KINDS) \
                                and _valid_now(fr, as_of, include_superseded,
                                               include_expired, now):
                            merged[fid] = [dict(fr), vec_w / (60 + rank)]
                    finally:
                        con.close()

    # Третий канал: сущности запроса (коды моделей, адреса, пути, порты).
    # Вливается тем же RRF, поэтому порядок не переворачивает — только
    # добавляет факт, который лексика и вектор не нашли («PF450» ↔ «PF-450»).
    if q.strip() and ent_w > 0:
        con = _conn()
        try:
            ent_map, _ent_keys = _ent_channel(con, q, limit, skip_f, valid_f, exp_f,
                                              vpar_f, epar_f)
            for rank, (fid, _w) in enumerate(ent_map.items()):
                if fid in merged:
                    merged[fid][1] += ent_w / (60 + rank)
                else:
                    fr = con.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
                    if fr:
                        merged[fid] = [dict(fr), ent_w / (60 + rank)]
        finally:
            con.close()

    max_rrf = max((rrf for _, rrf in merged.values()), default=0.0)

    def _score(pair):
        return _final_score(pair, recency_w=recency_w, days=recency_days,
                            chat_w=chat_w, temporal_w=temporal_w,
                            max_rrf=max_rrf, prio_w=prio_w)

    ordered = sorted(merged.values(), key=lambda x: -_score(x))

    if rerank and q.strip() and len(ordered) > 1:
        head = ordered[:max(2, rerank_n)]
        scores = await _rerank_scores(q, [f["text"] or "" for f, _ in head])
        if scores:
            order = sorted(range(len(head)), key=lambda i: -scores[i])
            ordered = [head[i] for i in order] + ordered[len(head):]
    # --- слои: роль записи в ответе, а не возрастная корзина -------------------
    # Бюджет 800 делится 270/330/140/60. Смысл в том, что cluster `chat` — это
    # 25 % базы, и без кэпа он вытесняет правила и рабочую память просто потому,
    # что его больше. Невыбранный остаток течёт вниз: у кого нет кандидатов, тот
    # отдаёт свой кэп следующему.
    fresh_days = float(recency_days)

    def _classify(fact) -> str:
        exp = fact.get("expires_at") or ""
        if include_expired and exp and exp <= now:
            return "L3"
        ra = fact.get("review_after") or ""
        vf = fact.get("valid_from") or ""
        # Просроченная ревизия — тоже L3, но только когда L3 вообще доступен:
        # без include_expired протухшее скрыто, и его квота (60 токенов) должна
        # уйти в L1, а не сгорать на записях, которых в ответе не будет.
        if include_expired and ra and vf:
            # Ревизия просрочена на весь свой интервал: (ra - vf) уже прошёл.
            try:
                d_ra = datetime.fromisoformat(str(ra).replace("Z", "+00:00"))
                d_vf = datetime.fromisoformat(str(vf).replace("Z", "+00:00"))
                if d_ra.tzinfo is None:
                    d_ra = d_ra.replace(tzinfo=timezone.utc)
                if d_vf.tzinfo is None:
                    d_vf = d_vf.replace(tzinfo=timezone.utc)
                if d_ra + (d_ra - d_vf) < datetime.now(timezone.utc):
                    return "L3"
            except Exception:
                pass
        if bool(fact["pinned"]) or str(fact["kind"]) in ("constraint", "decision"):
            return "L0"
        # Граница L1/L2 — тот же recency_days, что и у свежести: два разных
        # определения «свежего» в одном ответе — это баг, который никто не заметит.
        if _age_days(fact) <= fresh_days or int(fact.get("hits") or 0) > 0:
            return "L1"
        return "L2"

    buckets: dict[str, list] = {L: [] for L in LAYER_ORDER}
    flow: list = []          # те же записи, но единым списком в порядке score
    seen_stems: list[set] = []
    dropped_dup = 0
    # Дедуп до слоёв, а не внутри выдачи: один и тот же факт иначе попадает в L0
    # как decision и в L1 как solidified, и Jaccard их не увидит.
    for fact, rrf in ordered:
        st = _stems(fact["text"])
        if dedup and st:
            if any(len(st & prev) / max(1, len(st | prev)) >= 0.72 for prev in seen_stems):
                dropped_dup += 1
                continue
            seen_stems.append(st)
        layer = _classify(fact)
        buckets[layer].append((fact, rrf))
        flow.append((fact, rrf, layer))

    caps = _layer_caps(budget, has_l3=any(buckets["L3"]))
    nominal = _layer_shares(budget)   # доли до слияний и перетока — для поля base
    items, lines, used = [], [], 0
    # Токены считаются на слой, а не на ответ: кэп слоя сравнивается с тем, что
    # потратил он сам, иначе L1 недополучал ровно столько, сколько съел L0
    # (замер: cap 417, а в L1 влезало 220).
    layer_tok: dict[str, int] = {L: 0 for L in LAYER_ORDER}
    layer_n: dict[str, int] = {L: 0 for L in LAYER_ORDER}
    per_topic_count: dict[str, int] = {}
    dropped_topic = 0
    dropped_layer = 0
    dropped_budget = 0
    layer_info: dict[str, dict] = {}

    def _add(fact, rrf, layer: str, cap: int, ignore_topic: bool = False,
             count_drop: bool = True) -> bool:
        """Добавить запись, если она влезает в кэп слоя и в бюджет ответа.

        `ignore_topic` — второй проход снимает лимит на тему (спека §3): выдача
        уже собрана по правилам, и добирать нечего, кроме «ещё из той же темы».
        `count_drop` — добор не считает отброшенных заново, иначе `dropped.layer`
        считает одного кандидата дважды.
        """
        nonlocal used, dropped_topic, dropped_layer, dropped_budget
        if len(items) >= limit:
            return False
        topic = fact["topic"]
        # per_topic=3 для L0 — тоже привилегия режима context: в поиске
        # третья запись одной темы вытесняет чужую, более подходящую.
        pt = LAYER_PER_TOPIC.get(layer, per_topic) if layered else per_topic
        if not ignore_topic and per_topic_count.get(topic, 0) >= pt:
            dropped_topic += 1
            return False
        # В поиске границу задаёт max_chars запроса: слойный кэп тут резал бы
        # тексты до 180–220 символов и выбрасывал хвосты, где лежит ответ
        # (7 попаданий из 220 на gold-200).
        chars = max_chars if not layered else min(max_chars, LAYER_CHARS[layer])
        if fact["kind"] == "chat" and chat_max_chars > chars:
            # Замер 09.12.2026 (docs/research/chat-chunking.md): при лимите 250
            # hits@5 по реальным вопросам 0.20, при 900 — 0.64, латентность та же.
            chars = chat_max_chars
        text = _shorten(fact["text"], chars)
        line = f"[{topic}/{fact['kind']}] {text}"
        if layered:
            # LLM-потребитель context читает строки, а не JSON: без маркера он
            # не отличает правило L0 от архива L2 и не знает возраста.
            line += f"  \u27e8{layer}\u00b7{int(_age_days(fact))}d\u27e9"
        if fact["tags"]:
            line += "  #" + " #".join(fact["tags"].split())
        cost = _tokens(line)
        if layer_tok[layer] + cost > cap or (layered and layer_n[layer] >= LAYER_MAX_N[layer]):
            if count_drop:
                dropped_layer += 1
            return False
        if used + cost > budget and items:
            if count_drop:
                dropped_budget += 1
            return False
        used += cost
        layer_tok[layer] += cost
        layer_n[layer] += 1
        per_topic_count[topic] = per_topic_count.get(topic, 0) + 1
        items.append(
            {
                "id": fact["id"],
                "topic": topic,
                "kind": fact["kind"],
                "text": text,
                # cropped остаётся булевым «текст короче исходного» — старые
                # потребители читают его как раньше; crop_limit говорит, по
                # какой границе резали, потому что она теперь разная по слоям.
                "cropped": len(text) < len(fact["text"] or ""),
                "crop_limit": chars,
                "tags": fact["tags"],
                "pinned": bool(fact["pinned"]),
                "priority": fact.get("priority", PRIORITY_DEFAULT),
                "score": round(_score((fact, rrf)), 5),
                # RRF до веса приоритета: иначе не отличить «поднялось по
                # релевантности» от «поднялось приоритетом».
                "base_score": round(rrf, 5),
                "layer": layer,
                "age_days": round(_age_days(fact), 1),
                # Окна жизни в выдаче. valid_from/invalid_at закрывают вопрос
                # «когда это было правдой», expires_at — «до когда», а
                # duplicate_count показывает, сколько раз одно и то же
                # утверждение приезжало повторно (для будущего heat/decay).
                "valid_from": fact.get("valid_from") or "",
                "invalid_at": fact.get("invalid_at") or "",
                "expires_at": fact.get("expires_at") or "",
                "review_after": fact.get("review_after") or "",
                "verified_at": fact.get("verified_at") or "",
                "stale": bool(fact.get("review_after")
                              and fact.get("review_after") <= now),
                "duplicate_count": fact.get("duplicate_count") or 0,
                "revision_count": fact.get("revision_count") or 0,
                "superseded_by": fact.get("superseded_by"),
                # Провенанс: откуда строка пришла буквально. Пустая строка —
                # источник не записан (старые записи, ручной /remember).
                "source": fact.get("source") or "",
                "source_path": fact.get("source_path") or "",
                "source_line": fact.get("source_line") or 0,
                "episode_id": fact.get("episode_id") or "",
                # ent=1 — факт пришёл (или подтвердился) каналом сущностей:
                # точное совпадение идентификатора. Хуку это нужно, чтобы
                # пропустить такой хит мимо порога min_score.
                "ent": 1 if fact["id"] in ent_map else 0,
                # ts — сила свежести по бакетам: 1.00 новая, 0.05 самая старая.
                # Видно в выдаче, поэтому проверяется тестом без знания состава
                # пула кандидатов.
                "temporal": round(_temporal_ts(fact), 2),
            }
        )
        lines.append("- " + line)
        return True

    final_cap: dict[str, int] = {}
    if layered:
        residual = 0
        for layer in LAYER_ORDER:
            cap = caps[layer] + residual
            final_cap[layer] = cap
            for fact, rrf in buckets[layer]:
                if len(items) >= limit:
                    break
                _add(fact, rrf, layer, cap)
            # Переток вниз по одному шагу: у слоя нет кандидатов — весь кэп уходит
            # дальше, слой упёрся в лимит выдачи — остаток тоже не должен пропасть.
            residual = max(0, cap - layer_tok[layer])
    else:
        # Поиск: один проход в порядке score, слой — метка и граница обрезки.
        # Квоты тут работают против запроса: место занимает роль записи, а не
        # совпадение (замер: 148 → 105 попаданий из 220).
        for fact, rrf, layer in flow:
            if len(items) >= limit:
                break
            _add(fact, rrf, layer, budget)
        final_cap = {L: budget for L in LAYER_ORDER}

    if len(items) < limit:
        # Добор: снимаем лимит темы. В режиме слоёв порядок остаётся по слоям,
        # иначе доборщик первым делом зальёт ответ кусками одного разговора.
        have = {i["id"] for i in items}
        rest = ([(f, r, l) for l in LAYER_ORDER for f, r in buckets[l]]
                if layered else flow)
        for fact, rrf, layer in rest:
            if len(items) >= limit:
                break
            if fact["id"] in have:
                continue
            # Добор уважает кэп слоя (иначе доливает L0 поверх квоты), но
            # снимает лимит на тему: спека §3 — второй проход для «ещё из этой
            # же темы». Отброшенных заново не считаем — кандидат уже посчитан.
            if _add(fact, rrf, layer, final_cap.get(layer, budget),
                    ignore_topic=True, count_drop=False):
                have.add(fact["id"])

    # Статистика слоёв — после добора и в токенах: used в штуках клиент читает
    # как токены и получает расхождение в десятки раз.
    for layer in LAYER_ORDER:
        n = sum(1 for it in items if it["layer"] == layer)
        layer_info[layer] = {
            "cap": final_cap.get(layer, budget),
            "base": nominal.get(layer, budget),
            "used": layer_tok[layer],
            "n": n,
        }

    if track_hits and items:
        # hits — единственный сигнал «этот факт реально пригодился». Без него
        # не отличить рабочую память от мёртвого груза, и любой будущий
        # heat/decay/dead-weight будет пальцем в небо.
        try:
            hcon = _conn()
            hcon.executemany("UPDATE facts SET hits=hits+1 WHERE id=?",
                             [(i["id"],) for i in items])
            hcon.commit()
            hcon.close()
        except DB_ERRORS as exc:
            print(f"contextd: hits не обновились ({exc})", flush=True)

    return {
        "query": q,
        "context": "\n".join(lines),
        "items": items,
        "tokens_est": used,
        "budget": budget,
        "dropped": {"dup": dropped_dup, "topic": dropped_topic,
                    "layer": dropped_layer, "budget": dropped_budget,
                    "cands": len(ordered)},
        "temporal_w": temporal_w,
        "vectors": bool(EMBED_URL and _vec_ready),
        "as_of": as_of or "",
        # Честный промах: пустой запрос — это «дай свежее», непустой без
        # попаданий ни в одном канале — «не найдено», а не «вот что попало».
        "matched": (not q.strip()) or bool(fts_hits or vec_hits or ent_map or rare_hits),
        "reason": ("empty_query" if not q.strip()
                   else ("ok" if (fts_hits or vec_hits or ent_map or rare_hits)
                         else "no_channel_hit")),
        "channels": {"fts": fts_hits, "vector": vec_hits, "entity": len(ent_map),
                     "rare": rare_hits},
        # Сколько слою досталось бюджета и сколько записей он занял. `used: 0` при
        # непустом cap — это не пустой слой, а «упёрлись в limit раньше».
        "layers": layer_info,
        # search — порядок по совпадению, слой только метка; context — квоты
        # по слоям (layers=true). Одно слово в ответе, чтобы было видно, каким
        # режимом его собрали, не сверяясь с запросом.
        "layer_mode": "context" if layered else "search",
    }


@app.get("/recall", dependencies=[Depends(require_token)])
async def recall(
    q: str = Query(""),
    limit: int = Query(8, ge=1, le=50),
    budget: int = Query(DEFAULT_BUDGET, ge=100, le=8000),
    max_chars: int = Query(250, ge=60, le=8000),
    per_topic: int = Query(2, ge=1, le=50),
    dedup: bool = Query(True),
    fts_w: float = Query(FTS_W, ge=0.0, le=5.0),
    vec_w: float = Query(VEC_W, ge=0.0, le=5.0),
    ent_w: float = Query(ENT_W, ge=0.0, le=5.0),
    temporal_w: float = Query(TEMPORAL_W, ge=0.0, le=0.08),
    layers: bool = Query(LAYER_MODE_DEFAULT),
    recency_w: float = Query(0.0, ge=0.0, le=2.0),
    recency_days: float = Query(14.0, ge=1.0, le=365.0),
    rerank: bool = Query(False),
    rerank_n: int = Query(12, ge=2, le=40),
    chat_w: float = Query(1.0, ge=0.0, le=1.0),
    prio_w: float = Query(PRIO_W, ge=0.0, le=1.0),
    rare_w: float = Query(RARE_W, ge=0.0, le=3.0),
    rare_df: int = Query(RARE_DF, ge=1, le=5000),
    traces: bool = Query(False),
    as_of: str = Query("", max_length=40),
    include_superseded: bool = Query(False),
    include_expired: bool = Query(False),
    track_hits: bool = Query(True),
    chat_max_chars: int = Query(CHAT_MAX_CHARS, ge=0, le=4000),
):
    return await _recall_run(q=q, limit=limit, budget=budget, max_chars=max_chars,
                             per_topic=per_topic, dedup=dedup, fts_w=fts_w, vec_w=vec_w,
                             ent_w=ent_w,
                             temporal_w=temporal_w, layered=layers,
                             recency_w=recency_w, recency_days=recency_days,
                             rerank=rerank, rerank_n=rerank_n, chat_w=chat_w,
                             prio_w=prio_w, rare_w=rare_w, rare_df=rare_df,
                             traces=traces, as_of=as_of,
                             include_superseded=include_superseded,
                             include_expired=include_expired,
                             chat_max_chars=chat_max_chars,
                             track_hits=track_hits)


# --- auto-recall для shell-хуков ------------------------------------------------

_STOP = {
    "какой", "какая", "какие", "каком", "какую", "каким", "можно", "нужно", "надо",
    "лучше", "стоит", "почему", "зачем", "когда", "сколько", "есть", "было", "будет",
    "про", "для", "там", "тут", "этот", "этом", "того", "чтобы", "также", "вообще",
    "просто", "самый", "более", "менее", "надо", "тебе", "меня", "мне", "нам",
    "which", "about", "what", "when", "where", "should", "could", "would", "please",
    "there", "their", "these", "those", "have", "from", "with", "your", "mine",
}


def _stems(text: str) -> set[str]:
    """Грубые основы слов: 4 символа для длинных слов, целиком для кодов и латиницы.

    Шесть и пять символов не ловили падежи («сопла» vs «сопло», «порту» vs «порт»),
    поэтому четыре. Коды моделей (P104, V100, PF450, B85) и латинские термины
    (PCIe, PETG) короче пяти — берутся как есть.
    """
    out: set[str] = set()
    for w in _WORD.findall((text or "").lower()):
        if w in _STOP:
            continue
        if len(w) >= 5:
            out.add(w[:4])
        elif len(w) >= 3 and (any(c.isdigit() for c in w) or w.isascii()):
            out.add(w)
    return out


class HookIn(BaseModel):
    q: str = ""
    limit: int = Field(4, ge=1, le=20)
    budget: int = Field(350, ge=100, le=2000)
    min_score: float = Field(0.015, ge=0.0, le=1.0)
    max_chars: int = Field(900, ge=100, le=4000)
    stem_boost: float = Field(0.02, ge=0.0, le=0.5)
    traces: bool = Field(False)


@app.post("/recall_hook", dependencies=[Depends(require_token)])
async def recall_hook(body: HookIn):
    """Блок памяти, готовый к вставке в промпт: recall + фильтр по основам слов.

    Вызывается shell-хуком агента (pre_llm_call). contextd на любой запрос
    отдаёт хоть что-то, а RRF-скоры лежат в узкой полосе (0.015-0.035), поэтому
    решает не score, а пересечение основ слов запроса с текстом факта; score
    только поднимает в списке и отсекает совсем низ rank.
    """
    q = (body.q or "").strip()
    if len(q) < 8:
        return {"context": "", "n": 0, "reason": "short"}
    res = await _recall_run(q=q, limit=max(body.limit * 3, 8),
                            budget=body.budget * 3,
                            max_chars=min(body.max_chars, 500),
                            chat_max_chars=min(body.max_chars, CHAT_MAX_CHARS),
                            traces=body.traces, track_hits=False)
    q_stems = _stems(q)
    if not q_stems:
        return {"context": "", "n": 0, "reason": "no-stems"}

    scored = []
    for it in res["items"]:
        overlap = len(q_stems & _stems(it["text"] + " " + it["topic"]))
        # Сущностный хит — точное совпадение идентификатора (PF450 ↔ PF-450),
        # ему не нужны ни пересечение основ, ни порог score: слова «блок
        # питания» в запросе могут быть, а в тексте стоять в другом падеже.
        ent_hit = int(it.get("ent") or 0)
        if (overlap == 0 and not ent_hit) or (not ent_hit and it["score"] < body.min_score):
            continue
        scored.append((it["score"] + body.stem_boost * overlap, overlap, it))
    scored.sort(key=lambda x: -x[0])

    # Режем каждую строку отдельно: бюджет блока 700 символов при записях по
    # 500 давал ровно одну строку в промпте. Четыре коротких факта полезнее
    # одного длинного куска переписки.
    per_line = max(120, body.max_chars // max(1, body.limit))
    lines: list[str] = []
    total = 0
    for _, overlap, it in scored[: body.limit]:
        # Чат уже обрезан своим лимитом (`chat_max_chars`) внутри `_recall_run`;
        # вторичная обрезка до `per_line` съедала ровно тот хвост, где лежит
        # ответ: замер 10.12.2026 — hits 0.12 при per_line 225 против 0.64 при
        # полноразмерной строке (docs/research/chat-chunking.md).
        text = it["text"] if it["kind"] == "chat" else _shorten(it["text"], per_line)
        # Просроченную запись хук не выбрасывает (в ней может быть ответ), но
        # помечает: агент видит, что утверждение давно не подтверждали.
        mark = " [stale]" if it.get("stale") else ""
        line = f"- [{it['topic']}]{mark} {text}"
        if total + len(line) > body.max_chars and lines:
            continue
        total += len(line) + 1
        lines.append(line)
    if not lines:
        return {"context": "", "n": 0, "dropped": len(res["items"])}
    print(
        f"contextd: recall_hook n={len(lines)} qlen={len(q)} topics={','.join(sorted({i['topic'] for _, _, i in scored[: len(lines)]}))}",
        flush=True,
    )
    return {
        "context": "Память contextd (найдено по запросу, может быть нерелевантно):\n"
        + "\n".join(lines),
        "n": len(lines),
        "dropped": len(res["items"]) - len(lines),
    }


@app.get("/episode", dependencies=[Depends(require_token)])
async def episode(
    id: int = Query(..., ge=1),
    limit: int = Query(8, ge=1, le=50),
    max_chars: int = Query(250, ge=60, le=8000),
):
    """Соседи найденного чанка: тот же эпизод, ближайшие по строке.

    Провенанс сам по себе — метка; польза начинается здесь: нашли кусок файла
    или сообщение в сессии — можно посмотреть, что вокруг. Формат намеренно
    беднее `/recall`: это навигация по источнику, а не поиск. Без провенанса
    у записи (ручная заметка) отдаём `reason: no_episode`, а не соседей
    «по теме в целом» — иначе выдача выглядит как связь, которой нет.
    """
    con = _conn()
    try:
        row = con.execute(
            "SELECT id, episode_id, source_path, source_line, topic FROM facts WHERE id=?",
            (id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="нет такой записи")
        ep = row["episode_id"] or ""
        path = row["source_path"] or ""
        if not ep and not path:
            return {"id": id, "episode_id": "", "source_path": "", "line": 0,
                    "count": 0, "items": [], "reason": "no_episode"}
        where, args = ("episode_id=?", [ep]) if ep else ("source_path=?", [path])
        line = int(row["source_line"] or 0)
        rows = con.execute(
            f"SELECT id, text, topic, kind, source_path, source_line, created_at "
            f"FROM facts WHERE {where} AND id<>? AND invalid_at IS NULL "
            f"AND (expires_at IS NULL OR expires_at='' OR expires_at>?) "
            f"ORDER BY ABS(source_line-?), source_line, id LIMIT ?",
            (*args, id, _now(), line, limit),
        ).fetchall()
    finally:
        con.close()
    items = []
    for r in rows:
        text = r["text"] or ""
        if max_chars and len(text) > max_chars:
            text = text[:max_chars].rstrip() + "…"
        items.append({"id": r["id"], "topic": r["topic"], "kind": r["kind"],
                      "text": text, "source_path": r["source_path"] or "",
                      "source_line": int(r["source_line"] or 0),
                      "created_at": r["created_at"] or ""})
    return {"id": id, "episode_id": ep, "source_path": path, "line": line,
            "count": len(items), "items": items, "reason": "ok"}


@app.get("/context", dependencies=[Depends(require_token)])
async def context(
    budget: int = Query(DEFAULT_BUDGET, ge=100, le=8000),
    pinned_only: bool = False,
    include_superseded: bool = False,
    include_expired: bool = False,
    traces: bool = False,
):
    """Постоянный блок «что известно» — только живое и содержательное.

    До этой правки здесь был `SELECT * FROM facts` без фильтров: в блок
    попадали погашенные утверждения (устаревшие решения), протухшее по TTL и
    следы хода, которых `/recall` сознательно не выдаёт. То есть «всегда
    включённый контекст» мог утверждать то, что уже перестало быть правдой.
    История и следы доступны явными флагами, как в `/recall`.
    """
    conds, args = ["text<>''"], []
    if pinned_only:
        conds.append("pinned=1")
    if not include_superseded:
        conds.append("invalid_at IS NULL")
    if not include_expired:
        conds.append("(expires_at IS NULL OR expires_at='' OR expires_at>?)")
        args.append(_now())
    if not traces and TRACE_KINDS:
        marks = ",".join("?" * len(TRACE_KINDS))
        conds.append(f"kind NOT IN ({marks})")
        args.extend(sorted(TRACE_KINDS))
    con = _conn()
    try:
        rows = [dict(r) for r in con.execute(
            f"SELECT * FROM facts WHERE {' AND '.join(conds)} "
            "ORDER BY pinned DESC, updated_at DESC LIMIT 300", args
        )]
    finally:
        con.close()
    lines, used = [], 0
    for f in rows:
        line = f"- [{f['topic']}/{f['kind']}] {f['text']}"
        cost = _tokens(line)
        if used + cost > budget and lines:
            break
        used += cost
        lines.append(line)
    return {"context": "\n".join(lines), "tokens_est": used, "budget": budget}


def _purge_facts(ids: list[int]) -> int:
    """Снести записи и их следы в индексах. Возвращает число удалённых строк.

    Тот же путь, что у `/forget`: сначала сами факты, потом `fact_vec`,
    `fact_keys`, `fact_entity` (каждая таблица отдельно и в `try` — какая-то
    из них могла не создаться). Порядок важен: пока факт есть,
    поиск может его вернуть, а после удаления вектора без факта — уже нет.
    """
    if not ids:
        return 0
    con = _conn()
    try:
        with _lock:
            marks = ",".join("?" * len(ids))
            deleted = con.execute(f"DELETE FROM facts WHERE id IN ({marks})", ids).rowcount
            con.commit()
            for fid in ids:
                for tbl in ("fact_vec", "fact_keys", "fact_entity", "fact_hash"):
                    try:
                        con.execute(f"DELETE FROM {tbl} WHERE fact_id=?", (fid,))
                    except Exception:
                        pass
                try:
                    con.execute("DELETE FROM fact_link WHERE src_id=? OR dst_id=?",
                                (fid, fid))
                except Exception:
                    pass
            con.commit()
    finally:
        con.close()
    return deleted


@app.get("/source", dependencies=[Depends(require_token)])
async def source(
    path: str = Query(..., min_length=3, max_length=512),
    limit: int = Query(200, ge=1, le=2000),
    max_chars: int = Query(250, ge=60, le=8000),
):
    """Все живые чанки одного файла по порядку строк.

    Нужно, когда в памяти нашли кусок, а читать надо источник: склеенные чанки
    идут по `source_line`, так что текст восстанавливается как в файле, без
    поиска и без весов. Пустой ответ — честный `reason: not_indexed`.
    """
    con = _conn()
    try:
        rows = con.execute(
            "SELECT id, text, topic, kind, source_line, created_at FROM facts "
            "WHERE source_path=? AND invalid_at IS NULL "
            "AND (expires_at IS NULL OR expires_at='' OR expires_at>?) "
            "ORDER BY source_line, id LIMIT ?",
            (path, _now(), limit),
        ).fetchall()
        total = con.execute(
            "SELECT count(*) FROM facts WHERE source_path=? AND invalid_at IS NULL",
            (path,),
        ).fetchone()[0]
    finally:
        con.close()
    items = []
    for r in rows:
        text = r["text"] or ""
        if max_chars and len(text) > max_chars:
            text = text[:max_chars].rstrip() + "…"
        items.append({"id": r["id"], "topic": r["topic"], "kind": r["kind"],
                      "source_line": int(r["source_line"] or 0), "text": text,
                      "created_at": r["created_at"] or ""})
    return {"path": path, "count": len(items), "total_live": total,
            "items": items, "reason": "ok" if items else "not_indexed"}


@app.post("/source/version", dependencies=[Depends(require_token)])
async def source_version(path: str = Query(..., min_length=3, max_length=512),
                         body: SourceVersionIn = None):
    """Опубликовать новую версию файла-источника.

    Изменившиеся чанки становятся новой записью, а старые **гаснут**
    (`invalid_at`/`superseded_by`) и остаются в истории — вместо `/forget`,
    который стирал версию вместе с её `hits` и `pinned`. Неизменившиеся чанки
    сохраняют id и счётчики (upsert по тексту и пути), изменившиеся получают
    `hits`/`pinned` от старой записи с той же строки начала. Идемпотентно:
    повтор той же версии не создаёт новых записей и ничего не гасит.
    """
    if body is None:
        raise HTTPException(status_code=400, detail="нужен body {items, hash}")
    path = path.strip()
    digest = (body.hash or "").strip()
    stamp = _now()

    # Откат в памяти при неизменившемся файле: индексатор присылает ту же
    # версию, что мы только что откатили. Не перезаписываем откат, пока
    # содержимое файла не изменилось (другой хеш снимет метку).
    con = _conn()
    try:
        marker = _rollback_marker(con, path)
        if digest and marker:
            if marker == digest:
                return {"ok": True, "suppressed": True, "path": path,
                        "hash": digest, "version": 0, "inserted": 0,
                        "updated": 0, "superseded": 0,
                        "reason": "rollback держит эту версию"}
            _rollback_clear(con, path)
            con.commit()
    finally:
        con.close()

    con = _conn()
    try:
        old = [dict(r) for r in con.execute(
            "SELECT id, source_line, hits, pinned FROM facts "
            "WHERE source_path=? AND invalid_at IS NULL", (path,))]
    finally:
        con.close()

    pairs: list[tuple[RememberIn, int]] = []
    inserted = 0
    for item in body.items:
        item.source_path = path
        if digest:
            item.source_hash = digest
        try:
            res = await _remember_one(item, strict=False)
        except Exception as exc:  # одна плохая запись не должна рушить версию
            print(f"contextd: source_version remember failed ({exc})", flush=True)
            continue
        fid = res.get("id")
        if fid is None:
            continue
        pairs.append((item, int(fid)))
        if res.get("action") in ("inserted", "merged", "superseded"):
            inserted += 1

    old_by_id = {int(o["id"]): o for o in old}
    old_by_line = {int(o["source_line"] or 0): o
                   for o in old if int(o["source_line"] or 0) > 0}
    new_by_line: dict[int, int] = {}
    for item, fid in pairs:
        line = int(item.source_line or 0)
        if line > 0 and line not in new_by_line:
            new_by_line[line] = fid

    con = _conn()
    try:
        with _lock:
            # Хеш версии — свойство нынешнего содержимого файла: у обновлённого
            # чанка он обязан стать новым, даже если текст не менялся (upsert и
            # дозаполнение провенанса старый хеш намеренно не затирают).
            if digest:
                con.executemany("UPDATE facts SET source_hash=? WHERE id=?",
                                [(digest, fid) for _, fid in pairs])
            # Счётчики и закрепление переезжают на изменившийся чанк той же строки.
            for item, fid in pairs:
                prev = old_by_line.get(int(item.source_line or 0))
                if prev and int(prev["id"]) != fid:
                    con.execute(
                        "UPDATE facts SET "
                        "pinned=CASE WHEN ? > pinned THEN ? ELSE pinned END, "
                        "hits=CASE WHEN ? > hits THEN ? ELSE hits END, "
                        "source_hash=CASE WHEN ?<>'' THEN ? ELSE source_hash END "
                        "WHERE id=?",
                        (int(prev["pinned"] or 0), int(prev["pinned"] or 0),
                         int(prev["hits"] or 0), int(prev["hits"] or 0),
                         digest, digest, fid),
                    )
            new_ids = {fid for _, fid in pairs}
            superseded = 0
            for oid in old_by_id:
                if oid in new_ids:
                    continue
                con.execute(
                    "UPDATE facts SET invalid_at=?, superseded_by=? "
                    "WHERE id=? AND invalid_at IS NULL",
                    (stamp, new_by_line.get(int(old_by_id[oid]["source_line"] or 0)), oid),
                )
                superseded += 1
            con.commit()
    finally:
        con.close()

    version_info = {"id": None, "action": "none", "prev_id": None}
    if digest and pairs:
        con = _conn()
        try:
            with _lock:
                version_info = _version_publish(con, path, digest, len(pairs),
                                                chunk_ids=[fid for _, fid in pairs])
                con.commit()
        finally:
            con.close()

    return {"ok": True, "path": path, "hash": digest, "version": len(pairs),
            "inserted": inserted, "updated": len(pairs) - inserted,
            "superseded": superseded, "ids": [fid for _, fid in pairs],
            "version_id": version_info["id"],
            "prev_version_id": version_info["prev_id"]}


@app.post("/verify", dependencies=[Depends(require_token)])
def verify(body: VerifyIn):
    """Итог перепроверки старой записи.

    `confirm` — актуально: verified_at = сейчас, review_after пересчитан от
    текущего момента, счётчик обращений и закрепление не трогаются.
    `outdated` — больше не правда: запись гаснет (`invalid_at`), но остаётся
    в истории и видна через `as_of`/`include_superseded`.
    """
    action = (body.action or "confirm").strip().lower()
    if action not in ("confirm", "outdated"):
        raise HTTPException(status_code=400, detail="action: confirm или outdated")
    now = _now()
    updated = 0
    con = _conn()
    try:
        with _lock:
            for fid in body.ids:
                row = con.execute("SELECT kind, invalid_at FROM facts WHERE id=?",
                                  (int(fid),)).fetchone()
                if not row:
                    continue
                if action == "confirm":
                    con.execute(
                        "UPDATE facts SET verified_at=?, "
                        "review_after=COALESCE(NULLIF(?,''), review_after) WHERE id=?",
                        (now, _review_reset(row["kind"], now), int(fid)))
                else:
                    con.execute(
                        "UPDATE facts SET invalid_at=? WHERE id=? AND invalid_at IS NULL",
                        (now, int(fid)))
                updated += 1
            con.commit()
    finally:
        con.close()
    return {"ok": True, "action": action, "updated": updated}


@app.post("/source/verify", dependencies=[Depends(require_token)])
def source_verify(path: str = Query(..., min_length=3, max_length=512),
                  hash: str = Query("", max_length=128)):
    """Подтвердить живые факты файла, если хеш его содержимого совпал.

    Автоматическая половина «перепроверки при обращении»: индексатор на машине
    с файлами видит, что файл не изменился (хеш тот же), и подтверждает все его
    живые чанки без хода агента. Если хеш другой — подтверждаем только те
    записи, чья версия совпала, остальные остаются на ручную проверку.
    """
    path = path.strip()
    digest = (hash or "").strip()
    if not digest:
        raise HTTPException(status_code=400, detail="нужен hash содержимого файла")
    now = _now()
    confirmed = mismatched = 0
    con = _conn()
    try:
        rows = con.execute(
            "SELECT id, kind, source_hash FROM facts "
            "WHERE source_path=? AND invalid_at IS NULL", (path,)).fetchall()
        with _lock:
            for row in rows:
                if (row["source_hash"] or "") != digest:
                    mismatched += 1
                    continue
                con.execute(
                    "UPDATE facts SET verified_at=?, "
                    "review_after=COALESCE(NULLIF(?,''), review_after) WHERE id=?",
                    (now, _review_reset(row["kind"], now), row["id"]))
                confirmed += 1
            con.commit()
    finally:
        con.close()
    return {"ok": True, "path": path, "hash": digest,
            "confirmed": confirmed, "mismatched": mismatched}


@app.get("/history", dependencies=[Depends(require_token)])
def history(path: str = Query(..., min_length=3, max_length=512),
            limit: int = Query(20, ge=1, le=200)):
    """История версий файла-источника, как git log для памяти."""
    path = path.strip()
    con = _conn()
    try:
        versions = [dict(r) for r in con.execute(
            "SELECT * FROM source_version WHERE path=? "
            "ORDER BY created_at DESC, id DESC LIMIT ?", (path, limit))]
        live = _version_live(con, path)
        for row in versions:
            row["chunks_total"] = con.execute(
                "SELECT count(*) c FROM version_chunk WHERE version_id=?",
                (row["id"],)).fetchone()["c"]
            row["chunks_live"] = con.execute(
                "SELECT count(*) c FROM version_chunk vc JOIN facts f ON f.id=vc.fact_id "
                "WHERE vc.version_id=? AND f.invalid_at IS NULL",
                (row["id"],)).fetchone()["c"]
        rollback = _rollback_marker(con, path)
    finally:
        con.close()
    return {"ok": True, "path": path, "live": live, "versions": versions,
            "rollback_marker": rollback}


@app.get("/version", dependencies=[Depends(require_token)])
def version(path: str = Query(..., min_length=3, max_length=512),
            id: int = Query(0, ge=0), as_of: str = Query("", max_length=64)):
    """Содержимое версии файла: «что говорил файл на эту дату».

    Текст собирается из чанков версии по порядку строк. Это реконструкция по
    памяти, а не побайтовая копия файла: пропуски между строками и заголовки
    чанков могут отличаться от исходника — для сверки есть `source_line`.
    """
    path = path.strip()
    con = _conn()
    try:
        if id:
            row = con.execute("SELECT * FROM source_version WHERE id=? AND path=?",
                              (int(id), path)).fetchone()
            row = dict(row) if row else None
        elif as_of.strip():
            row = _version_at(con, path, as_of)
        else:
            raise HTTPException(status_code=400, detail="нужен id или as_of")
        if row is None:
            raise HTTPException(status_code=404, detail="версия не найдена для этого пути")
        chunks = _version_chunks(con, int(row["id"]))
    finally:
        con.close()
    if not chunks:
        raise HTTPException(status_code=409, detail="у версии нет чанков")
    lines = [int(c["source_line"] or 0) for c in chunks if int(c["source_line"] or 0) > 0]
    return {"ok": True, "path": path, "version": row,
            "text": "\n".join(c["text"] for c in chunks),
            "n_chunks": len(chunks),
            "source_lines": {"first": min(lines) if lines else 0,
                             "last": max(lines) if lines else 0},
            "note": "реконструкция по чанкам памяти; исходник на диске может "
                    "отличаться пробелами/заголовками"}


@app.get("/diff", dependencies=[Depends(require_token)])
def diff(path: str = Query(..., min_length=3, max_length=512),
         from_id: int = Query(0, ge=0), to_id: int = Query(0, ge=0),
         from_as_of: str = Query("", max_length=64),
         to_as_of: str = Query("", max_length=64),
         context_lines: int = Query(2, ge=0, le=10)):
    """Дифф двух версий файла: по id версий или по датам («что изменилось с 1-го»)."""
    path = path.strip()
    con = _conn()
    try:
        def resolve(version_id: int, as_of: str, label: str) -> dict:
            if version_id:
                row = con.execute(
                    "SELECT * FROM source_version WHERE id=? AND path=?",
                    (int(version_id), path)).fetchone()
                row = dict(row) if row else None
            elif as_of.strip():
                row = _version_at(con, path, as_of)
            else:
                raise HTTPException(status_code=400,
                                    detail=f"нужен {label} или {label}_as_of")
            if row is None:
                raise HTTPException(status_code=404,
                                    detail="версия не найдена для этого пути")
            return row

        a = resolve(from_id, from_as_of, "from")
        b = resolve(to_id, to_as_of, "to")
        text_a = _version_text(con, int(a["id"]))
        text_b = _version_text(con, int(b["id"]))
    finally:
        con.close()
    lines = list(difflib.unified_diff(
        text_a.splitlines(), text_b.splitlines(), lineterm="",
        fromfile=f"v{a['id']}:{a['hash'][:8]}", tofile=f"v{b['id']}:{b['hash'][:8]}",
        n=context_lines))
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    return {"ok": True, "path": path,
            "from": {"id": a["id"], "hash": a["hash"], "created_at": a["created_at"]},
            "to": {"id": b["id"], "hash": b["hash"], "created_at": b["created_at"]},
            "added": added, "removed": removed, "lines": lines}


@app.post("/rollback", dependencies=[Depends(require_token)])
def rollback(path: str = Query(..., min_length=3, max_length=512),
             to_id: int = Query(0, ge=0), as_of: str = Query("", max_length=64)):
    """Откатить память по файлу на прежнюю версию.

    Диск не трогаем: восстанавливаем живые чанки версии и гасим текущие.
    Чтобы индексатор сразу не перезаписал откат тем же файлом, ставится метка
    `rollback:<path>` = хеш той версии, которую откатили; публикация файла с
    этим хешем подавляется, пока содержимое не изменится.
    """
    path = path.strip()
    con = _conn()
    try:
        if to_id:
            target = con.execute("SELECT * FROM source_version WHERE id=? AND path=?",
                                 (to_id, path)).fetchone()
        elif as_of.strip():
            target = _version_at(con, path, as_of)
        else:
            raise HTTPException(status_code=400, detail="нужен to_id или as_of")
        if target is None:
            raise HTTPException(status_code=404, detail="версия не найдена")
        target = dict(target)
        live = _version_live(con, path)
        if target["status"] == "live":
            return {"ok": True, "restored": 0, "superseded": 0,
                    "version_id": target["id"], "note": "эта версия уже живая"}
        target_chunks = _version_chunks(con, int(target["id"]))
        if not target_chunks:
            raise HTTPException(status_code=409,
                                detail="у версии нет чанков: восстанавливать нечего")
        target_ids = {int(c["id"]) for c in target_chunks}
        line_map = {int(c["source_line"]): int(c["id"]) for c in target_chunks
                    if int(c["source_line"] or 0) > 0}
        cur_chunks = [dict(r) for r in con.execute(
            "SELECT id, source_line FROM facts WHERE source_path=? AND invalid_at IS NULL",
            (path,))]
        stamp = _now()
        restored = superseded = 0
        with _lock:
            for chunk in target_chunks:
                con.execute(
                    "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                    "valid_from=?, verified_at=?, "
                    "review_after=COALESCE(NULLIF(?,''), review_after), "
                    "revision_count=revision_count+1 WHERE id=?",
                    (stamp, stamp, _review_reset(chunk.get("kind") or "skill", stamp),
                     int(chunk["id"])))
                restored += 1
            for chunk in cur_chunks:
                if int(chunk["id"]) in target_ids:
                    continue
                con.execute(
                    "UPDATE facts SET invalid_at=?, superseded_by=? "
                    "WHERE id=? AND invalid_at IS NULL",
                    (stamp, line_map.get(int(chunk["source_line"] or 0)),
                     int(chunk["id"])))
                superseded += 1
            version = _version_publish(con, path, target["hash"], restored,
                                       note=f"rollback к версии {target['id']}",
                                       chunk_ids=[int(c["id"]) for c in target_chunks])
            if live and (live["hash"] or ""):
                _rollback_mark(con, path, live["hash"])
            con.commit()
    finally:
        con.close()
    return {"ok": True, "path": path, "restored": restored, "superseded": superseded,
            "version_id": version["id"], "prev_version_id": version["prev_id"],
            "hash": target["hash"], "as_of": as_of or "",
            "note": "восстановлено в памяти; файл на диске не менялся, индексатор "
                    "не перезапишет откат, пока содержимое файла не изменится"}


@app.get("/doctor", dependencies=[Depends(require_token)])
def doctor():
    """Проверка целостности памяти: один список «что не так и чем лечить»."""
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, hint: str, critical: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail,
                       "hint": hint, "critical": critical})

    con = _conn()
    try:
        facts = con.execute("SELECT count(*) c FROM facts").fetchone()["c"]
        live = con.execute("SELECT count(*) c FROM facts WHERE invalid_at IS NULL"
                          ).fetchone()["c"]
        keys = con.execute("SELECT count(*) c FROM fact_keys").fetchone()["c"]
        fts = (facts if BACKEND == "postgres" else
               con.execute("SELECT count(*) c FROM facts_fts").fetchone()["c"])
        add("facts_keys", keys == facts, f"фактов {facts}, ключей {keys}",
            "ключи теряются при удалении мимо API: переиндексация "
            "POST /reindex?force=true или починка миграцией")
        add("facts_fts", fts == facts, f"фактов {facts}, FTS {fts}",
            "пересобрать индекс: INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")

        hash_orph = con.execute(
            "SELECT count(*) c FROM fact_hash WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()["c"]
        add("hash_orphans", hash_orph == 0, f"sha-строк без факта: {hash_orph}",
            "уборка: POST /dedupe (apply=false покажет, apply=true почистит) или миграция")
        ent_orph = con.execute(
            "SELECT count(*) c FROM fact_entity WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()["c"]
        add("entity_orphans", ent_orph == 0, f"связей сущностей без факта: {ent_orph}",
            "уборка в миграции / POST /dedupe")

        stats = _vec_stats()
        if stats["rows"] is None:
            add("vectors", False, "sqlite-vec недоступен",
                f"смотреть /health vec_error: {_vec_error or 'модуль не загрузился'}")
        else:
            add("vec_orphans", (stats["orphans"] or 0) == 0,
                f"векторов {stats['rows']}, сирот {stats['orphans']}",
                "сироты чистятся повторной записью вектора или /reindex?force=true")
            add("embeddings", not EMBED_MISMATCH and not _vec_error,
                f"модель {EMBED_MODEL}/{EMBED_DIM}, mismatch={EMBED_MISMATCH}",
                "POST /reindex?force=true пересчитает векторы новой моделью")

        by_path: dict[str, set] = {}
        for row in con.execute(
                "SELECT source_path path, source_hash hash FROM facts "
                "WHERE invalid_at IS NULL AND coalesce(source_path,'')<>'' "
                "AND coalesce(source_hash,'')<>'' GROUP BY 1,2"):
            by_path.setdefault(row["path"], set()).add(row["hash"] or "")
        broken = []
        for path, hashes in by_path.items():
            owner = _version_live(con, path)
            if owner is None or (owner["hash"] or "") not in hashes:
                broken.append(path)
        add("versions", not broken,
            f"путей с живыми чанками без живой версии в реестре: {len(broken)}",
            "реестр восстанавливается миграцией при старте сервиса")

        # Дубль — одинаковый ТЕКСТ в одном файле. Считать по номеру строки
        # нельзя: одна очень длинная строка (minified-доки) режется на десятки
        # чанков, и все начинаются с той же строки — это норма, не дубль.
        dup_text = con.execute(
            "SELECT count(*) c FROM (SELECT source_path, text FROM facts "
            "WHERE invalid_at IS NULL AND coalesce(source_path,'')<>'' "
            "GROUP BY 1,2 HAVING count(*)>1)"
        ).fetchone()["c"]
        add("dup_text", dup_text == 0,
            f"живых чанков-близнецов в одном файле: {dup_text}",
            "второй экземпляр того же текста гасится через /source/version "
            "или /verify outdated")

        q = {r["state"]: r["c"] for r in con.execute(
            "SELECT state, count(*) c FROM ingest_queue GROUP BY 1")}
        depth = q.get("new", 0) + q.get("running", 0)
        add("queue", q.get("error", 0) == 0,
            f"в очереди {depth}, с ошибкой {q.get('error', 0)}",
            "очередь чистится /ingest/queue/prune, ошибки видны в /ingest/stats")

        due = con.execute(
            "SELECT count(*) c FROM facts WHERE invalid_at IS NULL "
            "AND coalesce(review_after,'')<>'' AND review_after<=?",
            (_now(),)).fetchone()["c"]
        add("review", True, f"просрочено перепроверить: {due} из {live}",
            "GET /stale — список, POST /verify confirm|outdated — решение", False)

        size_mb = 0
        if BACKEND == "postgres":
            try:
                size_mb = round(float(con.execute(
                    "SELECT pg_database_size(current_database()) sz").fetchone()["sz"])
                    / (1024 * 1024), 1)
            except DB_ERRORS:
                pass
        else:
            try:
                size_mb = round(os.path.getsize(DB_PATH) / (1024 * 1024), 1)
            except OSError:
                pass
        add("size", True, f"база {size_mb} МБ, фактов {facts}, живых {live}",
            "рост базы — очередь и следы хода: смотреть /health прошлых дней", False)
    finally:
        con.close()
    ok = all(check["ok"] for check in checks if check["critical"])
    return {"ok": True, "healthy": ok, "checks": checks, "now": _now()}


@app.get("/consolidation", dependencies=[Depends(require_token)])
def consolidation(limit: int = Query(50, ge=1, le=500),
                  action: str = Query("", max_length=64)):
    """Журнал решений консолидации: что слилось, погасло или связалось."""
    sql = "SELECT * FROM consolidation_log"
    params: list = []
    if action.strip():
        sql += " WHERE action=?"
        params.append(action.strip())
    sql += " ORDER BY id DESC LIMIT ?"
    con = _conn()
    try:
        rows = [dict(r) for r in con.execute(sql, (*params, limit))]
        total = con.execute("SELECT count(*) c FROM consolidation_log").fetchone()["c"]
    finally:
        con.close()
    return {"ok": True, "count": len(rows), "total": total, "items": rows}


@app.post("/maintenance/run", dependencies=[Depends(require_token)])
async def maintenance_run(dry_run: bool = Query(False)):
    """Запустить проход уборки вручную (dry_run показывает, что было бы сделано)."""
    return await asyncio.to_thread(_maintenance_run, dry_run)


@app.get("/maintenance", dependencies=[Depends(require_token)])
def maintenance_status(limit: int = Query(10, ge=1, le=100)):
    """Последние проходы и когда будет следующий."""
    con = _conn()
    try:
        rows = []
        for row in con.execute(
                "SELECT * FROM maintenance_log ORDER BY id DESC LIMIT ?", (limit,)):
            item = dict(row)
            try:
                item["actions"] = json.loads(item.get("actions") or "{}")
            except ValueError:
                item["actions"] = {}
            rows.append(item)
        due = con.execute("SELECT count(*) c FROM facts WHERE invalid_at IS NULL "
                          "AND coalesce(review_after,'')<>'' AND review_after<=?",
                          (_now(),)).fetchone()["c"]
    finally:
        con.close()
    next_run_in = None
    if CONTEXTD_MAINTENANCE_EVERY > 0 and rows:
        try:
            last = datetime.fromisoformat(rows[0]["started_at"])
            nxt = last + timedelta(seconds=CONTEXTD_MAINTENANCE_EVERY)
            next_run_in = max(0, int((nxt - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError):
            next_run_in = None
    return {"ok": True, "runs": rows,
            "every_seconds": CONTEXTD_MAINTENANCE_EVERY or None,
            "next_run_in": next_run_in, "due_review": due}


@app.post("/link", dependencies=[Depends(require_token)])
def link_create(body: LinkIn):
    """Создать связь руками (kind: related/supersedes/contradicts/manual)."""
    kind = (body.kind or "manual").strip().lower()
    if kind not in LINK_KINDS:
        raise HTTPException(status_code=400,
                            detail=f"kind: {', '.join(sorted(LINK_KINDS))}")
    con = _conn()
    try:
        ids = [int(body.src_id), int(body.dst_id)]
        marks = ",".join("?" * len(ids))
        found = [int(r["id"]) for r in con.execute(
            f"SELECT id FROM facts WHERE id IN ({marks})", ids)]
        if len(found) != 2:
            raise HTTPException(status_code=404, detail="факт не найден")
        with _lock:
            link_id = _link_upsert(con, int(body.src_id), int(body.dst_id), kind,
                                   confidence=1.0, note=body.note or "")
            con.commit()
    finally:
        con.close()
    return {"ok": True, "id": link_id, "kind": kind}


@app.delete("/link", dependencies=[Depends(require_token)])
def link_delete(id: int = Query(..., ge=1)):
    """Убрать связь (мягко: invalid_at, чтобы история осталась)."""
    con = _conn()
    try:
        with _lock:
            updated = con.execute(
                "UPDATE fact_link SET invalid_at=? WHERE id=? AND invalid_at IS NULL",
                (_now(), int(id))).rowcount
            con.commit()
    finally:
        con.close()
    return {"ok": True, "updated": updated}


@app.get("/links", dependencies=[Depends(require_token)])
def links(id: int = Query(..., ge=1), limit: int = Query(50, ge=1, le=200)):
    """Связи записи в обе стороны."""
    con = _conn()
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM fact_link WHERE invalid_at IS NULL "
            "AND (src_id=? OR dst_id=?) ORDER BY confidence DESC, id DESC LIMIT ?",
            (int(id), int(id), limit))]
        for row in rows:
            other = int(row["dst_id"]) if int(row["src_id"]) == int(id) else int(row["src_id"])
            fact = con.execute("SELECT id, topic, text FROM facts WHERE id=?",
                               (other,)).fetchone()
            row["direction"] = "out" if int(row["src_id"]) == int(id) else "in"
            row["other"] = {"id": other,
                            "topic": (fact["topic"] if fact else ""),
                            "text": ((fact["text"] or "")[:160] if fact else "")}
    finally:
        con.close()
    return {"ok": True, "id": int(id), "count": len(rows), "links": rows}


@app.get("/related", dependencies=[Depends(require_token)])
def related(id: int = Query(..., ge=1), limit: int = Query(10, ge=1, le=100),
            kind: str = Query("", max_length=32)):
    """«Через что связано»: соседи записи по связям с превью текста."""
    sql = ("SELECT * FROM fact_link WHERE invalid_at IS NULL AND (src_id=? OR dst_id=?)")
    params: list = [int(id), int(id)]
    if kind.strip():
        sql += " AND kind=?"
        params.append(kind.strip())
    sql += " ORDER BY confidence DESC, id DESC LIMIT ?"
    params.append(limit)
    con = _conn()
    try:
        items = []
        for row in con.execute(sql, tuple(params)):
            row = dict(row)
            other = int(row["dst_id"]) if int(row["src_id"]) == int(id) else int(row["src_id"])
            fact = con.execute(
                "SELECT id, topic, kind, text FROM facts WHERE id=? AND invalid_at IS NULL",
                (other,)).fetchone()
            if fact is None:
                continue
            items.append({"id": other, "topic": fact["topic"], "kind": fact["kind"],
                          "text": (fact["text"] or "")[:240],
                          "link_kind": row["kind"],
                          "confidence": row["confidence"],
                          "note": row["note"]})
    finally:
        con.close()
    return {"ok": True, "id": int(id), "count": len(items), "items": items}


@app.get("/conflicts", dependencies=[Depends(require_token)])
def conflicts(limit: int = Query(20, ge=1, le=200)):
    """Противоречия как объект: пары живых записей с похожим смыслом и разными числами."""
    con = _conn()
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM fact_link WHERE kind='contradicts' AND invalid_at IS NULL "
            "ORDER BY confidence DESC, id DESC LIMIT ?", (limit,))]
        items = []
        for row in rows:
            facts = {int(r["id"]): dict(r) for r in con.execute(
                "SELECT id, topic, kind, text, invalid_at FROM facts WHERE id IN (?,?)",
                (int(row["src_id"]), int(row["dst_id"])))}
            a, b = facts.get(int(row["src_id"])), facts.get(int(row["dst_id"]))
            if not a or not b or a["invalid_at"] or b["invalid_at"]:
                continue
            items.append({"link_id": row["id"], "confidence": row["confidence"],
                          "note": row["note"],
                          "a": {"id": a["id"], "topic": a["topic"], "kind": a["kind"],
                                "text": (a["text"] or "")[:240]},
                          "b": {"id": b["id"], "topic": b["topic"], "kind": b["kind"],
                                "text": (b["text"] or "")[:240]}})
    finally:
        con.close()
    return {"ok": True, "count": len(items), "items": items}


@app.get("/stale", dependencies=[Depends(require_token)])
def stale(limit: int = Query(50, ge=1, le=1000),
          topic: str = Query("", max_length=200)):
    """Живые записи, у которых срок перепроверки прошёл (старые, но не мёртвые)."""
    now = _now()
    where = ("WHERE invalid_at IS NULL AND coalesce(review_after,'')<>'' "
             "AND review_after <= ?")
    params: list = [now]
    if topic.strip():
        where += " AND topic LIKE ?"
        params.append(topic.strip().rstrip("*") + "%")
    con = _conn()
    try:
        total = con.execute(f"SELECT count(*) c FROM facts {where}", params).fetchone()["c"]
        rows = con.execute(
            f"SELECT id, topic, kind, text, verified_at, review_after, "
            f"source_path, source_hash FROM facts {where} "
            f"ORDER BY review_after LIMIT ?", (*params, limit)).fetchall()
    finally:
        con.close()
    items = []
    for row in rows:
        text = row["text"] or ""
        items.append({
            "id": row["id"], "topic": row["topic"], "kind": row["kind"],
            "text": _shorten(text, 250),
            "verified_at": row["verified_at"] or "",
            "review_after": row["review_after"] or "",
            "source_path": row["source_path"] or "",
            "source_hash": row["source_hash"] or "",
        })
    return {"ok": True, "count": len(items), "total_due": total, "now": now,
            "items": items}


@app.post("/source/forget", dependencies=[Depends(require_token)])
async def source_forget(path: str = Query(..., min_length=3, max_length=512),
                        dry_run: bool = Query(False)):
    """Удалить из памяти все чанки файла — для удалённых и переименованных.

    Без `dry_run` удаляет физически, как `/forget`: держать в памяти текст файла,
    которого больше нет, значит отвечать про удалённый код как про живой.
    """
    con = _conn()
    try:
        ids = [int(r["id"]) for r in con.execute(
            "SELECT id FROM facts WHERE source_path=?", (path,))]
    finally:
        con.close()
    if dry_run:
        return {"ok": True, "path": path, "dry_run": True, "would_delete": len(ids)}
    return {"ok": True, "path": path, "deleted": _purge_facts(ids)}


@app.post("/expire", dependencies=[Depends(require_token)])
async def expire(
    kinds: str = Query("reasoning,tool,code"),
    days: int = Query(7, ge=1, le=3650),
    limit: int = Query(50000, ge=1, le=1000000),
    dry_run: bool = Query(True),
):
    """Проставить срок задним числом следовым записям — архив, не удаление.

    TTL работает только для новых записей: ставить `expires_at` старым фактам
    при миграции значило бы разом погасить часть памяти, которую никто не просил
    трогать. Это отдельное решение и отдельный вызов, по умолчанию `dry_run`.

    Записи не удаляются: у них появляется `expires_at`, и дальше их не видно в
    выдаче, но `/source`, `sqlite3` и повторный `/expire` с `days` побольше
    вернут их обратно. `pinned` не трогаем — закреплённое переживает срок.
    """
    kl = [k.strip() for k in kinds.split(",") if k.strip()]
    if not kl:
        raise HTTPException(status_code=400, detail="give kinds")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    marks = ",".join("?" * len(kl))
    con = _conn()
    try:
        where = (f"kind IN ({marks}) AND pinned=0 "
                 f"AND (expires_at IS NULL OR expires_at='') AND created_at < ?")
        args = [*kl, cutoff]
        victims = con.execute(
            f"SELECT id FROM facts WHERE {where} LIMIT ?", (*args, limit)
        ).fetchall()
        ids = [int(r["id"]) for r in victims]
        if dry_run:
            return {"ok": True, "dry_run": True, "kinds": kl, "days": days,
                    "cutoff": cutoff, "would_expire": len(ids), "sample": ids[:20]}
        if not ids:
            return {"ok": True, "dry_run": False, "kinds": kl, "days": days,
                    "cutoff": cutoff, "expired": 0}
        with _lock:
            con.execute(
                f"UPDATE facts SET expires_at=? WHERE id IN ({','.join('?' * len(ids))})",
                [_now(), *ids],
            )
            con.commit()
    finally:
        con.close()
    return {"ok": True, "dry_run": False, "kinds": kl, "days": days,
            "cutoff": cutoff, "expired": len(ids)}


@app.post("/pin", dependencies=[Depends(require_token)])
async def pin(id: int, pinned: bool = True):
    con = _conn()
    try:
        with _lock:
            cur = con.execute("UPDATE facts SET pinned=?, updated_at=? WHERE id=?",
                              (1 if pinned else 0, _now(), id))
            con.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="no such fact")
            fr = con.execute("SELECT * FROM facts WHERE id=?", (id,)).fetchone()
    finally:
        con.close()
    vec = await _embed(fr["text"])
    if vec is not None:
        _store_vector(id, vec, _payload(dict(fr)))
    return {"ok": True, "id": id, "pinned": pinned}


@app.delete("/forget", dependencies=[Depends(require_token)])
async def forget(id: int | None = None, topic: str | None = None):
    if id is None and not topic:
        raise HTTPException(status_code=400, detail="give id or topic")
    con = _conn()
    deleted = 0
    ids: list[int] = []
    try:
        with _lock:
            if id is not None:
                rows = con.execute("SELECT id FROM facts WHERE id=?", (id,)).fetchall()
                ids = [int(r["id"]) for r in rows]
                cur = con.execute("DELETE FROM facts WHERE id=?", (id,))
            else:
                rows = con.execute("SELECT id FROM facts WHERE topic=?", (topic,)).fetchall()
                ids = [int(r["id"]) for r in rows]
                cur = con.execute("DELETE FROM facts WHERE topic=?", (topic,))
            deleted = cur.rowcount
            con.commit()
            for fid in ids:
                try:
                    # В vec0 нет колонки rowid — только объявленный PRIMARY KEY.
                    con.execute("DELETE FROM fact_vec WHERE fact_id=?", (fid,))
                except Exception:
                    pass
                try:
                    con.execute("DELETE FROM fact_keys WHERE fact_id=?", (fid,))
                except Exception:
                    pass
                try:
                    con.execute("DELETE FROM fact_entity WHERE fact_id=?", (fid,))
                except Exception:
                    pass
                try:
                    con.execute("DELETE FROM fact_link WHERE src_id=? OR dst_id=?",
                                (fid, fid))
                except Exception:
                    pass
                try:
                    # sha-строка переживала удаление: повторная запись того же
                    # текста не могла занять своё место в fact_hash и теряла
                    # sha-дедуп навсегда.
                    con.execute("DELETE FROM fact_hash WHERE fact_id=?", (fid,))
                except Exception:
                    pass
            con.commit()
    finally:
        con.close()
    return {"ok": True, "deleted": deleted}


@app.post("/dedupe", dependencies=[Depends(require_token)])
def dedupe(apply: bool = Query(False), garbage: bool = Query(True),
           limit: int = Query(20000, ge=1, le=200000)):
    """Разовая уборка того, что уже накопилось.

    Группирует факты по нормализованному ключу (тот же текст без обёртки
    «U:»/«>» и без «[ran tool: …]») и оставляет одну запись из группы —
    самую длинную, при равенстве самую старую. С garbage=true дополнительно
    сносит записи, состоящие из вызовов тулов и оборванных ходов.
    """
    con = _conn()
    groups, victims = [], []
    try:
        ids_sql = ("string_agg(CAST(fact_id AS TEXT), ',' ORDER BY fact_id)"
                   if BACKEND == "postgres" else "group_concat(fact_id)")
        groups = con.execute(
            f"SELECT nkey, count(*) c, {ids_sql} ids FROM fact_keys "
            "GROUP BY nkey HAVING count(*) > 1 ORDER BY count(*) DESC LIMIT ?", (limit,)
        ).fetchall()
        for g in groups:
            ids = [int(x) for x in str(g["ids"]).split(",") if x]
            rows = con.execute(
                f"SELECT id, length(text) l, pinned FROM facts WHERE id IN ({','.join('?'*len(ids))})",
                ids,
            ).fetchall()
            if len(rows) < 2:
                continue
            rows.sort(key=lambda r: (-(r["pinned"] or 0), -(r["l"] or 0), r["id"]))
            keep = rows[0]["id"]
            victims += [r["id"] for r in rows[1:]]
        if garbage:
            for r in con.execute("SELECT id, text, kind FROM facts"):
                if r["id"] in victims:
                    continue
                if _garbage(r["text"], r["kind"]):
                    victims.append(r["id"])
    finally:
        con.close()

    if not apply:
        return {"ok": True, "dry_run": True, "groups": len(groups),
                "would_delete": len(victims), "sample": victims[:20]}

    con = _conn()
    try:
        with _lock:
            for i in range(0, len(victims), 500):
                part = victims[i:i + 500]
                ph = ",".join("?" * len(part))
                con.execute(f"DELETE FROM facts WHERE id IN ({ph})", part)
                con.execute(f"DELETE FROM fact_keys WHERE fact_id IN ({ph})", part)
                try:
                    con.execute(f"DELETE FROM fact_hash WHERE fact_id IN ({ph})", part)
                except Exception:
                    pass
                try:
                    con.execute(f"DELETE FROM fact_entity WHERE fact_id IN ({ph})", part)
                except Exception:
                    pass
                try:
                    con.execute(f"DELETE FROM fact_vec WHERE fact_id IN ({ph})", part)
                except Exception:
                    pass
                con.commit()
            if BACKEND != "postgres":
                con.execute("INSERT INTO facts_fts(facts_fts) VALUES('optimize')")
                con.commit()
    finally:
        con.close()
    return {"ok": True, "dry_run": False, "deleted": len(victims), "groups": len(groups)}
