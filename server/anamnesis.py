#!/usr/bin/env python3
"""Anamnesis - local memory service for limited-context LLMs.

Module name ``anamnesis`` and environment prefix ``ANAMNESIS_`` are kept for
backward compatibility. Production storage is PostgreSQL + pgvector; SQLite
with FTS5 + sqlite-vec remains the self-contained fallback mode.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import heapq
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import struct
import sys
import time
import threading
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import auth
import auth_oidc
import extraction_policy as extract_policy
import work
from auth_oidc import OidcError
from llm_consolidator import (
    ChatClient as LLMChatClient,
    LLMError,
    dream_messages,
    intake_messages,
)
from code_understanding import (
    CODE_EXTENSIONS,
    detect_language,
    identifier_tokens,
    is_ignored_dir,
    is_secret_path,
    parse_file,
)
import memfs as memfs_fmt
from logging_setup import (
    LOG,
    REQUEST_ID_HEADER,
    REQUEST_ID,
    configure_logging,
    get_request_id,
    request_id_from_header,
)
from redaction import redact_secrets

DB_PATH = os.environ.get("ANAMNESIS_DB", "/srv/anamnesis/context.db")
BASE_DB_DIR = os.path.dirname(os.path.abspath(DB_PATH))
TENANT_DIR = os.environ.get(
    "ANAMNESIS_TENANT_DIR", os.path.join(BASE_DB_DIR, "tenants"))
BACKEND = os.environ.get("ANAMNESIS_BACKEND", "sqlite").strip().lower() or "sqlite"
PG_DSN = os.environ.get("ANAMNESIS_PG_DSN", "").strip()
if BACKEND not in ("sqlite", "postgres"):
    raise RuntimeError(f"anamnesis: неизвестный ANAMNESIS_BACKEND={BACKEND!r}")
if BACKEND == "postgres":
    import psycopg
    from pg_store import (PgConnection, init_pg, rebuild_pg_search,  # noqa: F401
                          pg_vec_literal, pg_tsquery, pg_query_tokens,
                          PG_TEXT_CONFIG, close_pg_pools,
                          pg_apply_hnsw_search, pg_vector_operator)
    DB_ERRORS = (sqlite3.Error, psycopg.Error)
else:
    DB_ERRORS = sqlite3.Error
TOKEN = os.environ.get("ANAMNESIS_TOKEN", "").strip()
ALLOW_INSECURE = os.environ.get("ANAMNESIS_ALLOW_INSECURE", "").strip() == "1"
MAX_TEXT_CHARS = max(1, int(os.environ.get("ANAMNESIS_MAX_TEXT_CHARS", "20000")))
MAX_BATCH_ITEMS = max(1, int(os.environ.get("ANAMNESIS_MAX_BATCH_ITEMS", "1000")))
RATE_LIMIT_PER_WINDOW = max(0, int(os.environ.get("ANAMNESIS_RATE_LIMIT", "300")))
RATE_LIMIT_WINDOW_SECONDS = max(1, int(os.environ.get("ANAMNESIS_RATE_WINDOW", "60")))
EMBED_URL = os.environ.get("ANAMNESIS_EMBED_URL", "").strip()
EMBED_MODEL = os.environ.get("ANAMNESIS_EMBED_MODEL", "bge-m3")
EMBED_DIM = int(os.environ.get("ANAMNESIS_EMBED_DIM", "1024"))
DEFAULT_BUDGET = int(os.environ.get("ANAMNESIS_BUDGET", "800"))
CODE_MAX_FILE_BYTES = max(1024, int(os.environ.get("ANAMNESIS_CODE_MAX_FILE_BYTES", "262144")))
CODE_MAX_FILES = max(1, int(os.environ.get("ANAMNESIS_CODE_MAX_FILES", "2000")))
CODE_MAX_TOTAL_BYTES = max(1024, int(os.environ.get("ANAMNESIS_CODE_MAX_TOTAL_BYTES", "16777216")))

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
TRACES_IN_RECALL = os.environ.get("ANAMNESIS_TRACES_IN_RECALL", "0") == "1"

_lock = threading.Lock()
_wake = None
_WORKERS_READY = None
_vec_ready = False
_vec_error = ""
_metrics: dict[str, int] = {}
_TENANT_READY: set[str] = set()
_TENANT_INIT_LOCK = threading.RLock()
_TENANT_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
# Профили/команды получают store-тенанты u_<slug>/t_<slug>; префикс + 30
# символов укладывается в лимит tenant-slug (32).
_WORKSPACE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,29}$")

# Фоновые воркеры запускает только один процесс-лидер.  В PostgreSQL это
# session-level advisory lock (живёт, пока открыто соединение), в SQLite —
# отдельный файл-блокировка рядом с БД.  Ведущий периодически проверяет
# соединение; остальные процессы ждут и подхватывают роль после его ухода.
# Ключ PostgreSQL включает имя текущей БД: иначе тестовая и рабочая базы на
# одном сервере мешали бы друг другу (advisory locks в PG кластерные).
_PG_WORKER_LOCK_SEED = "anamnesis-worker-lock:"
_WORKER_LOCK_PATH = os.path.join(BASE_DB_DIR, ".anamnesis-worker.lock")
WORKER_LEADER_POLL_SECONDS = max(
    1.0, float(os.environ.get("ANAMNESIS_WORKER_LEADER_POLL", "5")))
WORKER_LEADER_HEARTBEAT_SECONDS = max(
    1.0, float(os.environ.get("ANAMNESIS_WORKER_LEADER_HEARTBEAT", "5")))
_WORKER_LEADER_MUTEX = threading.Lock()
_WORKER_LEADER_HANDLE = None


class Identity(NamedTuple):
    tenant: str
    role: str
    scopes: tuple[str, ...]
    token_id: int | None = None
    is_root: bool = False
    legacy: bool = False
    profile: str = ""
    team: str = ""
    store_tenant: str = ""
    token_role: str = ""
    token_name: str = ""

    def can(self, scope: str) -> bool:
        return scope in self.scopes


ROLE_SCOPES = {
    "reader": ("read",),
    "editor": ("read", "write"),
    "admin": ("read", "write", "admin"),
}
_ANON = Identity("default", "anonymous", ())
_IDENTITY: ContextVar[Identity | None] = ContextVar("anamnesis_identity", default=None)
# Строка активной UI-сессии (join platform_session/platform_account) для
# /ui*; для API-запросов всегда None. Сессия не даёт доступа к публичному API.
_UI_SESSION: ContextVar[dict | None] = ContextVar("anamnesis_ui_session", default=None)


def _bump(name: str, n: int = 1) -> None:
    """Счётчик тихих отказов: пропущенный вектор, упавший эмбеддинг, рерэнк.

    Без него «векторный поиск не работает» не отличить от «векторов нет»:
    обе ситуации выглядели как пустая выдача.
    """
    _metrics[name] = _metrics.get(name, 0) + n


def _log_best_effort(action: str, exc: Exception) -> None:
    """Записать сбой необязательного шага, не меняя его результата."""
    LOG.warning("best-effort %s failed (%s: %s)",
                action, type(exc).__name__, exc)


class _TokenBucketLimiter:
    """Потокобезопасный token bucket в памяти процесса.

    ``limit`` — размер корзины (сколько запросов можно сделать залпом), она
    же пополняется до ``limit`` за ``window`` секунд.  Ключ — хеш токена:
    сырые токены не хранятся даже в памяти ограничителя.
    """

    def __init__(self, limit: int, window: float, clock=time.monotonic):
        self.limit = max(0, int(limit))
        self.window = max(0.1, float(window))
        self.rate = (self.limit / self.window) if self.limit else 0.0
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._last_prune = 0.0
        self._lock = threading.Lock()

    def _prune_locked(self, now: float) -> None:
        if (len(self._buckets) < 4096
                and now - self._last_prune < max(60.0, self.window)):
            return
        cutoff = now - max(120.0, self.window * 2.0)
        stale = [key for key, (_tokens, last) in self._buckets.items()
                 if last < cutoff]
        for key in stale:
            self._buckets.pop(key, None)
        self._last_prune = now

    def check(self, key: str) -> tuple[bool, int]:
        """Потратить один токен: (разрешено, Retry-After в секундах)."""
        if self.limit <= 0:
            return True, 0
        with self._lock:
            now = float(self._clock())
            self._prune_locked(now)
            tokens, last = self._buckets.get(key, (float(self.limit), now))
            tokens = min(float(self.limit),
                         tokens + max(0.0, now - last) * self.rate)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                return True, 0
            self._buckets[key] = (tokens, now)
            retry = math.ceil((1.0 - tokens) / self.rate) if self.rate > 0 else self.window
            return False, max(1, int(retry))

    def size(self) -> int:
        with self._lock:
            return len(self._buckets)


_RATE_LIMITER = _TokenBucketLimiter(
    RATE_LIMIT_PER_WINDOW, RATE_LIMIT_WINDOW_SECONDS)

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
  -- Когда произошло событие, о котором запись (nullable, UTC ISO-8601).
  -- Пусто = «неизвестно»; created_at — когда запись появилась в памяти.
  occurred_at TEXT,
  -- Логическая область: агент (короткий slug) и плоский JSON-объект metadata.
  -- NULL = область/метаданные не заданы; старые записи не переписываются.
  agent_id TEXT,
  metadata TEXT CHECK (metadata IS NULL OR
    (CASE WHEN json_valid(metadata) THEN json_type(metadata) = 'object' ELSE 0 END)),
  hits INTEGER NOT NULL DEFAULT 0,
  -- Обращения для затухания (этап 6): use_count и время последней реальной
  -- выдачи. У старых записей 0 и '' — историю обращений не выдумываем.
  use_count INTEGER NOT NULL DEFAULT 0 CHECK(use_count >= 0),
  last_used_at TEXT NOT NULL DEFAULT '',
  -- Явная оценка полезности (P1 поиска): /feedback useful|wrong. Счётчики
  -- участвуют в ранжировании отдельным множителем, а не через hits/use_count.
  useful_count INTEGER NOT NULL DEFAULT 0 CHECK(useful_count >= 0),
  wrong_count INTEGER NOT NULL DEFAULT 0 CHECK(wrong_count >= 0),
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
  source_hash TEXT NOT NULL DEFAULT '',
  -- Политики извлечения (этап 7). Категория — отдельная ось, kind и topic
  -- не переписываются. policy_version/policy_ref фиксируют, под какой
  -- версией политики администратора появилась запись; 0 и '' — без политики.
  category TEXT NOT NULL DEFAULT '',
  policy_version INTEGER NOT NULL DEFAULT 0 CHECK(policy_version >= 0),
  policy_ref TEXT NOT NULL DEFAULT '',
  -- Обратимый архив: пусто — запись активна, непустая метка (ISO-время) —
  -- запись скрыта из обычной выдачи, но остаётся в базе до /restore или
  -- жёсткого /forget. Архивная запись не участвует в дедупликации.
  archived_at TEXT NOT NULL DEFAULT ''
);
-- Уникальность — только среди активных записей: архивная строка не должна
-- мешать новой активной записи с тем же текстом (иначе /remember пришлось бы
-- «воскрешать» архив, а это необратимо для пользователя). Архивные дубли
-- между собой разрешены; /restore проверяет конфликт с активной записью.
CREATE UNIQUE INDEX IF NOT EXISTS ux_facts
  ON facts(topic, kind, text, source_path) WHERE archived_at = '';
CREATE INDEX IF NOT EXISTS ix_facts_topic ON facts(topic);
CREATE INDEX IF NOT EXISTS ix_facts_occurred ON facts(occurred_at);
CREATE INDEX IF NOT EXISTS ix_facts_agent ON facts(agent_id)
  WHERE agent_id IS NOT NULL;
-- Области-фильтры этапа 2: равенство по episode_id и диапазон created_at.
-- episode_id — отдельный непартиальный индекс: частичный ix_facts_episode
-- (WHERE episode_id <> '') планировщик не обязан применять к равенству.
CREATE INDEX IF NOT EXISTS ix_facts_episode_scope ON facts(episode_id);
CREATE INDEX IF NOT EXISTS ix_facts_created ON facts(created_at);
-- Нормализованный metadata: одна строка на (факт, ключ). Значение хранится
-- как (тип, канонический текст), чтобы фильтр metadata.<key>=<value> был
-- обычным индексным доступом, одинаковым в SQLite и PostgreSQL.
CREATE TABLE IF NOT EXISTS fact_meta(
  fact_id INTEGER NOT NULL,
  key TEXT NOT NULL,
  value_type TEXT NOT NULL,
  value_text TEXT NOT NULL,
  PRIMARY KEY (fact_id, key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_fact_meta_lookup
  ON fact_meta(key, value_type, value_text, fact_id);
CREATE TABLE IF NOT EXISTS fact_keys(
  fact_id INTEGER PRIMARY KEY,
  nkey TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_fact_keys ON fact_keys(nkey);
-- Связь факт → сущность: одна строка на (факт, ключ). Ключ нормализован
-- (_enorm: NFKC + casefold), потому что «PRN1», «prn1» и «ＰＳＵ４５０» —
-- одна и та же модель, а unicode61 в FTS делит по дефису и точкам и
-- «PSU450» в запросе не находит «PSU-450» в тексте.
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
-- SQLite не умеет добавить CHECK к существующей таблице, поэтому для
-- мигрированных баз объектность metadata стерегут триггеры. Приложение
-- проверяет metadata раньше и строже (ключи, типы, размер, секреты).
CREATE TRIGGER IF NOT EXISTS facts_meta_obj_ai AFTER INSERT ON facts
WHEN NEW.metadata IS NOT NULL AND
  CASE WHEN json_valid(NEW.metadata) THEN json_type(NEW.metadata) <> 'object' ELSE 1 END
BEGIN
  SELECT RAISE(ABORT, 'facts.metadata must be a JSON object');
END;
CREATE TRIGGER IF NOT EXISTS facts_meta_obj_au AFTER UPDATE OF metadata ON facts
WHEN NEW.metadata IS NOT NULL AND
  CASE WHEN json_valid(NEW.metadata) THEN json_type(NEW.metadata) <> 'object' ELSE 1 END
BEGIN
  SELECT RAISE(ABORT, 'facts.metadata must be a JSON object');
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
-- Граф знаний: узлы типизированы (kind), факты — тоже узлы (fact_id задан).
-- Узел сущности имеет key='entity:<нормализованное имя>', узел факта —
-- 'fact:<id>'. Ключ уникален, поэтому «PRN1» из текста и от LLM — один узел.
CREATE TABLE IF NOT EXISTS graph_node(
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'concept',
  name TEXT NOT NULL DEFAULT '',
  fact_id INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_graph_node_fact
  ON graph_node(fact_id) WHERE fact_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_graph_node_kind ON graph_node(kind);
CREATE INDEX IF NOT EXISTS ix_graph_node_name ON graph_node(name);
-- Рёбра направленные, с провенансом. fact_id=0 — ручная/LLM-связь между
-- фактами; fact_id>0 — утверждение-источник (mentions/derived_from и т.п.).
CREATE TABLE IF NOT EXISTS graph_edge(
  id INTEGER PRIMARY KEY,
  src_id INTEGER NOT NULL,
  dst_id INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT 'related',
  fact_id INTEGER NOT NULL DEFAULT 0,
  confidence REAL NOT NULL DEFAULT 0,
  evidence TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  invalid_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_graph_edge
  ON graph_edge(src_id, dst_id, kind, fact_id);
CREATE INDEX IF NOT EXISTS ix_graph_edge_src ON graph_edge(src_id);
CREATE INDEX IF NOT EXISTS ix_graph_edge_dst ON graph_edge(dst_id);
CREATE INDEX IF NOT EXISTS ix_graph_edge_kind ON graph_edge(kind);
-- Конфликт — объект со статусом, а не просто ребро fact_link. Одна пара
-- фактов имеет одну карточку; повторное обнаружение усиливает confidence.
CREATE TABLE IF NOT EXISTS fact_conflict(
  id INTEGER PRIMARY KEY,
  pair_key TEXT NOT NULL UNIQUE,
  fact_a INTEGER NOT NULL,
  fact_b INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  source TEXT NOT NULL DEFAULT 'semantic',
  confidence REAL NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  resolution TEXT NOT NULL DEFAULT '',
  resolution_note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_fact_conflict_status ON fact_conflict(status, id);
CREATE INDEX IF NOT EXISTS ix_fact_conflict_a ON fact_conflict(fact_a);
CREATE INDEX IF NOT EXISTS ix_fact_conflict_b ON fact_conflict(fact_b);
-- Очередь LLM-заданий. Результат хранится как JSON для аудита; сырой ответ
-- модели не применяется без валидации в коде.
CREATE TABLE IF NOT EXISTS llm_job(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'consolidate',
  fact_id INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'new',
  tries INTEGER NOT NULL DEFAULT 0,
  err TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  next_try_at TEXT,
  result TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_llm_job_state ON llm_job(state, id);
CREATE INDEX IF NOT EXISTS ix_llm_job_fact ON llm_job(kind, fact_id, id);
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
-- Control plane платформы. В тенантных SQLite/схемах таблицы пусты; читаются
-- только из default-хранилища, поэтому токен одного тенанта не видит другой.
CREATE TABLE IF NOT EXISTS platform_tenant(
  id INTEGER PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_token(
  id INTEGER PRIMARY KEY,
  tenant_slug TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'reader',
  scopes TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  expires_at TEXT,
  revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_platform_token_tenant
  ON platform_token(tenant_slug, id);
-- Командный режим: профиль человека = личное физическое хранилище,
-- команда = общее хранилище; platform_member задаёт роль участника.
-- Читаются только из default-хранилища (как platform_tenant/platform_token).
CREATE TABLE IF NOT EXISTS platform_team(
  id INTEGER PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  tenant_slug TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_profile(
  id INTEGER PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  tenant_slug TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_member(
  id INTEGER PRIMARY KEY,
  team_slug TEXT NOT NULL,
  profile_slug TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'reader',
  -- manual — назначено администратором; oidc — синхронизировано с группой
  -- Authentik при входе. Ручные назначения синхронизация не перезаписывает.
  source TEXT NOT NULL DEFAULT 'manual',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(team_slug, profile_slug)
);
CREATE INDEX IF NOT EXISTS ix_platform_member_team
  ON platform_member(team_slug, id);
CREATE INDEX IF NOT EXISTS ix_platform_member_profile
  ON platform_member(profile_slug, team_slug);
-- Политики извлечения (этап 7): каждая строка — неизменяемая версия
-- политики для области tenant/team/profile. Читается только default.
CREATE TABLE IF NOT EXISTS platform_policy(
  id INTEGER PRIMARY KEY,
  scope_kind TEXT NOT NULL CHECK(scope_kind IN ('tenant','team','profile')),
  scope_id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK(version > 0),
  policy TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_by TEXT NOT NULL DEFAULT '',
  UNIQUE(scope_kind, scope_id, version)
);
CREATE INDEX IF NOT EXISTS ix_platform_policy_scope
  ON platform_policy(scope_kind, scope_id, version DESC);
-- Учётные записи людей, внешние/локальные identity и серверные сессии для
-- браузерной консоли (/ui). API-токены продолжают работать как раньше.
-- Эти таблицы читаются только из default-хранилища (control plane).
CREATE TABLE IF NOT EXISTS platform_account(
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  email TEXT,
  display_name TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  is_root INTEGER NOT NULL DEFAULT 0,
  -- local — root выдан CLI/администратором; oidc — группой Authentik.
  root_source TEXT NOT NULL DEFAULT '',
  profile_slug TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_platform_account_email
  ON platform_account(email) WHERE email IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_platform_account_status
  ON platform_account(status, id);
CREATE TABLE IF NOT EXISTS platform_identity(
  id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL,
  provider TEXT NOT NULL,
  subject TEXT NOT NULL,
  email TEXT NOT NULL DEFAULT '',
  email_verified INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  last_login_at TEXT,
  UNIQUE(provider, subject)
);
CREATE INDEX IF NOT EXISTS ix_platform_identity_account
  ON platform_identity(account_id, id);
CREATE TABLE IF NOT EXISTS platform_session(
  id INTEGER PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,
  account_id INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  revoked_at TEXT,
  csrf_hash TEXT NOT NULL,
  user_agent TEXT NOT NULL DEFAULT '',
  ip_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_platform_session_account
  ON platform_session(account_id, id);
CREATE INDEX IF NOT EXISTS ix_platform_session_expires
  ON platform_session(expires_at);
CREATE TABLE IF NOT EXISTS platform_auth_event(
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL,
  account_id INTEGER,
  actor_account_id INTEGER,
  actor_name TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  rate_key TEXT NOT NULL DEFAULT '',
  ip_hash TEXT NOT NULL DEFAULT '',
  user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_platform_auth_event_created
  ON platform_auth_event(created_at);
CREATE INDEX IF NOT EXISTS ix_platform_auth_event_account
  ON platform_auth_event(account_id, created_at);
CREATE INDEX IF NOT EXISTS ix_platform_auth_event_rate
  ON platform_auth_event(rate_key, created_at);
CREATE INDEX IF NOT EXISTS ix_platform_auth_event_kind
  ON platform_auth_event(kind, created_at);
CREATE TABLE IF NOT EXISTS platform_auth_flow(
  id INTEGER PRIMARY KEY,
  state_hash TEXT NOT NULL UNIQUE,
  provider TEXT NOT NULL,
  code_verifier TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  next_path TEXT NOT NULL DEFAULT '/ui/',
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_platform_auth_flow_expires
  ON platform_auth_flow(expires_at);
CREATE TABLE IF NOT EXISTS platform_group_map(
  id INTEGER PRIMARY KEY,
  provider TEXT NOT NULL,
  group_name TEXT NOT NULL,
  team_slug TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'reader',
  grant_root INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(provider, group_name, team_slug)
);
CREATE INDEX IF NOT EXISTS ix_platform_group_map_provider
  ON platform_group_map(provider, group_name);
-- Этап 4. Задачи, сессии и журнал процесса. Хранятся в текущем store
-- (профиль или команда), а не в control plane: у каждого физического
-- хранилища свои work_*. События только добавляются; статус/прогресс —
-- материализованные поля, а version служит оптимистической блокировкой.
CREATE TABLE IF NOT EXISTS work_project(
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_work_project_status ON work_project(status, id);
CREATE TABLE IF NOT EXISTS work_task(
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL,
  parent_id INTEGER,
  kind TEXT NOT NULL DEFAULT 'task'
    CHECK(kind IN ('goal','task','bug','idea')),
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  acceptance TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','active','blocked','paused','done','cancelled')),
  priority INTEGER NOT NULL DEFAULT 0 CHECK(priority BETWEEN 0 AND 100),
  stage TEXT NOT NULL DEFAULT '',
  owner_profile_slug TEXT NOT NULL DEFAULT '',
  assignee_agent TEXT NOT NULL DEFAULT '',
  claimed_by TEXT NOT NULL DEFAULT '',
  claim_expires_at TEXT,
  progress_current INTEGER NOT NULL DEFAULT 0 CHECK(progress_current >= 0),
  progress_total INTEGER NOT NULL DEFAULT 0 CHECK(progress_total >= 0),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  archived_at TEXT,
  version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
  CHECK(progress_total = 0 OR progress_current <= progress_total),
  CHECK(progress_total > 0 OR progress_current = 0)
);
CREATE INDEX IF NOT EXISTS ix_work_task_project
  ON work_task(project_id, status, id);
CREATE INDEX IF NOT EXISTS ix_work_task_parent
  ON work_task(parent_id) WHERE parent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_work_task_assignee
  ON work_task(assignee_agent, id) WHERE assignee_agent <> '';
CREATE INDEX IF NOT EXISTS ix_work_task_claimed
  ON work_task(claimed_by, id) WHERE claimed_by <> '';
CREATE INDEX IF NOT EXISTS ix_work_task_claim
  ON work_task(claim_expires_at) WHERE claim_expires_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_work_task_archived
  ON work_task(archived_at) WHERE archived_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS work_dependency(
  task_id INTEGER NOT NULL,
  depends_on_id INTEGER NOT NULL,
  relation TEXT NOT NULL DEFAULT 'blocks'
    CHECK(relation IN ('blocks','relates','duplicates','supersedes')),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  PRIMARY KEY(task_id, depends_on_id, relation),
  CHECK(task_id <> depends_on_id)
);
CREATE INDEX IF NOT EXISTS ix_work_dependency_depends
  ON work_dependency(depends_on_id, relation, task_id);
CREATE TABLE IF NOT EXISTS work_session(
  id INTEGER PRIMARY KEY,
  episode_id TEXT NOT NULL UNIQUE,
  agent_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active'
    CHECK(status IN ('active','paused','ended')),
  started_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  ended_at TEXT,
  created_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_work_session_agent
  ON work_session(agent_id, last_seen_at);
CREATE INDEX IF NOT EXISTS ix_work_session_status
  ON work_session(status, last_seen_at);
CREATE TABLE IF NOT EXISTS work_task_session(
  task_id INTEGER NOT NULL,
  episode_id TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'primary'
    CHECK(role IN ('primary','supporting')),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  PRIMARY KEY(task_id, episode_id)
);
-- У задачи не больше одной основной сессии; при привязке новой primary
-- прежняя становится supporting (см. server/work.py).
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_task_session_primary
  ON work_task_session(task_id) WHERE role = 'primary';
CREATE INDEX IF NOT EXISTS ix_work_task_session_episode
  ON work_task_session(episode_id, task_id);
CREATE TABLE IF NOT EXISTS work_event(
  id INTEGER PRIMARY KEY,
  project_id INTEGER,
  task_id INTEGER,
  episode_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(data)),
  actor_kind TEXT NOT NULL DEFAULT 'system'
    CHECK(actor_kind IN ('account','agent','system')),
  actor_id TEXT NOT NULL DEFAULT '',
  actor_name TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_work_event_task ON work_event(task_id, id);
CREATE INDEX IF NOT EXISTS ix_work_event_project ON work_event(project_id, id);
CREATE INDEX IF NOT EXISTS ix_work_event_episode
  ON work_event(episode_id, id) WHERE episode_id <> '';
CREATE INDEX IF NOT EXISTS ix_work_event_kind ON work_event(kind, id);
CREATE INDEX IF NOT EXISTS ix_work_event_created ON work_event(created_at);
-- Связь с фактами хранит только id (без дублирования текста); ровно одна
-- из ссылок task_id/event_id заполнена.
CREATE TABLE IF NOT EXISTS work_fact_link(
  id INTEGER PRIMARY KEY,
  task_id INTEGER,
  event_id INTEGER,
  fact_id INTEGER NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  CHECK ((task_id IS NOT NULL AND event_id IS NULL)
      OR (task_id IS NULL AND event_id IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_fact_link_task
  ON work_fact_link(task_id, fact_id) WHERE task_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_fact_link_event
  ON work_fact_link(event_id, fact_id) WHERE event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_work_fact_link_fact ON work_fact_link(fact_id);
-- SQLite не проверяет внешние ключи без PRAGMA, поэтому физическое удаление
-- факта (/forget, /source/forget, /dedupe) убирает его связи с задачами и
-- событиями триггером — так же, как ON DELETE CASCADE в PostgreSQL.
CREATE TRIGGER IF NOT EXISTS facts_work_link_ad AFTER DELETE ON facts BEGIN
  DELETE FROM work_fact_link WHERE fact_id = old.id;
END;
-- Понимание кода: отдельное пространство имён, не смешивается с facts.
CREATE TABLE IF NOT EXISTS code_repo(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS code_file(
  id INTEGER PRIMARY KEY,
  repo_id INTEGER NOT NULL,
  path TEXT NOT NULL,
  language TEXT NOT NULL DEFAULT 'text',
  content TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL DEFAULT 0,
  line_count INTEGER NOT NULL DEFAULT 1,
  parse_error TEXT NOT NULL DEFAULT '',
  parser TEXT NOT NULL DEFAULT '',
  indexed_at TEXT NOT NULL,
  UNIQUE(repo_id, path)
);
CREATE INDEX IF NOT EXISTS ix_code_file_repo ON code_file(repo_id, path);
CREATE TABLE IF NOT EXISTS code_symbol(
  id INTEGER PRIMARY KEY,
  repo_id INTEGER NOT NULL,
  file_id INTEGER NOT NULL,
  parent_id INTEGER,
  name TEXT NOT NULL,
  qualified_name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'function',
  start_line INTEGER NOT NULL DEFAULT 1,
  end_line INTEGER NOT NULL DEFAULT 1,
  signature TEXT NOT NULL DEFAULT '',
  docstring TEXT NOT NULL DEFAULT '',
  tokens TEXT NOT NULL DEFAULT '',
  is_exported INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_code_symbol_file ON code_symbol(file_id);
CREATE INDEX IF NOT EXISTS ix_code_symbol_repo_name ON code_symbol(repo_id, name);
CREATE INDEX IF NOT EXISTS ix_code_symbol_repo_qname
  ON code_symbol(repo_id, qualified_name);
CREATE TABLE IF NOT EXISTS code_edge(
  id INTEGER PRIMARY KEY,
  repo_id INTEGER NOT NULL,
  src_file_id INTEGER NOT NULL DEFAULT 0,
  src_symbol_id INTEGER NOT NULL DEFAULT 0,
  dst_name TEXT NOT NULL DEFAULT '',
  dst_symbol_id INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT 'calls',
  line INTEGER NOT NULL DEFAULT 0,
  confidence REAL NOT NULL DEFAULT 1.0,
  UNIQUE(repo_id, src_file_id, src_symbol_id, dst_name, kind, line)
);
CREATE INDEX IF NOT EXISTS ix_code_edge_dst
  ON code_edge(repo_id, kind, dst_name);
CREATE INDEX IF NOT EXISTS ix_code_edge_src
  ON code_edge(repo_id, src_symbol_id, kind);
CREATE INDEX IF NOT EXISTS ix_code_edge_file
  ON code_edge(repo_id, src_file_id);
-- Профиль: один текущий слот на (topic, sub_topic). Это отдельное от facts
-- пространство имён: слоты не попадают в FTS/векторы/recall и не протухают.
CREATE TABLE IF NOT EXISTS profile_slot(
  topic TEXT NOT NULL,
  sub_topic TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'fact',
  value TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 1.0,
  source TEXT NOT NULL DEFAULT 'manual',
  source_fact_id INTEGER,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(topic, sub_topic)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_profile_slot_updated
  ON profile_slot(updated_at DESC, topic, sub_topic);
CREATE INDEX IF NOT EXISTS ix_profile_slot_kind
  ON profile_slot(kind, topic, sub_topic);
CREATE INDEX IF NOT EXISTS ix_profile_slot_source_fact
  ON profile_slot(source_fact_id) WHERE source_fact_id IS NOT NULL;
-- Таймлайн: occurred_at — когда произошло, created_at — когда записали.
-- occurred_end — эксклюзивный конец интервала события (для overlap-запросов).
CREATE TABLE IF NOT EXISTS timeline_event(
  id INTEGER PRIMARY KEY,
  occurred_at TEXT NOT NULL,
  occurred_end TEXT NOT NULL,
  granularity TEXT NOT NULL,
  title TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'manual',
  topic TEXT NOT NULL DEFAULT '',
  dedupe_key TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_timeline_dedupe
  ON timeline_event(dedupe_key) WHERE dedupe_key <> '';
CREATE INDEX IF NOT EXISTS ix_timeline_time
  ON timeline_event(occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS ix_timeline_end
  ON timeline_event(occurred_end);
CREATE INDEX IF NOT EXISTS ix_timeline_source
  ON timeline_event(source, occurred_at DESC);
CREATE INDEX IF NOT EXISTS ix_timeline_topic
  ON timeline_event(topic, occurred_at DESC) WHERE topic <> '';
CREATE TABLE IF NOT EXISTS timeline_fact(
  event_id INTEGER NOT NULL,
  fact_id INTEGER NOT NULL,
  PRIMARY KEY(event_id, fact_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_timeline_fact_fact
  ON timeline_fact(fact_id);
-- MemFS: канонический markdown в memfs_doc, история — memfs_revision и
-- линейные коммиты memfs_commit. facts с source='memfs' — производный индекс.
CREATE TABLE IF NOT EXISTS memfs_doc(
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'topic',
  title TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  rev INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'live',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_memfs_doc_status ON memfs_doc(status, path);
CREATE TABLE IF NOT EXISTS memfs_commit(
  id INTEGER PRIMARY KEY,
  parent_id INTEGER,
  created_at TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'api',
  message TEXT NOT NULL DEFAULT '',
  tree_hash TEXT NOT NULL DEFAULT '',
  changes TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_memfs_commit_parent ON memfs_commit(parent_id);
CREATE TABLE IF NOT EXISTS memfs_revision(
  id INTEGER PRIMARY KEY,
  doc_id INTEGER NOT NULL,
  path TEXT NOT NULL,
  rev INTEGER NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  commit_id INTEGER,
  created_at TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'api',
  note TEXT NOT NULL DEFAULT '',
  UNIQUE(doc_id, rev)
);
CREATE INDEX IF NOT EXISTS ix_memfs_revision_path ON memfs_revision(path, rev);
CREATE INDEX IF NOT EXISTS ix_memfs_revision_commit ON memfs_revision(commit_id);
CREATE TABLE IF NOT EXISTS memfs_block(
  doc_id INTEGER NOT NULL,
  block_id TEXT NOT NULL,
  fact_id INTEGER NOT NULL DEFAULT 0,
  position INTEGER NOT NULL DEFAULT 0,
  retired_at TEXT,
  PRIMARY KEY(doc_id, block_id)
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS ux_memfs_block_fact
  ON memfs_block(fact_id) WHERE fact_id > 0;
CREATE INDEX IF NOT EXISTS ix_memfs_block_doc ON memfs_block(doc_id, position);
CREATE INDEX IF NOT EXISTS ix_memfs_block_fact ON memfs_block(fact_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- время события (occurred_at) ----------------------------------------------
# occurred_at — когда произошло событие. Это не created_at (когда запись
# появилась в памяти) и не reference_date (дата, относительно которой считается
# свежесть выдачи). Внутри — UTC: в SQLite канонический ISO-текст с +00:00, в
# PostgreSQL timestamptz. Пустое значение/NULL = «неизвестно».

_EVENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EVENT_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})$"
)


class EventTimeError(ValueError):
    """Строка не является допустимой датой события."""


def _parse_event_time(value, field: str = "occurred_at") -> datetime | None:
    """Строгий разбор даты события в aware UTC.

    ``YYYY-MM-DD`` — полночь UTC. Timestamp обязан иметь ``Z`` или смещение;
    наивный timestamp отклоняется (нельзя угадывать зону). Пусто/NULL — None.
    Смещение и время нормализуются в UTC. Исключение — EventTimeError.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if _EVENT_DATE_RE.fullmatch(raw):
            return datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if not _EVENT_TS_RE.fullmatch(raw):
            raise ValueError("format")
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EventTimeError(
            f"{field}: нужна дата YYYY-MM-DD или ISO-8601 со смещением/Z"
        ) from exc
    if dt.tzinfo is None:
        raise EventTimeError(
            f"{field}: timestamp без часового пояса запрещён; укажите Z или смещение"
        )
    return dt.astimezone(timezone.utc)


def _normalize_event_time(value, field: str = "occurred_at") -> str | None:
    dt = _parse_event_time(value, field)
    return dt.isoformat() if dt is not None else None


def _event_time_arg(value, field: str, *, end_of_day: bool = False
                    ) -> tuple[datetime | None, bool]:
    """Разобрать параметр запроса /recall.

    Возвращает ``(dt, exclusive_upper)``. Для ``occurred_to`` дата без времени
    означает конец дня: ``YYYY-MM-DD`` → следующий день 00:00 UTC исключительно.
    Для точного timestamp верхняя граница включительная (``<=``).
    """
    raw = "" if value is None else str(value).strip()
    try:
        dt = _parse_event_time(raw, field)
    except EventTimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if dt is None:
        return None, False
    if end_of_day and raw and _EVENT_DATE_RE.fullmatch(raw):
        return dt + timedelta(days=1), True
    return dt, False


# --- области памяти: agent_id, episode_id и metadata --------------------------
# agent_id — короткий slug; metadata — плоский JSON-объект со скалярными
# значениями (string/number/boolean/null). И то и другое необязательно и
# хранится как NULL, когда не задано. metadata дополнительно раскладывается в
# таблицу fact_meta: по ней строятся одинаковые индексированные фильтры на
# SQLite и PostgreSQL без JSON-операторов в горячем SQL.

_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_META_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_META_MAX_KEYS = 32
_META_MAX_BYTES = 4096
_META_MAX_VALUE_CHARS = 1024
_META_PREFIX = "metadata."


def _agent_id_norm(value) -> str | None:
    """Нормализовать agent_id; пусто → None. Исключение ValueError."""
    raw = "" if value is None else str(value).strip()
    if not raw:
        return None
    if not _AGENT_ID_RE.fullmatch(raw):
        raise ValueError(
            "agent_id: нужен slug из [a-z0-9_.-], начиная с буквы/цифры, до 64 символов")
    return raw


def _agent_id_arg(value, field: str = "agent_id") -> str | None:
    try:
        return _agent_id_norm(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _episode_id_norm(value) -> str | None:
    raw = "" if value is None else str(value).strip()
    if not raw:
        return None
    if len(raw) > 128 or "\x00" in raw:
        raise ValueError("episode_id: строка до 128 символов без NUL")
    return raw


def _episode_id_arg(value, field: str = "episode_id") -> str | None:
    try:
        return _episode_id_norm(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _meta_scalar(value, field: str = "metadata") -> tuple[str, str]:
    """Канонизировать скаляр metadata в (тип, текст) для fact_meta/фильтров.

    Типы: s — строка, n — число, b — boolean, z — null. Числа хранятся без
    различия int/float (5 и 5.0 совпадают), строки сравниваются как есть.
    """
    if value is None:
        return "z", "null"
    if isinstance(value, bool):
        return "b", ("true" if value else "false")
    if isinstance(value, int):
        return "n", str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field}: число должно быть конечным")
        if value.is_integer() and abs(value) < 2 ** 53:
            return "n", str(int(value))
        return "n", json.dumps(value, allow_nan=False)
    if isinstance(value, str):
        if len(value) > _META_MAX_VALUE_CHARS:
            raise ValueError(
                f"{field}: строка длиннее {_META_MAX_VALUE_CHARS} символов")
        if "\x00" in value:
            raise ValueError(f"{field}: NUL-символ запрещён")
        if redact_secrets(value) != value:
            raise ValueError(
                f"{field}: значение похоже на секрет; секреты и токены "
                "в metadata не сохраняются")
        return "s", value
    raise ValueError(
        f"{field}: допустимы только строка, число, boolean или null")


def _validate_metadata(value, field: str = "metadata") -> dict | None:
    """Проверить плоский metadata; None остаётся None, иначе новый dict."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{field}: нужен плоский JSON-объект")
    if len(value) > _META_MAX_KEYS:
        raise ValueError(f"{field}: не больше {_META_MAX_KEYS} ключей")
    out: dict = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _META_KEY_RE.fullmatch(key):
            raise ValueError(
                f"{field}: недопустимый ключ {key!r}; нужен [a-z][a-z0-9_-]*, "
                "до 64 символов")
        _meta_scalar(item, f"{field}.{key}")
        out[key] = item
    try:
        blob = json.dumps(out, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field}: не сериализуется в JSON: {exc}") from exc
    if len(blob.encode("utf-8")) > _META_MAX_BYTES:
        raise ValueError(
            f"{field}: слишком большой (максимум {_META_MAX_BYTES} байт JSON)")
    return out


def _metadata_json(value) -> str | None:
    """Канонический JSON для колонки metadata (None → None)."""
    if value is None:
        return None
    try:
        obj = value if isinstance(value, dict) else _metadata_db_out(value)
        if obj is None:
            return None
        return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None


def _metadata_db_out(value) -> dict | None:
    """Достать metadata из строки SQLite / jsonb PostgreSQL / dict."""
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return obj if isinstance(obj, dict) else None
    return None


def _meta_rows(metadata) -> list[tuple[str, str, str]]:
    meta = metadata if isinstance(metadata, dict) else _metadata_db_out(metadata)
    if not meta:
        return []
    try:
        obj = _validate_metadata(meta)
    except ValueError:
        return []
    return [(key, *_meta_scalar(obj[key], f"metadata.{key}"))
            for key in sorted(obj)]


def _replace_fact_meta(con, fid: int, metadata) -> None:
    """Переписать нормализованные пары fact_meta по полю facts.metadata."""
    con.execute("DELETE FROM fact_meta WHERE fact_id=?", (int(fid),))
    for key, vtype, vtext in _meta_rows(metadata):
        con.execute(
            "INSERT INTO fact_meta(fact_id,key,value_type,value_text) "
            "VALUES(?,?,?,?)", (int(fid), key, vtype, vtext))


def _apply_area_fill(con, fid: int, agent_id: str | None, metadata) -> None:
    """Дозаполнить agent_id/metadata существующей записи, не перезаписывая.

    Повторная запись из другой области не меняет владельца и уже известный
    metadata — как occurred_at и провенанс, они только дозаполняются.
    """
    sets: list[str] = []
    params: list = []
    if agent_id:
        sets.append("agent_id=COALESCE(NULLIF(agent_id,''), ?)")
        params.append(agent_id)
    if metadata is not None:
        sets.append("metadata=COALESCE(metadata, ?)")
        params.append(_metadata_json(metadata))
    if not sets:
        return
    con.execute(f"UPDATE facts SET {', '.join(sets)} WHERE id=?",
                (*params, int(fid)))
    if metadata is not None:
        row = con.execute("SELECT metadata FROM facts WHERE id=?",
                          (int(fid),)).fetchone()
        _replace_fact_meta(con, fid,
                           _metadata_db_out(row["metadata"]) if row else None)


def _meta_query_scalar(raw, key: str = "") -> tuple[str, str]:
    """Разобрать значение metadata.<key> из URL: JSON-скаляр или строка."""
    text = "" if raw is None else str(raw)
    field = f"metadata.{key}" if key else "metadata"
    if len(text) > _META_MAX_VALUE_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"{field}: значение длиннее {_META_MAX_VALUE_CHARS} символов")
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = text
    else:
        if isinstance(parsed, (dict, list)):
            raise HTTPException(
                status_code=422,
                detail=f"{field}: допустимы только скалярные значения")
    try:
        return _meta_scalar(parsed, field)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _metadata_pairs_from_query(items) -> list[tuple[str, str, str]]:
    """Собрать metadata.<key>=<value> из query-параметров запроса."""
    pairs: dict[str, tuple[str, str]] = {}
    for raw_key, raw_val in items:
        raw_key = str(raw_key)
        if not raw_key.startswith(_META_PREFIX):
            continue
        key = raw_key[len(_META_PREFIX):]
        if not _META_KEY_RE.fullmatch(key):
            raise HTTPException(
                status_code=422,
                detail=f"metadata.{key}: недопустимый ключ metadata")
        if key in pairs:
            raise HTTPException(
                status_code=422,
                detail=f"metadata.{key}: параметр указан дважды")
        pairs[key] = _meta_query_scalar(raw_val, key)
    return [(key, vtype, vtext) for key, (vtype, vtext) in sorted(pairs.items())]


def _metadata_pairs_from_mapping(mapping) -> list[tuple[str, str, str]]:
    if mapping is None:
        return []
    try:
        meta = _validate_metadata(mapping)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not meta:
        return []
    return [(key, *_meta_scalar(meta[key], f"metadata.{key}"))
            for key in sorted(meta)]


def _tags_norm(value) -> list[str]:
    """Фильтр tags: строка через запятую и/или список; все теги обязательны."""
    if value is None:
        return []
    raw_parts: list[str] = []
    if isinstance(value, str):
        raw_parts = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_parts = [str(x) for x in value if x is not None]
    else:
        raw_parts = [str(value)]
    tags: list[str] = []
    saw_text = False
    for part in raw_parts:
        for piece in part.split(","):
            piece = piece.strip()
            if not piece:
                continue
            saw_text = True
            if (len(piece) > 64 or "\x00" in piece
                    or any(ch.isspace() for ch in piece)):
                raise ValueError("tags: тег — до 64 символов без пробелов")
            if piece not in tags:
                tags.append(piece)
    if saw_text is False and any(p.strip() for p in raw_parts):
        raise ValueError("tags: пустой тег")
    if len(tags) > 32:
        raise ValueError("tags: не больше 32 тегов")
    return tags


def _parse_fact_filters(*, agent_id="", episode_id="", kind="", tags=None,
                        category="",
                        source="", created_from="", created_to="",
                        occurred_from="", occurred_to="",
                        metadata_pairs=()) -> dict:
    """Проверить и нормализовать общий набор фильтров /recall, /memories."""
    out: dict = {}
    try:
        out["agent_id"] = _agent_id_norm(agent_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    out["episode_id"] = _episode_id_arg(episode_id)
    k = "" if kind is None else str(kind).strip()
    if len(k) > 128 or "\x00" in k:
        raise HTTPException(
            status_code=422, detail="kind: строка до 128 символов без NUL")
    out["kind"] = k or None
    try:
        out["tags"] = _tags_norm(tags)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        out["category"] = extract_policy.normalize_category_name(category) or None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    src = "" if source is None else str(source).strip()
    if len(src) > 200 or "\x00" in src:
        raise HTTPException(
            status_code=422, detail="source: строка до 200 символов без NUL")
    out["source"] = src or None
    cf, _ = _event_time_arg(created_from, "created_from")
    ct, ct_ex = _event_time_arg(created_to, "created_to", end_of_day=True)
    if cf is not None and ct is not None and (cf > ct or (ct_ex and cf >= ct)):
        raise HTTPException(
            status_code=422,
            detail="created_from не может быть позже created_to")
    out["created_from"], out["created_to"] = cf, ct
    out["created_to_exclusive"] = ct_ex
    of, _ = _event_time_arg(occurred_from, "occurred_from")
    ot, ot_ex = _event_time_arg(occurred_to, "occurred_to", end_of_day=True)
    if of is not None and ot is not None and (of > ot or (ot_ex and of >= ot)):
        raise HTTPException(
            status_code=422,
            detail="occurred_from не может быть позже occurred_to")
    out["occurred_from"], out["occurred_to"] = of, ot
    out["occurred_to_exclusive"] = ot_ex
    out["metadata"] = list(metadata_pairs or ())
    return out


def _filters_active(flt: dict) -> bool:
    return any((
        flt.get("agent_id"), flt.get("episode_id"), flt.get("kind"),
        flt.get("tags"), flt.get("category"), flt.get("source"),
        flt.get("created_from"), flt.get("created_to"),
        flt.get("occurred_from"), flt.get("occurred_to"),
        flt.get("metadata"),
    ))


def _filter_sql_parts(flt: dict, alias: str = "") -> tuple[list[str], list]:
    """SQL-условия фильтров (без ведущего AND) и параметры к ним.

    Одинаковые для SQLite и PostgreSQL: даты — ISO-строки, теги — поиск
    целого слова через instr/strpos, metadata — EXISTS по fact_meta.
    """
    p = alias
    conds: list[str] = []
    params: list = []
    if flt.get("agent_id"):
        conds.append(f"{p}agent_id = ?")
        params.append(flt["agent_id"])
    if flt.get("episode_id"):
        conds.append(f"{p}episode_id = ?")
        params.append(flt["episode_id"])
    if flt.get("kind"):
        conds.append(f"{p}kind = ?")
        params.append(flt["kind"])
    if flt.get("category"):
        conds.append(f"{p}category = ?")
        params.append(flt["category"])
    if flt.get("source"):
        conds.append(f"{p}source = ?")
        params.append(flt["source"])
    for tag in flt.get("tags") or ():
        if BACKEND == "postgres":
            conds.append(f"strpos(' ' || {p}tags || ' ', ?) > 0")
        else:
            conds.append(f"instr(' ' || {p}tags || ' ', ?) > 0")
        params.append(f" {tag} ")
    if flt.get("created_from") is not None:
        conds.append(f"{p}created_at >= ?")
        params.append(flt["created_from"].isoformat())
    if flt.get("created_to") is not None:
        op = "<" if flt.get("created_to_exclusive") else "<="
        conds.append(f"{p}created_at {op} ?")
        params.append(flt["created_to"].isoformat())
    if flt.get("occurred_from") is not None:
        conds.append(f"{p}occurred_at >= ?")
        params.append(flt["occurred_from"].isoformat())
    if flt.get("occurred_to") is not None:
        op = "<" if flt.get("occurred_to_exclusive") else "<="
        conds.append(f"{p}occurred_at {op} ?")
        params.append(flt["occurred_to"].isoformat())
    for key, vtype, vtext in flt.get("metadata") or ():
        # IN, а не коррелированный EXISTS: на SQLite 3.45 планировщик для
        # EXISTS выбирал SCAN facts с точечным поиском по PK, тогда как
        # IN-подзапрос стабильно использует ix_fact_meta_lookup и на старых,
        # и на новых версиях SQLite. Семантика та же: fm.fact_id NOT NULL.
        conds.append(
            f"{p}id IN (SELECT fm.fact_id FROM fact_meta fm WHERE fm.key = ? "
            "AND fm.value_type = ? AND fm.value_text = ?)")
        params.extend((key, vtype, vtext))
    return conds, params


def _filter_sql(flt: dict, alias: str = "") -> tuple[str, list]:
    conds, params = _filter_sql_parts(flt, alias)
    return "".join(" AND " + c for c in conds), params


def _fact_passes_filters(fact, flt: dict) -> bool:
    """Проверка факта по тем же правилам, что и SQL-условия (пост-фильтр)."""
    if not _filters_active(flt):
        return True
    if not isinstance(fact, dict):
        try:
            fact = dict(fact)
        except Exception:
            return False
    if flt.get("agent_id") and (fact.get("agent_id") or None) != flt["agent_id"]:
        return False
    if flt.get("episode_id") and (fact.get("episode_id") or "") != flt["episode_id"]:
        return False
    if flt.get("kind") and (fact.get("kind") or "") != flt["kind"]:
        return False
    if flt.get("category") and (fact.get("category") or "") != flt["category"]:
        return False
    if flt.get("source") and (fact.get("source") or "") != flt["source"]:
        return False
    if flt.get("tags"):
        stored = " " + " ".join(str(fact.get("tags") or "").split()) + " "
        for tag in flt["tags"]:
            if f" {tag} " not in stored:
                return False
    meta = _metadata_db_out(fact.get("metadata"))
    for key, vtype, vtext in flt.get("metadata") or ():
        if not isinstance(meta, dict) or key not in meta:
            return False
        try:
            got = _meta_scalar(meta[key], f"metadata.{key}")
        except ValueError:
            return False
        if got != (vtype, vtext):
            return False
    for col, lo, hi, hi_ex in (
            ("created_at", flt.get("created_from"), flt.get("created_to"),
             bool(flt.get("created_to_exclusive"))),
            ("occurred_at", flt.get("occurred_from"), flt.get("occurred_to"),
             bool(flt.get("occurred_to_exclusive")))):
        if lo is None and hi is None:
            continue
        raw = fact.get(col)
        if not raw:
            return False
        try:
            when = _parse_event_time(raw, col)
        except EventTimeError:
            return False
        if when is None:
            return False
        if lo is not None and when < lo:
            return False
        if hi is not None:
            if hi_ex and when >= hi:
                return False
            if not hi_ex and when > hi:
                return False
    return True


def _iso_out(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _memory_item(row) -> dict:
    """Полная запись факта для GET /memories (ISO-даты, metadata — объект)."""
    f = dict(row)
    return {
        "id": int(f["id"]),
        "topic": f.get("topic") or "",
        "kind": f.get("kind") or "",
        "text": f.get("text") or "",
        "tags": f.get("tags") or "",
        "source": f.get("source") or "",
        "pinned": bool(f.get("pinned")),
        "priority": int(f["priority"]) if f.get("priority") is not None else None,
        "created_at": _iso_out(f.get("created_at")),
        "updated_at": _iso_out(f.get("updated_at")),
        "occurred_at": _iso_out(f.get("occurred_at")),
        "hits": int(f.get("hits") or 0),
        "use_count": int(f.get("use_count") or 0),
        "last_used_at": _iso_out(f.get("last_used_at")),
        "useful_count": int(f.get("useful_count") or 0),
        "wrong_count": int(f.get("wrong_count") or 0),
        "valid_from": _iso_out(f.get("valid_from")),
        "invalid_at": _iso_out(f.get("invalid_at")),
        "superseded_by": f.get("superseded_by"),
        "expires_at": _iso_out(f.get("expires_at")),
        "review_after": _iso_out(f.get("review_after")),
        "verified_at": _iso_out(f.get("verified_at")),
        "duplicate_count": int(f.get("duplicate_count") or 0),
        "revision_count": int(f.get("revision_count") or 0),
        "ent_at": _iso_out(f.get("ent_at")),
        "source_path": f.get("source_path") or "",
        "source_line": int(f.get("source_line") or 0),
        "episode_id": f.get("episode_id") or "",
        "agent_id": f.get("agent_id") or None,
        "metadata": _metadata_db_out(f.get("metadata")),
        "source_hash": f.get("source_hash") or "",
        "category": f.get("category") or "",
        "policy_version": int(f.get("policy_version") or 0),
        "policy_ref": f.get("policy_ref") or "",
        "archived_at": _iso_out(f.get("archived_at")),
    }


# --- профиль и таймлайн: время, курсоры, представление -------------------------

_GRAN_ORDER = {"year": 0, "month": 1, "day": 2, "hour": 3, "minute": 4, "second": 5}
_OCCURRED_RE = re.compile(
    r"^(\d{4})(?:-(\d{2})(?:-(\d{2})"
    r"(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?)?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)


def _parse_occurred(value: str, granularity: str | None = None) -> tuple[str, str, str]:
    """Разобрать дату события в канонический UTC-интервал [start, end).

    Точность входа задаёт гранулярность по умолчанию (YYYY → year, …).
    Явная гранулярность может быть только грубее или равна точности входа и
    округляет вниз в часовом поясе, указанном во входе (наивное время — UTC).
    Возвращает (occurred_at, occurred_end, granularity).
    """
    raw = str(value or "").strip()
    m = _OCCURRED_RE.match(raw)
    if not m:
        raise HTTPException(400, "invalid occurred_at")
    year, month, day, hh, mm, ss, frac, tz = m.groups()
    if month is None:
        precision = "year"
    elif day is None:
        precision = "month"
    elif hh is None:
        precision = "day"
    elif ss is None:
        precision = "minute"
    else:
        precision = "second"
    if granularity is None or granularity == "":
        gran = precision
    else:
        gran = str(granularity)
        if gran not in _GRAN_ORDER:
            raise HTTPException(400, "invalid granularity")
        if _GRAN_ORDER[gran] > _GRAN_ORDER[precision]:
            raise HTTPException(400, "granularity is finer than occurred_at")
    try:
        local = datetime(
            int(year), int(month or 1), int(day or 1),
            int(hh or 0), int(mm or 0), int(ss or 0), tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(400, "invalid occurred_at")
    # округляем вниз в локальном поясе входа
    if gran == "year":
        local = local.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    elif gran == "month":
        local = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif gran == "day":
        local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif gran == "hour":
        local = local.replace(minute=0, second=0, microsecond=0)
    elif gran == "minute":
        local = local.replace(second=0, microsecond=0)
    else:
        local = local.replace(microsecond=0)
    if gran == "year":
        end_local = local.replace(year=local.year + 1)
    elif gran == "month":
        end_local = (local.replace(day=28) + timedelta(days=4)).replace(day=1)
    elif gran == "day":
        end_local = local + timedelta(days=1)
    elif gran == "hour":
        end_local = local + timedelta(hours=1)
    elif gran == "minute":
        end_local = local + timedelta(minutes=1)
    else:
        end_local = local + timedelta(seconds=1)
    offset = timedelta(0)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        digits = tz[1:].replace(":", "")
        oh, om = int(digits[:2]), int(digits[2:])
        if oh > 23 or om > 59:
            raise HTTPException(400, "invalid timezone offset")
        offset = timedelta(hours=oh, minutes=om) * sign
    start_utc = (local - offset).astimezone(timezone.utc)
    end_utc = (end_local - offset).astimezone(timezone.utc)
    return (start_utc.isoformat(timespec="seconds"),
            end_utc.isoformat(timespec="seconds"), gran)


def _encode_cursor(obj: dict) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(value: str) -> dict:
    try:
        raw = str(value).encode("ascii")
        raw += b"=" * (-len(raw) % 4)
        obj = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))
        if not isinstance(obj, dict) or obj.get("v") != 1:
            raise ValueError
        return obj
    except Exception:
        raise HTTPException(400, "invalid cursor")


def _like_escape(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _slot_out(row) -> dict:
    return {k: row[k] for k in (
        "topic", "sub_topic", "kind", "value", "confidence", "source",
        "source_fact_id", "version", "created_at", "updated_at")}


def _event_out(row, fact_ids: list[int]) -> dict:
    out = {k: row[k] for k in (
        "id", "occurred_at", "occurred_end", "granularity", "title", "detail",
        "source", "topic", "dedupe_key", "version", "created_at", "updated_at")}
    out["fact_ids"] = sorted(int(x) for x in fact_ids)
    return out


def _cleanup_profile_timeline(con) -> None:
    """Убрать ссылки на несуществующие события/факты; сами слоты и события целы."""
    try:
        con.execute(
            "DELETE FROM timeline_fact WHERE event_id NOT IN (SELECT id FROM timeline_event) "
            "OR fact_id NOT IN (SELECT id FROM facts)")
        con.execute(
            "UPDATE profile_slot SET source_fact_id=NULL WHERE source_fact_id IS NOT NULL "
            "AND source_fact_id NOT IN (SELECT id FROM facts)")
    except DB_ERRORS as exc:
        LOG.debug("profile/timeline cleanup skipped: %s", exc)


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
        LOG.warning(
            "эмбеддер сменился (%s/%s -> %s/%s); /reindex без force запрещён, "
            "векторы пересчитать через POST /reindex?force=true",
            stored_model, stored_dim or "?", EMBED_MODEL, EMBED_DIM)


def _current_tenant() -> str:
    ident = _IDENTITY.get()
    if not ident:
        return "default"
    # X-Context-Team переключает data-соединение на общий store команды;
    # идентичность/токен при этом остаются личными (tenant = u_<profile>).
    return ident.store_tenant or ident.tenant or "default"


def _active_tenant_slugs() -> list[str]:
    """Активные тенанты для фоновых воркеров; при сбое — только default."""
    try:
        con = _control_conn()
        try:
            rows = con.execute(
                "SELECT slug FROM platform_tenant WHERE status='active' ORDER BY slug"
            ).fetchall()
            out = [str(r["slug"]) for r in rows if r["slug"] in ("default",) or _TENANT_SLUG_RE.fullmatch(str(r["slug"]))]
            return ["default"] + [s for s in out if s != "default"]
        finally:
            con.close()
    except Exception:
        LOG.exception("tenant scan failed; using default store only")
        return ["default"]


@contextmanager
def _worker_tenant(slug: str):
    if not slug or slug == "default":
        token = _IDENTITY.set(Identity("default", "admin", ROLE_SCOPES["admin"], legacy=True))
    else:
        token = _IDENTITY.set(Identity(slug, "admin", ROLE_SCOPES["admin"]))
    try:
        yield
    finally:
        _IDENTITY.reset(token)


def _try_acquire_worker_lock():
    """Попробовать стать лидером фоновых воркеров, не блокируясь.

    Возвращает непрозрачный handle, который надо держать открытым до конца
    лидерства, либо ``None``.  Блокировка живёт на уровне соединения, поэтому
    падение процесса освобождает её автоматически.
    """
    if BACKEND == "postgres":
        import psycopg

        conn = None
        try:
            conn = psycopg.connect(PG_DSN, autocommit=True)
            row = conn.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s || "
                "current_database(), 0))",
                (_PG_WORKER_LOCK_SEED,),
            ).fetchone()
            if row and bool(row[0]):
                return ("pg", conn)
            LOG.debug("worker leader lock is held by another process")
            conn.close()
            return None
        except Exception as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    LOG.debug("worker lock connection close failed", exc_info=True)
            LOG.warning("PostgreSQL worker leader lock failed (%s: %s)",
                        type(exc).__name__, exc)
            return None

    conn = None
    try:
        os.makedirs(os.path.dirname(_WORKER_LOCK_PATH) or ".", exist_ok=True)
        conn = sqlite3.connect(
            _WORKER_LOCK_PATH, timeout=0.05, check_same_thread=False)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS worker_lock("
            "id INTEGER PRIMARY KEY, acquired_at TEXT)")
        conn.commit()
        # RESERVED-блокировка держится до commit/rollback или закрытия
        # соединения.  Другие процессы получат «database is locked» и уйдут
        # ждать следующей попытки.
        conn.execute("BEGIN IMMEDIATE")
        return ("sqlite", conn)
    except sqlite3.OperationalError as exc:
        if conn is not None:
            conn.close()
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            LOG.debug("worker leader lock is held by another process: %s", exc)
        else:
            LOG.warning("SQLite worker leader lock failed: %s", exc)
        return None
    except Exception as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                LOG.debug("worker lock connection close failed", exc_info=True)
        LOG.warning("worker leader lock failed (%s: %s)",
                    type(exc).__name__, exc)
        return None


def _release_worker_lock_handle(handle) -> None:
    kind, conn = handle
    try:
        if kind == "sqlite":
            try:
                conn.rollback()
            except Exception:
                LOG.debug("worker lock rollback failed", exc_info=True)
        conn.close()
    except Exception as exc:
        LOG.warning("worker leader lock release failed (%s: %s)",
                    type(exc).__name__, exc)


def _acquire_worker_leader() -> bool:
    global _WORKER_LEADER_HANDLE
    with _WORKER_LEADER_MUTEX:
        if _WORKER_LEADER_HANDLE is not None:
            return True
        handle = _try_acquire_worker_lock()
        if handle is None:
            return False
        _WORKER_LEADER_HANDLE = handle
        LOG.info("background workers: leader lock acquired (backend=%s)", BACKEND)
        return True


def _worker_leader_alive() -> bool:
    """Проверить, что соединение-лидер ещё живо (а с ним и блокировка)."""
    with _WORKER_LEADER_MUTEX:
        handle = _WORKER_LEADER_HANDLE
        if handle is None:
            return False
        try:
            cur = handle[1].execute("SELECT 1")
            cur.fetchone()
            return True
        except Exception as exc:
            LOG.warning("worker leader lock lost (%s: %s)",
                        type(exc).__name__, exc)
            return False


def _release_worker_leader() -> None:
    global _WORKER_LEADER_HANDLE
    with _WORKER_LEADER_MUTEX:
        handle = _WORKER_LEADER_HANDLE
        _WORKER_LEADER_HANDLE = None
    if handle is None:
        return
    _release_worker_lock_handle(handle)
    LOG.info("background workers: leader lock released")


def _signal_workers_ready() -> None:
    ready = _WORKERS_READY
    if ready is not None:
        ready.set()


async def _worker_supervisor() -> None:
    """Держать лидерство и запускать/останавливать набор фоновых воркеров."""
    while True:
        acquire_task = asyncio.create_task(
            asyncio.to_thread(_acquire_worker_leader))
        try:
            acquired = await asyncio.shield(acquire_task)
        except asyncio.CancelledError:
            # Поток с connect()/блокировкой нельзя прервать.  Если он всё же
            # захватит лидерство уже после отмены supervisor, обязательно
            # освобождаем handle, иначе до конца процесса воркеры не поднимутся.
            def _cleanup_late_acquire(task):
                try:
                    if not task.cancelled() and task.exception() is None \
                            and task.result():
                        _release_worker_leader()
                except Exception:
                    LOG.exception("worker leader late-acquire cleanup failed")
            acquire_task.add_done_callback(_cleanup_late_acquire)
            raise
        if not acquired:
            _signal_workers_ready()
            await asyncio.sleep(WORKER_LEADER_POLL_SECONDS)
            continue
        tasks = [asyncio.create_task(_queue_worker())]
        if ANAMNESIS_MAINTENANCE_EVERY > 0:
            tasks.append(asyncio.create_task(_maintenance_loop()))
        if LLM_ENABLED:
            tasks.append(asyncio.create_task(_llm_worker()))
        if _graph_auto_backfill_enabled():
            tasks.append(asyncio.create_task(_graph_backfill_loop()))
        try:
            while True:
                done, _pending = await asyncio.wait(
                    tasks,
                    timeout=WORKER_LEADER_HEARTBEAT_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done:
                    for finished in done:
                        if finished.cancelled():
                            continue
                        exc = finished.exception()
                        if exc is not None:
                            LOG.error("background worker stopped: %s", exc,
                                      exc_info=exc)
                        else:
                            LOG.warning("background worker exited unexpectedly: %s",
                                        finished.get_name())
                    break
                if not await asyncio.to_thread(_worker_leader_alive):
                    LOG.error("background worker leader lost; stopping workers")
                    break
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            _release_worker_leader()
        # Не крутимся горячим циклом, если воркер завершился сразу.
        await asyncio.sleep(WORKER_LEADER_POLL_SECONDS)


def _tenant_schema(slug: str) -> str:
    return "tenant_" + slug


def _tenant_db_path(slug: str) -> str:
    return os.path.join(TENANT_DIR, f"{slug}.db")


def _open_sqlite(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=False, timeout=10)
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


def _open_pg(tenant: str = "default") -> PgConnection:
    if not PG_DSN:
        raise RuntimeError("anamnesis: ANAMNESIS_BACKEND=postgres, но ANAMNESIS_PG_DSN пуст")
    con = PgConnection(PG_DSN, pooled=True)
    if tenant and tenant != "default":
        schema = _tenant_schema(tenant)
        con.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        con.execute(f'SET search_path TO "{schema}", public')
        # Кеши разбора/IDF ключуются db_key; без схемы тенанты делили бы кеш.
        con.db_key = f"{getattr(con, 'db_key', 'pg')}:{schema}"
        con.commit()
    else:
        # Соединение пришло из общего пула: после прошлого арендатора в нём
        # мог остаться чужой search_path.  RESET возвращает путь по умолчанию
        # из DSN/роли, не полагаясь на то, что пул сам всё почистил.
        con.execute("RESET search_path")
        con.commit()
    return con


def _ensure_store_embed_meta(con) -> None:
    if not _meta_get(con, "embed_model"):
        _meta_set(con, "embed_model", EMBED_MODEL)
        _meta_set(con, "embed_dim", EMBED_DIM)


def _ensure_tenant_store(slug: str) -> None:
    """Лениво создать физически отдельное хранилище тенанта (идемпотентно)."""
    if not slug or slug == "default":
        return
    if not _TENANT_SLUG_RE.fullmatch(slug):
        raise RuntimeError(f"anamnesis: недопустимый slug тенанта {slug!r}")
    if slug in _TENANT_READY:
        return
    with _TENANT_INIT_LOCK:
        if slug in _TENANT_READY:
            return
        if BACKEND == "postgres":
            con = _open_pg(slug)
            try:
                init_pg(con, EMBED_DIM, with_indexes=True,
                        schema=_tenant_schema(slug))
                _cleanup_profile_timeline(con)
                _ensure_store_embed_meta(con)
                con.commit()
            finally:
                con.close()
        else:
            os.makedirs(TENANT_DIR, exist_ok=True)
            con = _open_sqlite(_tenant_db_path(slug))
            try:
                con.executescript(SCHEMA)
                _migrate(con)
                _ensure_store_embed_meta(con)
                try:
                    con.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS fact_vec USING vec0("
                        f"fact_id INTEGER PRIMARY KEY, embedding float[{EMBED_DIM}])"
                    )
                except DB_ERRORS as exc:
                    LOG.debug("tenant %s: optional vec0 table not created: %s",
                              slug, exc)
                con.commit()
            finally:
                con.close()
        _TENANT_READY.add(slug)


def _conn_for_tenant(tenant: str = "default"):
    if not tenant or tenant == "default":
        if BACKEND == "postgres":
            return _open_pg("default")
        return _open_sqlite(DB_PATH)
    _ensure_tenant_store(tenant)
    if BACKEND == "postgres":
        return _open_pg(tenant)
    os.makedirs(TENANT_DIR, exist_ok=True)
    return _open_sqlite(_tenant_db_path(tenant))


def _control_conn():
    """Соединение с default-хранилищем для control plane (вне тенантного контекста)."""
    return _conn_for_tenant("default")


def _conn():
    """Соединение текущего тенанта запроса; вне запроса — default-хранилище."""
    return _conn_for_tenant(_current_tenant())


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
    "config": int(os.environ.get("ANAMNESIS_TTL_CONFIG", "90")),
    "preference": int(os.environ.get("ANAMNESIS_TTL_PREFERENCE", "90")),
    "discovery": int(os.environ.get("ANAMNESIS_TTL_DISCOVERY", "180")),
    "pattern": int(os.environ.get("ANAMNESIS_TTL_PATTERN", "180")),
    "decision": int(os.environ.get("ANAMNESIS_TTL_DECISION", "180")),
    "architecture": int(os.environ.get("ANAMNESIS_TTL_ARCHITECTURE", "365")),
    "bugfix": int(os.environ.get("ANAMNESIS_TTL_BUGFIX", "365")),
    "policy": int(os.environ.get("ANAMNESIS_TTL_POLICY", "365")),
    # Следовые классы. Это не знания, а шум хода: «прогнал тест, упало»,
    # «вызвал тул». У них hits=0, и из обычной выдачи они исключены. Держать
    # их дольше недели незачем, но и стирать сразу нельзя: по свежим следам
    # разбирают, что было.
    "reasoning": int(os.environ.get("ANAMNESIS_TTL_REASONING", "7")),
    "tool": int(os.environ.get("ANAMNESIS_TTL_TOOL", "7")),
    "code": int(os.environ.get("ANAMNESIS_TTL_CODE", "7")),
}
# Когда показать факт человеку на ревью. Всегда меньше TTL: просроченный
# review — это «посмотри, ещё верно?», а не «удаляю».
REVIEW_DAYS_BY_KIND = {
    ("config", "preference", "settings"): int(os.environ.get("ANAMNESIS_REVIEW_FAST", "30")),
    ("discovery", "pattern", "decision", "fact"): int(os.environ.get("ANAMNESIS_REVIEW_MID", "60")),
    ("architecture", "bugfix", "policy", "skill", "chat"):
        int(os.environ.get("ANAMNESIS_REVIEW_SLOW", "180")),
}
# Неизвестный тип считается средним: лучше напомнить проверить, чем забыть.
REVIEW_DAYS_DEFAULT = int(os.environ.get("ANAMNESIS_REVIEW_MID", "60"))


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
    """Чанки версии (включая погашенные) в порядке строк файла.

    Архивные чанки входят в историческую версию: файл когда-то их содержал.
    Флаг archived_at нужен /rollback, чтобы не «воскрешать» их молча.
    """
    return [dict(r) for r in con.execute(
        "SELECT f.id, f.source_line, f.text, f.invalid_at, f.valid_from, f.kind, "
        "f.archived_at "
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
ANAMNESIS_SEM_DUP = float(os.environ.get("ANAMNESIS_SEM_DUP", "0.93"))
ANAMNESIS_SEM_NEAR = float(os.environ.get("ANAMNESIS_SEM_NEAR", "0.78"))
ANAMNESIS_LINK_DF_MAX = int(os.environ.get("ANAMNESIS_LINK_DF_MAX", "5000"))
ANAMNESIS_MAINTENANCE_EVERY = int(os.environ.get("ANAMNESIS_MAINTENANCE_EVERY", "21600"))
ANAMNESIS_MAINT_PAIRS = int(os.environ.get("ANAMNESIS_MAINT_PAIRS", "500"))

# --- граф знаний -------------------------------------------------------------
# Графовый канал — дополнительный сигнал к RRF, а не замена поиску. Он
# включается только при непустом запросе, ходит не глубже GRAPH_HOPS и не
# разгоняет хабы: у узла с сотнями упоминаний вес делится на sqrt(степени).
# По умолчанию 0: существующая выдача и её тесты не меняются, пока графовый
# сигнал не включён явно (graph_w в /recall или ANAMNESIS_GRAPH_W в env).
GRAPH_W = max(0.0, min(3.0, float(os.environ.get("ANAMNESIS_GRAPH_W", "0.0"))))
GRAPH_HOPS = max(1, min(4, int(os.environ.get("ANAMNESIS_GRAPH_HOPS", "2"))))
GRAPH_MAX_DEGREE = max(8, int(os.environ.get("ANAMNESIS_GRAPH_MAX_DEGREE", "250")))
GRAPH_MAX_FRONTIER = max(20, int(os.environ.get("ANAMNESIS_GRAPH_MAX_FRONTIER", "250")))
GRAPH_BACKFILL_BATCH = max(1, min(1000, int(os.environ.get("ANAMNESIS_GRAPH_BACKFILL_BATCH", "200"))))
GRAPH_NODE_KINDS = {"fact", "concept", "person", "organization", "project", "service",
                    "technology", "document", "place", "event", "other",
                    "name", "code", "ip", "port", "path", "hex", "quoted"}
GRAPH_RELATIONS = {"mentions", "related", "supports", "contradicts", "supersedes",
                   "duplicate_of", "depends_on", "part_of", "causes", "derived_from",
                   "manual"}

# --- LLM-консолидация --------------------------------------------------------
# Без явно заданного URL провайдера ни одного внешнего запроса не будет.
# Ключ не логируется и не попадает в БД; в ответах API его тоже нет.
LLM_URL = os.environ.get("ANAMNESIS_LLM_URL", "").strip()
LLM_MODEL = os.environ.get("ANAMNESIS_LLM_MODEL", "").strip()
LLM_API_KEY = os.environ.get("ANAMNESIS_LLM_API_KEY", "").strip()
LLM_ENABLED = bool(LLM_URL and LLM_MODEL)
LLM_AUTO = os.environ.get("ANAMNESIS_LLM_AUTO", "1").strip().lower() not in ("0", "false", "no")
LLM_TIMEOUT = max(1.0, float(os.environ.get("ANAMNESIS_LLM_TIMEOUT", "60")))
LLM_MIN_CONF = max(0.0, min(1.0, float(os.environ.get("ANAMNESIS_LLM_MIN_CONF", "0.75"))))
LLM_RELATION_MIN_CONF = max(0.0, min(1.0, float(os.environ.get("ANAMNESIS_LLM_RELATION_MIN_CONF", "0.5"))))
LLM_CANDIDATES = max(1, min(30, int(os.environ.get("ANAMNESIS_LLM_CANDIDATES", "8"))))
LLM_DREAM_EVERY = max(0, int(os.environ.get("ANAMNESIS_LLM_DREAM_EVERY", "86400")))
LLM_DREAM_BATCH = max(2, min(100, int(os.environ.get("ANAMNESIS_LLM_DREAM_BATCH", "20"))))
LLM_DREAM_MIN_CONF = max(0.0, min(1.0, float(os.environ.get("ANAMNESIS_LLM_DREAM_MIN_CONF", "0.8"))))
LLM_MAX_ATTEMPTS = max(1, min(10, int(os.environ.get("ANAMNESIS_LLM_MAX_ATTEMPTS", "3"))))


def _llm_chat() -> LLMChatClient:
    """Свежий клиент на вызов: тесты подменяют именно эту точку."""
    return LLMChatClient(LLM_URL, LLM_MODEL, LLM_API_KEY, LLM_TIMEOUT)
# Гасить старую запись можно только там, где новая версия её правда отменяет.
# Для kind=fact «похожий текст в той же теме» ≠ «устарело»: два разных
# устройства с почти одинаковым описанием (БП 450 Вт и БП 1200 Вт) дают
# jaccard 0.9+, и гашение съело бы верный факт. Похожие факты не гасятся
# автоматически только по сходству текста: для этого нужна отдельная проверка.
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


RERANK_URL = os.environ.get("ANAMNESIS_RERANK_URL", "http://127.0.0.1:8083/rerank")
FTS_W = float(os.environ.get("ANAMNESIS_FTS_W", "1.0"))
VEC_W = float(os.environ.get("ANAMNESIS_VEC_W", "0.5"))
RECENCY_W = float(os.environ.get("ANAMNESIS_RECENCY_W", "0.0"))
# Амплитуда веса по kind — см. _final_score. 1.0 = исторические 0.5–1.5,
# 0 = приоритет не влияет на порядок.
PRIO_W = float(os.environ.get("ANAMNESIS_PRIO_W", "1.0"))
# Канал редких термов: вес и порог «редкости» (в записях базы).
RARE_W = float(os.environ.get("ANAMNESIS_RARE_W", "1.0"))
RARE_DF = int(os.environ.get("ANAMNESIS_RARE_DF", "20"))
# FTS-скоринг PostgreSQL: термы чаще этого df не участвуют в IDF-сумме.
# 2000 — практический порог: очень частые слова не должны топить редкий терм.
PG_RANK_DF = int(os.environ.get("ANAMNESIS_PG_RANK_DF", "2000"))
# BM25-переранжирование top60 PostgreSQL FTS.  ts_rank_cd*IDF даёт мало
# уровней скора (десятки документов с одинаковым score), к тому же norm=4
# наказывает повторения термов.  Здесь считается формула FTS5 bm25() по тем же
# позициям tsvector; отключается ANAMNESIS_PG_BM25_RERANK=0.
PG_BM25_RERANK = os.environ.get("ANAMNESIS_PG_BM25_RERANK", "1") not in ("0", "false", "no", "")
PG_BM25_CANDIDATES = int(os.environ.get("ANAMNESIS_PG_BM25_CANDIDATES", "200"))
# 0 = брать среднюю длину из fact_search.doc_len (с кешем); положительное
# число — ручной override для фиксированного снимка/эксперимента.
PG_BM25_AVGDL = float(os.environ.get("ANAMNESIS_PG_BM25_AVGDL", "0"))
PG_BM25_K1 = float(os.environ.get("ANAMNESIS_PG_BM25_K1", "1.2"))
PG_BM25_B = float(os.environ.get("ANAMNESIS_PG_BM25_B", "0.75"))
# Доля старого IDF-скора в нормализованной смеси с BM25 (0 — чистый BM25).
# В лексическом режиме (vec_w=0) это PG_BM25_BLEND; в гибриде с вектором
# смесь задаёт PG_BM25_HYBRID_BLEND (отдельная ручка для гибридного режима).
PG_BM25_BLEND = float(os.environ.get("ANAMNESIS_PG_BM25_BLEND", "0.1"))
PG_BM25_HYBRID_BLEND = float(os.environ.get("ANAMNESIS_PG_BM25_HYBRID_BLEND", "0.5"))
# Токен-разделитель полей в fact_search.document (см. pg_store.py). Он есть
# только в PostgreSQL-индексе, в doc_len и BM25-длину не входит.
PG_FIELD_SENTINEL = "anamnesisfieldboundary"
# Константа RRF. 60 — классическая, но при ней верхние ранги почти равны.
# 18 сильнее различает места. Значение можно переопределить без пересборки
# индекса.
RRF_K = float(os.environ.get("ANAMNESIS_RRF_K", "18"))
# Порог хука был 0.015 при RRF_K=60 и соответствовал ~7-му рангу одного
# канала. Сохраняем тот же ранг при другой константе, а не абсолютное число.
HOOK_MIN_SCORE = round(min(
    1.0,
    1.0 / (max(RRF_K, 1e-9) + max(0.0, 1.0 / 0.015 - 60.0)),
), 4)
_PG_BM25_INFO: dict[tuple[str, str, bool], tuple[float, list[str], float]] = {}
_PG_AVGDL_CACHE: dict[str, tuple[float, float]] = {}
RECENCY_DAYS = float(os.environ.get("ANAMNESIS_RECENCY_DAYS", "14"))
CHAT_W = float(os.environ.get("ANAMNESIS_CHAT_W", "1.0"))
# Лимит обрезки для чанков истории чата. Ответ часто лежит в середине или
# хвосте длинного чанка, поэтому для kind=chat действует отдельный, более
# щедрый лимит. 0 — обрезать как всё остальное.
CHAT_MAX_CHARS = int(os.environ.get("ANAMNESIS_CHAT_MAX_CHARS", "900"))
ENT_W = float(os.environ.get("ANAMNESIS_ENT_W", "0.8"))
# Порог «хаба»: сущность, встречающаяся в базе чаще, чем в 1% фактов, ничего
# не различает (sqlite, anamnesis, jaccard). Считается вживую от размера базы
# только в /health; в канале — жёсткое число, чтобы SQL был одним запросом.
ENT_MAX_DF = int(os.environ.get("ANAMNESIS_ENT_MAX_DF", "92"))
# Выдача без запроса: доля одного kind в пуле. Без кэпа свежие или частые
# записи одного типа вытесняют остальные; кэп держит разнообразие.
EMPTY_KIND_CAP = float(os.environ.get("ANAMNESIS_EMPTY_KIND_CAP", "0.35"))

# --- temporal ---
# Свежесть — надбавка внутри взвешенного RRF, а не четвёртый список каналов.
# TEMPORAL_W — доля лучшего совпадения: 0.03 значит, что самая старая запись
# может отстать от самой новой на 3 % base, то есть ~2,3 позиции векторного
# ранга. Нормировка на max_rrf обязательна: сырые веса каналов берутся из env,
# и правка ANAMNESIS_FTS_W молча меняла бы силу свежести.
# Кламп обязателен: env не проходит через валидацию FastAPI, и ANAMNESIS_TEMPORAL_W=0.5
# даёт 50 % надбавки — свежесть переворачивает выдачу, а в ответе это не видно.
TEMPORAL_W = max(0.0, min(0.08, float(os.environ.get("ANAMNESIS_TEMPORAL_W", "0.03"))))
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

# Пул кандидатов на канал. 60 — компромисс: большее значение повышает полноту
# на длинном limit, но растёт задержка.
POOL_MIN = int(os.environ.get("ANAMNESIS_POOL_MIN", "60"))

# --- этап 6: затухание по обращениям -----------------------------------------
# Выключено по умолчанию: без флага score и порядок выдачи не меняются.
DECAY_ENABLED = os.environ.get("ANAMNESIS_DECAY", "0").strip().lower() not in (
    "", "0", "false", "no", "off")
# Множитель к score после всех весов: неиспользуемая запись получает 0.3,
# часто и недавно использованная — до 1.5. Pinned/constraint/decision — 1.0.
DECAY_MIN_MULTIPLIER = 0.3
DECAY_MAX_MULTIPLIER = 1.5
# Масштаб спада по времени последнего использования (экспонента e^-age/tau).
DECAY_TAU_DAYS = max(1.0, min(3650.0, float(
    os.environ.get("ANAMNESIS_DECAY_TAU_DAYS", "30"))))
# Частота насыщается на этом числе использований (логарифмическая шкала).
DECAY_FREQ_CAP = max(1, min(1000, int(
    os.environ.get("ANAMNESIS_DECAY_FREQ_CAP", "10"))))
# Пул кандидатов при включённом decay: не меньше удвоенного базового пула,
# top_k × 3 и 50 записей. Одного «top_k × 3» мало: базовый пул уже равен
# max(top_k × 3, POOL_MIN=60), поэтому без коэффициента к базе расширения не
# было бы вовсе, и затухание не могло бы поднять в выдачу запись за пределами
# обычных 60 кандидатов.
DECAY_POOL_FACTOR = 3
DECAY_POOL_BASE_FACTOR = 2
DECAY_POOL_MIN = max(1, int(os.environ.get("ANAMNESIS_DECAY_POOL_MIN", "50")))
DECAY_PROTECTED_KINDS = ("constraint", "decision")

# --- P1 поиска: явная полезность и порог выдачи ------------------------------
# /feedback useful|wrong даёт собственный, не зависящий от поисковых выдач
# сигнал. Множитель ограничен 0.5…1.5: одна оценка меняет скор на ±25 %,
# серия — до ±50 %, но не переворачивает выдачу бесконечно.
FEEDBACK_WEIGHT = 0.5
FEEDBACK_MIN_MULTIPLIER = 0.5
FEEDBACK_MAX_MULTIPLIER = 1.5

# Отсев частых термов в FTS-запросе: доля базы, выше которой слово считается
# шумом и в MATCH не попадает. 0 — выключить фильтр. Обоснование — в docstring
# `_fts_match`.
DF_MAX = float(os.environ.get("ANAMNESIS_DF_MAX", "0.0"))
DF_MIN = 500  # абсолютный порог: на маленькой базе фильтр не включается
_DF_TTL = 300.0
_DF_CACHE: dict[tuple[str, str], tuple[float, int]] = {}
_DF_TOTAL: dict[str, list] = {}
_DF_CACHE_MAX = 50_000

# Префиксное совпадение в FTS (`"слово"*` + усечённая основа). Добирает
# словоформы и поднимает MRR, но матчит больше строк и может быть медленнее.
# Флаг даёт выбор: `ANAMNESIS_FTS_PREFIX=0` — точные словоформы для слабого
# железа.
FTS_PREFIX = os.environ.get("ANAMNESIS_FTS_PREFIX", "1") not in ("0", "false", "no", "")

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
# вниз, потому что её слой исчерпал квоту. Поэтому по умолчанию — поиск по
# score (слой остаётся меткой и границей обрезки), а квоты включаются явно:
# layers=true или ANAMNESIS_LAYERS=1.
LAYER_MODE_DEFAULT = os.environ.get("ANAMNESIS_LAYERS", "0") == "1"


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
# вырезаются маской, иначе код внутри пути (C:\Users\alice\...) распадается
# на лишние «сущности».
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
    「ＰＲＮ１」 и обычные латинские буквы дали один ключ.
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
        # ломает: unicode61 делит «PSU-450» по дефису, и запрос «PSU450» его не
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
                "SELECT id, text FROM facts WHERE ent_at IS NULL "
                "AND archived_at='' ORDER BY id LIMIT ?",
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
        left = con.execute(
            "SELECT count(*) FROM facts WHERE ent_at IS NULL "
            "AND archived_at=''").fetchone()[0]
    finally:
        con.close()
    return {"indexed": n, "batches": batches, "left": left}


def _age_days(fact: dict, time_basis: str = "created",
              ref_dt: datetime | None = None) -> float:
    """Возраст записи в днях по выбранной основе времени.

    ``created`` (по умолчанию) — как раньше: ``valid_from`` (когда факт стал
    правдой), иначе ``created_at``/``updated_at``. Перенесённый из старой базы
    факт 2020 года сегодня имеет created_at сегодняшний, и по нему он попадал
    в L1 «свежая рабочая память».
    ``occurred`` — ``occurred_at``, а для записей без даты события fallback на
    ``created_at`` (``valid_from`` не используется — это не время события).
    ``ref_dt`` — опорная дата (reference_date); без неё — текущий UTC.
    Битые даты считаем свежими.
    """
    if time_basis == "occurred":
        ts = fact.get("occurred_at") or fact.get("created_at") or ""
    else:
        ts = (fact.get("valid_from") or fact.get("created_at")
              or fact.get("updated_at") or "")
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = ref_dt or datetime.now(timezone.utc)
        return max(0.0, (now - dt).total_seconds() / 86400.0)
    except Exception as exc:
        LOG.debug("не разобрана дата %r при расчёте возраста (%s)", ts, exc)
        return 0.0


def _temporal_ts(fact: dict, time_basis: str = "created",
                 ref_dt: datetime | None = None) -> float:
    """Свежесть записи в нормированных единицах: 1.00 новая → 0.05 самая старая.

    Возраст считается от `valid_from` (когда это стало правдой), а не от
    `updated_at`: последний сдвигается от /pin и от повторного приезда той же
    записи, то есть означает «последнее касание». Битые даты считаем новыми.

    Бакеты по 0.05, а не непрерывная функция: разница «на час свежее» не должна
    двигать выдачу. Шаг бакета = 0.15 % base = 0.12 позиции ранга.
    """
    if time_basis == "occurred":
        ts = fact.get("occurred_at") or fact.get("created_at") or ""
    else:
        ts = fact.get("valid_from") or fact.get("created_at") or ""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = ref_dt or datetime.now(timezone.utc)
        age = max(0.0, (now - dt).total_seconds() / 86400.0)
    except Exception as exc:
        LOG.debug("не разобрана дата %r при расчёте свежести (%s)", ts, exc)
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
                 prio_w: float = 1.0, time_basis: str = "created",
                 ref_dt: datetime | None = None) -> float:
    """RRF, взвешенный приоритетом.

    `prio_w` — амплитуда веса по kind: 1.0 даёт привычные 0.5–1.5, 0 — выключает
    совсем, 0.1 — ±5 %. Амплитуду нельзя держать большой: соседние позиции RRF
    при RRF_K=60 отличались на 1.6 % при r=2, а вид записи (`skill` 40 → 0.90
    против `code` 55 → 1.05) менял вес на 17 % и уверенно переворачивал
    порядок. При RRF_K=18 шаг ранга сильнее, но приоритет по-прежнему мягкий
    множитель: он должен сдвигать на шаг-два, а не решать.

    Свежесть — множитель до 1+recency_w с экспоненциальным спадом: запись
    недельной давности получает почти полный буст, месячной — около трети.
    По умолчанию выключена (recency_w=0), включается параметром recall.

    temporal_w — надбавка внутри скобки, приоритет снаружи: свежий `chat`
    не обгонит старый `constraint`. Масштаб score относительно RRF не
    меняется (см. ниже); абсолютный порог хука пересчитан от RRF_K
    (`HOOK_MIN_SCORE`), чтобы отсекать тот же ранг одного канала.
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
        weight *= 1.0 + w * math.exp(
            -_age_days(fact, time_basis, ref_dt) / max(1.0, hl))
    if temporal_w > 0 and max_rrf > 0:
        # Спека требует base = rrf/max_rrf и final = w*(base + TW*ts). Умножать
        # score на 1/max_rrf нельзя: порог хука и UI ожидают сырые единицы RRF.
        # Поэтому надбавка переводится обратно в сырые:
        # TW*max_rrf*ts — те же 3 % от лучшего совпадения, тот же порядок.
        rrf = rrf + temporal_w * max_rrf * _temporal_ts(
            fact, time_basis, ref_dt)
    return rrf * weight


def _usage_age_days(last_used_at, ref_dt: datetime | None = None) -> float | None:
    """Сколько дней прошло с последнего обращения; None — дата пустая/битая."""
    raw = str(last_used_at or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = ref_dt or datetime.now(timezone.utc)
        return max(0.0, (now - dt).total_seconds() / 86400.0)
    except Exception as exc:
        LOG.debug("не разобрана дата last_used_at=%r (%s)", last_used_at, exc)
        return None


def _usage_decay_multiplier(fact: dict, ref_dt: datetime | None = None) -> float:
    """Множитель затухания по обращениям (этап 6), 0.3…1.5.

    Выключенный флаг, pinned и критические kind (constraint/decision) дают
    нейтральный 1.0. Для остальных:
      fresh = exp(-age(last_used_at) / DECAY_TAU_DAYS)
      freq  = min(1, log1p(use_count) / log1p(DECAY_FREQ_CAP))
      mult  = 0.3 + 1.2 * fresh * (0.4 + 0.6 * freq)
    Никогда не использованная запись получает 0.3; недавно и часто
    использованная — до 1.5; одно недавнее обращение даёт почти нейтральный
    множитель. Битый last_used_at при use_count>0 не наказывает запись (1.0).
    Запись не отбрасывается из-за множителя — он влияет только на порядок.
    """
    if not DECAY_ENABLED:
        return 1.0
    if bool(fact.get("pinned")) or str(fact.get("kind") or "") in DECAY_PROTECTED_KINDS:
        return 1.0
    uses = int(fact.get("use_count") or 0)
    last = fact.get("last_used_at") or ""
    if uses <= 0 or not last:
        return DECAY_MIN_MULTIPLIER
    age = _usage_age_days(last, ref_dt)
    if age is None:
        return 1.0
    fresh = math.exp(-age / max(1.0, float(DECAY_TAU_DAYS)))
    cap = max(1, int(DECAY_FREQ_CAP))
    freq = min(1.0, math.log1p(max(0, uses)) / math.log1p(cap))
    benefit = fresh * (0.4 + 0.6 * freq)
    mult = (DECAY_MIN_MULTIPLIER
            + (DECAY_MAX_MULTIPLIER - DECAY_MIN_MULTIPLIER) * benefit)
    return max(DECAY_MIN_MULTIPLIER, min(DECAY_MAX_MULTIPLIER, mult))


def _feedback_multiplier(fact: dict) -> float:
    """Множитель явной полезности факта, 0.5…1.5; без оценок — 1.0.

    useful и wrong — счётчики конкретной записи (не версии и не темы):
      quality = (useful - wrong) / (useful + wrong + 1)
      mult    = 1 + 0.5 * quality
    Одна useful даёт 1.25, одна wrong — 0.75, равное число оценок — 1.0.
    Нейтральная запись не меняет порядок; множитель применяется после
    релевантностного score и decay, поэтому не влияет на min_score.
    """
    useful = max(0, int(fact.get("useful_count") or 0))
    wrong = max(0, int(fact.get("wrong_count") or 0))
    if useful == 0 and wrong == 0:
        return 1.0
    quality = (useful - wrong) / (useful + wrong + 1.0)
    return max(FEEDBACK_MIN_MULTIPLIER,
               min(FEEDBACK_MAX_MULTIPLIER,
                   1.0 + FEEDBACK_WEIGHT * quality))


def _decay_pool(limit: int, base: int, decay: bool | None = None) -> int:
    """Пул кандидатов канала: при decay не меньше 2×base, top_k×3, pool_min."""
    if decay is None:
        decay = DECAY_ENABLED
    if not decay:
        return int(base)
    return int(max(int(base) * int(DECAY_POOL_BASE_FACTOR),
                   int(limit) * int(DECAY_POOL_FACTOR),
                   int(DECAY_POOL_MIN)))


def _priority_for(kind: str, pinned: bool) -> int:
    if pinned:
        return PRIORITY_MAX
    return PRIORITY_BY_KIND.get(kind, PRIORITY_DEFAULT)


QUEUE_KEEP_DAYS = int(os.environ.get("ANAMNESIS_QUEUE_KEEP_DAYS", "1"))


def _queue_prune(con: sqlite3.Connection, days: int | None = None) -> int:
    """Убрать из очереди строки, которые уже никто не разберёт.

    Успешная строка удаляется сразу в `_queue_mark`, поэтому копятся только
    `error` и застрявшие `running` (воркер упал посреди пачки).
    `ANAMNESIS_QUEUE_KEEP_DAYS=0` отключает снос.
    """
    keep = QUEUE_KEEP_DAYS if days is None else int(days)
    if keep <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep)).isoformat(timespec="seconds")
    cur = con.execute(
        "DELETE FROM ingest_queue WHERE state IN ('done','error','running') "
        "AND coalesce(finished_at, started_at, created_at) < ?", (cutoff,))
    return int(cur.rowcount or 0)


def _migrate(con: sqlite3.Connection) -> None:
    """Доводит рабочую базу до текущей схемы. Идемпотентно, на каждом старте."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    # Обратимый архив (WP-4). Колонка нужна уже в начале миграции: на неё
    # опирается отбор review-бэкфилла ниже. Пустая у всех старых записей —
    # архив задним числом не включаем, старые факты остаются активными.
    if "archived_at" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN archived_at TEXT NOT NULL DEFAULT ''")
        con.commit()
        cols.add("archived_at")
        LOG.info("миграция — facts.archived_at (архив)")
    if "priority" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN priority INTEGER NOT NULL DEFAULT 50")
        for kind, prio in PRIORITY_BY_KIND.items():
            con.execute("UPDATE facts SET priority=? WHERE kind=?", (prio, kind))
        con.commit()
        LOG.info("миграция — добавлен priority")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_priority ON facts(priority DESC)")
    # Окна валидности: факт не удаляется и не перезаписывается, а гаснет —
    # invalid_at ставится тому, кого вытеснило новое утверждение. Старое
    # остаётся в базе и доступно через /recall?as_of=.
    if "valid_from" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN valid_from TEXT NOT NULL DEFAULT ''")
        con.execute("UPDATE facts SET valid_from=created_at WHERE valid_from=''")
        con.commit()
        LOG.info("миграция — окна валидности (valid_from)")
    # Время события. Не выдумываем его для старых записей: NULL = «неизвестно»,
    # backfill не делается (даже created_at не подставляем — это другая величина).
    if "occurred_at" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN occurred_at TEXT")
        con.commit()
        cols.add("occurred_at")
        LOG.info("миграция — facts.occurred_at (время события)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_occurred ON facts(occurred_at)")
    # Этап 6: счётчик и время реальных выдач для затухания. У старых записей
    # 0 и пустая строка: историю обращений нельзя восстановить из created_at.
    for name, ddl in (("use_count", "INTEGER NOT NULL DEFAULT 0 CHECK(use_count >= 0)"),
                      ("last_used_at", "TEXT NOT NULL DEFAULT ''")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            cols.add(name)
            LOG.info("миграция — facts.%s (обращения)", name)
    # Явная оценка полезности: у старых записей 0/0, множитель 1.0.
    for name, ddl in (
            ("useful_count", "INTEGER NOT NULL DEFAULT 0 CHECK(useful_count >= 0)"),
            ("wrong_count", "INTEGER NOT NULL DEFAULT 0 CHECK(wrong_count >= 0)")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            cols.add(name)
            LOG.info("миграция — facts.%s (обратная связь)", name)
    # Этап 7: категория и провенанс применённой политики. Старые факты
    # получают пустую категорию и версию 0 — задним числом политику не
    # приписываем и содержимое не переписываем.
    for name, ddl in (("category", "TEXT NOT NULL DEFAULT ''"),
                      ("policy_version", "INTEGER NOT NULL DEFAULT 0"),
                      ("policy_ref", "TEXT NOT NULL DEFAULT ''")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            cols.add(name)
            LOG.info("миграция — facts.%s (политика извлечения)", name)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_category ON facts(category) "
                "WHERE category <> ''")
    # Области памяти этапа 2: agent_id и metadata. Старые записи получают NULL
    # (неизвестно / не задано), backfill не делается. metadata на SQLite —
    # TEXT с JSON-объектом; новый CHECK/триггеры описаны в SCHEMA.
    if "agent_id" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN agent_id TEXT")
        con.commit()
        cols.add("agent_id")
        LOG.info("миграция — facts.agent_id (область агента)")
    if "metadata" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN metadata TEXT")
        con.commit()
        cols.add("metadata")
        LOG.info("миграция — facts.metadata (JSON-область)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_agent ON facts(agent_id) "
                "WHERE agent_id IS NOT NULL")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_created ON facts(created_at)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS fact_meta("
        "fact_id INTEGER NOT NULL, key TEXT NOT NULL, "
        "value_type TEXT NOT NULL, value_text TEXT NOT NULL, "
        "PRIMARY KEY (fact_id, key)) WITHOUT ROWID")
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_fact_meta_lookup "
        "ON fact_meta(key, value_type, value_text, fact_id)")
    # CHECK к существующей таблице SQLite не добавит, поэтому объектность
    # metadata стерегут те же триггеры, что и в SCHEMA (идемпотентно).
    con.execute(
        "CREATE TRIGGER IF NOT EXISTS facts_meta_obj_ai AFTER INSERT ON facts "
        "WHEN NEW.metadata IS NOT NULL AND CASE WHEN json_valid(NEW.metadata) "
        "THEN json_type(NEW.metadata) <> 'object' ELSE 1 END "
        "BEGIN SELECT RAISE(ABORT, 'facts.metadata must be a JSON object'); END")
    con.execute(
        "CREATE TRIGGER IF NOT EXISTS facts_meta_obj_au "
        "AFTER UPDATE OF metadata ON facts "
        "WHEN NEW.metadata IS NOT NULL AND CASE WHEN json_valid(NEW.metadata) "
        "THEN json_type(NEW.metadata) <> 'object' ELSE 1 END "
        "BEGIN SELECT RAISE(ABORT, 'facts.metadata must be a JSON object'); END")
    con.commit()
    # Каждую колонку проверяем отдельно. Проверка «по первой колонке группы»
    # ломается на частично мигрированной базе: valid_from есть, invalid_at нет —
    # ветка пропускается, и приложение падает на «no such column: invalid_at».
    for name, ddl in (("invalid_at", "TEXT"), ("superseded_by", "INTEGER")):
        if name not in cols:
            con.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            con.commit()
            LOG.info("миграция — facts.%s", name)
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
            LOG.info("миграция — facts.%s", name)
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
        "FROM facts WHERE invalid_at IS NULL AND archived_at='' "
        "AND coalesce(review_after,'')='' "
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
            # не отдать всё «просроченное» в первый день миграции.
            due = _iso_plus(now_iso, int(row["id"]) % max(1, int(days)) + 1)
            con.execute("UPDATE facts SET verified_at=?, review_after=? WHERE id=?",
                        (base, due, row["id"]))
            touched += 1
        con.commit()
        if touched:
            LOG.info("миграция — срок ревью размазан для %s записей", touched)
    # Сущности. ent_at — отметка «посчитано», а не NOT EXISTS по fact_entity:
    # у факта может быть ноль сущностей, и тогда NOT EXISTS навсегда оставил бы
    # его в очереди бэкфилла, заново сканируя всю базу на каждом запуске.
    cols = {r[1] for r in con.execute("PRAGMA table_info(facts)")}
    if "ent_at" not in cols:
        con.execute("ALTER TABLE facts ADD COLUMN ent_at TEXT")
        con.commit()
        LOG.info("миграция — facts.ent_at (сущности)")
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
            LOG.info("миграция — facts.%s (провенанс)", name)
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_episode ON facts(episode_id) "
                "WHERE episode_id <> ''")
    # Индекс области episode_id создаётся после добавления самой колонки:
    # на базе, где провенанса ещё не было, ранний CREATE TABLE facts(episode_id)
    # упал бы с «no such column».
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_episode_scope "
                "ON facts(episode_id)")
    # Обратимый архив (WP-4): индекс по признаку архива.
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_archived ON facts(archived_at)")
    # Индекс уникальности до провенанса не различал файлы: одинаковый текст из
    # двух скилов схлопывался в одну запись, и второй путь терялся. Пересобираем
    # — на старой базе это единственный способ, `CREATE IF NOT EXISTS` старый
    # индекс не тронет. Колонка source_path к этому месту уже добавлена.
    # Уникальность теперь частичная (только archived_at=''): архивная запись не
    # блокирует новую активную с тем же ключом. Старый полный индекс без
    # archived_at в определении пересобираем явным DROP.
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_facts'"
    ).fetchone()
    idx_sql = (row[0] or "") if row else ""
    if row and ("source_path" not in idx_sql or "archived_at" not in idx_sql):
        con.execute("DROP INDEX ux_facts")
        con.execute("CREATE UNIQUE INDEX ux_facts ON facts(topic, kind, text, source_path) "
                    "WHERE archived_at = ''")
        con.commit()
        LOG.info("миграция — ux_facts учитывает source_path и архив")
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
    # Этап 3: источник членства (manual/oidc). Новые таблицы аккаунтов,
    # сессий и аудита создаются из SCHEMA (CREATE IF NOT EXISTS) при каждом
    # старте; здесь только колонка уже существующей platform_member.
    pm_cols = {r[1] for r in con.execute("PRAGMA table_info(platform_member)")}
    if "source" not in pm_cols:
        con.execute("ALTER TABLE platform_member ADD COLUMN "
                    "source TEXT NOT NULL DEFAULT 'manual'")
        con.commit()
        LOG.info("миграция — platform_member.source (manual/oidc)")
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
        LOG.info("миграция — ключи для %s фактов", missing)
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
            LOG.info("миграция — убрано %s сиротских векторов", orphan_vec)
    except DB_ERRORS:
        pass  # vec расширение не загрузилось — таблицы нет
    orphan = con.execute(
        "SELECT count(*) FROM fact_keys WHERE fact_id NOT IN (SELECT id FROM facts)"
    ).fetchone()[0]
    if orphan:
        con.execute("DELETE FROM fact_keys WHERE fact_id NOT IN (SELECT id FROM facts)")
        LOG.info("миграция — убрано %s ключей от удалённых фактов", orphan)
    # Хвост для диагностики: строки старше QUEUE_KEEP_DAYS суток не нужны никому.
    stale = _queue_prune(con)
    if stale:
        con.commit()
        LOG.info("миграция — убрано %s старых строк очереди", stale)
    try:
        orphan_ent = con.execute(
            "SELECT count(*) FROM fact_entity WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()[0]
        if orphan_ent:
            con.execute("DELETE FROM fact_entity WHERE fact_id NOT IN (SELECT id FROM facts)")
            LOG.info("миграция — убрано %s сущностей от удалённых фактов", orphan_ent)
    except DB_ERRORS as exc:
        LOG.debug("migration: orphan entity cleanup skipped: %s", exc)
    try:
        # sha-строки, оставшиеся от удалённых фактов: держат sha мёртвого id и
        # мешают новой записи занять место в fact_hash (INSERT OR IGNORE).
        orphan_hash = con.execute(
            "SELECT count(*) FROM fact_hash WHERE fact_id NOT IN (SELECT id FROM facts)"
        ).fetchone()[0]
        if orphan_hash:
            con.execute("DELETE FROM fact_hash WHERE fact_id NOT IN (SELECT id FROM facts)")
            LOG.info("миграция — убрано %s sha-строк от удалённых фактов", orphan_hash)
    except DB_ERRORS as exc:
        LOG.debug("migration: orphan fact_hash cleanup skipped: %s", exc)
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
    LOG.info("миграция — реестр версий для %s путей (%s версий)",
             len(touched), len(new_rows))
    # Старые связи-противоречия получают карточку конфликта. Это идемпотентно
    # и не переоткрывает уже разрешённые человеком/LLM карточки.
    try:
        _conflicts_backfill(con)
    except DB_ERRORS as exc:
        LOG.debug("migration: conflict cards backfill skipped: %s", exc)
    _cleanup_profile_timeline(con)


def _seed_platform(con) -> None:
    now = _now()
    con.execute(
        "INSERT INTO platform_tenant(slug, name, status, created_at, updated_at) "
        "VALUES('default', 'Default', 'active', ?, ?) "
        "ON CONFLICT(slug) DO NOTHING",
        (now, now),
    )


def init_db() -> None:
    global _vec_ready, _vec_error
    if BACKEND == "postgres":
        con = _conn()
        try:
            init_pg(con, EMBED_DIM, with_indexes=True)
            try:
                _conflicts_backfill(con)
            except DB_ERRORS as exc:
                LOG.debug("init: conflict cards backfill skipped: %s", exc)
            _cleanup_profile_timeline(con)
            _sync_embed_meta(con)
            _seed_platform(con)
            con.commit()
        finally:
            con.close()
        _vec_ready = True
        _vec_error = ""
        LOG.info("backend=%s pgvector ready (dim=%s)", BACKEND, EMBED_DIM)
        return
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = _conn()
    con.executescript(SCHEMA)
    _migrate(con)
    _sync_embed_meta(con)
    _seed_platform(con)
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
        LOG.warning("sqlite-vec disabled (%s)", _vec_error)
    con.commit()
    con.close()
    LOG.info("vectors sqlite_vec=%s", _vec_ready)


def _tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 3.2))


_WORD = re.compile(r"[\w\.]+", re.UNICODE)

# --- P1 поиска: морфология запроса ---------------------------------------------
# Индекс хранит слова как есть: SQLite FTS5 unicode61 и PostgreSQL simple не
# приводят словоформы к основе. Внешних стеммеров в зависимостях нет, поэтому
# основа считается здесь и применяется к ЗАПРОСУ: «токенами» -> «токен»*, и
# префикс находит «токен», «токена», «токену», «токенами» в обоих бэкендах без
# пересборки индекса. Это компромисс: ловятся словоизменения, а не однокоренные
# derivation-пары («настройка»/«настроить»); для них остаётся старое усечение.
_RU_ENDINGS = tuple(sorted({
    # падежные и родовые окончания существительных/прилагательных
    "иями", "ями", "ами", "иях", "ях", "иям", "ям", "ием", "ией",
    "ого", "его", "ому", "ему", "ими", "ыми", "ую", "юю", "ая", "яя",
    "ое", "ее", "ые", "ие", "ий", "ый", "ой", "ия", "ии", "ию",
    "ов", "ев", "ей", "ом", "ем", "им", "ым", "ах", "ам",
    # глагольные окончания: достаточно длинные, чтобы не резать «совет»
    "ируется", "ируются", "ировали", "ировать", "ирует", "ируют",
    "ается", "аются", "яется", "яются", "уется", "уются",
    "ает", "яет", "ует", "ают", "яют", "уют",
    # инфинитив — только «ть»/«ться»: «-ять» резало бы «память» до «пам»
    "ться", "тся", "ть", "ешь", "ишь", "ете", "ите",
    "у", "ю", "а", "я", "ы", "и", "е", "о", "ь", "й",
}, key=len, reverse=True))

_EN_ENDINGS = tuple(sorted({
    "izations", "ization", "ational", "ations", "ation", "ments", "ment",
    "ities", "ity", "nesses", "ness", "ingly", "ings", "ing", "ied", "ies",
    "ers", "er", "est", "ed", "es", "s", "ly", "ally", "al", "ous", "ive",
    "ize", "ise", "tion", "sion", "ance", "ence", "able", "ible",
}, key=len, reverse=True))


def _stem_word(word: str) -> str:
    """Грубая основа слова: отсечь словоизменительное окончание.

    Это не словарь и не Snowball: список окончаний подобран под частые
    русские падежи/роды и английские словоизменения. Задача — не получить
    каноническую лемму, а укоротить ЗАПРОС до префикса, общего со всеми его
    формами в тексте. Короткие слова и термины с цифрами/пунктуацией не
    трогаем: «PRN1», «PSU450», «state.json» должны искаться как есть.
    """
    w = (word or "").lower().replace("ё", "е")
    if len(w) < 3:
        return w
    if w.isascii() and w.isalpha():
        endings = _EN_ENDINGS
    elif w.isalpha() and all("\u0400" <= ch <= "\u04ff" for ch in w):
        endings = _RU_ENDINGS
    else:
        return w
    for suffix in endings:
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            return w[:-len(suffix)]
    return w


def _query_forms(word: str, prefix: bool | None = None) -> tuple[list[str], str]:
    """Формы одного слова запроса и основная форма для ранжирования.

    Возвращает ``(forms, primary)``: OR-набор для MATCH (само слово и основа;
    если стеммер ничего не снял — прежнее усечение) и форму, по которой
    строится префиксный запрос в FTS-скоре. ``prefix=None`` означает
    глобальный ``FTS_PREFIX``; при ``False`` формы — точные словоформы.
    """
    w = (word or "").lower()
    forms = [w]
    primary = w
    use_prefix = FTS_PREFIX if prefix is None else bool(prefix)
    if use_prefix and w:
        stem = _stem_word(w)
        if stem and stem != w and len(stem) >= 3:
            forms.append(stem)
            primary = stem
        else:
            # Старое усечение — запасной вариант, когда стеммер не дал новой
            # формы («manim» -> «mani»); с настоящей основой оно лишнее и
            # только добавляло шумных совпадений.
            trunc = w[:-2] if len(w) >= 6 else (w[:-1] if len(w) == 5 else "")
            if trunc and trunc not in forms and len(trunc) >= 3:
                forms.append(trunc)
    return forms, primary


def _prefix_df(con, prefix: str) -> int:
    """Сколько документов содержат слово, начинающееся с ``prefix``.

    SQLite читает сумму ``doc`` по диапазону словаря fts5vocab, PostgreSQL —
    ``count(*)`` по ``to_tsquery('simple', '<prefix>:*')``. Кеш общий на
    _DF_TTL; при ошибке возвращается 0 (фильтр не должен ронять поиск).
    """
    if not prefix:
        return 0
    key = _db_key(con)
    now = time.monotonic()
    ck = (key, "p:" + prefix.lower())
    hit = _DF_CACHE.get(ck)
    if hit and now - hit[0] < _DF_TTL:
        return hit[1]
    if BACKEND == "postgres":
        try:
            doc = _pg_term_count(con, prefix, prefix=True)
        except DB_ERRORS as exc:
            _bump("df_fail")
            LOG.warning("df недоступен (%s: %s)", type(exc).__name__, exc)
            return 0
    else:
        doc = 0
        try:
            _vocab(con)
            lo = prefix.lower()
            doc = int(con.execute(
                "SELECT coalesce(sum(doc), 0) FROM temp.facts_vocab "
                "WHERE term >= ?1 AND term < ?2", (lo, lo + "\uffff"),
            ).fetchone()[0] or 0)
        except DB_ERRORS as exc:
            _bump("df_fail")
            LOG.warning("df недоступен (%s: %s)", type(exc).__name__, exc)
            return 0
    if len(_DF_CACHE) >= _DF_CACHE_MAX:
        _DF_CACHE.clear()
    _DF_CACHE[ck] = (now, doc)
    return doc


def _forms_df(con, forms: list[str]) -> int:
    """df группы запроса: максимум по точному слову и префиксным основам.

    Судить по точной словоформе нельзя: «locale» есть в одной записи, а его
    усечение «loca» — в тысяче. При выключенном FTS_PREFIX группы состоят
    только из точных словоформ, и префиксное расширение не считается.
    """
    if not forms:
        return 0
    doc = _term_df(con, forms[0])
    if FTS_PREFIX:
        for form in forms:
            doc = max(doc, _prefix_df(con, form))
    return doc


def _shorten(text: str, limit: int) -> str:
    """Обрезает длинный факт по границе слова.

    Суть записи почти всегда в первых строках, а чанки истории чата бывают по
    600–700 символов: одна такая запись съедала половину бюджета recall и
    вытесняла остальные. Обрезка — только в выдаче, в базе текст целый.

    Для истории чата лимит другой (`CHAT_MAX_CHARS`): ответ часто лежит в
    середине или хвосте длинного чанка, поэтому общий короткий лимит его теряет.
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
    tq = pg_tsquery([term], prefix=prefix, con=con)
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
                doc = max(doc, _prefix_df(con, stem))
        except DB_ERRORS as exc:
            _bump("df_fail")
            LOG.warning("df недоступен (%s: %s)", type(exc).__name__, exc)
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
            doc = max(doc, _prefix_df(con, stem))
    except DB_ERRORS as exc:
        # Не кешируем неудачу: иначе «словарь не скомпилирован» тихо выключает
        # фильтр на пять минут и снаружи неотличим от «фильтр не нужен».
        _bump("df_fail")
        LOG.warning("df недоступен (%s: %s)", type(exc).__name__, exc)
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
    исторически к каждому токену добавлялась усечённая основа с `*`. Это
    компромисс, а не улучшение «вообще»: префиксные формы матчат в разы больше
    строк, из-за чего одни кейсы уезжают вниз, а другие всплывают; по полноте
    выигрыш небольшой, по MRR префикс полезнее, по латентности хуже. Поэтому
    префикс — флаг `ANAMNESIS_FTS_PREFIX`, по умолчанию включённый, и его можно
    снять на слабом железе.

    Термы, которые есть больше чем в DF_MAX доле базы, выбрасываются: «на»,
    «какой», «про» матчат десятки тысяч записей, и по bm25 в топ пролезают
    документы, где нужного слова нет вовсе. Фильтр — ручка под слабое железо:
    он снижает нагрузку и может немного менять порядок выдачи. Если после
    фильтра не осталось ни одного терма — возвращаем исходный список: пустой
    MATCH означает не «ничего не нашлось», а «поиск не выполнялся».
    """
    # Слово и его основа (плюс запасное усечение) — одна группа. Судим по
    # максимуму df всех её форм: `locale` есть в одной записи, а усечение
    # `loca*` — в тысяче, и префиксный MATCH по нему матчит всё.
    groups: list[tuple[list[str], str]] = []
    for raw in _WORD.findall(q)[:12]:
        # `_WORD` тащит точку в токен («local.», «2026.»). В словаре FTS такого
        # терма нет → df=0 → фильтр молчит, и шумное слово возвращается через
        # префикс. Точка по краям — пунктуация, а не часть слова.
        t = raw.strip(".")
        if not t:
            continue
        forms, primary = _query_forms(t)
        groups.append((forms, primary))
    kept_groups = groups
    if con is not None and DF_MAX > 0:
        total = _fts_total(con)
        if total:
            # Порог по доле и по абсолюту: на базе в сотню записей слово с
            # df=20 — это уже 20 %, но выкидывать его нельзя, там весь корпус
            # мал. Фильтр включается, когда база достаточно большая.
            limit = max(DF_MAX * total, DF_MIN)
            kept_groups = [(f, p) for f, p in groups
                           if _forms_df(con, f) <= limit]
            if not kept_groups:
                kept_groups = groups
    kept = [form for forms, _primary in kept_groups for form in forms]
    if BACKEND == "postgres":
        return pg_tsquery(kept, prefix=FTS_PREFIX, con=con)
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

    Нормализация 4 (средняя гармоническая дистанция) эмпирически ближе всего
    к bm25 FTS5; без неё редкие термы сильнее тонут в длинных чанках.

    Возвращает (sql_expression, params); пустая строка — план недоступен.
    """
    total = _fts_total(con)
    if not total:
        return "", []
    groups: list[tuple[list[str], str]] = []
    for raw in _WORD.findall(q)[:12]:
        t = raw.strip(".")
        if not t:
            continue
        forms, primary = _query_forms(t)
        groups.append((forms, primary))
    if DF_MAX > 0:
        limit = max(DF_MAX * total, DF_MIN)
        kept = [(f, p) for f, p in groups if _forms_df(con, f) <= limit]
        if kept:
            groups = kept
    parts: list[str] = []
    params: list = []
    for forms, primary in groups:
        # Скор считаем по основной форме (основе запроса), а не по точной
        # словоформе: у «deployments» точной лексемы в тексте может не быть,
        # а префикс 'deploy':* находит deploy/deployed/deployments. IDF — по
        # df группы, потому что префикс матчит шире одной словоформы.
        df = _forms_df(con, forms)
        if df <= 0 or df > max_df:
            continue
        idf = math.log(1.0 + (total - df + 0.5) / (df + 0.5))
        if idf <= 0:
            continue
        tq = pg_tsquery([primary], prefix=FTS_PREFIX, con=con)
        if not tq:
            continue
        parts.append("ts_rank_cd(fs.document, to_tsquery('simple', ?), 4) * ?")
        params.extend([tq, idf])
    return " + ".join(parts), params


def _pg_bm25_form_info(con, form: str, total: int, prefix: bool = True) -> tuple[list[str], float]:
    """Лексемы pref-формы запроса и её IDF по FTS5-формуле.

    Документ и запрос теперь нормализованы одинаково: ``state.json`` —
    фраза state→json, ``NUT_DEPTH`` — nut→depth.  Части и IDF считаем по
    тому же Python-токенизатору, что и ``pg_tsquery``; IDF — число
    документов, где фраза (или префикс последнего токена) встречается.
    """
    key = (_db_key(con), form, bool(prefix))
    now = time.monotonic()
    hit = _PG_BM25_INFO.get(key)
    if hit and now - hit[0] < _DF_TTL:
        return hit[1], hit[2]
    parts = pg_query_tokens(con, form)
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


def _pg_avgdl(con) -> float:
    """Средняя длина документа PostgreSQL FTS (токенов) с кешем на _DF_TTL.

    Берётся из fact_search.doc_len, который заполняет триггер (и пересборка).
    На 128k фактов полный avg — около 0.1 с, поэтому результат кешируется;
    при заметных вставках/удалениях он обновится через _DF_TTL (300 с).
    """
    if PG_BM25_AVGDL > 0:
        return PG_BM25_AVGDL
    key = _db_key(con)
    now = time.monotonic()
    hit = _PG_AVGDL_CACHE.get(key)
    if hit and now - hit[0] < _DF_TTL:
        return hit[1]
    try:
        row = con.execute(
            "SELECT avg(doc_len) AS a FROM fact_search").fetchone()
        val = float(row["a"] or 0.0) if row else 0.0
    except DB_ERRORS:
        val = 0.0
    if val <= 0:
        # Пустая/очень маленькая база: формула BM25 всё равно должна работать.
        val = 1.0
    if len(_PG_AVGDL_CACHE) >= _DF_CACHE_MAX:
        _PG_AVGDL_CACHE.clear()
    _PG_AVGDL_CACHE[key] = (now, val)
    return val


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
    use_prefix = bool(prefix_forms and FTS_PREFIX)
    for raw in _WORD.findall(q)[:12]:
        base = raw.strip(".")
        if not base:
            continue
        # Те же формы, что у _fts_match: слово, основа стеммера, запасное
        # усечение. Ранжирование обязано видеть ровно те термы, по которым
        # шёл MATCH, иначе вес BM25 разойдётся с SQLite.
        variants, _primary = _query_forms(base, prefix=use_prefix)
        for form in variants:
            parts, idf = _pg_bm25_form_info(con, form, total, prefix=use_prefix)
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
    av = _pg_avgdl(con) if avgdl is None else float(avgdl)
    k1, b = PG_BM25_K1, PG_BM25_B
    scored: list[tuple[float, int, dict]] = []
    for old, row in enumerate(rows):
        fid = int(row["id"])
        lexmap = docs.get(fid, {})
        dl = (sum(len(v) for v in lexmap.values())
              - len(lexmap.get(PG_FIELD_SENTINEL, ()))) or 1
        posmap: dict[int, set[str]] = {}
        for lex, poss in lexmap.items():
            for p in poss:
                posmap.setdefault(int(p), set()).add(lex)
        score = 0.0
        for parts, idf in forms:
            if len(parts) == 1:
                pref = parts[0]
                if use_prefix:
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
                        # FTS5: в фразе "a b"* префикс только у последнего токена.
                        want_prefix = use_prefix and j == n - 1
                        if not at or not any(
                                lex.startswith(part) if want_prefix else lex == part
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


EMBED_MANY = int(os.environ.get("ANAMNESIS_EMBED_MANY", "16"))
# bge-m3 принимает ≤512 токенов; для русского это примерно 1000 символов.
# Текст длиннее делим на части и усредняем векторы, а не теряем запись.
EMBED_MAX_CHARS = int(os.environ.get("ANAMNESIS_EMBED_MAX_CHARS", "800"))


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
        LOG.warning("embed failed (%s: %s)", type(exc).__name__, exc)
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
            LOG.warning("batch embed failed (%s), по одной", type(exc).__name__)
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
        LOG.warning("rerank failed (%s)", exc)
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
        LOG.warning("vector upsert failed (%s)", exc)
    finally:
        con.close()


def _vec_stats() -> dict:
    """Единственная методика счёта векторов для /health и диагностических скриптов.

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


PUBLIC_PATHS = {"/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico"}
ADMIN_PATHS = {
    "/reindex", "/maintenance/run", "/dedupe", "/doctor",
    "/llm/consolidate", "/llm/dream", "/source/forget",
    "/memfs/import",
}
READ_POST_PATHS = {"/recall_hook"}


def _request_token(request: Request) -> str:
    supplied = request.headers.get("x-context-token", "")
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
    return supplied.strip()


def _iso_expired(value: str | None) -> bool:
    if not value:
        return False
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when <= datetime.now(timezone.utc)
    except Exception as exc:
        LOG.debug("не разобрана дата протухания %r (%s)", value, exc)
        return True


def _platform_identity_for_token(supplied: str) -> Identity | None:
    digest = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT t.id, t.tenant_slug, t.name, t.role, t.scopes, "
            "t.created_at, t.last_used_at, t.expires_at, t.revoked_at, "
            "p.status AS tenant_status "
            "FROM platform_token t JOIN platform_tenant p "
            "ON p.slug=t.tenant_slug WHERE t.token_hash=?",
            (digest,),
        ).fetchone()
        if not row:
            return None
        if row["revoked_at"] or row["tenant_status"] != "active":
            return None
        if _iso_expired(row["expires_at"]):
            return None
        role = str(row["role"] or "reader")
        allowed = ROLE_SCOPES.get(role, ("read",))
        raw_scopes = [s.strip() for s in str(row["scopes"] or "").split(",") if s.strip()]
        scopes = tuple(s for s in raw_scopes if s in allowed) if raw_scopes else allowed
        ident = Identity(
            tenant=str(row["tenant_slug"]), role=role, scopes=scopes,
            token_id=int(row["id"]), is_root=False, legacy=False,
            token_role=role, token_name=str(row["name"] or ""),
        )
        now = _now()
        last = row["last_used_at"]
        # Обновляем не чаще раза в минуту: auth остаётся дешёвым.
        if not last:
            con.execute("UPDATE platform_token SET last_used_at=? WHERE id=?",
                        (now, row["id"]))
            con.commit()
        else:
            try:
                prev = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                if prev.tzinfo is None:
                    prev = prev.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - prev).total_seconds() >= 60:
                    con.execute("UPDATE platform_token SET last_used_at=? WHERE id=?",
                                (now, row["id"]))
                    con.commit()
            except Exception as exc:
                LOG.warning("platform token last_used_at not updated: %s", exc)
        return ident
    finally:
        con.close()


def _request_team(request: Request) -> str:
    """Выбранное общее пространство: X-Context-Team (алиас X-Anamnesis-Team)."""
    return (request.headers.get("x-context-team")
            or request.headers.get("x-anamnesis-team") or "").strip().lower()


def _identity_with_profile(ident: Identity) -> Identity:
    """Дополнить личный platform-токен профилем (для whoami и team-header)."""
    if ident.is_root or not ident.tenant:
        return ident
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, status FROM platform_profile WHERE tenant_slug=?",
            (ident.tenant,)).fetchone()
    finally:
        con.close()
    out = ident._replace(token_role=ident.token_role or ident.role)
    if row:
        out = out._replace(profile=str(row["slug"]))
    return out


def _team_identity(ident: Identity, team_slug: str) -> Identity:
    """Переключить data-tenant на общий store команды, проверив доступ.

    Права в команде — пересечение скоупов личного токена и роли участника:
    reader/editor/admin из ROLE_SCOPES. Root (legacy) может открыть любую
    активную команду без membership — это административный доступ.
    """
    if not _WORKSPACE_SLUG_RE.fullmatch(team_slug):
        raise HTTPException(status_code=400, detail="invalid team slug")
    con = _control_conn()
    try:
        team = con.execute(
            "SELECT t.slug, t.name, t.tenant_slug, t.status, "
            "p.status AS tenant_status FROM platform_team t "
            "LEFT JOIN platform_tenant p ON p.slug=t.tenant_slug "
            "WHERE t.slug=?", (team_slug,)).fetchone()
    finally:
        con.close()
    if not team:
        raise HTTPException(status_code=404, detail="team not found")
    if str(team["status"]) != "active" or str(team["tenant_status"] or "") != "active":
        raise HTTPException(status_code=403, detail="team is disabled")
    store = str(team["tenant_slug"])
    if ident.is_root:
        return ident._replace(
            role="admin", scopes=tuple(ROLE_SCOPES["admin"]),
            team=team_slug, store_tenant=store,
            token_role=ident.token_role or ident.role)
    # Токен, выпущенный root'ом прямо на общий store, тоже работает как
    # team-контекст — без membership (он и так ограничен этим store).
    if ident.tenant == store:
        allowed = set(ROLE_SCOPES.get(ident.role, ("read",)))
        scopes = tuple(s for s in ident.scopes if s in allowed)
        return ident._replace(
            scopes=scopes, team=team_slug, store_tenant=store,
            token_role=ident.token_role or ident.role)
    if not ident.profile:
        raise HTTPException(status_code=403,
                            detail="profile token required for team access")
    con = _control_conn()
    try:
        profile = con.execute(
            "SELECT slug, status FROM platform_profile WHERE slug=?",
            (ident.profile,)).fetchone()
        member = con.execute(
            "SELECT role FROM platform_member WHERE team_slug=? AND profile_slug=?",
            (team_slug, ident.profile)).fetchone()
    finally:
        con.close()
    if not profile or str(profile["status"]) != "active":
        raise HTTPException(status_code=403, detail="profile is disabled")
    if not member:
        raise HTTPException(status_code=403,
                            detail="not a member of this team")
    role = str(member["role"] or "reader")
    allowed = set(ROLE_SCOPES.get(role, ("read",)))
    scopes = tuple(s for s in ident.scopes if s in allowed)
    return ident._replace(
        role=role, scopes=scopes, team=team_slug, store_tenant=store,
        token_role=ident.token_role or ident.role)


def _resolve_request_identity(request: Request) -> Identity | None:
    supplied = _request_token(request)
    legacy_scopes = ROLE_SCOPES["admin"]
    ident: Identity | None = None
    if TOKEN and supplied and secrets.compare_digest(supplied, TOKEN):
        ident = Identity("default", "admin", legacy_scopes,
                         is_root=True, legacy=True)
    elif supplied and supplied.startswith("ana_"):
        ident = _platform_identity_for_token(supplied)
    elif not TOKEN and ALLOW_INSECURE:
        # Пустой токен сам по себе больше не открывает доступ: нужен явный
        # ANAMNESIS_ALLOW_INSECURE=1 (только локально/для тестов).  Именованный
        # platform-токен при этом всё равно изолирует запрос в своего тенанта.
        ident = Identity("default", "admin", legacy_scopes,
                         is_root=True, legacy=True)
    if ident is None:
        return None
    if not ident.is_root:
        ident = _identity_with_profile(ident)
    team = _request_team(request)
    if team:
        ident = _team_identity(ident, team)
    return ident


def _is_ui_path(path: str) -> bool:
    return path == "/ui" or path.startswith("/ui/")


def _identity_from_session_row(row) -> Identity | None:
    """Identity браузерной сессии: владелец личного профиля (роль admin)."""
    tenant = str(row["profile_tenant"] or "")
    if not tenant or row["profile_status"] != "active":
        return None
    return Identity(
        tenant, "admin", tuple(ROLE_SCOPES["admin"]), token_id=None,
        is_root=bool(row["is_root"]), legacy=False,
        profile=str(row["profile_slug"] or ""), team="",
        store_tenant=tenant, token_role="admin")


def _resolve_ui_identity(request: Request):
    """Вернуть (Identity | None, строка сессии | None) для /ui*.

    Сессия читается только из HttpOnly-cookie; API-токены (включая legacy)
    доступ к /ui не дают. Публичный API, наоборот, cookie не принимает.
    """
    token = request.cookies.get(auth.session_cookie_name(), "")
    if not token or len(token) > 512:
        return None, None
    con = _control_conn()
    try:
        row = auth.resolve_session(con, token)
        if row is None:
            return None, None
        ident = _identity_from_session_row(row)
        if ident is None:
            return None, None
        team = _request_team(request)
        if team:
            ident = _team_identity(ident, team)
        return ident, dict(row)
    finally:
        con.close()


def _required_scope(request: Request) -> str:
    path = request.url.path.rstrip("/") or "/"
    method = request.method.upper()
    if path == "/platform/whoami":
        return "read"
    if path.startswith("/platform/"):
        return "admin"
    if path in ADMIN_PATHS:
        return "admin"
    if method == "GET" or (method == "POST" and path in READ_POST_PATHS):
        return "read"
    return "write"


def require_token(request: Request) -> None:
    ident = _IDENTITY.get()
    if ident is None or ident.role == "anonymous" or not ident.tenant:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    need = _required_scope(request)
    if not ident.can(need):
        raise HTTPException(status_code=403, detail=f"token scope '{need}' required")


def _check_exposure() -> None:
    """Не подниматься с пустым токеном без явного opt-in.

    Раньше пустой ``ANAMNESIS_TOKEN`` молча открывал полный доступ к default
    (с оговоркой лишь про внешний host).  Теперь без токена нужен явный
    ``ANAMNESIS_ALLOW_INSECURE=1``; это режим тестов и локальной отладки, и о
    нём громко пишется в журнал.  С токеном поведение прежнее.
    """
    if TOKEN:
        return
    if auth.ui_enabled():
        # Браузерная консоль входит по сессиям этапа 3; публичный API при этом
        # остаётся token-only, поэтому пустой legacy-токен не открывает его.
        # Наличие хотя бы одного способа входа проверяет _validate_ui_startup().
        if ALLOW_INSECURE:
            LOG.warning(
                "ANAMNESIS_TOKEN пуст и ANAMNESIS_ALLOW_INSECURE=1: API открыт "
                "без токена (режим тестов/отладки), UI — по сессиям.")
        return
    if not ALLOW_INSECURE:
        raise RuntimeError(
            "anamnesis: ANAMNESIS_TOKEN пуст. Задайте токен в env-файле. "
            "Для локальных тестов/отладки без токена явно включите "
            "ANAMNESIS_ALLOW_INSECURE=1: тогда доступ получает любой, кто "
            "видит сервис.")
    LOG.warning(
        "ANAMNESIS_TOKEN пуст, но ANAMNESIS_ALLOW_INSECURE=1: проверка токена "
        "отключена, полный доступ к default. Используйте только для тестов "
        "или локальной отладки.")


class RememberIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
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
    # Время события (когда оно произошло), необязательно. Дата YYYY-MM-DD —
    # полночь UTC; timestamp — только со смещением/Z. Пусто/null = неизвестно.
    occurred_at: str | None = None
    # Область памяти: агент (короткий slug) и плоский JSON-объект metadata.
    # Пусто/null = область и метаданные не заданы.
    agent_id: str = Field("", max_length=64)
    metadata: dict | None = None
    # Этап 7: категория — отдельная ось (kind/topic не меняются), а
    # policy_version/policy_ref — провенанс применённой политики извлечения.
    category: str = Field("", max_length=64)
    policy_version: int = Field(0, ge=0, le=1_000_000)
    policy_ref: str = Field("", max_length=128)

    @field_validator("category", mode="before")
    @classmethod
    def _check_category(cls, value):
        return extract_policy.normalize_category_name(value)

    @field_validator("policy_ref", mode="before")
    @classmethod
    def _check_policy_ref(cls, value):
        return extract_policy.valid_policy_ref(value)

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _check_occurred_at(cls, value):
        try:
            return _normalize_event_time(value, "occurred_at")
        except EventTimeError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("agent_id", mode="before")
    @classmethod
    def _check_agent_id(cls, value):
        try:
            return _agent_id_norm(value) or ""
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("metadata", mode="before")
    @classmethod
    def _check_metadata(cls, value):
        try:
            return _validate_metadata(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class BulkIn(BaseModel):
    items: list[RememberIn] = Field(max_length=MAX_BATCH_ITEMS)


class SourceVersionIn(BaseModel):
    """Новая версия файла-источника: чанки + хеш содержимого."""

    items: list[RememberIn] = Field(max_length=MAX_BATCH_ITEMS)
    hash: str = Field("", max_length=128)


class LinkIn(BaseModel):
    """Ручная связь между двумя фактами."""

    src_id: int = Field(ge=1)
    dst_id: int = Field(ge=1)
    kind: str = Field("manual", max_length=32)
    note: str = Field("", max_length=300)


LINK_KINDS = {"related", "supersedes", "contradicts", "duplicate_of", "manual"}


class GraphNodeIn(BaseModel):
    """Ручной типизированный узел графа."""

    name: str = Field(min_length=1, max_length=300)
    kind: str = Field("concept", max_length=32)


class GraphEdgeIn(BaseModel):
    """Ручное типизированное ребро; концы — имена или 'fact:<id>'."""

    src: str = Field(min_length=1, max_length=300)
    dst: str = Field(min_length=1, max_length=300)
    kind: str = Field("related", max_length=32)
    confidence: float = Field(0.8, ge=0.0, le=1.0)
    evidence: str = Field("", max_length=500)


class ConflictResolveIn(BaseModel):
    """Решение по карточке конфликта: keep_a/keep_b/both/dismiss."""

    action: str = Field(..., max_length=16)
    note: str = Field("", max_length=500)


class PlatformTenantIn(BaseModel):
    slug: str = Field(min_length=1, max_length=32)
    name: str = Field("", max_length=200)


class PlatformTenantPatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    status: str | None = Field(None, max_length=16)


class PlatformTokenIn(BaseModel):
    tenant: str = Field("", max_length=32)
    profile: str = Field("", max_length=30)
    name: str = Field("", max_length=200)
    role: str = Field("editor", max_length=16)
    scopes: list[str] | None = None
    expires_at: str = Field("", max_length=64)


class PlatformTeamIn(BaseModel):
    slug: str = Field(min_length=1, max_length=30)
    name: str = Field("", max_length=200)


class PlatformTeamPatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    status: str | None = Field(None, max_length=16)


class PlatformProfileIn(BaseModel):
    slug: str = Field(min_length=1, max_length=30)
    name: str = Field("", max_length=200)
    team: str = Field("", max_length=30)
    role: str = Field("editor", max_length=16)


class PlatformProfilePatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    status: str | None = Field(None, max_length=16)


class PlatformMemberIn(BaseModel):
    profile: str = Field(..., min_length=1, max_length=30)
    role: str = Field("reader", max_length=16)


class PlatformMemberPatch(BaseModel):
    role: str = Field(..., max_length=16)


class CodeFileIn(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    text: str = ""


class CodeIndexIn(BaseModel):
    repo: str = Field(..., min_length=1, max_length=128)
    files: list[CodeFileIn] = Field(default_factory=list)
    prune: bool = False
    force: bool = False


class VerifyIn(BaseModel):
    """Итог перепроверки: confirm — актуально, outdated — больше не правда."""

    ids: list[int] = Field(min_length=1)
    action: str = Field("confirm", max_length=16)
    note: str = Field("", max_length=300)


class ProfileSlotIn(BaseModel):
    topic: str = Field(max_length=200)
    sub_topic: str = Field(max_length=200)
    value: str = Field(max_length=4000)
    kind: str | None = Field(default=None, max_length=32)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    source: str | None = Field(default=None, max_length=64)
    source_fact_id: int | None = Field(default=None, ge=1)


class TimelineEventIn(BaseModel):
    occurred_at: str = Field(max_length=40)
    granularity: str | None = None
    title: str = Field(max_length=300)
    detail: str = Field(default="", max_length=4000)
    source: str | None = Field(default=None, max_length=64)
    topic: str | None = Field(default=None, max_length=200)
    fact_ids: list[int] | None = None
    dedupe_key: str | None = Field(default=None, max_length=200)


class TimelineEventPatch(BaseModel):
    occurred_at: str | None = Field(default=None, max_length=40)
    granularity: str | None = None
    title: str | None = Field(default=None, max_length=300)
    detail: str | None = Field(default=None, max_length=4000)
    source: str | None = Field(default=None, max_length=64)
    topic: str | None = Field(default=None, max_length=200)
    fact_ids: list[int] | None = None
    dedupe_key: str | None = Field(default=None, max_length=200)


class MemfsPutIn(BaseModel):
    content: str
    base_rev: int | None = Field(default=None, ge=0)
    force: bool = False
    message: str | None = Field(default=None, max_length=500)


class MemfsRollbackIn(BaseModel):
    to_rev: int = Field(ge=1)
    base_rev: int | None = Field(default=None, ge=0)
    force: bool = False
    message: str | None = Field(default=None, max_length=500)


class MemfsFileIn(BaseModel):
    path: str = Field(max_length=240)
    content: str


class MemfsImportIn(BaseModel):
    files: list[MemfsFileIn] = Field(default_factory=list)
    mode: str = "merge"
    base_commit: int | None = Field(default=None, ge=0)
    force: bool = False
    dry_run: bool = False
    message: str | None = Field(default=None, max_length=500)


def _expire_overdue(con: sqlite3.Connection, now_iso: str, limit: int = 2000) -> int:
    """Погасить записи, у которых срок жизни истёк (не удаляя их из базы)."""
    rows = con.execute(
        "SELECT id FROM facts WHERE invalid_at IS NULL AND pinned=0 "
        "AND source<>'memfs' AND archived_at='' "
        "AND coalesce(expires_at,'')<>'' AND expires_at<=? LIMIT ?",
        (now_iso, int(limit))).fetchall()
    ids = [int(r["id"]) for r in rows]
    if ids:
        marks = ",".join("?" * len(ids))
        con.execute(f"UPDATE facts SET invalid_at=? WHERE id IN ({marks})",
                    (now_iso, *ids))
    return len(ids)


def _merge_duplicate_pair(con: sqlite3.Connection, keep_id: int, drop_id: int,
                          now_iso: str) -> bool:
    """Слить точную пару дублей: одинаковая формулировка, вторая гаснет.

    Разные формулировки не склеиваем: это либо версия (её делает _remember_one
    через superseded), либо два самостоятельных утверждения. Фоновый проход
    не имеет права перезаписывать текст живой записи.

    Возвращает True, только если слияние реально выполнено. Архивные и
    memfs-записи не трогаем (False): архив — защищённое пользователем
    состояние, а не кандидат на уборку.
    """
    rows = {int(r["id"]): dict(r) for r in con.execute(
        "SELECT id, text, tags, hits, use_count, last_used_at, pinned, "
        "useful_count, wrong_count, duplicate_count, source, topic, kind, "
        "archived_at "
        "FROM facts "
        "WHERE id IN (?,?)", (int(keep_id), int(drop_id)))}
    if len(rows) != 2:
        return False
    if any((r.get("source") or "") == "memfs"
           or (r.get("archived_at") or "") for r in rows.values()):
        return False
    keep, drop = rows[int(keep_id)], rows[int(drop_id)]
    if ((keep.get("topic") or "") != (drop.get("topic") or "")
            or (keep.get("kind") or "") != (drop.get("kind") or "")):
        return False
    if (keep.get("text") or "") != (drop.get("text") or ""):
        return False
    text = keep["text"]
    tags = " ".join(dict.fromkeys(((keep["tags"] or "") + " " +
                                   (drop["tags"] or "")).split()))
    last_used = max(str(keep.get("last_used_at") or ""),
                    str(drop.get("last_used_at") or ""))
    cur = con.execute(
        "UPDATE facts SET text=?, tags=?, hits=?, use_count=?, last_used_at=?, "
        "useful_count=?, wrong_count=?, pinned=?, "
        "duplicate_count=duplicate_count+?, updated_at=?, verified_at=? WHERE id=?",
        (text, tags, int(keep["hits"] or 0) + int(drop["hits"] or 0),
         int(keep.get("use_count") or 0) + int(drop.get("use_count") or 0),
         last_used,
         int(keep.get("useful_count") or 0) + int(drop.get("useful_count") or 0),
         int(keep.get("wrong_count") or 0) + int(drop.get("wrong_count") or 0),
         1 if (keep["pinned"] or drop["pinned"]) else 0,
         int(drop["duplicate_count"] or 0) + 1, now_iso, now_iso, int(keep_id)))
    if cur.rowcount != 1:
        return False
    con.execute("UPDATE facts SET invalid_at=?, superseded_by=? "
                "WHERE id=? AND invalid_at IS NULL AND archived_at=''",
                (now_iso, int(keep_id), int(drop_id)))
    _link_upsert(con, int(keep_id), int(drop_id), "duplicate_of", 1.0,
                 "слито фоновым проходом")
    return True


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
            f"AND source<>'memfs' AND archived_at='' AND pinned=0 "
            f"AND kind IN ({marks}) "
            f"ORDER BY id DESC LIMIT ?",
            (*sorted(CONSOLIDATE_KINDS), ANAMNESIS_MAINT_PAIRS)).fetchall()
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
                if cand["cos"] < ANAMNESIS_SEM_DUP:
                    continue
                if (cand["topic"] or "") != (row["topic"] or ""):
                    continue
                if _numbers_of(cand["text"]) != _numbers_of(row["text"]):
                    continue
                # Формулировки не перезаписываем: фоновый проход сливает
                # только точные тексты. Разные слова — версия или
                # самостоятельное утверждение, его не трогаем.
                if (cand["text"] or "") != (row["text"] or ""):
                    continue
                keep, drop = sorted((fid, int(cand["id"])))
                if dry_run:
                    actions["merged"] += 1
                elif _merge_duplicate_pair(con, keep, drop, now):
                    _log_consolidation(con, "maintenance-merge", keep, drop,
                                       cand["cos"], "дубль по смыслу и числам")
                    actions["merged"] += 1
                break
        actions["pairs_checked"] = len(rows)

        overdue = con.execute(
            "SELECT count(*) c FROM facts WHERE invalid_at IS NULL AND pinned=0 "
            "AND archived_at='' "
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
    except DB_ERRORS as exc:
        LOG.warning("maintenance_log write failed: %s", exc)
    return {"ok": ok, "dry_run": dry_run, "actions": actions,
            "started_at": started, "finished_at": finished, "error": error}


async def _maintenance_loop() -> None:
    """Регулярный проход. Первый — через минуту после старта, не на старте."""
    if ANAMNESIS_MAINTENANCE_EVERY <= 0:
        LOG.info("maintenance off (ANAMNESIS_MAINTENANCE_EVERY=0)")
        return
    await asyncio.sleep(60)
    while True:
        for slug in await asyncio.to_thread(_active_tenant_slugs):
            try:
                with _worker_tenant(slug):
                    res = await asyncio.to_thread(_maintenance_run, False)
                    LOG.info("maintenance tenant=%s %s", slug,
                             json.dumps(res["actions"], ensure_ascii=False))
            except Exception as exc:
                LOG.error("maintenance tenant=%s failed (%s)", slug, exc)
        await asyncio.sleep(max(60, ANAMNESIS_MAINTENANCE_EVERY))


def _validate_ui_startup() -> None:
    """Проверить конфигурацию входа при ANAMNESIS_UI=1 (после init_db)."""
    if not auth.ui_enabled():
        return
    con = _control_conn()
    try:
        auth.validate_ui_config(con, break_glass=bool(TOKEN))
        auth.purge_flows(con)
        local = bool(con.execute(
            "SELECT 1 FROM platform_account WHERE password_hash<>'' LIMIT 1"
        ).fetchone()) and auth.argon2_available()
        try:
            oidc = auth.oidc_settings()
        except auth.AuthError as exc:
            raise RuntimeError(f"anamnesis: ANAMNESIS_UI=1: {exc}") from exc
        LOG.info(
            "UI enabled: local=%s oidc=%s legacy_break_glass=%s",
            local, bool(oidc), bool(TOKEN))
    finally:
        con.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    _check_exposure()
    init_db()
    _validate_ui_startup()
    global _wake, _WORKERS_READY
    _wake = asyncio.Event()
    _WORKERS_READY = asyncio.Event()
    supervisor = asyncio.create_task(_worker_supervisor())
    try:
        try:
            await asyncio.wait_for(_WORKERS_READY.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            LOG.warning("background workers did not signal readiness within 5s")
        yield
    finally:
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)
        if BACKEND == "postgres":
            close_pg_pools()


app = FastAPI(title="Anamnesis", version="0.2.0", lifespan=lifespan)


@app.middleware("http")
async def _tenant_identity_middleware(request: Request, call_next):
    """Определить тенанта/роль до эндпоинта и привязать их к async-контексту."""
    path = request.url.path
    if _is_ui_path(path) and not auth.ui_enabled():
        # ANAMNESIS_UI=0: ни /ui, ни /ui/api, ни статика не должны существовать.
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    if path not in PUBLIC_PATHS and RATE_LIMIT_PER_WINDOW > 0:
        # Лимит до похода за identity: иначе поток неверных platform-токенов
        # бесконечно дёргает БД ещё до того, как упрётся в ограничитель.
        supplied_token = _request_token(request)
        if supplied_token:
            bucket_key = hashlib.sha256(supplied_token.encode("utf-8")).hexdigest()
        else:
            # В insecure-режиме токена нет; ограничиваем хотя бы по адресу
            # клиента, чтобы случайный цикл не положил сервис.
            host = request.client.host if request.client else "-"
            bucket_key = hashlib.sha256(
                ("insecure:" + host).encode("utf-8")).hexdigest()
        allowed, retry_after = _RATE_LIMITER.check(bucket_key)
        if not allowed:
            _bump("rate_limited")
            LOG.warning("rate limit exceeded path=%s", path)
            response = JSONResponse(
                status_code=429, content={"detail": "rate limit exceeded"})
            response.headers["Retry-After"] = str(retry_after)
            return response
    ui_session = None
    if path in PUBLIC_PATHS:
        ident = _ANON
    elif _is_ui_path(path):
        try:
            ident, ui_session = await asyncio.to_thread(_resolve_ui_identity, request)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code,
                                content={"detail": exc.detail})
        except Exception:
            LOG.exception("UI session resolution failed for %s", path)
            ident, ui_session = None, None
    else:
        try:
            ident = await asyncio.to_thread(_resolve_request_identity, request)
        except HTTPException as exc:
            # Команда/участник проверены после токена: важно вернуть 403/404,
            # а не превращать их в общий 401.
            return JSONResponse(status_code=exc.status_code,
                                content={"detail": exc.detail})
        except Exception:
            LOG.exception("identity resolution failed for %s", path)
            ident = None
    token = _IDENTITY.set(ident or _ANON)
    session_token = _UI_SESSION.set(ui_session)
    try:
        return await call_next(request)
    finally:
        _UI_SESSION.reset(session_token)
        _IDENTITY.reset(token)


@app.middleware("http")
async def _request_context_middleware(request: Request, call_next):
    """Проставить request id на весь запрос и записать итоговую строку.

    Заголовок ``X-Request-ID`` клиента принимается только в безопасном
    формате, иначе генерируется новый идентификатор.  Тот же id возвращается
    в ответе и попадает во все записи журнала, сделанные внутри обработчика,
    включая фоновые задачи, которые наследуют контекст.
    """
    rid = request_id_from_header(request.headers.get(REQUEST_ID_HEADER))
    token = REQUEST_ID.set(rid)
    started = time.perf_counter()
    try:
        try:
            response = await call_next(request)
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000.0
            LOG.exception("http %s %s failed after %.1f ms",
                          request.method, request.url.path, elapsed)
            response = JSONResponse(
                status_code=500,
                content={"detail": "internal server error", "request_id": rid},
            )
        response.headers[REQUEST_ID_HEADER] = rid
        elapsed = (time.perf_counter() - started) * 1000.0
        level = logging.DEBUG if request.url.path == "/health" else logging.INFO
        LOG.log(level, "http %s %s -> %s (%.1f ms)",
                request.method, request.url.path, response.status_code, elapsed)
        return response
    finally:
        REQUEST_ID.reset(token)


def _fill_provenance(con, fid: int, item: "RememberIn") -> None:
    """Дозаполнить провенанс уже существующей записи, не трогая непустые поля.

    Нужно для повторов: индексатор, перезаливая тот же чанк, приносит путь и
    строку, которых у записи не было (sha-дубль и «duplicate» выходят раньше
    основного INSERT). Затирать известный источник нельзя — только пустые.
    """
    if not (item.source_path or item.source_line or item.episode_id or item.source_hash
            or item.category or item.policy_version):
        return
    con.execute(
        "UPDATE facts SET "
        "source_path=CASE WHEN source_path='' THEN ? ELSE source_path END, "
        "source_line=CASE WHEN source_line=0 THEN ? ELSE source_line END, "
        "episode_id=CASE WHEN episode_id='' THEN ? ELSE episode_id END, "
        "source_hash=CASE WHEN source_hash='' THEN ? ELSE source_hash END, "
        "category=CASE WHEN category='' THEN ? ELSE category END, "
        "policy_version=CASE WHEN policy_version=0 THEN ? ELSE policy_version END, "
        "policy_ref=CASE WHEN policy_ref='' THEN ? ELSE policy_ref END "
        "WHERE id=?",
        (item.source_path, item.source_line, item.episode_id, item.source_hash,
         item.category or "", int(item.policy_version or 0),
         extract_policy.valid_policy_ref(item.policy_ref), fid),
    )


def _bind_hash(con: sqlite3.Connection, sha: str, fid: int, kind: str, ts: str) -> None:
    """Привязать sha к активному факту, не отдавая его архивной записи.

    Раньше ``ON CONFLICT DO NOTHING`` оставлял sha за прежним фактом навсегда:
    если тот ушёл в архив, sha-дедуп нового активного текста переставал
    работать. Перепривязываем, только если строка указывает на отсутствующий
    или архивный факт; живую запись не трогаем.
    """
    if not sha:
        return
    row = con.execute(
        "SELECT h.fact_id, x.archived_at FROM fact_hash h "
        "LEFT JOIN facts x ON x.id=h.fact_id WHERE h.sha=?", (sha,)).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO fact_hash(sha,fact_id,kind,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT DO NOTHING", (sha, fid, kind, ts))
        return
    if row["archived_at"] is None or (row["archived_at"] or ""):
        con.execute(
            "UPDATE fact_hash SET fact_id=?, kind=?, created_at=? WHERE sha=?",
            (fid, kind, ts, sha))


async def _remember_one(item: RememberIn, strict: bool = True, sha: str = "",
                        embed: bool = True, pre_vec: list | None = None) -> dict:
    text = " ".join(item.text.split())
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    if len(text) > MAX_TEXT_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"text too long: maximum {MAX_TEXT_CHARS} characters")
    unmasked = text
    text = redact_secrets(text)
    if text != unmasked:
        # Хеши и дедуп должны считаться по уже очищенному тексту: иначе
        # sha256 исходного секрета становился бы отдельным идентификатором,
        # а один и тот же факт с разными секретами не дедуплицировался.
        LOG.info("secret material redacted from fact text")
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    topic = (item.topic or "general").strip() or "general"
    kind = (item.kind or "fact").strip() or "fact"
    tags = " ".join((item.tags or "").split())
    try:
        category = extract_policy.normalize_category_name(item.category)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    policy_ref = extract_policy.valid_policy_ref(item.policy_ref)
    policy_version = int(item.policy_version or 0)
    if policy_version <= 0 or not policy_ref:
        # Провенанс без обеих частей бессмыслен: не позволяем записать
        # полупустую ссылку или версию без области.
        policy_version, policy_ref = 0, ""
    prio = _priority_for(kind, item.pinned)
    if item.priority is not None:
        prio = max(PRIORITY_MIN, min(PRIORITY_MAX, int(item.priority)))
    # Время события: NULL = неизвестно (никогда не подставляем _now()).
    occurred_at = item.occurred_at or None
    # Область памяти: NULL, если не задана. metadata уже проверен и
    # нормализован field_validator'ом модели.
    agent_id = item.agent_id or None
    metadata = item.metadata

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
    merge_old = None
    ins_pinned = bool(item.pinned)
    ins_source = item.source
    ins_source_path = item.source_path or ""
    ins_source_line = int(item.source_line or 0)
    ins_episode_id = item.episode_id or ""
    ins_source_hash = item.source_hash or ""
    ins_category = category
    ins_policy_version = policy_version
    ins_policy_ref = policy_ref
    ins_occurred_at = occurred_at
    ins_agent_id = agent_id
    ins_metadata = metadata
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
                "JOIN facts x ON x.id=h.fact_id WHERE h.sha=? AND x.source<>'memfs' "
                "AND x.topic=? AND x.kind=? AND x.archived_at='' "
                "AND (x.source_path='' OR x.source_path=?)",
                (sha, topic, kind, src),
            ).fetchone()
            if hit:
                _fill_provenance(con, hit["fact_id"], item)
                _apply_area_fill(con, hit["fact_id"], agent_id, metadata)
                # Повторная запись — это и есть подтверждение: индексатор,
                # переславший неизменённый файл, ручается за его содержимое.
                # Без этой ветки verified_at не двигался бы никогда: перезаливка
                # того же текста уходит именно сюда (sha-duplicate).
                con.execute(
                    "UPDATE facts SET verified_at=?, "
                    "review_after=COALESCE(NULLIF(?,''), review_after), "
                    "occurred_at=COALESCE(occurred_at, ?) WHERE id=?",
                    (ts, review_after or _review_reset(kind, ts), occurred_at,
                     hit["fact_id"]))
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
                "JOIN facts x ON x.id=k.fact_id WHERE k.nkey=? AND x.topic=? "
                "AND x.kind=? AND x.source<>'memfs' AND x.archived_at='' "
                "ORDER BY x.id", (nk, topic, kind)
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
                    "review_after=COALESCE(NULLIF(?,''), review_after), "
                    "occurred_at=COALESCE(occurred_at, ?) WHERE id=?",
                    (ts, ts, tags, 1 if item.pinned else 0, 1 if item.pinned else 0,
                     prio, prio, expires_at, review_after, occurred_at, fid),
                )
                # Вернувшийся текст — снова правда: при откате версии или
                # повторной публикации того же содержимого чанк обязан стать
                # живым, иначе файл «есть», а память молчит.
                con.execute(
                    "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                    "valid_from=?, revision_count=revision_count+1 "
                    "WHERE id=? AND invalid_at IS NOT NULL", (ts, fid))

                _fill_provenance(con, fid, item)
                _apply_area_fill(con, fid, agent_id, metadata)
                con.commit()
                if sha:
                    _bind_hash(con, sha, fid, kind, ts)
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
                        "review_after=COALESCE(NULLIF(?,''), review_after), "
                        "occurred_at=COALESCE(occurred_at, ?) WHERE id=?",
                        (ts, ts, 1 if item.pinned else 0, 1 if item.pinned else 0,
                         prio, prio,
                         review_after or _review_reset(kind, ts), occurred_at,
                         old_id))
                    _fill_provenance(con, old_id, item)
                    _apply_area_fill(con, old_id, agent_id, metadata)
                    _log_consolidation(con, "semantic-duplicate", old_id, old_id,
                                       semantic["score"],
                                       "одно утверждение другими словами")
                    _bind_hash(con, sha, old_id, kind, ts)
                    con.commit()
                    return {"id": old_id, "action": "semantic-duplicate"}

            # 2. почти-дубль. Разбор до записи, потому что от смысла зависит,
            #    слить это в старую строку или погасить её. «Тот же факт другими
            #    словами» (один текст — надмножество другого) сливаем. Другое
            #    утверждение в той же теме (изменилось число, адрес, вывод) —
            #    не дубль, а новая версия: старую гасим, новую пишем отдельно.
            old = _near_dup(con, text, kind, topic) if kind in NEAR_DUP_KINDS else None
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
                    if len(text) <= len(old_text):
                        # Новый текст — подмножество старого: это подтверждение,
                        # не новая версия. Старый текст не переписываем.
                        con.execute(
                            "UPDATE facts SET tags=?, updated_at=?, verified_at=?, "
                            "duplicate_count=duplicate_count+1, "
                            "pinned=CASE WHEN ? > pinned THEN ? ELSE pinned END, "
                            "priority=CASE WHEN ? > priority THEN ? ELSE priority END, "
                            "occurred_at=COALESCE(occurred_at, ?) "
                            "WHERE id=?",
                            (merged_tags, ts, ts, 1 if item.pinned else 0,
                             1 if item.pinned else 0, prio, prio, occurred_at,
                             old_id),
                        )
                        con.execute(
                            "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                            "valid_from=?, revision_count=revision_count+1 "
                            "WHERE id=? AND invalid_at IS NOT NULL", (ts, old_id))
                        _fill_provenance(con, old_id, item)
                        _apply_area_fill(con, old_id, agent_id, metadata)
                        _bind_hash(con, sha, old_id, kind, ts)
                        con.commit()
                        return {"id": old_id, "action": "merged", "priority": prio}
                    # Новый текст длиннее: versioned merge. Старую строку не
                    # перезаписываем — ниже вставится новая версия, а old уйдёт
                    # в историю как superseded_by=new_id.
                    merge_old = dict(old)
                    tags = merged_tags
                    ins_pinned = bool(item.pinned or old["pinned"])
                    prio = max(prio, int(old["priority"] or prio))
                    if not item.source or item.source == "manual":
                        ins_source = old["source"] or ins_source
                    ins_source_path = ins_source_path or (old["source_path"] or "")
                    ins_source_line = ins_source_line or int(old["source_line"] or 0)
                    ins_episode_id = ins_episode_id or (old["episode_id"] or "")
                    ins_source_hash = ins_source_hash or (old["source_hash"] or "")
                    if not ins_category:
                        ins_category = old["category"] or ""
                    if not ins_policy_version:
                        ins_policy_version = int(old["policy_version"] or 0)
                        ins_policy_ref = old["policy_ref"] or ""
                    if not ins_agent_id:
                        ins_agent_id = old["agent_id"] or None
                    if ins_metadata is None:
                        ins_metadata = _metadata_db_out(old["metadata"])
                    # Расширение того же утверждения: если у новой записи нет
                    # своей даты события, сохраняем дату исходной версии.
                    if not ins_occurred_at:
                        try:
                            ins_occurred_at = old["occurred_at"] or None
                        except (KeyError, IndexError):
                            ins_occurred_at = None
                    supersede = old_id
                elif (old["topic"] or "") == topic and kind in SUPERSEDE_KINDS:
                    supersede = old_id

            if supersede is None and semantic and \
                    semantic.get("action") == "semantic-supersede":
                supersede = int(semantic["old_id"])
            contradicts = (int(semantic["old_id"]) if semantic
                           and semantic.get("action") == "contradicts" else None)

            if fid is None:
                conflict_target = (
                    "(topic,kind,(md5(text)),source_path) WHERE archived_at=''"
                    if BACKEND == "postgres"
                    else "(topic,kind,text,source_path) WHERE archived_at=''"
                )
                cur = con.execute(
                    "INSERT INTO facts(topic,kind,text,tags,source,pinned,priority,"
                    "created_at,updated_at,occurred_at,valid_from,expires_at,"
                    "review_after,verified_at,"
                    "source_path,source_line,episode_id,source_hash,"
                    "agent_id,metadata,category,policy_version,policy_ref) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    f"ON CONFLICT{conflict_target} DO UPDATE SET "
                    "tags=excluded.tags, source=excluded.source, "
                    "pinned=CASE WHEN excluded.pinned > facts.pinned "
                    "THEN excluded.pinned ELSE facts.pinned END, "
                    "priority=CASE WHEN excluded.priority > facts.priority "
                    "THEN excluded.priority ELSE facts.priority END, "
                    "updated_at=excluded.updated_at, "
                    # Всегда сохраняем уже известную дату события: повтор не
                    # переписывает историю, а лишь дозаполняет пустое значение.
                    "occurred_at=COALESCE(facts.occurred_at, excluded.occurred_at), "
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
                    "THEN excluded.source_hash ELSE facts.source_hash END, "
                    # Категория и провенанс политики, как источник, только
                    # дозаполняют пустое: повтор не переписывает историю.
                    "category=CASE WHEN facts.category<>'' "
                    "THEN facts.category ELSE excluded.category END, "
                    "policy_version=CASE WHEN facts.policy_version>0 "
                    "THEN facts.policy_version ELSE excluded.policy_version END, "
                    "policy_ref=CASE WHEN facts.policy_ref<>'' "
                    "THEN facts.policy_ref ELSE excluded.policy_ref END, "
                    # Область и metadata, как и occurred_at, только дозаполняют
                    # пустое: повтор из чужой области не переписывает владельца.
                    "agent_id=COALESCE(NULLIF(facts.agent_id,''), "
                    "excluded.agent_id), "
                    "metadata=COALESCE(facts.metadata, excluded.metadata) "
                    "RETURNING id, (created_at = ?) AS created",
                    (topic, kind, text, tags, ins_source, 1 if ins_pinned else 0,
                     prio, ts, ts, ins_occurred_at, ts, expires_at or None,
                     review_after or None, ts,
                      ins_source_path, ins_source_line,
                      ins_episode_id, ins_source_hash,
                      ins_agent_id, _metadata_json(ins_metadata),
                      ins_category, ins_policy_version, ins_policy_ref, ts),
                )
                row = cur.fetchone()
                fid = row["id"]
                action = "inserted" if row["created"] else "updated"
                # fact_meta всегда отражает фактически сохранённый metadata:
                # при конфликте могло победить уже существующее значение.
                stored_meta = con.execute(
                    "SELECT metadata FROM facts WHERE id=?", (fid,)).fetchone()
                _replace_fact_meta(
                    con, fid,
                    _metadata_db_out(stored_meta["metadata"]) if stored_meta else None)
                con.execute(
                    "INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?) "
                    "ON CONFLICT(fact_id) DO UPDATE SET nkey=excluded.nkey, kind=excluded.kind",
                    (fid, nk, kind),
                )
                _index_entities(con, fid, text)
                # Граф синхронизируется в той же транзакции, что факт и
                # сущности: иначе поиск мог бы увидеть узел без факта.
                _graph_index_fact(con, fid, text)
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
                    if merge_old is not None:
                        action = "merged"
                        con.execute(
                            "UPDATE facts SET duplicate_count=? WHERE id=?",
                            (int(merge_old.get("duplicate_count") or 0) + 1, fid),
                        )
                    con.commit()
        if sha and fid:
            _bind_hash(con, sha, fid, kind, ts)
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
                 "pinned": ins_pinned},
            )
    return {"id": fid, "action": action, "priority": prio}


def _near_dup(con: sqlite3.Connection, text: str, kind: str, topic: str,
              threshold: float = 0.9) -> sqlite3.Row | None:
    """Самый похожий факт того же kind и topic выше порога. Кандидаты — через FTS.

    Числа из сравнения исключены: «порог 0.72» и «порог 0.85» — это одна и та
    же фраза с новым значением, и по основам слов она совпадает на 1.0. Если
    оставить числа в жаккаре, две — единственные — различающиеся основы дают
    0.75 и порог никогда не берётся: вытеснение старой версии не срабатывает
    там, где задумано. Сверка самих чисел идёт отдельно, в _remember_one.

    Границы: только один store (соединение) и одна тема. Одинаковый текст в
    другой теме — отдельный факт, а не дубль.
    """
    def _nostr(st: set[str]) -> set[str]:
        return {s for s in st if not any(ch.isdigit() for ch in s)}

    stems = _nostr(_stems(text))
    if len(stems) < 5:
        return None
    try:
        if BACKEND == "postgres":
            tq = pg_tsquery(sorted(stems)[:12], prefix=True, con=con)
            rows = con.execute(
                "SELECT f.id, f.text, f.tags, f.topic, f.priority, f.pinned, "
                "f.source, f.source_path, f.source_line, f.episode_id, "
                "f.source_hash, f.duplicate_count, f.occurred_at, "
                "f.agent_id, f.metadata, f.category, f.policy_version, "
                "f.policy_ref "
                "FROM fact_search fs "
                "JOIN facts f ON f.id = fs.fact_id "
                "WHERE fs.document @@ to_tsquery('simple', ?) AND f.kind = ? "
                "AND f.topic = ? "
                "AND f.text <> ? AND f.invalid_at IS NULL AND f.source<>'memfs' "
                "AND f.archived_at='' "
                "ORDER BY ts_rank_cd(fs.document, to_tsquery('simple', ?)) DESC LIMIT 8",
                (tq, kind, topic, text, tq),
            ).fetchall()
        else:
            query = " OR ".join(f'"{s}"*' for s in sorted(stems)[:12])
            rows = con.execute(
                "SELECT f.id, f.text, f.tags, f.topic, f.priority, f.pinned, "
                "f.source, f.source_path, f.source_line, f.episode_id, "
                "f.source_hash, f.duplicate_count, f.occurred_at, "
                "f.agent_id, f.metadata, f.category, f.policy_version, "
                "f.policy_ref "
                "FROM facts_fts "
                "JOIN facts f ON f.id = facts_fts.rowid "
                "WHERE facts_fts MATCH ? AND f.kind = ? AND f.topic = ? "
                "AND f.text <> ? AND f.invalid_at IS NULL "
                "AND f.source<>'memfs' AND f.archived_at='' "
                "ORDER BY rank LIMIT 8",
                (query, kind, topic, text),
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
            pg_apply_hnsw_search(con)
            vec_op = pg_vector_operator()
            cur = con.execute(
                f"SELECT fact_id, (embedding {vec_op} ?::vector) AS distance "
                "FROM fact_vec ORDER BY distance LIMIT ?",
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
            "SELECT id, text, topic, kind, invalid_at, source, archived_at FROM facts "
            "WHERE id=?",
            (fid,)).fetchone()
        if (fact is None or fact["invalid_at"] or fact["kind"] != kind
                or (fact["source"] or "") == "memfs" or (fact["archived_at"] or "")):
            continue
        # vec0 без метрики — это L2; векторы эмбеддера единичные, поэтому
        # cos = 1 - d²/2. Формула `1 - d` давала заниженную близость и глушила
        # консолидацию.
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
        if cand["cos"] < ANAMNESIS_SEM_NEAR:
            break
        same_numbers = _numbers_of(cand["text"]) == numbers
        same_topic = (cand["topic"] or "") == (topic or "")
        if cand["cos"] >= ANAMNESIS_SEM_DUP and same_numbers and same_topic:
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
                 confidence: float = 0.0, note: str = "",
                 source: str = "semantic") -> int | None:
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
    if row is None:
        return None
    link_id = int(row["id"])
    try:
        _graph_link_sync(con, int(src_id), int(dst_id), kind, confidence, note)
        if kind == "contradicts":
            _conflict_upsert(con, int(src_id), int(dst_id), source, confidence, note)
    except DB_ERRORS:
        # Старые базы до миграции графа не должны ломать запись фактов:
        # таблицы графа создаются на старте, но вызывающий код может
        # работать с урезанной тестовой схемой.
        _bump("graph_sync_failed")
    return link_id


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
            f"AND f.archived_at='' "
            f"AND f.kind IN (?,?,?,?) AND f.topic=? "
            f"AND (SELECT count(*) FROM fact_entity x WHERE x.entity=fe.entity) <= ? "
            f"GROUP BY fe.fact_id HAVING count(*)>=2 ORDER BY count(*) DESC LIMIT 3",
            (*names, int(fid), *sorted(CONSOLIDATE_KINDS), topic,
             ANAMNESIS_LINK_DF_MAX)).fetchall()
    except DB_ERRORS:
        return 0
    made = 0
    for row in rows:
        _link_upsert(con, fid, int(row["fact_id"]), "related",
                     confidence=min(1.0, int(row["c"]) / max(2, len(names))),
                     note="общие редкие сущности")
        made += 1
    return made


# --- граф знаний -------------------------------------------------------------

_GENERIC_NODE_KINDS = {"concept", "other", "name", "code", "ip", "port", "path",
                       "hex", "quoted"}


def _graph_node_kind(value: object, default: str = "concept") -> str:
    kind = str(value or default).strip().lower()
    return kind if kind in GRAPH_NODE_KINDS else "other"


def _graph_node_upsert(con: sqlite3.Connection, key: str, kind: str = "concept",
                       name: str = "", fact_id: int | None = None) -> int:
    """Найти/создать узел; семантический тип LLM не затирается общим name."""
    kind = _graph_node_kind(kind)
    name = (name or "").strip()[:300]
    now = _now()
    row = con.execute("SELECT id, kind, name FROM graph_node WHERE key=?", (key,)).fetchone()
    if row is not None:
        old_kind = str(row["kind"] or "concept")
        if kind == "fact":
            final_kind = "fact"
        elif old_kind in _GENERIC_NODE_KINDS and kind not in _GENERIC_NODE_KINDS:
            final_kind = kind
        else:
            final_kind = old_kind
        final_name = name or (row["name"] or "")
        con.execute(
            "UPDATE graph_node SET kind=?, name=?, fact_id=COALESCE(?, fact_id), updated_at=? "
            "WHERE id=?", (final_kind, final_name, fact_id, now, int(row["id"])))
        return int(row["id"])
    cur = con.execute(
        "INSERT INTO graph_node(key,kind,name,fact_id,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?) RETURNING id",
        (key, kind, name, fact_id, now, now))
    return int(cur.fetchone()["id"])


def _graph_edge_upsert(con: sqlite3.Connection, src_id: int, dst_id: int, kind: str,
                       fact_id: int = 0, confidence: float = 0.5,
                       evidence: str = "") -> int | None:
    """Идемпотентное ребро; повтор усиливает confidence и обновляет провенанс."""
    if int(src_id) == int(dst_id):
        return None
    now = _now()
    evidence = (evidence or "").strip()[:500]
    cur = con.execute(
        "INSERT INTO graph_edge(src_id,dst_id,kind,fact_id,confidence,evidence,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(src_id,dst_id,kind,fact_id) DO UPDATE SET "
        "confidence=CASE WHEN excluded.confidence > graph_edge.confidence "
        "THEN excluded.confidence ELSE graph_edge.confidence END, "
        "evidence=CASE WHEN excluded.evidence<>'' THEN excluded.evidence "
        "ELSE graph_edge.evidence END, updated_at=excluded.updated_at, invalid_at=NULL "
        "RETURNING id",
        (int(src_id), int(dst_id), kind, int(fact_id or 0),
         round(max(0.0, min(1.0, float(confidence))), 3), evidence, now, now))
    return int(cur.fetchone()["id"])


def _graph_ensure_fact_node(con: sqlite3.Connection, fact_id: int,
                            text: str | None = None) -> int | None:
    row = con.execute("SELECT id, kind, text FROM facts WHERE id=?", (int(fact_id),)).fetchone()
    if row is None or (text is None and row["kind"] in TRACE_KINDS):
        return None
    return _graph_node_upsert(
        con, f"fact:{int(fact_id)}", "fact",
        _shorten(text if text is not None else (row["text"] or ""), 160),
        fact_id=int(fact_id))


def _graph_index_fact(con: sqlite3.Connection, fact_id: int, text: str) -> int:
    """Синхронизировать узел факта и рёбра mentions с fact_entity.

    Идемпотентно: старые mentions этого факта пересоздаются, остальные
    типизированные рёбра (LLM/ручные) сохраняются.
    """
    row = con.execute("SELECT kind FROM facts WHERE id=?", (int(fact_id),)).fetchone()
    if row is None or row["kind"] in TRACE_KINDS:
        return 0
    fn = _graph_ensure_fact_node(con, int(fact_id), text)
    if fn is None:
        return 0
    con.execute("DELETE FROM graph_edge WHERE kind='mentions' AND src_id=? AND fact_id=?",
                (fn, int(fact_id)))
    made = 0
    for ent in con.execute(
            "SELECT entity, etype, weight FROM fact_entity WHERE fact_id=? ORDER BY entity",
            (int(fact_id),)):
        value = str(ent["entity"] or "").strip()
        if not value:
            continue
        en = _graph_node_upsert(con, "entity:" + value, str(ent["etype"] or "concept"),
                                value)
        weight = max(0.05, min(1.0, float(ent["weight"] or 1.0)))
        if _graph_edge_upsert(con, fn, en, "mentions", fact_id=int(fact_id),
                              confidence=weight):
            made += 1
    return made


def _graph_link_sync(con: sqlite3.Connection, src_fact: int, dst_fact: int,
                     kind: str, confidence: float = 0.5, note: str = "",
                     invalidate: bool = False) -> None:
    """Отразить fact_link в графе как ребро между узлами фактов (fact_id=0)."""
    src = _graph_ensure_fact_node(con, int(src_fact))
    dst = _graph_ensure_fact_node(con, int(dst_fact))
    if src is None or dst is None:
        return
    if invalidate:
        con.execute(
            "UPDATE graph_edge SET invalid_at=?, updated_at=? WHERE src_id=? AND dst_id=? "
            "AND kind=? AND fact_id=0 AND invalid_at IS NULL",
            (_now(), _now(), src, dst, kind))
    else:
        _graph_edge_upsert(con, src, dst, kind, 0, confidence, note)


def _graph_purge(con: sqlite3.Connection, ids: list[int]) -> None:
    """Удалить узлы/рёбра и карточки конфликтов жёстко удалённых фактов."""
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    nodes = [int(r["id"]) for r in con.execute(
        f"SELECT id FROM graph_node WHERE fact_id IN ({marks})", tuple(ids))]
    if nodes:
        nm = ",".join("?" * len(nodes))
        con.execute(
            f"DELETE FROM graph_edge WHERE src_id IN ({nm}) OR dst_id IN ({nm}) "
            f"OR fact_id IN ({marks})", (*nodes, *nodes, *ids))
        con.execute(f"DELETE FROM graph_node WHERE id IN ({nm})", tuple(nodes))
    con.execute(
        "DELETE FROM graph_node WHERE fact_id IS NULL AND NOT EXISTS "
        "(SELECT 1 FROM graph_edge e WHERE e.src_id=graph_node.id OR e.dst_id=graph_node.id)")
    con.execute(
        f"DELETE FROM fact_conflict WHERE fact_a IN ({marks}) OR fact_b IN ({marks})",
        (*ids, *ids))


def _graph_backfill(batch: int = GRAPH_BACKFILL_BATCH, max_batches: int = 0) -> dict:
    """Идемпотентно построить граф для фактов, у которых ещё нет узла."""
    n = batches = 0
    left = -1
    con = _conn()
    try:
        while True:
            rows = con.execute(
                "SELECT f.id, f.text, f.ent_at FROM facts f "
                "LEFT JOIN graph_node gn ON gn.fact_id=f.id WHERE gn.id IS NULL "
                "AND f.archived_at='' AND f.kind NOT IN (?,?,?) ORDER BY f.id LIMIT ?",
                (*sorted(TRACE_KINDS), int(batch))).fetchall()
            if not rows:
                break
            with _lock:
                for r in rows:
                    if not r["ent_at"]:
                        _index_entities(con, int(r["id"]), r["text"] or "")
                    n += _graph_index_fact(con, int(r["id"]), r["text"] or "")
                con.commit()
            batches += 1
            if max_batches and batches >= max_batches:
                break
        left = con.execute(
            "SELECT count(*) c FROM facts f LEFT JOIN graph_node gn ON gn.fact_id=f.id "
            "WHERE gn.id IS NULL AND f.archived_at='' AND f.kind NOT IN (?,?,?)",
            tuple(sorted(TRACE_KINDS))).fetchone()["c"]
        # Старые fact_link должны попасть в граф так же, как новые. Делаем это
        # после обхода фактов, идемпотентно; при left>0 следующий батч повторит.
        links = 0
        if left == 0:
            with _lock:
                for r in con.execute(
                        "SELECT * FROM fact_link WHERE invalid_at IS NULL"):
                    _graph_link_sync(con, int(r["src_id"]), int(r["dst_id"]),
                                     str(r["kind"]), float(r["confidence"] or 0),
                                     str(r["note"] or ""))
                    links += 1
                con.commit()
    finally:
        con.close()
    return {"indexed": n, "batches": batches, "left": left, "links": links}


def _graph_walk(con: sqlite3.Connection, seeds: list[int], hops: int,
                directed: bool = False, kinds: set[str] | None = None,
                live_only: bool = True, limit_nodes: int = 400) -> dict[int, dict]:
    """BFS по graph_edge. Возвращает достигнутые узлы и кратчайшие рёбра."""
    seen: dict[int, dict] = {
        int(s): {"id": int(s), "distance": 0, "prev": None, "edge_id": None,
                 "edge_kind": "", "confidence": 0.0}
        for s in dict.fromkeys(int(x) for x in seeds)}
    frontier = list(seen)[:GRAPH_MAX_FRONTIER]
    depth = 0
    while frontier and depth < int(hops) and len(seen) < int(limit_nodes):
        depth += 1
        marks = ",".join("?" * len(frontier))
        sql = (f"SELECT id,src_id,dst_id,kind,confidence FROM graph_edge "
               f"WHERE invalid_at IS NULL AND (src_id IN ({marks}) OR dst_id IN ({marks}))")
        params: list = [*frontier, *frontier]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params.extend(sorted(kinds))
        sql += " ORDER BY confidence DESC, id LIMIT ?"
        params.append(max(1000, int(limit_nodes) * 8))
        rows = con.execute(sql, tuple(params)).fetchall()
        fset = set(frontier)
        nexts: list[int] = []
        candidate: dict[int, tuple[int, int, str, float]] = {}
        for row in rows:
            pairs = []
            if int(row["src_id"]) in fset:
                pairs.append((int(row["src_id"]), int(row["dst_id"])))
            if not directed and int(row["dst_id"]) in fset:
                pairs.append((int(row["dst_id"]), int(row["src_id"])))
            for prev, nxt in pairs:
                if nxt in seen or nxt in candidate:
                    continue
                candidate[nxt] = (prev, int(row["id"]), str(row["kind"]),
                                  float(row["confidence"] or 0))
        if not candidate:
            break
        cm = ",".join("?" * len(candidate))
        info_sql = (
            f"SELECT n.id, n.fact_id, CASE WHEN n.fact_id IS NULL THEN 1 "
            f"WHEN f.invalid_at IS NULL AND f.archived_at='' THEN 1 ELSE 0 END AS live "
            f"FROM graph_node n LEFT JOIN facts f ON f.id=n.fact_id "
            f"WHERE n.id IN ({cm})")
        live = {int(r["id"]): bool(r["live"]) for r in con.execute(
            info_sql, tuple(candidate))}
        for nxt, (prev, eid, ekind, conf) in candidate.items():
            if live_only and not live.get(nxt, False):
                continue
            if live.get(nxt) is None:
                continue
            seen[nxt] = {"id": nxt, "distance": depth, "prev": prev,
                         "edge_id": eid, "edge_kind": ekind, "confidence": conf}
            nexts.append(nxt)
            if len(seen) >= int(limit_nodes):
                break
        frontier = nexts[:GRAPH_MAX_FRONTIER]
    return seen


def _graph_node_info(con: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    out = {}
    for r in con.execute(
            f"SELECT n.*, CASE WHEN n.fact_id IS NULL THEN 1 "
            f"WHEN f.invalid_at IS NULL AND f.archived_at='' THEN 1 ELSE 0 END AS live "
            f"FROM graph_node n LEFT JOIN facts f ON f.id=n.fact_id "
            f"WHERE n.id IN ({marks})", tuple(ids)):
        d = dict(r)
        d["id"] = int(d["id"])
        d["live"] = bool(d.get("live"))
        out[d["id"]] = d
    return out


def _graph_channel(con: sqlite3.Connection, q: str, base_fact_ids: set[int],
                   limit: int, hops: int = GRAPH_HOPS) -> list[tuple[int, float, int]]:
    """Графовый канал: активировать соседние факты через сущности/связи.

    Семена — сущности запроса (точный нормализованный ключ) и несколько
    лучших фактов основных каналов. Хабы с сотнями рёбер не сеются как
    сущности; степень достигнутого узла не разгоняет выдачу.
    """
    seeds: list[int] = []
    keys: set[str] = set()
    for _etype, value in _entities(q):
        if value:
            keys.add("entity:" + _enorm(value))
    for tok in _WORD.findall((q or "").lower()):
        if len(tok) >= 3 and tok not in _STOP and not tok.isdigit():
            keys.add("entity:" + _enorm(tok))
    keys = set(list(keys)[:40])
    if keys:
        marks = ",".join("?" * len(keys))
        for r in con.execute(
                f"SELECT n.id, count(e.id) deg FROM graph_node n "
                f"LEFT JOIN graph_edge e ON (e.src_id=n.id OR e.dst_id=n.id) "
                f"AND e.invalid_at IS NULL WHERE n.key IN ({marks}) "
                f"AND n.fact_id IS NULL GROUP BY n.id ORDER BY deg ASC LIMIT 24",
                tuple(sorted(keys))):
            if int(r["deg"] or 0) <= GRAPH_MAX_DEGREE:
                seeds.append(int(r["id"]))
    if base_fact_ids:
        bm = ",".join("?" * len(base_fact_ids))
        for r in con.execute(
                f"SELECT id FROM graph_node WHERE fact_id IN ({bm}) LIMIT 8",
                tuple(sorted(base_fact_ids))):
            seeds.append(int(r["id"]))
    if not seeds:
        return []
    walk = _graph_walk(con, seeds, hops, directed=False, live_only=True,
                       limit_nodes=max(120, min(600, GRAPH_MAX_FRONTIER * 2)))
    if not walk:
        return []
    info = _graph_node_info(con, list(walk))
    scored: list[tuple[int, float, int]] = []
    for nid, node in info.items():
        fid = node.get("fact_id")
        if not fid or int(fid) in base_fact_ids:
            continue
        dist = int(walk[nid]["distance"])
        if dist <= 0:
            continue
        # Чем короче путь, тем выше вклад; множитель confidence пути не
        # копим, чтобы один шумный LLM-шум не перевесил прямую связь.
        scored.append((int(fid), 1.0 / float(dist), dist))
    scored.sort(key=lambda x: (-x[1], x[2], x[0]))
    return scored[:max(1, int(limit))]


def _conflict_pair(a: int, b: int) -> tuple[int, int, str]:
    x, y = sorted((int(a), int(b)))
    return x, y, f"{x}:{y}"


def _conflict_upsert(con: sqlite3.Connection, a: int, b: int, source: str = "semantic",
                     confidence: float = 0.0, note: str = "") -> int | None:
    """Создать карточку конфликта; закрытую моделью/человеком не переоткрываем."""
    if int(a) == int(b):
        return None
    x, y, pair = _conflict_pair(a, b)
    now = _now()
    row = con.execute("SELECT * FROM fact_conflict WHERE pair_key=?", (pair,)).fetchone()
    conf = round(max(0.0, min(1.0, float(confidence or 0))), 3)
    note = (note or "").strip()[:500]
    if row is not None:
        if str(row["status"]) == "open":
            con.execute(
                "UPDATE fact_conflict SET confidence=CASE WHEN ?>confidence THEN ? "
                "ELSE confidence END, note=CASE WHEN ?<>'' THEN ? ELSE note END, "
                "source=CASE WHEN ?<>'' THEN ? ELSE source END, updated_at=? WHERE id=?",
                (conf, conf, note, note, source, source, now, int(row["id"])))
        return int(row["id"])
    cur = con.execute(
        "INSERT INTO fact_conflict(pair_key,fact_a,fact_b,status,source,confidence,"
        "note,created_at,updated_at) VALUES(?,?,?,'open',?,?,?,?,?) RETURNING id",
        (pair, x, y, source or "semantic", conf, note, now, now))
    return int(cur.fetchone()["id"])


def _conflicts_backfill(con: sqlite3.Connection) -> int:
    """Поднять карточки для старых fact_link.contradicts (идемпотентно)."""
    n = 0
    for r in con.execute("SELECT * FROM fact_link WHERE kind='contradicts' "
                         "AND invalid_at IS NULL"):
        if _conflict_upsert(con, int(r["src_id"]), int(r["dst_id"]), "link",
                            float(r["confidence"] or 0), str(r["note"] or "")):
            n += 1
    return n


# --- LLM-консолидация: кандидаты, очередь, Dream ------------------------------

LLM_RELATIONS = {"related", "supports", "contradicts", "supersedes", "duplicate_of",
                 "depends_on", "part_of", "causes", "derived_from"}
LLM_DREAM_KINDS = {"pattern", "fact", "decision", "constraint", "architecture"}
_llm_lock = asyncio.Lock()


def _llm_conf(value: object) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(n):
        return 0.0
    return max(0.0, min(1.0, n))


def _llm_ids(value: object, limit: int = 30) -> list[int]:
    """Только положительные целые id, без bool/строк/дублей."""
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for x in value:
        if isinstance(x, bool):
            continue
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
        if len(out) >= limit:
            break
    return out


def _fact_vector(con: sqlite3.Connection, fact_id: int) -> list[float]:
    """Достать вектор факта в виде list[float] для кандидатов LLM."""
    if not _vec_ready:
        return []
    try:
        row = con.execute("SELECT embedding FROM fact_vec WHERE fact_id=?",
                          (int(fact_id),)).fetchone()
        if not row or row["embedding"] is None:
            return []
        raw = row["embedding"]
        if BACKEND == "postgres":
            if isinstance(raw, str):
                return [float(x) for x in raw.strip("[]").split(",") if x.strip()]
            return [float(x) for x in raw]
        return list(struct.unpack(f"{EMBED_DIM}f", raw))
    except (DB_ERRORS, struct.error, ValueError, TypeError):
        return []


def _llm_candidates(con: sqlite3.Connection, fact_id: int, fact: dict,
                    limit: int = LLM_CANDIDATES) -> list[dict]:
    """Собрать ограниченный набор живых кандидатов разных каналов.

    Модель видит только эти id: ссылка на любой другой факт будет отброшена.
    """
    out: dict[int, dict] = {}

    def add(row, _via: str) -> None:
        if len(out) >= int(limit):
            return
        fid = int(row["id"])
        if fid == int(fact_id) or fid in out:
            return
        out[fid] = {"id": fid, "topic": row["topic"] or "",
                    "kind": row["kind"] or "fact",
                    "text": _shorten(row["text"] or "", 2000),
                    "tags": row["tags"] or "",
                    "category": row["category"] or ""}

    marks = ",".join("?" * len(CONSOLIDATE_KINDS))
    kinds = tuple(sorted(CONSOLIDATE_KINDS))
    topic = fact.get("topic") or ""
    for r in con.execute(
            f"SELECT id, topic, kind, text, tags, category FROM facts "
            f"WHERE invalid_at IS NULL "
            f"AND source<>'memfs' AND archived_at='' AND kind IN ({marks}) "
            f"AND id<>? AND topic=? "
            f"ORDER BY updated_at DESC, id DESC LIMIT ?",
            (*kinds, int(fact_id), topic, int(limit))):
        add(r, "topic")
    # Общие сущности: тот же механизм, что у fact_link, но без порога
    # «редкости» и без ограничения одной темой — LLM сам решит, один ли объект.
    try:
        for r in con.execute(
                "SELECT f.id, f.topic, f.kind, f.text, f.tags, f.category, "
                "count(*) shared "
                "FROM fact_entity a JOIN fact_entity b ON b.entity=a.entity "
                "AND b.fact_id<>a.fact_id JOIN facts f ON f.id=b.fact_id "
                f"WHERE a.fact_id=? AND f.invalid_at IS NULL AND f.source<>'memfs' "
                f"AND f.archived_at='' "
                f"AND f.kind IN ({marks}) "
                "GROUP BY f.id, f.topic, f.kind, f.text, f.tags, f.category "
                "ORDER BY shared DESC, f.id DESC LIMIT ?",
                (int(fact_id), *kinds, int(limit))):
            add(r, "entity")
    except DB_ERRORS as exc:
        LOG.debug("consolidation candidates by entity skipped: %s", exc)
    for r in con.execute(
            "SELECT f.id, f.topic, f.kind, f.text, f.tags, f.category "
            "FROM fact_link l "
            "JOIN facts f ON f.id=CASE WHEN l.src_id=? THEN l.dst_id ELSE l.src_id END "
            f"WHERE (l.src_id=? OR l.dst_id=?) AND l.invalid_at IS NULL "
            f"AND f.invalid_at IS NULL AND f.source<>'memfs' AND f.archived_at='' "
            f"AND f.kind IN ({marks}) "
            f"ORDER BY l.confidence DESC, l.id DESC LIMIT ?",
            (int(fact_id), int(fact_id), int(fact_id), *kinds, int(limit))):
        add(r, "link")
    # Векторные соседи того же kind: смысловой дубль может не иметь общих
    # regex-сущностей. Ошибки вектора не мешают остальным кандидатам.
    try:
        vec = _fact_vector(con, int(fact_id))
        if vec:
            for cand in _vec_neighbors(
                    con, vec, fact.get("kind") or "fact",
                    limit=max(4, int(limit) // 2), exclude_id=int(fact_id)):
                r = con.execute("SELECT id, topic, kind, text, tags, category "
                                "FROM facts WHERE id=? "
                                "AND invalid_at IS NULL AND source<>'memfs' "
                                "AND archived_at=''",
                                (int(cand["id"]),)).fetchone()
                if r is not None and (r["kind"] or "") in CONSOLIDATE_KINDS:
                    add(r, "vector")
    except (DB_ERRORS, ValueError, TypeError) as exc:
        LOG.debug("consolidation vector neighbors skipped: %s", exc)
    return list(out.values())[:int(limit)]


def _llm_relation_items(raw: object, candidate_ids: set[int]) -> list[dict]:
    """Проверить relations от модели, оставив только существующие цели."""
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw[:30]:
        if not isinstance(item, dict):
            continue
        tid = _llm_ids([item.get("target_id")], 1)
        if not tid or tid[0] not in candidate_ids:
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in LLM_RELATIONS:
            continue
        conf = _llm_conf(item.get("confidence"))
        if conf < LLM_RELATION_MIN_CONF:
            continue
        note = str(item.get("note") or "").strip()[:300]
        out.append({"target_id": int(tid[0]), "kind": kind,
                    "confidence": round(conf, 3), "note": note})
    return out


async def _llm_consolidate_fact(fact_id: int, dry_run: bool = False) -> dict:
    """Одно решение ADD/UPDATE/DELETE/NOOP по новой записи.

    Все опасные действия — только после проверки id из candidates и порога
    уверенности. DELETE гасит саму новую запись, а не выбранный моделью
    старый факт. Физического удаления нет: только invalid_at/superseded_by.
    """
    con = _conn()
    try:
        row = con.execute("SELECT * FROM facts WHERE id=?", (int(fact_id),)).fetchone()
        if row is None:
            return {"status": "skipped", "reason": "факт не найден", "applied": False}
        fact = dict(row)
        if (fact.get("archived_at") or ""):
            return {"status": "skipped", "reason": "факт в архиве",
                    "applied": False}
        if fact.get("invalid_at"):
            return {"status": "skipped", "reason": "факт уже погашен", "applied": False}
        if (fact.get("kind") or "") not in CONSOLIDATE_KINDS:
            return {"status": "skipped", "reason": "kind не консолидируется LLM",
                    "applied": False}
        if (fact.get("source") or "") == "memfs":
            return {"status": "skipped",
                    "reason": "факт MemFS меняется только через /memfs/*",
                    "applied": False}
        eff = _effective_extraction_policy()
        policy = eff.get("policy") if eff.get("applied") else None
        policy_text = extract_policy.policy_prompt_block(eff) if policy else ""
        policy_decisions: list[dict] = []
        allowed, why = extract_policy.policy_allows_text(
            policy, fact.get("text") or "",
            topic=fact.get("topic") or "", kind=fact.get("kind") or "",
            tags=fact.get("tags") or "", category=fact.get("category") or ""
        ) if policy else (True, "")
        if not allowed:
            return {
                "candidate_ids": [], "dry_run": bool(dry_run),
                "policy_version": int(eff.get("version") or 0),
                "policy_ref": str(eff.get("ref") or ""),
                "policy_decisions": [{"action": "skip_new_fact", "reason": why}],
                "status": "skipped",
                "reason": "политика извлечения: " + why,
                "operation": "NOOP", "effective_operation": "NOOP",
                "confidence": 0.0, "target_ids": [], "keep_ids": [],
                "relations": [], "applied": False,
            }
        candidates = _llm_candidates(con, int(fact_id), fact)
        if policy:
            filtered = []
            for cand in candidates:
                ok, cwhy = extract_policy.policy_allows_text(
                    policy, cand.get("text") or "",
                    topic=cand.get("topic") or "", kind=cand.get("kind") or "",
                    tags=cand.get("tags") or "",
                    category=cand.get("category") or "")
                if ok:
                    filtered.append(cand)
                else:
                    policy_decisions.append({
                        "action": "candidate_excluded",
                        "fact_id": int(cand["id"]), "reason": cwhy})
            candidates = filtered
    finally:
        con.close()
    base = {"candidate_ids": [c["id"] for c in candidates],
            "dry_run": bool(dry_run),
            "policy_version": int(eff.get("version") or 0),
            "policy_ref": str(eff.get("ref") or ""),
            "policy_decisions": policy_decisions, "category": ""}
    if not candidates:
        return {**base, "status": "done", "operation": "ADD", "effective_operation": "ADD",
                "confidence": 0.0, "reason": "кандидатов нет: новая запись остаётся",
                "target_ids": [], "keep_ids": [], "relations": [],
                "applied": False}
    payload = {"id": int(fact_id), "topic": fact.get("topic") or "",
               "kind": fact.get("kind") or "fact",
               "text": _shorten(fact.get("text") or "", 2000)}
    model_candidates = [{k: c[k] for k in ("id", "topic", "kind", "text")}
                        for c in candidates]
    intake_policy_text = policy_text
    if policy and policy.get("categories"):
        intake_policy_text += (
            '\nДля этого ответа добавь в JSON-объект поле "category" — одну '
            'строку из списка категорий политики; если ни одна не подходит, '
            'оставь пустую строку.')
    raw = await _llm_chat().chat_json(
        intake_messages(payload, model_candidates, intake_policy_text),
                                      max_tokens=1200)
    operation = str(raw.get("operation") or "").strip().upper()
    if operation not in {"ADD", "UPDATE", "DELETE", "NOOP"}:
        raise LLMError("модель вернула неизвестную операцию")
    chosen_category = ""
    raw_category = str(raw.get("category") or "").strip().lower()
    if policy and raw_category:
        chosen_category, cat_note = extract_policy.choose_category(
            policy, raw_category)
        if chosen_category:
            policy_decisions.append({
                "action": "category_assigned",
                "category": chosen_category, "reason": "accepted"})
        else:
            policy_decisions.append({
                "action": "category_rejected",
                "category": raw_category[:64],
                "reason": cat_note or "category_invalid"})
    base["category"] = chosen_category
    confidence = _llm_conf(raw.get("confidence"))
    reason = str(raw.get("reason") or "").strip()[:500]
    valid = {c["id"] for c in candidates}
    requested_targets = [x for x in _llm_ids(raw.get("target_ids")) if x in valid]
    keep_ids = [x for x in _llm_ids(raw.get("keep_ids")) if x in valid]
    relations = _llm_relation_items(raw.get("relations"), valid)
    effective = operation
    downgraded = False
    rejected = ""
    if operation in {"UPDATE", "DELETE"} and confidence < LLM_MIN_CONF:
        effective = "NOOP"
        downgraded = True
    if operation == "UPDATE" and not requested_targets:
        effective = "NOOP"
        rejected = "UPDATE без действительных target_ids"
    if effective == "NOOP":
        return {**base, "status": "rejected" if (downgraded or rejected) else "done",
                "operation": operation, "effective_operation": "NOOP",
                "confidence": round(confidence, 3), "reason": reason,
                "downgraded": downgraded, "rejected": rejected,
                "target_ids": requested_targets, "keep_ids": keep_ids,
                "relations": relations, "applied": False}
    targets = requested_targets if effective == "UPDATE" else []
    if dry_run:
        return {**base, "status": "done", "operation": operation,
                "effective_operation": effective, "confidence": round(confidence, 3),
                "reason": reason, "target_ids": targets, "keep_ids": keep_ids,
                "relations": relations if effective in {"ADD", "UPDATE"} else [],
                "applied": False, "planned": True}

    con = _conn()
    try:
        with _lock:
            fresh = con.execute("SELECT * FROM facts WHERE id=?", (int(fact_id),)).fetchone()
            if fresh is None or fresh["invalid_at"] or fresh["archived_at"]:
                return {**base, "status": "skipped", "operation": operation,
                        "effective_operation": "NOOP", "confidence": round(confidence, 3),
                        "reason": "факт изменился во время вызова LLM", "applied": False}
            # Кандидаты могли погасить/удалить за время сетевого вызова.
            live = set()
            if valid:
                cm = ",".join("?" * len(valid))
                live = {int(r["id"]) for r in con.execute(
                    f"SELECT id FROM facts WHERE id IN ({cm}) AND invalid_at IS NULL "
                    "AND archived_at=''",
                    tuple(sorted(valid)))}
            targets = [x for x in targets if x in live]
            keep_ids = [x for x in keep_ids if x in live]
            if effective == "UPDATE" and not targets:
                return {**base, "status": "rejected", "operation": operation,
                        "effective_operation": "NOOP", "confidence": round(confidence, 3),
                        "reason": "кандидаты изменились во время вызова LLM",
                        "applied": False}
            applied_relations = []
            if effective == "UPDATE":
                max_rev = 0
                for tid in targets:
                    old = con.execute("SELECT revision_count FROM facts WHERE id=?",
                                      (int(tid),)).fetchone()
                    max_rev = max(max_rev, int(old["revision_count"] or 0) if old else 0)
                    con.execute(
                        "UPDATE facts SET invalid_at=?, superseded_by=? "
                        "WHERE id=? AND invalid_at IS NULL",
                        (_now(), int(fact_id), int(tid)))
                    _link_upsert(con, int(fact_id), int(tid), "supersedes", confidence,
                                 ("LLM: " + reason)[:300], "llm")
                con.execute(
                    "UPDATE facts SET revision_count=CASE WHEN revision_count < ? "
                    "THEN ? ELSE revision_count END WHERE id=?",
                    (max_rev + 1, max_rev + 1, int(fact_id)))
            elif effective == "DELETE":
                keep = keep_ids[0] if keep_ids else None
                con.execute(
                    "UPDATE facts SET invalid_at=?, superseded_by=? "
                    "WHERE id=? AND invalid_at IS NULL",
                    (_now(), keep, int(fact_id)))
                if keep:
                    _link_upsert(con, int(fact_id), keep, "duplicate_of", confidence,
                                 ("LLM: " + reason)[:300], "llm")
            if effective in {"ADD", "UPDATE"}:
                for rel in relations:
                    if rel["target_id"] not in live:
                        continue
                    _link_upsert(con, int(fact_id), int(rel["target_id"]), rel["kind"],
                                 rel["confidence"], rel["note"], "llm")
                    applied_relations.append(rel)
            if effective in {"ADD", "UPDATE", "DELETE"}:
                # Провенанс ставим только новой записи (она остаётся при
                # ADD/UPDATE), и только в пустые поля: категория и версия,
                # приехавшие с /remember, не переписываются.
                if effective in {"ADD", "UPDATE"} and policy:
                    con.execute(
                        "UPDATE facts SET "
                        "category=CASE WHEN category='' THEN ? ELSE category END, "
                        "policy_version=CASE WHEN policy_version=0 THEN ? "
                        "ELSE policy_version END, "
                        "policy_ref=CASE WHEN policy_ref='' THEN ? "
                        "ELSE policy_ref END WHERE id=?",
                        (chosen_category, int(eff.get("version") or 0),
                         str(eff.get("ref") or ""), int(fact_id)))
                _log_consolidation(
                    con, "llm-" + effective.lower(), int(fact_id),
                    (targets[0] if targets else (keep_ids[0] if keep_ids else None)),
                    confidence,
                    ("LLM: " + (
                        f"[policy {base['policy_ref']} v{base['policy_version']}] "
                        if policy else "") + reason)[:500])
            con.commit()
            return {**base, "status": "done", "operation": operation,
                    "effective_operation": effective,
                    "confidence": round(confidence, 3), "reason": reason,
                    "target_ids": targets,
                    "keep_ids": keep_ids if effective == "DELETE" else [],
                    "relations": applied_relations if effective in {"ADD", "UPDATE"} else [],
                    "applied": effective in {"ADD", "UPDATE", "DELETE"}}
    finally:
        con.close()


def _llm_start_job(kind: str, fact_id: int = 0) -> int:
    now = _now()
    con = _conn()
    try:
        with _lock:
            cur = con.execute(
                "INSERT INTO llm_job(kind,fact_id,state,tries,created_at,started_at) "
                "VALUES(?,?,'running',1,?,?) RETURNING id",
                (kind, int(fact_id), now, now))
            jid = int(cur.fetchone()["id"])
            con.commit()
        return jid
    finally:
        con.close()


def _llm_claim_job() -> dict | None:
    now = _now()
    con = _conn()
    try:
        with _lock:
            row = con.execute(
                "SELECT * FROM llm_job WHERE state='new' AND "
                "(next_try_at IS NULL OR next_try_at<=?) "
                "ORDER BY id LIMIT 1", (now,)).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE llm_job SET state='running', tries=tries+1, err='', "
                "started_at=?, next_try_at=NULL WHERE id=? AND state='new'",
                (now, int(row["id"])))
            con.commit()
            job = dict(row)
            job["tries"] = int(job.get("tries") or 0) + 1
            job["state"] = "running"
            return job
    finally:
        con.close()


def _llm_finish_job(job_id: int, result: dict | None = None, error: str = "",
                    retryable: bool = False) -> None:
    now_dt = datetime.now(timezone.utc)
    con = _conn()
    try:
        with _lock:
            row = con.execute("SELECT tries,state FROM llm_job WHERE id=?",
                              (int(job_id),)).fetchone()
            if row is None or row["state"] != "running":
                return
            if error:
                tries = int(row["tries"] or 0)
                if retryable and tries < LLM_MAX_ATTEMPTS:
                    delay = min(300, 5 * (2 ** max(0, tries - 1)))
                    nxt = (now_dt + timedelta(seconds=delay)).isoformat(timespec="seconds")
                    con.execute(
                        "UPDATE llm_job SET state='new', err=?, next_try_at=?, "
                        "finished_at=NULL, result='{}' WHERE id=?",
                        (error[:500], nxt, int(job_id)))
                else:
                    con.execute(
                        "UPDATE llm_job SET state='error', err=?, finished_at=?, "
                        "next_try_at=NULL WHERE id=?",
                        (error[:500], _now(), int(job_id)))
            else:
                con.execute(
                    "UPDATE llm_job SET state='done', err='', finished_at=?, "
                    "next_try_at=NULL, result=? WHERE id=?",
                    (_now(), json.dumps(result or {}, ensure_ascii=False), int(job_id)))
            con.commit()
    finally:
        con.close()


async def _llm_execute_job(job: dict) -> dict:
    if job.get("kind") == "consolidate":
        return await _llm_consolidate_fact(int(job.get("fact_id") or 0), dry_run=False)
    if job.get("kind") == "dream":
        return await _llm_dream_run(dry_run=False)
    raise LLMError("неизвестный вид задания")


def _llm_enqueue_fact(fact_id: int) -> int:
    """Поставить факт в очередь; повторный enqueue того же факта не плодит задания."""
    if not (LLM_ENABLED and LLM_AUTO):
        return 0
    con = _conn()
    try:
        row = con.execute("SELECT id, kind, source, invalid_at, archived_at FROM facts "
                          "WHERE id=?",
                          (int(fact_id),)).fetchone()
        if (row is None or row["invalid_at"] or row["archived_at"]
                or (row["source"] or "") == "memfs"
                or (row["kind"] or "") not in CONSOLIDATE_KINDS):
            return 0
        if con.execute("SELECT 1 FROM llm_job WHERE kind='consolidate' AND fact_id=? LIMIT 1",
                       (int(fact_id),)).fetchone() is not None:
            return 0
        with _lock:
            cur = con.execute(
                "INSERT INTO llm_job(kind,fact_id,state,tries,created_at) "
                "VALUES('consolidate',?,'new',0,?) RETURNING id",
                (int(fact_id), _now()))
            jid = int(cur.fetchone()["id"])
            con.commit()
        return jid
    finally:
        con.close()


def _llm_enqueue_from_result(res: dict) -> int:
    if not res or not res.get("id"):
        return 0
    if res.get("action") not in {"inserted", "updated", "superseded", "semantic-supersede"}:
        return 0
    try:
        return _llm_enqueue_fact(int(res["id"]))
    except Exception as exc:
        _bump("llm_enqueue_failed")
        LOG.warning("llm enqueue failed (%s)", type(exc).__name__)
        return 0


def _llm_dream_pick(con: sqlite3.Connection) -> dict | None:
    """Выбрать следующую тему и батч для Dream (ротация без повторов подряд)."""
    marks = ",".join("?" * len(CONSOLIDATE_KINDS))
    kinds = tuple(sorted(CONSOLIDATE_KINDS))
    topics = []
    for r in con.execute(
            f"SELECT topic, count(*) c FROM facts WHERE invalid_at IS NULL "
            f"AND source<>'memfs' AND archived_at='' AND kind IN ({marks}) "
            f"GROUP BY topic HAVING count(*)>=2 ORDER BY topic",
            kinds):
        topics.append((str(r["topic"] or "general"), int(r["c"])))
    if not topics:
        return None
    cursor = _meta_get(con, "llm_dream_topic_cursor")
    names = [t for t, _ in topics]
    chosen = next((t for t in names if t > cursor), names[0])
    total = dict(topics).get(chosen, 0)
    okey = "llm_dream_offset:" + hashlib.sha1(chosen.encode("utf-8")).hexdigest()[:24]
    try:
        offset = max(0, int(_meta_get(con, okey) or "0"))
    except ValueError:
        offset = 0
    if offset >= total:
        offset = 0
    rows = [dict(r) for r in con.execute(
        f"SELECT id, topic, kind, text, tags, category FROM facts "
        f"WHERE invalid_at IS NULL "
        f"AND source<>'memfs' AND archived_at='' AND kind IN ({marks}) AND topic=? "
        f"ORDER BY id LIMIT ? OFFSET ?",
        (*kinds, chosen, LLM_DREAM_BATCH, offset))]
    if len(rows) < 2:
        # Хвост меньше двух фактов — начинаем тему с начала.
        offset = 0
        rows = [dict(r) for r in con.execute(
            f"SELECT id, topic, kind, text, tags, category FROM facts "
            f"WHERE invalid_at IS NULL "
            f"AND source<>'memfs' AND archived_at='' AND kind IN ({marks}) AND topic=? "
            f"ORDER BY id LIMIT ? OFFSET 0",
            (*kinds, chosen, LLM_DREAM_BATCH))]
    if len(rows) < 2:
        return None
    next_offset = offset + len(rows)
    if next_offset >= total:
        next_offset = 0
    return {"topic": chosen, "facts": rows, "offset": offset,
            "next_offset": next_offset, "offset_key": okey}


def _policy_apply_and_log(items: list[dict], policy: dict,
                          decisions: list[dict]) -> tuple[list[dict], list[dict]]:
    """Применить include/exclude/лимиты/категории к выводам Dream и записать решения."""
    accepted, raw = extract_policy.apply_policy(items, policy)
    for d in raw:
        entry = {"action": "insight_" + str(d.get("action") or ""),
                 "index": int(d.get("index") or 0),
                 "reason": str(d.get("reason") or ""),
                 "category": str(d.get("category") or "")}
        if d.get("note"):
            entry["note"] = d["note"]
        decisions.append(entry)
    return accepted, decisions


async def _llm_dream_run(dry_run: bool = False) -> dict:
    """Один проход Dream: синтез выводов и связей по одной теме.

    Модель не удаляет и не переписывает факты. Она может предложить новые
    выводы (они проходят обычный _remember_one с дедупликацией), связи и
    открытые конфликты. Каждый вывод обязан опираться минимум на два id.
    """
    con = _conn()
    try:
        picked = _llm_dream_pick(con)
    finally:
        con.close()
    if not picked:
        return {"status": "skipped", "reason": "нет темы с двумя живыми фактами",
                "topic": "", "insights": [], "relations": [], "conflicts": [],
                "applied": False}
    eff = _effective_extraction_policy()
    policy = eff.get("policy") if eff.get("applied") else None
    policy_text = extract_policy.policy_prompt_block(eff) if policy else ""
    policy_meta = extract_policy.policy_result_meta(eff) if policy else {
        "policy_version": 0, "policy_ref": ""}
    policy_decisions: list[dict] = []
    facts = picked["facts"]
    if policy:
        kept = []
        for f in facts:
            ok, why = extract_policy.policy_allows_text(
                policy, f.get("text") or "",
                topic=f.get("topic") or "", kind=f.get("kind") or "",
                tags=f.get("tags") or "", category=f.get("category") or "")
            if ok:
                kept.append(f)
            else:
                policy_decisions.append({
                    "action": "fact_excluded", "fact_id": int(f["id"]),
                    "reason": why})
        facts = kept
        if len(facts) < 2:
            return {"status": "skipped",
                    "reason": "политика оставила меньше двух фактов для Dream",
                    "topic": picked["topic"], "insights": [], "relations": [],
                    "conflicts": [], "applied": False,
                    "policy_version": int(policy_meta["policy_version"]),
                    "policy_ref": policy_meta["policy_ref"],
                    "policy_decisions": policy_decisions}
    by_id = {int(f["id"]): f for f in facts}
    valid = set(by_id)
    topic = picked["topic"]
    dream_policy_text = policy_text
    if policy and policy.get("categories"):
        dream_policy_text += (
            '\nВ каждом объекте массива "insights" добавь поле "category" — '
            'одну строку из списка категорий политики; если ни одна не '
            'подходит, оставь пустую строку.')
    payload = [{"id": int(f["id"]), "topic": f["topic"], "kind": f["kind"],
                "text": _shorten(f["text"] or "", 1600)} for f in facts]
    if policy:
        payload = [{**p, "tags": f.get("tags") or "",
                    "category": f.get("category") or ""}
                   for p, f in zip(payload, facts)]
    raw = await _llm_chat().chat_json(
        dream_messages(topic, payload, dream_policy_text), max_tokens=2000)
    raw_insights = raw.get("insights", [])
    raw_relations = raw.get("relations", [])
    raw_conflicts = raw.get("conflicts", [])
    if not isinstance(raw_insights, list) or not isinstance(raw_relations, list) \
            or not isinstance(raw_conflicts, list):
        raise LLMError("Dream: insights/relations/conflicts должны быть списками")
    insights: list[dict] = []
    seen_text: set[str] = set()
    for item in raw_insights[:10]:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text") or "").split())
        kind = str(item.get("kind") or "pattern").strip().lower()
        ev = [x for x in _llm_ids(item.get("evidence_ids")) if x in valid]
        ev = list(dict.fromkeys(ev))
        conf = _llm_conf(item.get("confidence"))
        reason = str(item.get("reason") or "").strip()[:500]
        if kind not in LLM_DREAM_KINDS or len(ev) < 2 or conf < LLM_DREAM_MIN_CONF:
            continue
        if not text or len(text) > 1200:
            continue
        why = _garbage(text, kind)
        if why:
            continue
        norm = _enorm(text)
        if norm in seen_text:
            continue
        seen_text.add(norm)
        insights.append({"text": text, "kind": kind,
                         "tags": " ".join(str(item.get("tags") or "").split())[:200],
                         "category": str(item.get("category") or "").strip().lower()[:64],
                         "confidence": round(conf, 3), "evidence_ids": ev,
                         "reason": reason})
    if policy:
        insights, policy_decisions = _policy_apply_and_log(
            insights, policy, policy_decisions)
    relations: list[dict] = []
    for item in raw_relations[:30]:
        if not isinstance(item, dict):
            continue
        src = _llm_ids([item.get("src_id")], 1)
        dst = _llm_ids([item.get("dst_id")], 1)
        kind = str(item.get("kind") or "").strip().lower()
        conf = _llm_conf(item.get("confidence"))
        if not src or not dst or src[0] == dst[0] or src[0] not in valid \
                or dst[0] not in valid or kind not in LLM_RELATIONS \
                or conf < LLM_RELATION_MIN_CONF:
            continue
        relations.append({"src_id": src[0], "dst_id": dst[0], "kind": kind,
                          "confidence": round(conf, 3),
                          "note": str(item.get("note") or "").strip()[:300]})
    conflicts: list[dict] = []
    for item in raw_conflicts[:20]:
        if not isinstance(item, dict):
            continue
        a = _llm_ids([item.get("a_id")], 1)
        b = _llm_ids([item.get("b_id")], 1)
        conf = _llm_conf(item.get("confidence"))
        if not a or not b or a[0] == b[0] or a[0] not in valid or b[0] not in valid \
                or conf < LLM_DREAM_MIN_CONF:
            continue
        conflicts.append({"a_id": a[0], "b_id": b[0],
                          "confidence": round(conf, 3),
                          "reason": str(item.get("reason") or "").strip()[:400]})
    if dry_run:
        return {"status": "done", "dry_run": True, "topic": topic,
                "candidate_ids": [int(f["id"]) for f in facts],
                "insights": insights, "relations": relations,
                "conflicts": conflicts, "applied": False, "planned": True,
                "policy_version": int(policy_meta["policy_version"]),
                "policy_ref": policy_meta["policy_ref"],
                "policy_decisions": policy_decisions}
    applied_insights: list[dict] = []
    # Сначала связи и конфликты между уже существующими фактами.
    con = _conn()
    try:
        with _lock:
            for rel in relations:
                _link_upsert(con, rel["src_id"], rel["dst_id"], rel["kind"],
                             rel["confidence"], rel["note"], "llm-dream")
            for c in conflicts:
                _link_upsert(con, c["a_id"], c["b_id"], "contradicts",
                             c["confidence"], c["reason"], "llm-dream")
            con.commit()
    finally:
        con.close()
    for ins in insights:
        try:
            res = await _remember_one(
                RememberIn(text=ins["text"],
                           topic=ins.get("topic") or topic, kind=ins["kind"],
                           tags=ins["tags"], source="llm-dream", embed=True,
                           category=ins.get("category") or "",
                           policy_version=int(policy_meta["policy_version"]),
                           policy_ref=policy_meta["policy_ref"]),
                strict=True)
        except Exception as exc:
            LOG.warning("dream insert failed (%s)", type(exc).__name__)
            continue
        iid = res.get("id")
        ins_result = {**ins, "fact_id": iid, "action": res.get("action")}
        applied_insights.append(ins_result)
        if not iid:
            continue
        con = _conn()
        try:
            with _lock:
                for ev in ins["evidence_ids"]:
                    _link_upsert(con, int(iid), int(ev), "derived_from",
                                 ins["confidence"], ins["reason"][:300], "llm-dream")
                _log_consolidation(con, "llm-dream", int(iid), ins["evidence_ids"][0],
                                   ins["confidence"],
                                   ("LLM Dream: " + (
                                       f"[policy {policy_meta['policy_ref']} "
                                       f"v{policy_meta['policy_version']}] "
                                       if policy else "") + ins["reason"])[:500])
                con.commit()
        finally:
            con.close()
    # Сдвигаем курсор только после успешного применения. При ошибке сети
    # задание повторится с тем же батчем.
    con = _conn()
    try:
        with _lock:
            _meta_set(con, "llm_dream_topic_cursor", topic)
            _meta_set(con, picked["offset_key"], picked["next_offset"])
            con.commit()
    finally:
        con.close()
    return {"status": "done", "topic": topic,
            "candidate_ids": [int(f["id"]) for f in facts],
            "insights": applied_insights, "relations": relations,
            "conflicts": conflicts, "applied": True,
            "policy_version": int(policy_meta["policy_version"]),
            "policy_ref": policy_meta["policy_ref"],
            "policy_decisions": policy_decisions}


async def _llm_worker() -> None:
    if not LLM_ENABLED:
        return
    LOG.info("LLM worker up (model=%s)", LLM_MODEL)
    next_dream: dict[str, float] = {}
    while True:
        did_work = False
        for slug in await asyncio.to_thread(_active_tenant_slugs):
            with _worker_tenant(slug):
                job = None
                try:
                    job = await asyncio.to_thread(_llm_claim_job)
                except Exception as exc:
                    LOG.warning("llm claim failed tenant=%s (%s)",
                                slug, type(exc).__name__)
                if job is not None:
                    did_work = True
                    async with _llm_lock:
                        try:
                            res = await _llm_execute_job(job)
                            await asyncio.to_thread(
                                _llm_finish_job, int(job["id"]), res, "", False)
                        except Exception as exc:
                            msg = str(exc) if isinstance(exc, LLMError) else type(exc).__name__
                            LOG.warning("llm job %s failed tenant=%s (%s)",
                                        job.get("id"), slug, msg)
                            await asyncio.to_thread(
                                _llm_finish_job, int(job["id"]), None, msg, True)
                    continue
                due = next_dream.get(slug)
                if due is None:
                    due = time.monotonic() + (
                        min(30, LLM_DREAM_EVERY) if LLM_DREAM_EVERY > 0 else 10**12)
                    next_dream[slug] = due
                if LLM_DREAM_EVERY > 0 and time.monotonic() >= due:
                    next_dream[slug] = time.monotonic() + LLM_DREAM_EVERY
                    con = _conn()
                    try:
                        with _lock:
                            con.execute(
                                "INSERT INTO llm_job(kind,fact_id,state,tries,created_at) "
                                "VALUES('dream',0,'new',0,?)", (_now(),))
                            con.commit()
                    except DB_ERRORS as exc:
                        LOG.warning("dream job enqueue failed tenant=%s: %s",
                                    slug, exc)
                    finally:
                        con.close()
                    did_work = True
        if not did_work:
            await asyncio.sleep(2.0)


def _graph_auto_backfill_enabled() -> bool:
    return os.environ.get(
        "ANAMNESIS_GRAPH_AUTO_BACKFILL", "1"
    ).strip().lower() not in ("0", "false", "no")


async def _graph_backfill_loop() -> None:
    """Достроить граф существующих фактов небольшими порциями в фоне."""
    if not _graph_auto_backfill_enabled():
        return
    await asyncio.sleep(10)
    while True:
        more = False
        for slug in await asyncio.to_thread(_active_tenant_slugs):
            try:
                with _worker_tenant(slug):
                    res = await asyncio.to_thread(
                        _graph_backfill, GRAPH_BACKFILL_BATCH, 5)
                    if res["left"] > 0:
                        LOG.debug("graph backfill tenant=%s left=%s",
                                  slug, res["left"])
                        more = True
            except Exception as exc:
                LOG.warning("graph backfill tenant=%s failed (%s)",
                            slug, type(exc).__name__)
        if more:
            await asyncio.sleep(2)
            continue
        await asyncio.sleep(3600)


# --- понимание кода -----------------------------------------------------------
CODE_SYMBOL_KINDS = {
    "class", "function", "method", "interface", "type", "enum", "struct",
    "trait", "const", "variable", "field", "module", "macro", "property",
    "symbol",
}
CODE_EDGE_KINDS = {"imports", "calls", "inherits", "implements", "references"}
CODE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _code_norm_path(path: str) -> str:
    raw = str(path or "").replace("\\", "/").strip()
    if not raw or "\x00" in raw or len(raw) > 1024:
        return ""
    if re.match(r"^[A-Za-z]:", raw) or raw.startswith("/"):
        return ""
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return ""
    return "/".join(parts)


def _code_repo_id(con, name: str, create: bool = False, now: str = "") -> int:
    row = con.execute("SELECT id FROM code_repo WHERE name=?", (name,)).fetchone()
    if row:
        if create:
            con.execute("UPDATE code_repo SET updated_at=? WHERE id=?",
                        (now or _now(), row["id"]))
        return int(row["id"])
    if not create:
        raise KeyError(name)
    now = now or _now()
    con.execute(
        "INSERT INTO code_repo(name, description, created_at, updated_at) "
        "VALUES(?, '', ?, ?)", (name, now, now),
    )
    row = con.execute("SELECT id FROM code_repo WHERE name=?", (name,)).fetchone()
    return int(row["id"])


def _code_symbol_dict(row) -> dict:
    d = dict(row)
    if "is_exported" in d:
        d["is_exported"] = bool(d["is_exported"])
    return d


def _code_symbol_select() -> str:
    return (
        "SELECT s.id, s.repo_id, s.file_id, s.parent_id, s.name, "
        "s.qualified_name, s.kind, s.start_line, s.end_line, s.signature, "
        "s.docstring, s.tokens, s.is_exported, f.path, f.language, f.content "
        "FROM code_symbol s JOIN code_file f ON f.id=s.file_id "
    )


def _code_snippet(text: str, start: int, end: int,
                  max_lines: int = 80, max_chars: int = 5000) -> tuple[str, bool]:
    lines = str(text or "").splitlines()
    lo = max(1, int(start or 1))
    hi = max(lo, min(len(lines), int(end or lo)))
    part = lines[lo - 1:hi]
    truncated = False
    if len(part) > max_lines:
        part = part[:max_lines]
        truncated = True
    out = "\n".join(part)
    if len(out) > max_chars:
        out = out[:max_chars]
        truncated = True
    return out, truncated


def _code_resolve_edges(con, repo_id: int) -> int:
    rows = con.execute(
        "SELECT id, file_id, name, qualified_name, is_exported "
        "FROM code_symbol WHERE repo_id=? ORDER BY is_exported DESC, id",
        (repo_id,),
    ).fetchall()
    by_q: dict[str, list[int]] = {}
    by_n: dict[str, list[int]] = {}
    file_of: dict[int, int] = {}
    for r in rows:
        sid, fid = int(r["id"]), int(r["file_id"])
        file_of[sid] = fid
        by_q.setdefault(str(r["qualified_name"]), []).append(sid)
        by_n.setdefault(str(r["name"]), []).append(sid)
    edges = con.execute(
        "SELECT id, src_file_id, dst_name FROM code_edge "
        "WHERE repo_id=? AND dst_symbol_id=0 "
        "AND kind IN ('calls','inherits','implements','references') "
        "ORDER BY id LIMIT 20000",
        (repo_id,),
    ).fetchall()
    resolved = 0
    for e in edges:
        dst = str(e["dst_name"] or "").strip()
        if not dst:
            continue
        # self.foo / cls.foo / obj.foo: сначала точное имя, затем хвост.
        tail = dst.rsplit(".", 1)[-1].lstrip("(").strip()
        ids = by_q.get(dst) or by_n.get(dst)
        if not ids and tail:
            ids = by_q.get(tail) or by_n.get(tail)
        if not ids:
            continue
        same_file = [sid for sid in ids if file_of.get(sid) == int(e["src_file_id"])]
        dst_id = same_file[0] if same_file else ids[0]
        con.execute("UPDATE code_edge SET dst_symbol_id=? WHERE id=?",
                    (dst_id, e["id"]))
        resolved += 1
    return resolved


def _code_index_payload(repo: str, files: list[dict], prune: bool = False,
                        force: bool = False) -> dict:
    now = _now()
    con = _conn()
    try:
        repo_id = _code_repo_id(con, repo, create=True, now=now)
        indexed = unchanged = failed_parse = 0
        symbols_added = edges_added = 0
        skipped: list[dict] = []
        errors: list[dict] = []
        seen: set[str] = set()
        for item in files:
            raw_path = str(item.get("path", ""))
            path = _code_norm_path(raw_path)
            if not path:
                errors.append({"path": raw_path[:300], "error": "invalid path"})
                continue
            seen.add(path)
            if is_secret_path(path) or any(is_ignored_dir(p) for p in path.split("/")):
                skipped.append({"path": path, "reason": "ignored or secret path"})
                continue
            text = str(item.get("text", ""))
            size = len(text.encode("utf-8", "replace"))
            if size > CODE_MAX_FILE_BYTES:
                skipped.append({"path": path, "reason": "too large"})
                continue
            lang = detect_language(path)
            digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            old = con.execute(
                "SELECT id, content_hash FROM code_file WHERE repo_id=? AND path=?",
                (repo_id, path),
            ).fetchone()
            old_id = int(old["id"]) if old else 0
            if old and old["content_hash"] == digest and not force:
                unchanged += 1
                continue
            parsed = parse_file(path, text, lang)
            perr = str(parsed.get("parse_error") or "")
            if old_id:
                con.execute(
                    "UPDATE code_edge SET dst_symbol_id=0 WHERE repo_id=? "
                    "AND dst_symbol_id IN (SELECT id FROM code_symbol WHERE file_id=?)",
                    (repo_id, old_id),
                )
                con.execute("DELETE FROM code_edge WHERE repo_id=? AND src_file_id=?",
                            (repo_id, old_id))
                con.execute("DELETE FROM code_symbol WHERE file_id=?", (old_id,))
                con.execute(
                    "UPDATE code_file SET language=?, content=?, content_hash=?, "
                    "size_bytes=?, line_count=?, parse_error=?, parser=?, indexed_at=? "
                    "WHERE id=?",
                    (lang, text, digest, size, int(parsed.get("line_count") or 1),
                     perr, str(parsed.get("parser") or "builtin"), now, old_id),
                )
                file_id = old_id
            else:
                con.execute(
                    "INSERT INTO code_file(repo_id, path, language, content, "
                    "content_hash, size_bytes, line_count, parse_error, parser, indexed_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (repo_id, path, lang, text, digest, size,
                     int(parsed.get("line_count") or 1), perr,
                     str(parsed.get("parser") or "builtin"), now),
                )
                file_id = int(con.execute(
                    "SELECT id FROM code_file WHERE repo_id=? AND path=?",
                    (repo_id, path),
                ).fetchone()["id"])
            local_map: dict[str, int] = {}
            sym_count = 0
            for idx, sym in enumerate(parsed.get("symbols") or []):
                name = str(sym.get("name") or "").strip()[:300]
                if not name:
                    continue
                lk = str(sym.get("local_key") or f"sym:{idx}")
                kind = str(sym.get("kind") or "symbol")
                if kind not in CODE_SYMBOL_KINDS:
                    kind = "symbol"
                qname = str(sym.get("qualified_name") or name)[:1000]
                sig = str(sym.get("signature") or "")[:500]
                doc = str(sym.get("docstring") or "")[:2000]
                toks = str(sym.get("tokens") or "")
                if not toks:
                    toks = " ".join(identifier_tokens(
                        " ".join((name, qname, doc, sig))))[:2000]
                try:
                    start_line = max(1, int(sym.get("start_line") or 1))
                    end_line = max(start_line, int(sym.get("end_line") or start_line))
                except Exception as exc:
                    LOG.debug("code symbol line range fallback: %s", exc)
                    start_line = end_line = 1
                con.execute(
                    "INSERT INTO code_symbol(repo_id, file_id, parent_id, name, "
                    "qualified_name, kind, start_line, end_line, signature, docstring, "
                    "tokens, is_exported, created_at, updated_at) "
                    "VALUES(?,?,NULL,?,?,?,?,?,?,?,?,?,?,?)",
                    (repo_id, file_id, name, qname, kind, start_line, end_line,
                     sig, doc, toks[:8000], 1 if sym.get("is_exported", True) else 0,
                     now, now),
                )
                sid = int(con.execute(
                    "SELECT id FROM code_symbol WHERE file_id=? ORDER BY id DESC LIMIT 1",
                    (file_id,),
                ).fetchone()["id"])
                local_map[lk] = sid
                sym_count += 1
            for sym in parsed.get("symbols") or []:
                pk = str(sym.get("parent_key") or "")
                lk = str(sym.get("local_key") or "")
                if pk and lk in local_map and pk in local_map:
                    con.execute("UPDATE code_symbol SET parent_id=? WHERE id=?",
                                (local_map[pk], local_map[lk]))
            edge_count = 0
            for edge in parsed.get("edges") or []:
                dst_name = str(edge.get("dst_name") or "").strip()[:500]
                if not dst_name:
                    continue
                kind = str(edge.get("kind") or "references")
                if kind not in CODE_EDGE_KINDS:
                    kind = "references"
                src_key = str(edge.get("src_key") or "")
                src_sid = local_map.get(src_key, 0)
                try:
                    line = max(0, int(edge.get("line") or 0))
                    conf = max(0.0, min(1.0, float(edge.get("confidence", 0.8))))
                except Exception as exc:
                    LOG.debug("code edge line/confidence fallback: %s", exc)
                    line, conf = 0, 0.8
                con.execute(
                    "INSERT INTO code_edge(repo_id, src_file_id, src_symbol_id, "
                    "dst_name, dst_symbol_id, kind, line, confidence) "
                    "VALUES(?,?,?,?,0,?,?,?) ON CONFLICT DO NOTHING",
                    (repo_id, file_id, src_sid, dst_name, kind, line, conf),
                )
                edge_count += 1
            if perr:
                failed_parse += 1
                errors.append({"path": path, "error": perr[:300], "indexed": True})
            symbols_added += sym_count
            edges_added += edge_count
            indexed += 1
        removed = 0
        if prune:
            existing = con.execute(
                "SELECT id, path FROM code_file WHERE repo_id=?", (repo_id,),
            ).fetchall()
            for row in existing:
                if row["path"] in seen:
                    continue
                fid = int(row["id"])
                con.execute(
                    "UPDATE code_edge SET dst_symbol_id=0 WHERE repo_id=? "
                    "AND dst_symbol_id IN (SELECT id FROM code_symbol WHERE file_id=?)",
                    (repo_id, fid),
                )
                con.execute("DELETE FROM code_edge WHERE repo_id=? AND src_file_id=?",
                            (repo_id, fid))
                con.execute("DELETE FROM code_symbol WHERE file_id=?", (fid,))
                con.execute("DELETE FROM code_file WHERE id=?", (fid,))
                removed += 1
        con.execute(
            "UPDATE code_edge SET dst_symbol_id=0 WHERE repo_id=? AND dst_symbol_id<>0 "
            "AND dst_symbol_id NOT IN (SELECT id FROM code_symbol WHERE repo_id=?)",
            (repo_id, repo_id),
        )
        resolved = _code_resolve_edges(con, repo_id)
        con.commit()
        totals = {
            "files": int(con.execute(
                "SELECT count(*) c FROM code_file WHERE repo_id=?", (repo_id,)).fetchone()["c"]),
            "symbols": int(con.execute(
                "SELECT count(*) c FROM code_symbol WHERE repo_id=?", (repo_id,)).fetchone()["c"]),
            "edges": int(con.execute(
                "SELECT count(*) c FROM code_edge WHERE repo_id=?", (repo_id,)).fetchone()["c"]),
        }
        return {
            "ok": True, "repo": repo, "indexed": indexed, "unchanged": unchanged,
            "removed": removed, "symbols": symbols_added, "edges": edges_added,
            "resolved_edges": resolved, "skipped": skipped, "errors": errors,
            "totals": totals,
        }
    finally:
        con.close()


@app.get("/health")
async def health():
    con = _conn()
    try:
        facts = con.execute("SELECT COUNT(*) c FROM facts").fetchone()["c"]
        archived = con.execute(
            "SELECT COUNT(*) c FROM facts WHERE archived_at<>''").fetchone()["c"]
        pinned = con.execute(
            "SELECT COUNT(*) c FROM facts WHERE pinned=1 AND archived_at=''").fetchone()["c"]
        # Протухшее и просроченное ревью — два разных счётчика: первое уже не
        # выдаётся, второе ещё выдаётся, но просит внимания. Смешивать их нельзя,
        # иначе «память гниёт» не отличить от «память работает».
        now_iso = _now()
        expired = con.execute(
            "SELECT COUNT(*) c FROM facts "
            "WHERE expires_at IS NOT NULL AND expires_at<>'' AND expires_at <= ? "
            "AND archived_at=''",
            (now_iso,),
        ).fetchone()["c"]
        due_review = con.execute(
            "SELECT COUNT(*) c FROM facts WHERE review_after IS NOT NULL AND review_after<>'' "
            "AND review_after <= ? AND invalid_at IS NULL AND archived_at=''",
            (now_iso,),
        ).fetchone()["c"]
        with_ttl = con.execute(
            "SELECT COUNT(*) c FROM facts WHERE expires_at IS NOT NULL AND expires_at<>'' "
            "AND archived_at=''"
        ).fetchone()["c"]
        # Сущности: сколько строк и сколько фактов ещё не индексировано.
        # entities_pending > 0 после деплоя — норма до первого бэкфилла.
        try:
            ent_rows = con.execute("SELECT COUNT(*) c FROM fact_entity").fetchone()["c"]
            entities_pending = con.execute(
                "SELECT COUNT(*) c FROM facts WHERE ent_at IS NULL "
                "AND archived_at=''").fetchone()["c"]
        except DB_ERRORS:
            ent_rows = entities_pending = None
        # Состояние входа для диагностики: только факт наличия способов, без
        # имён аккаунтов, провайдерских секретов и путей.
        auth_info = {
            "ui_enabled": auth.ui_enabled(),
            "local": bool(con.execute(
                "SELECT 1 FROM platform_account WHERE password_hash<>'' LIMIT 1"
            ).fetchone()) and auth.argon2_available(),
            "oidc": False, "oidc_provider": "", "break_glass": bool(TOKEN),
        }
        try:
            settings = auth.oidc_settings()
            if settings is not None:
                auth_info["oidc"] = True
                auth_info["oidc_provider"] = settings.provider
        except auth.AuthError:
            auth_info["oidc"] = False
            auth_info["oidc_error"] = "invalid_configuration"
    finally:
        con.close()
    vec_stats = _vec_stats()
    vec_rows = vec_stats["rows"]
    vec_orphans = vec_stats["orphans"]
    return {
        "ok": True,
        "facts": facts,
        "active": int(facts) - int(archived),
        "archived": archived,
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
        "ui_enabled": auth_info["ui_enabled"],
        "decay_enabled": DECAY_ENABLED,
        "auth": auth_info,
    }


@app.get("/stats", dependencies=[Depends(require_token)])
def stats(topics: int | None = Query(None)):
    """Счётчики и темы для MCP-фасада и внешних интеграций.

    PostgreSQL — единственный источник этих данных. ``topics<=0`` означает все
    темы.
    """
    con = _conn()
    try:
        total = int(con.execute("SELECT count(*) c FROM facts").fetchone()["c"])
        archived = int(con.execute(
            "SELECT count(*) c FROM facts WHERE archived_at<>''").fetchone()["c"])
        pinned = int(con.execute(
            "SELECT count(*) c FROM facts WHERE pinned=1 AND archived_at=''").fetchone()["c"])
        rows = con.execute(
            "SELECT topic, count(*) c FROM facts WHERE archived_at='' GROUP BY topic "
            "ORDER BY count(*) DESC").fetchall()
        archived_rows = con.execute(
            "SELECT topic, count(*) c FROM facts WHERE archived_at<>'' GROUP BY topic"
        ).fetchall()
    finally:
        con.close()
    limit = 40 if topics is None else int(topics)
    shown = rows if limit <= 0 else rows[:limit]
    return {
        "ok": True,
        "facts": total,
        "active": total - archived,
        "archived": archived,
        "pinned": pinned,
        "topics": [[row["topic"], int(row["c"])] for row in shown],
        "topics_archived": [[row["topic"], int(row["c"])] for row in archived_rows],
        "topics_total": len(rows),
        "topics_shown": len(shown),
    }


@app.post("/remember", dependencies=[Depends(require_token)])
async def remember(item: RememberIn):
    res = await _remember_one(item)
    _llm_enqueue_from_result(res)
    return {"ok": True, **res}


@app.post("/remember_bulk", dependencies=[Depends(require_token)])
async def remember_bulk(body: BulkIn):
    out = []
    for item in body.items:
        res = await _remember_one(item)
        _llm_enqueue_from_result(res)
        out.append(res)
    return {"ok": True, "count": len(out), "items": out}


# --- приём в очередь (/ingest) --------------------------------------------------
# Хук агента не должен ждать эмбеддинг: /ingest только пишет пачку в очередь и
# отвечает за миллисекунды, а тяжёлое (эмбеддинг, поиск дублей) тянет воркер
# внутри того же процесса. Очередь переживает рестарт: незавершённые задачи
# возвращаются в 'new' в _migrate(), порядок — по prio (важное раньше).

PAYLOAD_KEYS = ("text", "topic", "kind", "tags", "source", "pinned", "priority",
                "embed", "source_path", "source_line", "episode_id", "source_hash",
                "occurred_at", "agent_id", "metadata",
                "category", "policy_version", "policy_ref")


class IngestItem(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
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
    occurred_at: str | None = None
    agent_id: str = Field("", max_length=64)
    metadata: dict | None = None
    category: str = Field("", max_length=64)
    policy_version: int = Field(0, ge=0, le=1_000_000)
    policy_ref: str = Field("", max_length=128)

    @field_validator("category", mode="before")
    @classmethod
    def _check_category(cls, value):
        return extract_policy.normalize_category_name(value)

    @field_validator("policy_ref", mode="before")
    @classmethod
    def _check_policy_ref(cls, value):
        return extract_policy.valid_policy_ref(value)

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _check_occurred_at(cls, value):
        try:
            return _normalize_event_time(value, "occurred_at")
        except EventTimeError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("agent_id", mode="before")
    @classmethod
    def _check_agent_id(cls, value):
        try:
            return _agent_id_norm(value) or ""
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("metadata", mode="before")
    @classmethod
    def _check_metadata(cls, value):
        try:
            return _validate_metadata(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class IngestIn(BaseModel):
    items: list[IngestItem] = Field(max_length=MAX_BATCH_ITEMS)


Q_CLAIM_BATCH = int(os.environ.get("ANAMNESIS_Q_BATCH", "16"))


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
                # а копия payload в очереди только раздувает базу.
                con.execute("DELETE FROM ingest_queue WHERE id=?", (qid,))
            else:
                con.execute("UPDATE ingest_queue SET state=?, err=?, finished_at=? WHERE id=?",
                            (state, err, _now(), qid))
            con.commit()
    except Exception as exc:
        LOG.warning("queue mark failed (%s)", exc)
    finally:
        con.close()


QUEUE_PRUNE_EVERY = float(os.environ.get("ANAMNESIS_QUEUE_PRUNE_EVERY", "600"))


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
    LOG.info("ingest worker up")
    pruned_at: dict[str, float] = {}
    signaled = False
    while True:
        did_work = False
        # Первый _claim должен произойти сразу при старте воркера, как в
        # исходной версии: иначе на медленном раннере фоновый воркер может
        # впервые проверить очередь уже после того, как тест вставил строку
        # и сам собирается вызвать _claim. Списки тенантов/claim — короткие
        # синхронные SQLite/PG-вызовы (так было и до тенантов).
        for slug in _active_tenant_slugs():
            with _worker_tenant(slug):
                try:
                    batch = _claim(Q_CLAIM_BATCH)
                except Exception as exc:
                    LOG.warning("queue claim failed tenant=%s (%s)", slug, exc)
                    if not signaled:
                        _signal_workers_ready()
                        signaled = True
                    continue
                if not signaled:
                    # Старт HTTP не должен обгонять первый опрос очереди:
                    # иначе тест, вставивший строку сразу после TestClient,
                    # рискует потерять её фоновому воркеру.
                    _signal_workers_ready()
                    signaled = True
                if not batch:
                    last = pruned_at.get(slug)
                    if last is None:
                        # Как и в исходном воркере: первый проход — не раньше
                        # QUEUE_PRUNE_EVERY после старта, не на первом idle-
                        # такте (иначе фоновый prune гоняется с тестами).
                        pruned_at[slug] = time.monotonic()
                    elif QUEUE_PRUNE_EVERY > 0 and (
                            time.monotonic() - last >= QUEUE_PRUNE_EVERY):
                        pruned_at[slug] = time.monotonic()
                        try:
                            n = _queue_prune_pass()
                            if n:
                                LOG.info("queue pruned %s stale rows tenant=%s",
                                         n, slug)
                        except Exception as exc:
                            LOG.warning("queue prune failed tenant=%s (%s)",
                                        slug, exc)
                    continue
                did_work = True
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
                        LOG.warning("batch embed failed tenant=%s (%s), по одной",
                                    slug, exc)
                for pos, (qid, item) in enumerate(batch):
                    try:
                        args = {k: item[k] for k in PAYLOAD_KEYS if k in item}
                        res = await _remember_one(
                            RememberIn(**args),
                            strict=item.get("kind") not in TRACE_KINDS and item.get("kind") != "chat",
                            sha=item.get("sha") or "",
                            embed=bool(item.get("embed", True)),
                            pre_vec=vecs[pos],
                        )
                        _llm_enqueue_from_result(res)
                        _queue_mark(qid, "done")
                    except Exception as exc:
                        LOG.error("ingest failed tenant=%s (%s)", slug, exc)
                        _queue_mark(qid, "error" if _tries(qid) >= 3 else "new",
                                    f"{type(exc).__name__}: {exc}"[:400])
        if not did_work:
            try:
                # API /ingest будит воркер сразу; таймаут — только для строк,
                # вставленных в БД в обход API. Большой запас не даёт
                # фоновому воркеру перехватить такую строку у прямых
                # вызывающих _claim (это проверяют тесты очереди).
                await asyncio.wait_for(_wake.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                LOG.debug("queue worker idle wait timed out")
            _wake.clear()


@app.post("/ingest", dependencies=[Depends(require_token)])
async def ingest(body: IngestIn):
    """Принять пачку и поставить в очередь. Тело — только запись в SQLite."""
    ts = _now()
    rows = []
    for it in body.items:
        text = " ".join(it.text.split())
        if not text:
            continue
        unmasked = text
        text = redact_secrets(text)
        item_sha = it.sha
        if text != unmasked:
            item_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            LOG.info("secret material redacted from queued ingest item")
        prio = it.priority if it.priority is not None else _priority_for(it.kind, False)
        prio = max(PRIORITY_MIN, min(PRIORITY_MAX, int(prio)))
        rows.append((json.dumps(
            {"text": text, "topic": it.topic, "kind": it.kind, "tags": it.tags,
             "source": it.source, "sha": item_sha, "priority": prio,
             "embed": bool(it.embed), "source_path": it.source_path,
             "source_line": it.source_line, "episode_id": it.episode_id,
             "source_hash": it.source_hash, "occurred_at": it.occurred_at,
             "agent_id": it.agent_id or None, "metadata": it.metadata},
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
            "SELECT kind, COUNT(*) c FROM facts WHERE archived_at='' "
            "GROUP BY kind ORDER BY c DESC")}
        kinds_archived = {r["kind"]: r["c"] for r in con.execute(
            "SELECT kind, COUNT(*) c FROM facts WHERE archived_at<>'' "
            "GROUP BY kind ORDER BY c DESC")}
        bad = con.execute(
            "SELECT id, err FROM ingest_queue WHERE state='error' ORDER BY id DESC LIMIT 5"
        ).fetchall()
    finally:
        con.close()
    return {"ok": True, "queue": queue, "depth": depth, "facts_by_kind": kinds,
            "archived_by_kind": kinds_archived,
            "last_errors": [dict(r) for r in bad]}


@app.post("/reindex", dependencies=[Depends(require_token)])
async def reindex(limit: int = Query(100000, ge=1, le=1000000),
                  force: bool = Query(False)):
    """Досчитать векторы. `force=true` — полный пересчёт с нуля.

    После смены модели эмбеддера старые векторы несовместимы с новыми, поэтому
    инкрементальный режим запрещён: иначе в `fact_vec` окажутся два пространства
    и выдача станет мусорной. `force` стирает векторы и считает заново, заодно
    обновляя записанную модель. Архивные факты в индекс не попадают: их не
    ищут каналы выдачи и не сравнивает дедупликация. После POST /restore
    запись снова активна, и её вектор досчитает обычный POST /reindex.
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
                except DB_ERRORS as exc:
                    LOG.debug("reindex: fact_vec delete skipped: %s", exc)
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
               f"AND kind NOT IN ({trace_marks}) AND archived_at='' "
               "ORDER BY id LIMIT ?" if missing_only
               else "SELECT * FROM facts WHERE archived_at='' ORDER BY id LIMIT ?")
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
               include_expired: bool = False, now: str = "",
               include_archived: bool = False) -> bool:
    """Действует ли факт: сейчас, на дату as_of, или вообще когда-либо."""
    # Архив — отдельное от валидности состояние: запись могла быть верной,
    # но пользователь убрал её из рабочей памяти. include_superseded/as_of
    # историю открывают, а архив — только явный include_archived.
    if not include_archived:
        try:
            arch = fact["archived_at"]
        except (IndexError, KeyError):
            arch = ""
        if arch:
            return False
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
                 max_df: int = ENT_MAX_DF,
                 arch_f: str = "", filt_f: str = "",
                 filt_params: tuple = ()) -> tuple[dict[int, float], int]:
    """Сущности запроса → {fact_id: суммарный вес}; возвращает (хиты, ключей).

    Это третий канал рядом с FTS и вектором. Нужен ровно для того, что FTS
    ломает: unicode61 делит «PSU-450» по дефису, и запрос «PSU450» его не находит,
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
        f"WHERE fe.entity IN ({ph}) AND fe.weight > 0" + skip_f + valid_f + exp_f + arch_f +
        filt_f +
        " GROUP BY fe.fact_id ORDER BY w DESC, max(f.updated_at) DESC LIMIT ?",
        (*keys, *vpar, *epar, *filt_params, limit * 3),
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
    graph_w: float = GRAPH_W,
    graph_hops: int = GRAPH_HOPS,
    traces: bool = False,
    as_of: str = "",
    include_superseded: bool = False,
    include_expired: bool = False,
    include_archived: bool = False,
    track_hits: bool = False,
    min_score: float | None = None,
    layered: bool = LAYER_MODE_DEFAULT,
    chat_max_chars: int = CHAT_MAX_CHARS,
    reference_date: str = "",
    time_basis: str = "created",
    occurred_from: str = "",
    occurred_to: str = "",
    agent_id: str = "",
    episode_id: str = "",
    kind: str = "",
    tags=None,
    category: str = "",
    source: str = "",
    created_from: str = "",
    created_to: str = "",
    metadata_pairs=(),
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
    # Временная основа выдачи. created — прежнее поведение (valid_from /
    # created_at); occurred — время события с fallback на created_at только
    # для записей без даты события. reference_date — опорная дата для
    # свежести/temporal-буста; она не фильтрует выдачу и не заменяет as_of.
    time_basis = str(time_basis or "created").strip().lower() or "created"
    if time_basis not in ("created", "occurred"):
        raise HTTPException(
            status_code=422, detail="time_basis: ожидается created или occurred")
    try:
        ref_dt = (_parse_event_time(reference_date, "reference_date")
                  or datetime.now(timezone.utc))
    except EventTimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    # Общие whitelisted-фильтры (область, kind, tags, source, даты, metadata).
    # Разбор и проверка — один раз здесь; SQL-условия одинаковы на SQLite и PG.
    flt = _parse_fact_filters(
        agent_id=agent_id, episode_id=episode_id, kind=kind, tags=tags,
        category=category,
        source=source, created_from=created_from, created_to=created_to,
        occurred_from=occurred_from, occurred_to=occurred_to,
        metadata_pairs=metadata_pairs)
    from_dt, to_dt = flt["occurred_from"], flt["occurred_to"]
    to_exclusive = bool(flt["occurred_to_exclusive"])
    # Для ответа: нормализованные границы (дата окончания — как её понял фильтр).
    occurred_from_norm = from_dt.isoformat() if from_dt is not None else ""
    if to_dt is None:
        occurred_to_norm = ""
    elif to_exclusive:
        occurred_to_norm = (to_dt - timedelta(days=1)).isoformat()
    else:
        occurred_to_norm = to_dt.isoformat()

    merged: dict[int, list] = {}
    # Явный kind в whitelisted-фильтре сильнее умолчания «скрывать следы»:
    # иначе kind=reasoning без traces=true всегда давал бы пустоту.
    show_traces = bool(traces or TRACES_IN_RECALL or flt.get("kind"))
    skip_f = "" if show_traces else " AND f.kind NOT IN ('reasoning','tool','trace')"
    skip_b = "" if show_traces else " AND kind NOT IN ('reasoning','tool','trace')"
    # SQL-условия фильтров: с алиасом f. для JOIN-запросов и без него для
    # bare FROM facts. Параметры идут сразу после параметров видимости.
    filt_f, filt_f_params = _filter_sql(flt, "f.")
    filt_b, filt_b_params = _filter_sql(flt, "")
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
    # Архив скрыт по умолчанию во всех каналах. Флаг include_archived снимает
    # только эту проверку: погашенные и протухшие архивные записи по-прежнему
    # требуют include_superseded/include_expired.
    arch_f = "" if include_archived else " AND f.archived_at=''"
    arch_b = "" if include_archived else " AND archived_at=''"
    # Протухшее не отдаётся по умолчанию. TTL — обещание «через N дней этого
    # не будет в контексте»; если фильтра нет, TTL превращается в декорацию.
    # Пустая строка трактуется как «бессрочно»: COALESCE в INSERT её не пишет,
    # но унаследованные данные могли прийти откуда угодно.
    now = _now()
    # as_of — дата наблюдения для всей видимости: и окон valid_from/invalid_at,
    # и срока expires_at. Без as_of это обычное «сейчас». Раньше TTL всегда
    # сравнивался с now, поэтому истёкшее сегодня решение исчезало из среза
    # на прошлую дату, хотя тогда оно ещё действовало.
    effective_now = as_of or now
    if include_expired:
        exp_f = exp_b = ""
        epar_f: tuple = ()
        epar_b: tuple = ()
    else:
        exp_f = " AND (f.expires_at IS NULL OR f.expires_at='' OR f.expires_at > ?)"
        exp_b = " AND (expires_at IS NULL OR expires_at='' OR expires_at > ?)"
        epar_f = epar_b = (effective_now,)
    fts_hits = vec_hits = rare_hits = 0
    ent_map: dict[int, float] = {}
    # P1 поиска: причина, по которой векторный канал не участвовал в этой
    # выдаче. До блока вектора здесь «ок»; ниже он заменяется конкретным кодом.
    vector_reason = ("empty_query" if not q.strip()
                     else ("vec_w_zero" if vec_w <= 0 else "ok"))
    vector_error = ""
    vector_used = False
    con = _conn()
    try:
        match = _fts_match(q, con)
        if match:
            fts_pool = _decay_pool(limit, max(limit * 3, POOL_MIN))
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
                except DB_ERRORS as exc:
                    LOG.debug("PostgreSQL FTS rank plan unavailable, "
                              "falling back to plain ts_rank: %s", exc)
                if rank_sql:
                    cur = con.execute(
                        f"SELECT f.*, ({rank_sql}) AS score "
                        "FROM fact_search fs JOIN facts f ON f.id=fs.fact_id "
                        "WHERE fs.document @@ to_tsquery('simple', ?)" + skip_f + valid_f + exp_f +
                        arch_f + filt_f +
                        " ORDER BY score DESC, f.id LIMIT ?",
                        (*rank_params, match, *vpar_f, *epar_f,
                         *filt_f_params, cand_limit),
                    )
                else:
                    cur = con.execute(
                        "SELECT f.*, ts_rank_cd(fs.document, to_tsquery('simple', ?)) AS score "
                        "FROM fact_search fs JOIN facts f ON f.id=fs.fact_id "
                        "WHERE fs.document @@ to_tsquery('simple', ?)" + skip_f + valid_f + exp_f +
                        arch_f + filt_f +
                        " ORDER BY score DESC, f.id LIMIT ?",
                        (match, match, *vpar_f, *epar_f, *filt_f_params,
                         cand_limit),
                    )
            else:
                cur = con.execute(
                    "SELECT f.*, bm25(facts_fts) AS score FROM facts_fts "
                    "JOIN facts f ON f.id=facts_fts.rowid "
                    "WHERE facts_fts MATCH ?" + skip_f + valid_f + exp_f + arch_f +
                    filt_f +
                    " ORDER BY score LIMIT ?",
                    (match, *vpar_f, *epar_f, *filt_f_params,
                     fts_pool),
                )
            if BACKEND == "postgres" and PG_BM25_RERANK:
                # Переранжируем только уже отобранный пул: BM25 непрерывен и
                # снимает произвольный выбор среди десятков равных ts_rank_cd.
                rows = list(cur)
                try:
                    cur = _pg_bm25_rerank(
                        con, q, rows,
                        # После SQL-нормализации blend полезен и в гибриде:
                        # он подмешивает старый IDF-скор к BM25, не меняя
                        # состав кандидатов и вес FTS-канала в RRF.
                        blend=PG_BM25_BLEND if vec_w <= 0 else PG_BM25_HYBRID_BLEND,
                    )[:fts_pool]
                except Exception as exc:
                    cur = rows
                    LOG.warning("bm25 rerank fallback (%s: %s)",
                                type(exc).__name__, exc)
            for rank, r in enumerate(cur):
                merged[r["id"]] = [dict(r), fts_w / (RRF_K + rank)]
        else:
            # Пустой запрос — это «дай базовый контекст», а не «последнее».
            # Раньше здесь стоял ORDER BY updated_at DESC, и свежие записи
            # класса code забирали слишком большую долю выдачи. Правила и
            # решения полезнее в начале сессии, чем случайный свежий кусок
            # кода, поэтому порядок — по приоритету и частоте обращений, а
            # однотипность ограничена кэпом на kind.
            pool = _decay_pool(limit, max(limit * 3, POOL_MIN))
            cap = max(1, math.ceil(pool * EMPTY_KIND_CAP))
            cur = con.execute(
                "SELECT * FROM facts WHERE 1=1" + skip_b + valid_b + exp_b + arch_b +
                filt_b +
                " ORDER BY pinned DESC, priority DESC, hits DESC, updated_at DESC LIMIT ?",
                (*vpar_b, *epar_b, *filt_b_params, max(pool * 8, 400)),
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
                merged[r["id"]] = [dict(r), fts_w / (RRF_K + rank)]
        fts_hits = len(merged)
    finally:
        con.close()

    if q.strip() and rare_w > 0:
        # Канал редких термов: слово из двух-тридцати записей — точный указатель,
        # который bm25 размывает в общем OR (см. _rare_terms).
        rare_pool = _decay_pool(limit, max(limit * 2, POOL_MIN))
        con = _conn()
        try:
            rare = _rare_terms(q, con, rare_df)
            if rare:
                if BACKEND == "postgres":
                    rmatch = pg_tsquery(rare, prefix=False, con=con)
                    cur = con.execute(
                        "SELECT f.*, ts_rank_cd(fs.document, to_tsquery('simple', ?)) AS score "
                        "FROM fact_search fs JOIN facts f ON f.id=fs.fact_id "
                        "WHERE fs.document @@ to_tsquery('simple', ?)" + skip_f + valid_f + exp_f +
                        arch_f + filt_f +
                        " ORDER BY score DESC, f.id LIMIT ?",
                        (rmatch, rmatch, *vpar_f, *epar_f, *filt_f_params,
                         rare_pool),
                    )
                    if PG_BM25_RERANK:
                        # SQLite и здесь сортирует bm25(): у редких термов
                        # запрос точный (без префиксных форм).
                        rows = list(cur)
                        try:
                            cur = _pg_bm25_rerank(
                                con, " ".join(rare), rows, prefix_forms=False,
                                blend=PG_BM25_BLEND if vec_w <= 0 else PG_BM25_HYBRID_BLEND,
                            )
                        except Exception as exc:
                            cur = rows
                            LOG.warning("rare bm25 rerank fallback (%s: %s)",
                                        type(exc).__name__, exc)
                else:
                    rmatch = " OR ".join(f'"{t}"' for t in rare)
                    cur = con.execute(
                        "SELECT f.* FROM facts_fts JOIN facts f ON f.id=facts_fts.rowid "
                        "WHERE facts_fts MATCH ?" + skip_f + valid_f + exp_f + arch_f +
                        filt_f +
                        " ORDER BY bm25(facts_fts) LIMIT ?",
                        (rmatch, *vpar_f, *epar_f, *filt_f_params,
                         rare_pool),
                    )
                for rank, r in enumerate(cur):
                    add = rare_w / (RRF_K + rank)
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
        # вытесняют лексические хиты, а эмбеддинг запроса всё равно считается.
        vec = await _embed(q)
        if vec is None:
            vector_reason = ("embed_not_configured" if not EMBED_URL
                             else "embed_failed")
        elif not _vec_ready:
            vector_reason = "index_unavailable"
            vector_error = redact_secrets(_vec_error or "")[:300]
        else:
            hits: list = []
            con = None
            try:
                con = _conn()
                # При активных фильтрах добираем больше соседей: часть
                # отсеется проверкой видимости/фильтром после KNN.
                knn_n = _decay_pool(
                    limit,
                    max(limit * 2, POOL_MIN) * (
                        2 if _filters_active(flt) else 1))
                if BACKEND == "postgres":
                    pg_apply_hnsw_search(con)
                    vec_op = pg_vector_operator()
                    if filt_f:
                        # Фильтр области/метаданных — до LIMIT: иначе чужие
                        # ближайшие соседи вытеснили бы всю выборку.
                        cur = con.execute(
                            f"SELECT fv.fact_id, (fv.embedding {vec_op} ?::vector) "
                            "AS distance FROM fact_vec fv "
                            "JOIN facts f ON f.id=fv.fact_id "
                            "WHERE 1=1" + filt_f +
                            " ORDER BY distance LIMIT ?",
                            (pg_vec_literal(vec), *filt_f_params, knn_n),
                        )
                    else:
                        cur = con.execute(
                            f"SELECT fact_id, (embedding {vec_op} ?::vector) AS distance "
                            "FROM fact_vec ORDER BY distance LIMIT ?",
                            (pg_vec_literal(vec), knn_n),
                        )
                else:
                    vec_blob = struct.pack(f"{len(vec)}f", *vec)
                    if filt_b:
                        cur = con.execute(
                            "SELECT fact_id, distance FROM fact_vec "
                            "WHERE embedding MATCH ? AND k = ? AND fact_id IN "
                            "(SELECT id FROM facts WHERE 1=1" + filt_b + ") "
                            "ORDER BY distance",
                            (vec_blob, knn_n, *filt_b_params),
                        )
                    else:
                        cur = con.execute(
                            "SELECT fact_id, distance FROM fact_vec "
                            "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                            (vec_blob, knn_n),
                        )
                hits = [(int(r["fact_id"]), 1.0 - float(r["distance"])) for r in cur]
                vector_used = True
                vector_reason = "ok"
            except Exception as exc:
                vector_reason = "search_failed"
                vector_error = redact_secrets(
                    f"{type(exc).__name__}: {exc}")[:300]
                LOG.warning("vector search failed (%s)", exc)
            finally:
                if con is not None:
                    con.close()
            vec_hits = len(hits)
            for rank, (fid, _score) in enumerate(hits):
                if fid in merged:
                    merged[fid][1] += vec_w / (RRF_K + rank)
                else:
                    con = _conn()
                    try:
                        fr = con.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
                        if fr and (show_traces or fr["kind"] not in TRACE_KINDS) \
                                and _valid_now(fr, as_of, include_superseded,
                                               include_expired, effective_now,
                                               include_archived) \
                                and _fact_passes_filters(fr, flt):
                            merged[fid] = [dict(fr), vec_w / (RRF_K + rank)]
                    finally:
                        con.close()

    # Третий канал: сущности запроса (коды моделей, адреса, пути, порты).
    # Вливается тем же RRF, поэтому порядок не переворачивает — только
    # добавляет факт, который лексика и вектор не нашли («PSU450» ↔ «PSU-450»).
    if q.strip() and ent_w > 0:
        con = _conn()
        try:
            ent_map, _ent_keys = _ent_channel(con, q, limit, skip_f, valid_f, exp_f,
                                              vpar_f, epar_f, arch_f=arch_f,
                                              filt_f=filt_f,
                                              filt_params=tuple(filt_f_params))
            for rank, (fid, _w) in enumerate(ent_map.items()):
                if fid in merged:
                    merged[fid][1] += ent_w / (RRF_K + rank)
                else:
                    fr = con.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
                    if fr:
                        merged[fid] = [dict(fr), ent_w / (RRF_K + rank)]
        finally:
            con.close()

    # Четвёртый канал: граф знаний. Он не заменяет лексику/векторы, а
    # добавляет факты, достижимые по типизированным связям и общим сущностям.
    # Графовый вес — такой же вклад RRF, поэтому один сигнал не переворачивает
    # выдачу; при graph_w=0 канал полностью выключен (старое поведение).
    graph_meta: dict[int, int] = {}
    graph_hits = 0
    if q.strip() and graph_w > 0:
        con = _conn()
        try:
            base_ids = {int(fid) for fid in merged}
            for rank, (fid, _w, _hop) in enumerate(
                    _graph_channel(con, q, base_ids, limit=max(limit * 2, 8),
                                   hops=max(1, int(graph_hops)))):
                if fid in merged:
                    merged[fid][1] += graph_w / (RRF_K + rank)
                    graph_meta.setdefault(fid, _hop)
                else:
                    fr = con.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
                    if fr and (show_traces or fr["kind"] not in TRACE_KINDS) \
                            and _valid_now(fr, as_of, include_superseded,
                                           include_expired, effective_now,
                                           include_archived) \
                            and _fact_passes_filters(fr, flt):
                        merged[fid] = [dict(fr), graph_w / (RRF_K + rank)]
                        graph_meta[fid] = _hop
                graph_hits += 1
        finally:
            con.close()

    # Финальный фильтр по всем whitelisted-условиям (область, kind, tags,
    # source, created/occurred-диапазоны, metadata). Каналы уже сужены в SQL,
    # но проверка после слияния гарантирует, что ни один канал (особенно граф
    # и пост-загрузка вектора) не протащит запись мимо фильтра. Диапазон дат
    # события — по ЯВНОМУ occurred_at: записи без неё в диапазон не попадают.
    # time_basis=occurred меняет только основу свежести/возраста, не фильтр.
    if _filters_active(flt):
        merged = {fid: pair for fid, pair in merged.items()
                  if _fact_passes_filters(pair[0], flt)}

    max_rrf = max((rrf for _, rrf in merged.values()), default=0.0)

    def _age(fact) -> float:
        return _age_days(fact, time_basis, ref_dt)

    def _temp(fact) -> float:
        return _temporal_ts(fact, time_basis, ref_dt)

    use_decay = bool(DECAY_ENABLED)

    def _decay_mult(fact) -> float:
        return _usage_decay_multiplier(fact, ref_dt) if use_decay else 1.0

    def _score_plain(pair):
        return _final_score(pair, recency_w=recency_w, days=recency_days,
                            chat_w=chat_w, temporal_w=temporal_w,
                            max_rrf=max_rrf, prio_w=prio_w,
                            time_basis=time_basis, ref_dt=ref_dt)

    def _feedback_mult(fact) -> float:
        return _feedback_multiplier(fact)

    def _score(pair):
        # Затухание — уже после весов и порогов релевантности, но до финального
        # order/limit: множитель не отбрасывает запись, только меняет порядок.
        score = _score_plain(pair)
        if use_decay:
            score *= _decay_mult(pair[0])
        # Явная полезность — отдельный множитель 0.5…1.5; при нулях он 1.0,
        # поэтому поведение по умолчанию не меняется. score_no_decay остаётся
        # релевантностью до decay и feedback: по нему работает min_score.
        return score * _feedback_mult(pair[0])

    ordered = sorted(merged.values(), key=lambda x: -_score(x))

    if rerank and q.strip() and len(ordered) > 1:
        head = ordered[:max(2, rerank_n)]
        scores = await _rerank_scores(q, [f["text"] or "" for f, _ in head])
        if scores:
            order = sorted(range(len(head)), key=lambda i: -scores[i])
            ordered = [head[i] for i in order] + ordered[len(head):]
    candidates_total = len(ordered)
    dropped_score = 0
    if min_score is not None:
        # Та же семантика, что у /recall_hook: порог по score_no_decay и
        # точные хиты сущностей (ent: 1) его не боятся. Фильтр идёт до слоёв,
        # чтобы limit мог добраться до следующих подходящих кандидатов.
        min_floor = float(min_score)
        kept = []
        for pair in ordered:
            if (int(pair[0]["id"]) in ent_map
                    or _score_plain(pair) >= min_floor):
                kept.append(pair)
            else:
                dropped_score += 1
        ordered = kept
    # --- слои: роль записи в ответе, а не возрастная корзина -------------------
    # Бюджет 800 делится 270/330/140/60. Смысл в том, что cluster `chat` — это
    # 25 % базы, и без кэпа он вытесняет правила и рабочую память просто потому,
    # что его больше. Невыбранный остаток течёт вниз: у кого нет кандидатов, тот
    # отдаёт свой кэп следующему.
    fresh_days = float(recency_days)

    def _classify(fact) -> str:
        exp = fact.get("expires_at") or ""
        if include_expired and exp and exp <= effective_now:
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
            except Exception as exc:
                LOG.debug("не разобраны окна валидности для слоя: %s", exc)
                pass
        if bool(fact["pinned"]) or str(fact["kind"]) in ("constraint", "decision"):
            return "L0"
        # Граница L1/L2 — тот же recency_days, что и у свежести: два разных
        # определения «свежего» в одном ответе — это баг, который никто не заметит.
        if _age(fact) <= fresh_days or int(fact.get("hits") or 0) > 0:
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
    # потратил он сам, иначе L1 недополучал ровно столько, сколько съел L0.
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
        # тексты до 180–220 символов и выбрасывал хвосты, где лежит ответ.
        chars = max_chars if not layered else min(max_chars, LAYER_CHARS[layer])
        if fact["kind"] == "chat" and chat_max_chars > chars:
            # Длинные чанки чата хранят ответ в середине/хвосте — даём им
            # отдельный лимит вместо короткой обрезки.
            chars = chat_max_chars
        text = _shorten(fact["text"], chars)
        line = f"[{topic}/{fact['kind']}] {text}"
        if layered:
            # LLM-потребитель context читает строки, а не JSON: без маркера он
            # не отличает правило L0 от архива L2 и не знает возраста.
            line += f"  \u27e8{layer}\u00b7{int(_age(fact))}d\u27e9"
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
                # score уже с затуханием (если оно включено); score_no_decay —
                # тот же score до множителя, чтобы это не было «магией».
                "score_no_decay": round(_score_plain((fact, rrf)), 5),
                "decay_multiplier": round(_decay_mult(fact), 4),
                "feedback_multiplier": round(_feedback_mult(fact), 4),
                # Состояние обращения на момент скоринга (до инкремента ниже).
                "use_count": int(fact.get("use_count") or 0),
                "last_used_at": _iso_out(fact.get("last_used_at")),
                "useful_count": int(fact.get("useful_count") or 0),
                "wrong_count": int(fact.get("wrong_count") or 0),
                # RRF до веса приоритета: иначе не отличить «поднялось по
                # релевантности» от «поднялось приоритетом».
                "base_score": round(rrf, 5),
                "layer": layer,
                "age_days": round(_age(fact), 1),
                # Окна жизни в выдаче. valid_from/invalid_at закрывают вопрос
                # «когда это было правдой», expires_at — «до когда», а
                # duplicate_count показывает, сколько раз одно и то же
                # утверждение приезжало повторно (для будущего heat/decay).
                "valid_from": fact.get("valid_from") or "",
                "invalid_at": fact.get("invalid_at") or "",
                "expires_at": fact.get("expires_at") or "",
                "review_after": fact.get("review_after") or "",
                "verified_at": fact.get("verified_at") or "",
                # Время события (NULL → ""). created_at остаётся в БД и
                # означает время появления записи в памяти, не события.
                "occurred_at": fact.get("occurred_at") or "",
                # Непусто только при include_archived=true: обычная выдача
                # архив не показывает.
                "archived_at": fact.get("archived_at") or "",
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
                # Область и metadata: отсутствие — None (episode_id исторически
                # отдаётся пустой строкой).
                "agent_id": fact.get("agent_id") or None,
                "metadata": _metadata_db_out(fact.get("metadata")),
                # ent=1 — факт пришёл (или подтвердился) каналом сущностей:
                # точное совпадение идентификатора. Хуку это нужно, чтобы
                # пропустить такой хит мимо порога min_score.
                "ent": 1 if fact["id"] in ent_map else 0,
                # graph_hops — кратчайшее расстояние в графе, 0 если факт
                # найден только основными каналами.
                "graph_hops": int(graph_meta.get(int(fact["id"]), 0)),
                # ts — сила свежести по бакетам: 1.00 новая, 0.05 самая старая.
                # Видно в выдаче, поэтому проверяется тестом без знания состава
                # пула кандидатов.
                "temporal": round(_temp(fact), 2),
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
        # совпадение.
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
        # hits — совместимый счётчик выдач; use_count и last_used_at — сигнал
        # этапа 6 для затухания по обращениям. Один executemany = одна
        # транзакция на всю выдачу, без отдельного commit на каждую запись.
        # track_hits=false (замеры, recall_hook) не трогает ни одно из полей.
        try:
            hcon = _conn()
            used_at = _now()
            hcon.executemany(
                "UPDATE facts SET hits=hits+1, use_count=use_count+1, "
                "last_used_at=? WHERE id=?",
                [(used_at, i["id"]) for i in items])
            hcon.commit()
            hcon.close()
        except DB_ERRORS as exc:
            LOG.warning("hits не обновились (%s)", exc)

    return {
        "query": q,
        "context": "\n".join(lines),
        "items": items,
        "tokens_est": used,
        "budget": budget,
        "min_score": min_score,
        "dropped": {"dup": dropped_dup, "topic": dropped_topic,
                    "layer": dropped_layer, "budget": dropped_budget,
                    "score": dropped_score, "cands": candidates_total},
        "temporal_w": temporal_w,
        "vectors": bool(EMBED_URL and _vec_ready),
        "vector_reason": vector_reason,
        "vector_error": vector_error,
        "vector_used": vector_used,
        "as_of": as_of or "",
        # Опорная дата свежести и выбранная основа времени. reference_date —
        # не снимок знаний (as_of), а «сегодня» для возраста/temporal-буста.
        "reference_date": ref_dt.isoformat(),
        "time_basis": time_basis,
        # Фактический режим затухания: enabled — флаг процесса, applied —
        # использовался ли шаг в этой выдаче. affected_items не считает
        # защищённые (pinned/constraint/decision) записи и множитель 1.0.
        "decay": {
            "enabled": use_decay,
            "applied": bool(use_decay and items),
            "affected_items": sum(1 for it in items
                                  if it["decay_multiplier"] != 1.0),
            "min_multiplier": DECAY_MIN_MULTIPLIER,
            "max_multiplier": DECAY_MAX_MULTIPLIER,
            "tau_days": DECAY_TAU_DAYS,
            "freq_cap": DECAY_FREQ_CAP,
            "pool_min": DECAY_POOL_MIN,
            "protected_kinds": list(DECAY_PROTECTED_KINDS),
            "protected_pinned": True,
        },
        "feedback": {
            "weight": FEEDBACK_WEIGHT,
            "min_multiplier": FEEDBACK_MIN_MULTIPLIER,
            "max_multiplier": FEEDBACK_MAX_MULTIPLIER,
        },
        "occurred_from": occurred_from_norm,
        "occurred_to": occurred_to_norm,
        # Честный промах: пустой запрос — это «дай свежее», непустой без
        # попаданий ни в одном канале — «не найдено», а не «вот что попало».
        "matched": (not q.strip()) or bool(fts_hits or vec_hits or ent_map or rare_hits),
        "reason": ("empty_query" if not q.strip()
                   else ("ok" if (fts_hits or vec_hits or ent_map or rare_hits)
                         else "no_channel_hit")),
        "channels": {"fts": fts_hits, "vector": vec_hits, "entity": len(ent_map),
                     "rare": rare_hits, "graph": graph_hits},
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
    request: Request,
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
    graph_w: float = Query(GRAPH_W, ge=0.0, le=3.0),
    graph_hops: int = Query(GRAPH_HOPS, ge=1, le=4),
    traces: bool = Query(False),
    as_of: str = Query("", max_length=40),
    # Опорная дата свежести/temporal (не as_of): YYYY-MM-DD или ISO со
    # смещением; пусто — текущий UTC. time_basis=created сохраняет прежнее
    # ранжирование, occurred считает время по occurred_at (fallback created_at).
    reference_date: str = Query("", max_length=40),
    time_basis: str = Query("created", pattern="^(created|occurred)$"),
    occurred_from: str = Query("", max_length=40),
    occurred_to: str = Query("", max_length=40),
    # Whitelisted-фильтры областей памяти. metadata.<key>=<value> читаются из
    # сырых query-параметров (request.query_params) и проверяются отдельно.
    agent_id: str = Query("", max_length=64),
    episode_id: str = Query("", max_length=128),
    kind: str = Query("", max_length=128),
    tags: list[str] | None = Query(None),
    category: str = Query("", max_length=64),
    source: str = Query("", max_length=200),
    created_from: str = Query("", max_length=40),
    created_to: str = Query("", max_length=40),
    include_superseded: bool = Query(False),
    include_expired: bool = Query(False),
    include_archived: bool = Query(False),
    track_hits: bool = Query(False),
    min_score: float | None = Query(None, ge=0.0, le=1.0),
    chat_max_chars: int = Query(CHAT_MAX_CHARS, ge=0, le=4000),
):
    metadata_pairs = _metadata_pairs_from_query(request.query_params.multi_items())
    return await _recall_run(q=q, limit=limit, budget=budget, max_chars=max_chars,
                             per_topic=per_topic, dedup=dedup, fts_w=fts_w, vec_w=vec_w,
                             ent_w=ent_w,
                             temporal_w=temporal_w, layered=layers,
                             recency_w=recency_w, recency_days=recency_days,
                             rerank=rerank, rerank_n=rerank_n, chat_w=chat_w,
                             prio_w=prio_w, rare_w=rare_w, rare_df=rare_df,
                             graph_w=graph_w, graph_hops=graph_hops,
                             traces=traces, as_of=as_of,
                             reference_date=reference_date, time_basis=time_basis,
                             occurred_from=occurred_from, occurred_to=occurred_to,
                             agent_id=agent_id, episode_id=episode_id, kind=kind,
                             tags=tags, category=category, source=source,
                             created_from=created_from, created_to=created_to,
                             metadata_pairs=metadata_pairs,
                             include_superseded=include_superseded,
                             include_expired=include_expired,
                             include_archived=include_archived,
                             chat_max_chars=chat_max_chars,
                             track_hits=track_hits, min_score=min_score)


class FeedbackIn(BaseModel):
    id: int = Field(..., ge=1)
    verdict: str = Field(..., pattern="^(useful|wrong)$")


@app.post("/feedback", dependencies=[Depends(require_token)])
async def feedback(body: FeedbackIn):
    """Явная полезность факта: useful поднимает, wrong опускает в /recall.

    Счётчики useful_count/wrong_count принадлежат конкретной записи (версии),
    не теме и не store. Повторный вызов добавляет ещё одну оценку; оценки не
    трогают hits/use_count/last_used_at и не пишутся в историю версий.
    Множитель ранжирования — 0.5…1.5, без оценок он равен 1.0.
    """
    column = "useful_count" if body.verdict == "useful" else "wrong_count"
    con = _conn()
    try:
        with _lock:
            cur = con.execute(
                f"UPDATE facts SET {column}={column}+1 WHERE id=?", (body.id,))
            if cur.rowcount != 1:
                con.rollback()
                raise HTTPException(status_code=404,
                                    detail=f"fact {body.id} not found")
            row = con.execute(
                "SELECT useful_count, wrong_count FROM facts WHERE id=?",
                (body.id,)).fetchone()
            con.commit()
    finally:
        con.close()
    fact = dict(row) if row is not None else {}
    return {
        "ok": True,
        "id": body.id,
        "verdict": body.verdict,
        "useful_count": int(fact.get("useful_count") or 0),
        "wrong_count": int(fact.get("wrong_count") or 0),
        "feedback_multiplier": round(_feedback_multiplier(fact), 4),
    }


@app.get("/memories", dependencies=[Depends(require_token)])
async def memories(
    request: Request,
    limit: int = Query(20, ge=1, le=200),
    cursor: str = Query("", max_length=512),
    agent_id: str = Query("", max_length=64),
    episode_id: str = Query("", max_length=128),
    kind: str = Query("", max_length=128),
    tags: list[str] | None = Query(None),
    category: str = Query("", max_length=64),
    source: str = Query("", max_length=200),
    created_from: str = Query("", max_length=40),
    created_to: str = Query("", max_length=40),
    occurred_from: str = Query("", max_length=40),
    occurred_to: str = Query("", max_length=40),
    include_superseded: bool = Query(False),
    include_expired: bool = Query(False),
    include_archived: bool = Query(False),
    as_of: str = Query("", max_length=40),
):
    """Read-only список фактов с фильтрами и keyset-пагинацией.

    Порядок — id по убыванию (новые сначала), стабильный на SQLite и
    PostgreSQL. Курсор — непрозрачная строка из ответа (`next_cursor`);
    передайте её в `cursor`, чтобы получить следующий лист. Пустой
    `next_cursor` значит «дальше ничего нет». Те же whitelisted-фильтры, что у
    /recall: agent_id, episode_id, kind, tags, source, created_from/to,
    occurred_from/to и metadata.<key>=<value>. По умолчанию скрыты погашенные,
    протухшие и архивные записи; следовые kind не прячутся (это обзор памяти).
    Требуется право чтения (reader/editor/admin); область не заменяет
    изоляцию tenant/profile/team.
    """
    flt = _parse_fact_filters(
        agent_id=agent_id, episode_id=episode_id, kind=kind, tags=tags,
        category=category,
        source=source, created_from=created_from, created_to=created_to,
        occurred_from=occurred_from, occurred_to=occurred_to,
        metadata_pairs=_metadata_pairs_from_query(request.query_params.multi_items()))
    as_of = (as_of or "").strip()
    if include_superseded:
        valid_sql, vpar = "", []
    elif as_of:
        valid_sql = " AND valid_from <= ? AND (invalid_at IS NULL OR invalid_at > ?)"
        vpar = [as_of, as_of]
    else:
        valid_sql, vpar = " AND invalid_at IS NULL", []
    arch_sql = "" if include_archived else " AND archived_at=''"
    effective_now = as_of or _now()
    if include_expired:
        exp_sql, epar = "", []
    else:
        exp_sql = " AND (expires_at IS NULL OR expires_at='' OR expires_at > ?)"
        epar = [effective_now]
    filt, filt_params = _filter_sql(flt, "")
    where = "1=1" + valid_sql + exp_sql + arch_sql + filt
    params: list = [*vpar, *epar, *filt_params]
    if cursor:
        obj = _decode_cursor(cursor)
        cur_id = obj.get("id")
        if not isinstance(cur_id, int) or isinstance(cur_id, bool) or cur_id <= 0:
            raise HTTPException(status_code=400, detail="invalid cursor")
        where += " AND id < ?"
        params.append(cur_id)
    con = _conn()
    try:
        rows = con.execute(
            f"SELECT * FROM facts WHERE {where} ORDER BY id DESC LIMIT ?",
            (*params, limit + 1)).fetchall()
    finally:
        con.close()
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_memory_item(r) for r in rows]
    next_cursor = (
        _encode_cursor({"v": 1, "id": int(rows[-1]["id"])})
        if has_more and rows else "")
    return {"ok": True, "count": len(items), "items": items,
            "next_cursor": next_cursor}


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
    поэтому четыре. Коды моделей (GPU100, V100, PSU450, B85) и латинские термины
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
    min_score: float = Field(HOOK_MIN_SCORE, ge=0.0, le=1.0)
    max_chars: int = Field(900, ge=100, le=4000)
    stem_boost: float = Field(0.02, ge=0.0, le=0.5)
    traces: bool = Field(False)


@app.post("/recall_hook", dependencies=[Depends(require_token)])
async def recall_hook(body: HookIn):
    """Блок памяти, готовый к вставке в промпт: recall + фильтр по основам слов.

    Вызывается shell-хуком агента (pre_llm_call). anamnesis на любой запрос
    отдаёт хоть что-то, а RRF-скоры лежат в узкой полосе, поэтому решает не
    score, а пересечение основ слов запроса с текстом факта; score только
    поднимает в списке и отсекает совсем низ rank. Порог по умолчанию
    считается от RRF_K (0.0405 при RRF_K=18; прежние 0.015 были для 60).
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
        # Сущностный хит — точное совпадение идентификатора (PSU450 ↔ PSU-450),
        # ему не нужны ни пересечение основ, ни порог score: слова «блок
        # питания» в запросе могут быть, а в тексте стоять в другом падеже.
        ent_hit = int(it.get("ent") or 0)
        # Порог релевантности проверяется по score до затухания: decay не должен
        # выбрасывать запись из хука, только понижать её в сортировке.
        relevance = it.get("score_no_decay", it["score"])
        if (overlap == 0 and not ent_hit) or (
                not ent_hit and relevance < body.min_score):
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
        # ответ.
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
    LOG.debug(
        "recall_hook n=%s qlen=%s topics=%s", len(lines), len(q),
        ",".join(sorted({i["topic"] for _, _, i in scored[: len(lines)]})))
    return {
        "context": "Память anamnesis (найдено по запросу, может быть нерелевантно):\n"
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
            "SELECT id, episode_id, source_path, source_line, topic FROM facts "
            "WHERE id=? AND archived_at=''",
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
            f"AND archived_at='' "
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
    include_archived: bool = False,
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
    if not include_archived:
        conds.append("archived_at=''")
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
                for tbl in ("fact_vec", "fact_keys", "fact_entity", "fact_hash",
                            "fact_meta"):
                    try:
                        con.execute(f"DELETE FROM {tbl} WHERE fact_id=?", (fid,))
                    except Exception as exc:
                        _log_best_effort(f"delete {tbl} fact_id={fid}", exc)
                try:
                    con.execute("DELETE FROM fact_link WHERE src_id=? OR dst_id=?",
                                (fid, fid))
                except Exception as exc:
                    _log_best_effort(f"delete links fact_id={fid}", exc)
            try:
                _graph_purge(con, ids)
            except Exception as exc:
                _log_best_effort("graph purge", exc)
            _cleanup_profile_timeline(con)
            con.commit()
    finally:
        con.close()
    return deleted


@app.get("/source", dependencies=[Depends(require_token)])
async def source(
    path: str = Query(..., min_length=3, max_length=512),
    limit: int = Query(200, ge=1, le=2000),
    max_chars: int = Query(250, ge=60, le=8000),
    include_archived: bool = Query(False),
):
    """Все живые чанки одного файла по порядку строк.

    Нужно, когда в памяти нашли кусок, а читать надо источник: склеенные чанки
    идут по `source_line`, так что текст восстанавливается как в файле, без
    поиска и без весов. Пустой ответ — честный `reason: not_indexed`.
    """
    con = _conn()
    try:
        arch_cond = "" if include_archived else "AND archived_at='' "
        rows = con.execute(
            "SELECT id, text, topic, kind, source_line, created_at, occurred_at "
            "FROM facts "
            "WHERE source_path=? AND invalid_at IS NULL "
            "AND (expires_at IS NULL OR expires_at='' OR expires_at>?) " + arch_cond +
            "ORDER BY source_line, id LIMIT ?",
            (path, _now(), limit),
        ).fetchall()
        total = con.execute(
            "SELECT count(*) FROM facts WHERE source_path=? AND invalid_at IS NULL "
            + arch_cond,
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
                      "created_at": r["created_at"] or "",
                      "occurred_at": r["occurred_at"] or ""})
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
    if path.startswith("memfs://"):
        raise HTTPException(400, {"code": "memfs_owned",
                                  "message": "memfs source is owned by markdown"})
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
            "SELECT id, source_line, hits, use_count, last_used_at, "
            "useful_count, wrong_count, pinned FROM facts "
            "WHERE source_path=? AND invalid_at IS NULL AND archived_at=''", (path,))]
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
            LOG.warning("source_version remember failed (%s)", exc)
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
                        "use_count=CASE WHEN ? > use_count THEN ? ELSE use_count END, "
                        "useful_count=CASE WHEN ? > useful_count THEN ? ELSE useful_count END, "
                        "wrong_count=CASE WHEN ? > wrong_count THEN ? ELSE wrong_count END, "
                        "last_used_at=CASE WHEN ?<>'' AND (?>last_used_at OR last_used_at='') "
                        "THEN ? ELSE last_used_at END, "
                        "source_hash=CASE WHEN ?<>'' THEN ? ELSE source_hash END "
                        "WHERE id=?",
                        (int(prev["pinned"] or 0), int(prev["pinned"] or 0),
                         int(prev["hits"] or 0), int(prev["hits"] or 0),
                         int(prev.get("use_count") or 0), int(prev.get("use_count") or 0),
                         int(prev.get("useful_count") or 0), int(prev.get("useful_count") or 0),
                         int(prev.get("wrong_count") or 0), int(prev.get("wrong_count") or 0),
                         str(prev.get("last_used_at") or ""),
                         str(prev.get("last_used_at") or ""),
                         str(prev.get("last_used_at") or ""),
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
                row = con.execute(
                    "SELECT kind, invalid_at, source, archived_at FROM facts WHERE id=?",
                    (int(fid),)).fetchone()
                if not row:
                    continue
                if (row["source"] or "") == "memfs":
                    raise HTTPException(409, {"code": "memfs_owned",
                                              "message": "memfs fact is owned by markdown"})
                if (row["archived_at"] or ""):
                    raise HTTPException(409, {"code": "archived",
                                              "message": "fact is archived; POST /restore first"})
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
            "WHERE source_path=? AND invalid_at IS NULL AND archived_at=''",
            (path,)).fetchall()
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


# --- история версий факта -----------------------------------------------------

_FACT_HISTORY_COLUMNS = (
    "id, topic, kind, text, tags, source, pinned, priority, created_at, "
    "updated_at, occurred_at, hits, valid_from, invalid_at, superseded_by, expires_at, "
    "review_after, verified_at, duplicate_count, revision_count, ent_at, "
    "source_path, source_line, episode_id, source_hash, archived_at, "
    "use_count, last_used_at, useful_count, wrong_count, category, "
    "policy_version, policy_ref"
)


def _fact_history_state(row: dict) -> str:
    """Состояние версии: архив важнее погашения, не путать с отсутствием замены."""
    if row.get("archived_at"):
        return "archived"
    if row.get("invalid_at"):
        return "superseded" if row.get("superseded_by") else "inactive"
    if row.get("superseded_by"):
        return "superseded"
    return "active"


def _fact_history_row(con, fact_id: int) -> dict | None:
    row = con.execute(
        f"SELECT {_FACT_HISTORY_COLUMNS} FROM facts WHERE id=?",
        (int(fact_id),)).fetchone()
    return dict(row) if row is not None else None


def _fact_history_lineage(con, fact_id: int):
    """Вся связная линия версий факта.

    Рёбра берутся из указателя ``facts.superseded_by`` (старая → новая) и
    действующих связей ``fact_link(kind='supersedes')`` (src заменяет dst,
    то есть ребро dst → src). Второй источник сохраняет линию после
    повторного ``/remember`` старого текста: при реактивации указатель
    сбрасывается, а явная связь остаётся. Обход идёт в обе стороны, поэтому
    запрос по любой версии возвращает всю компоненту. Это граф, а не
    обязательно цепочка: одна новая запись может заменить несколько старых
    (например, после LLM-консолидации); ветви сохраняются в
    ``parents``/``children``.
    """
    start = _fact_history_row(con, int(fact_id))
    if start is None:
        return None
    nodes = {int(start["id"]): start}
    link_edges: set[tuple[int, int]] = set()
    frontier = {int(start["id"])}
    while frontier:
        ids = sorted(frontier)
        candidates: set[int] = set()
        for rid in ids:
            target = nodes[rid].get("superseded_by")
            if target is not None:
                candidates.add(int(target))
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for row in con.execute(
                    f"SELECT id FROM facts WHERE superseded_by IN ({marks})",
                    tuple(chunk)):
                candidates.add(int(row["id"]))
            for row in con.execute(
                    "SELECT dst_id, src_id FROM fact_link WHERE kind='supersedes' "
                    f"AND invalid_at IS NULL AND dst_id IN ({marks})",
                    tuple(chunk)):
                pair = (int(row["src_id"]), int(row["dst_id"]))
                link_edges.add(pair)
                candidates.update(pair)
            for row in con.execute(
                    "SELECT dst_id, src_id FROM fact_link WHERE kind='supersedes' "
                    f"AND invalid_at IS NULL AND src_id IN ({marks})",
                    tuple(chunk)):
                pair = (int(row["src_id"]), int(row["dst_id"]))
                link_edges.add(pair)
                candidates.update(pair)
        new_ids = sorted(candidates - set(nodes))
        next_frontier: set[int] = set()
        for i in range(0, len(new_ids), 400):
            chunk = new_ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for row in con.execute(
                    f"SELECT {_FACT_HISTORY_COLUMNS} FROM facts "
                    f"WHERE id IN ({marks})", tuple(chunk)):
                rowd = dict(row)
                rid = int(rowd["id"])
                if rid not in nodes:
                    nodes[rid] = rowd
                    next_frontier.add(rid)
        frontier = next_frontier

    parents = {rid: [] for rid in nodes}
    children = {rid: [] for rid in nodes}
    edges: set[tuple[int, int]] = set()
    for rid, row in nodes.items():
        target = row.get("superseded_by")
        if target is None:
            continue
        target = int(target)
        if target in nodes and target != rid:
            edges.add((rid, target))
    for src, dst in link_edges:
        if src in nodes and dst in nodes and src != dst:
            edges.add((dst, src))
    for parent, child in edges:
        children[parent].append(child)
        parents[child].append(parent)
    return nodes, parents, children


def _fact_history_order(nodes: dict, parents: dict, children: dict) -> list[int]:
    """Топологический порядок от старых версий к новым; детерминированный."""
    def key(rid: int):
        return (str(nodes[rid].get("created_at") or ""), int(rid))

    indeg = {rid: len(parents[rid]) for rid in nodes}
    heap = [(key(rid), rid) for rid in nodes if indeg[rid] == 0]
    heapq.heapify(heap)
    order: list[int] = []
    while heap:
        _, rid = heapq.heappop(heap)
        order.append(rid)
        for cid in children[rid]:
            indeg[cid] -= 1
            if indeg[cid] == 0:
                heapq.heappush(heap, (key(cid), cid))
    if len(order) < len(nodes):
        # Цикл возможен только в повреждённых данных: не зависаем, отдаём всё.
        seen = set(order)
        order.extend(sorted((rid for rid in nodes if rid not in seen), key=key))
    return order


def _fact_history_change(parent: dict, child: dict, context_lines: int) -> dict:
    """Unified diff между текстами двух версий (без потери данных в ответе)."""
    lines = list(difflib.unified_diff(
        (parent.get("text") or "").splitlines(),
        (child.get("text") or "").splitlines(),
        fromfile=f"fact/{parent['id']}", tofile=f"fact/{child['id']}",
        lineterm="", n=int(context_lines)))
    added = removed = 0
    in_hunk = False
    for line in lines:
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added += 1
        elif in_hunk and line.startswith("-"):
            removed += 1
    return {"from_id": int(parent["id"]), "to_id": int(child["id"]),
            "at": parent.get("invalid_at") or "",
            "added": added, "removed": removed, "lines": lines}


def _fact_history_payload(con, fact_id: int, context_lines: int = 2) -> dict | None:
    loaded = _fact_history_lineage(con, int(fact_id))
    if loaded is None:
        return None
    nodes, parents, children = loaded
    order = _fact_history_order(nodes, parents, children)
    pos = {rid: i for i, rid in enumerate(order)}
    versions = []
    for rid in order:
        row = nodes[rid]
        state = _fact_history_state(row)
        if state == "superseded" and not children[rid]:
            # Преемник удалён (/forget) или ссылка повреждена: показывать
            # state=superseded без детей в ответе нельзя.
            state = "inactive" if row.get("invalid_at") else "active"
        versions.append({
            **row,
            "id": int(rid),
            "state": state,
            "parents": sorted(parents[rid], key=lambda x: (pos[x], x)),
            "children": sorted(children[rid], key=lambda x: (pos[x], x)),
        })
    changes = []
    for rid in order:
        for pid in sorted(parents[rid], key=lambda x: (pos[x], x)):
            changes.append(_fact_history_change(nodes[pid], nodes[rid],
                                                context_lines))
    return {
        "ok": True,
        "fact_id": int(fact_id),
        # Последняя вершина топологического порядка — терминальная версия;
        # для корректной линии она не зависит от того, с какого id начат обход.
        "head_id": int(order[-1]),
        "count": len(versions),
        "order": "oldest_first",
        "versions": versions,
        "changes": changes,
    }


@app.get("/fact/{fact_id}/history", dependencies=[Depends(require_token)])
def fact_history(fact_id: int, context_lines: int = Query(2, ge=0, le=10)):
    """История версий факта: цепочка замен и что изменилось между версиями.

    Принимает id любой версии и возвращает всю связную линию: и то, что было
    до неё, и то, чем она была заменена. Версии упорядочены от старой к новой;
    на каждую связь «предшественник → наследник» отдаётся unified diff.
    """
    if fact_id < 1 or fact_id > 9223372036854775807:
        raise HTTPException(status_code=404, detail="факт не найден")
    con = _conn()
    try:
        payload = _fact_history_payload(con, int(fact_id), int(context_lines))
    finally:
        con.close()
    if payload is None:
        raise HTTPException(status_code=404, detail="факт не найден")
    return payload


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
                "WHERE vc.version_id=? AND f.invalid_at IS NULL AND f.archived_at=''",
                (row["id"],)).fetchone()["c"]
            row["chunks_archived"] = con.execute(
                "SELECT count(*) c FROM version_chunk vc JOIN facts f ON f.id=vc.fact_id "
                "WHERE vc.version_id=? AND f.archived_at<>''",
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
            "SELECT id, source_line FROM facts WHERE source_path=? AND invalid_at IS NULL "
            "AND archived_at=''",
            (path,))]
        stamp = _now()
        restored = superseded = skipped_archived = 0
        with _lock:
            for chunk in target_chunks:
                # Архив — защищённое состояние: откат версии не воскрешает
                # архивный чанк молча, его возвращает только POST /restore.
                if (chunk.get("archived_at") or ""):
                    skipped_archived += 1
                    continue
                con.execute(
                    "UPDATE facts SET invalid_at=NULL, superseded_by=NULL, "
                    "valid_from=?, verified_at=?, "
                    "review_after=COALESCE(NULLIF(?,''), review_after), "
                    "revision_count=revision_count+1 WHERE id=? AND archived_at=''",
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
            "skipped_archived": skipped_archived,
            "version_id": version["id"], "prev_version_id": version["prev_id"],
            "hash": target["hash"], "as_of": as_of or "",
            "note": "восстановлено в памяти; файл на диске не менялся, индексатор "
                    "не перезапишет откат, пока содержимое файла не изменится"}


# --- MemFS: канонический markdown, факты-индекс, история и экспорт ------------

def _mf_err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message, **extra})


def _mf_path(path: str, editable: bool = False) -> str:
    try:
        return (memfs_fmt.validate_editable_path(path) if editable
                else memfs_fmt.validate_path(path))
    except memfs_fmt.MemfsFormatError as exc:
        raise _mf_err(400, "invalid_path", str(exc))


def _mf_parse(content: str, path: str) -> tuple[dict, list[dict], str, str]:
    """Разобрать, назначить id новым блокам и вернуть канонический markdown."""
    kind = memfs_fmt.kind_for_path(path)
    try:
        fm, blocks = memfs_fmt.parse_markdown(content, default_kind=kind)
    except memfs_fmt.MemfsFormatError as exc:
        raise _mf_err(400, "invalid_markdown", str(exc))
    if fm.get("kind") != kind:
        raise _mf_err(400, "invalid_markdown",
                      f"frontmatter kind must be {kind!r} for {path}")
    seen: set[str] = set()
    for b in blocks:
        bid = b.get("id")
        if bid is None:
            bid = "b" + secrets.token_hex(4)
            while bid in seen:
                bid = "b" + secrets.token_hex(4)
            b["id"] = bid
        elif bid in seen:
            raise _mf_err(400, "invalid_markdown", f"duplicate block id {bid}")
        seen.add(bid)
    try:
        canonical = memfs_fmt.render_markdown(fm, blocks)
    except memfs_fmt.MemfsFormatError as exc:
        raise _mf_err(400, "invalid_markdown", str(exc))
    return fm, blocks, canonical, memfs_fmt.content_hash(canonical)


def _mf_commit(con) -> dict | None:
    row = con.execute(
        "SELECT * FROM memfs_commit ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def _mf_live_docs(con) -> dict[str, str]:
    return {r["path"]: r["content"] for r in con.execute(
        "SELECT path, content FROM memfs_doc WHERE status='live' ORDER BY path").fetchall()}


def _mf_service_files(con, docs: dict[str, str] | None = None) -> dict[str, str]:
    """README/index/timeline/.anamnesis — детерминированные служебные файлы."""
    docs = _mf_live_docs(con) if docs is None else docs
    tree_hash = memfs_fmt.tree_hash_for(docs)
    lines = ["# Anamnesis MemFS", "", f"Формат: `{memfs_fmt.SCHEMA}`.", "",
             f"Документов: {len(docs)}. Tree hash: `{tree_hash}`.", ""]
    files: dict[str, str] = {}
    files["README.md"] = "\n".join(lines)
    idx = ["# Index", "", "Канонические документы памяти Anamnesis.", ""]
    items = []
    for path in sorted(docs):
        items.append({"path": path, "kind": memfs_fmt.kind_for_path(path),
                      "size_bytes": len(docs[path].encode("utf-8")),
                      "sha256": memfs_fmt.content_hash(docs[path])})
        idx.append(f"- `{path}` — {items[-1]['kind']} ({items[-1]['size_bytes']} байт)")
    files["index.md"] = "\n".join(idx) + "\n"
    fmt_info = {"schema": memfs_fmt.SCHEMA,
                "limits": {"max_file_bytes": memfs_fmt.MAX_FILE_BYTES,
                           "max_blocks": memfs_fmt.MAX_BLOCKS,
                           "max_block_chars": memfs_fmt.MAX_BLOCK_CHARS,
                           "max_frontmatter_bytes": memfs_fmt.MAX_FRONTMATTER_BYTES}}
    files[".anamnesis/format.json"] = json.dumps(
        fmt_info, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    manifest = {"schema": memfs_fmt.SCHEMA, "tree_hash": tree_hash,
                "documents": items}
    files[".anamnesis/manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    files[".anamnesis/index.json"] = json.dumps(
        {"schema": memfs_fmt.SCHEMA, "index": items}, ensure_ascii=False,
        indent=2, sort_keys=True) + "\n"
    tl = ["# Timeline", ""]
    try:
        for ev in con.execute(
                "SELECT * FROM timeline_event ORDER BY occurred_at DESC, id DESC LIMIT 500").fetchall():
            when = ev["occurred_at"][:10]
            tl.append(f"- {when} — {ev['title']}")
    except DB_ERRORS as exc:
        LOG.debug("MemFS export: timeline_event unavailable: %s", exc)
    files["timeline.md"] = "\n".join(tl) + "\n"
    return files


def _mf_readonly_files(con, docs: dict[str, str] | None = None) -> dict[str, str]:
    """Проекции read-only: служебные файлы, inbox, sources, streams."""
    docs = _mf_live_docs(con) if docs is None else docs
    files = _mf_service_files(con, docs)
    try:
        rows = con.execute(
            "SELECT id, topic, text, kind, source_path, created_at FROM facts "
            "WHERE source<>'memfs' AND invalid_at IS NULL AND archived_at='' "
            "ORDER BY topic, id").fetchall()
    except DB_ERRORS:
        rows = []
    inbox: dict[str, list[str]] = {}
    sources: dict[str, list[str]] = {}
    streams: dict[str, list[str]] = {}
    for r in rows:
        topic = (r["topic"] or "general").strip() or "general"
        inbox.setdefault(topic, []).append(f"- [{r['id']}] {r['text']}")
        sp = r["source_path"] or ""
        if sp and not sp.startswith("memfs://"):
            sources.setdefault(sp, []).append(f"- [{r['id']}] {r['text']}")
        streams.setdefault(f"{r['kind'] or 'fact'}/{str(r['created_at'] or '')[:7] or 'unknown'}",
                           []).append(f"- [{r['id']}] {r['text']}")
    for topic, lines in inbox.items():
        try:
            path = "inbox/" + memfs_fmt.encode_topic(topic) + ".md"
            files[path] = f"# Inbox: {topic}\n\n" + "\n".join(lines) + "\n"
        except memfs_fmt.MemfsFormatError:
            continue
    for sp, lines in sources.items():
        h = hashlib.sha1(sp.encode("utf-8")).hexdigest()[:16]
        files[f"sources/{h}.md"] = f"# Source: {sp}\n\n" + "\n".join(lines) + "\n"
    for key, lines in streams.items():
        kind, month = key.split("/", 1)
        try:
            path = f"streams/{memfs_fmt.encode_segment(kind)}/{memfs_fmt.encode_segment(month)}.md"
            files[path] = f"# Stream: {kind} / {month}\n\n" + "\n".join(lines) + "\n"
        except memfs_fmt.MemfsFormatError:
            continue
    return files


def _mf_reconcile(con, doc_id: int, path: str, blocks: list[dict], now: str) -> list[tuple[int, str]]:
    """Привести facts/source='memfs' к блокам документа (в текущей транзакции)."""
    topic = memfs_fmt.topic_for_doc(path)
    existing = {r["block_id"]: dict(r) for r in con.execute(
        "SELECT * FROM memfs_block WHERE doc_id=?", (doc_id,)).fetchall()}
    keep: set[str] = set()
    touched: list[tuple[int, str]] = []
    for pos, b in enumerate(blocks):
        bid = str(b["id"])
        keep.add(bid)
        old = existing.get(bid)
        old_fid = int(old["fact_id"]) if old and old["fact_id"] else 0
        text = redact_secrets(b.get("text") or "")
        kind = (b.get("kind") or "fact").strip() or "fact"
        tags = " ".join(str(x).strip() for x in (b.get("tags") or []) if str(x).strip())
        sf = f"memfs://{path}#{bid}"
        fr = None
        if old_fid:
            r = con.execute("SELECT * FROM facts WHERE id=?", (old_fid,)).fetchone()
            if r and (r["text"] or "") == text and (r["kind"] or "") == kind:
                fr = r
        if fr is None:
            fr = con.execute(
                "SELECT * FROM facts WHERE source_path=? AND topic=? AND kind=? AND text=? "
                "ORDER BY id LIMIT 1", (sf, topic, kind, text)).fetchone()
        pinned = 1 if b.get("pinned") else 0
        raw_prio = b.get("priority")
        if raw_prio is None or int(raw_prio or 0) == 0:
            prio = _priority_for(kind, bool(pinned))
        else:
            prio = max(PRIORITY_MIN, min(PRIORITY_MAX, int(raw_prio)))
        expires = b.get("expires_at") or None
        review = b.get("review_after") or None
        valid_from = b.get("valid_from") or now
        old_hits = old_rev = old_use = old_useful = old_wrong = 0
        old_used_at = ""
        if old_fid:
            o = con.execute(
                "SELECT hits, use_count, last_used_at, revision_count, "
                "useful_count, wrong_count FROM facts WHERE id=?",
                (old_fid,)).fetchone()
            if o:
                old_hits, old_rev = int(o["hits"] or 0), int(o["revision_count"] or 0)
                old_use = int(o["use_count"] or 0)
                old_useful = int(o["useful_count"] or 0)
                old_wrong = int(o["wrong_count"] or 0)
                old_used_at = str(o["last_used_at"] or "")
        if fr is None:
            cur = con.execute(
                "INSERT INTO facts(topic,kind,text,tags,source,pinned,priority,"
                "created_at,updated_at,valid_from,expires_at,review_after,verified_at,"
                "source_path,source_line,episode_id,source_hash,duplicate_count,revision_count) "
                "VALUES(?,?,?,?,'memfs',?,?,?,?,?,?,?,?,?,0,'','',0,?) RETURNING id",
                (topic, kind, text, tags, pinned, prio, now, now, valid_from,
                 expires, review, now, sf, old_rev + 1 if old_fid else 0))
            fid = int(cur.fetchone()["id"])
            if old_fid:
                con.execute(
                    "UPDATE facts SET hits=?, use_count=?, last_used_at=?, "
                    "useful_count=?, wrong_count=? WHERE id=?",
                    (old_hits, old_use, old_used_at, old_useful, old_wrong, fid))
            changed = True
        else:
            fid = int(fr["id"])
            changed = bool(old_fid and old_fid != fid)
            rev = old_rev + 1 if changed else int(fr["revision_count"] or 0)
            if changed:
                con.execute(
                    "UPDATE facts SET tags=?, pinned=?, priority=?, expires_at=?, "
                    "review_after=?, valid_from=?, updated_at=?, invalid_at=NULL, "
                    "superseded_by=NULL, source='memfs', source_hash='', "
                    "revision_count=?, hits=?, use_count=?, last_used_at=?, "
                    "useful_count=?, wrong_count=? WHERE id=?",
                    (tags, pinned, prio, expires, review, valid_from, now,
                     rev, old_hits, old_use, old_used_at, old_useful, old_wrong, fid))
            else:
                con.execute(
                    "UPDATE facts SET tags=?, pinned=?, priority=?, expires_at=?, "
                    "review_after=?, valid_from=?, updated_at=?, invalid_at=NULL, "
                    "superseded_by=NULL, source='memfs', source_hash='' WHERE id=?",
                    (tags, pinned, prio, expires, review, valid_from, now, fid))
        if old_fid and old_fid != fid:
            con.execute(
                "UPDATE facts SET invalid_at=?, superseded_by=? "
                "WHERE id=? AND invalid_at IS NULL", (now, fid, old_fid))
        con.execute(
            "INSERT INTO fact_keys(fact_id,nkey,kind) VALUES(?,?,?) "
            "ON CONFLICT(fact_id) DO UPDATE SET nkey=excluded.nkey, kind=excluded.kind",
            (fid, _nkey(text), kind))
        _index_entities(con, fid, text)
        _graph_index_fact(con, fid, text)
        con.execute(
            "INSERT INTO memfs_block(doc_id,block_id,fact_id,position,retired_at) "
            "VALUES(?,?,?,?,NULL) ON CONFLICT(doc_id,block_id) DO UPDATE SET "
            "fact_id=excluded.fact_id, position=excluded.position, retired_at=NULL",
            (doc_id, bid, fid, pos))
        touched.append((fid, text))
    for bid, row in existing.items():
        if bid not in keep and not row["retired_at"]:
            con.execute(
                "UPDATE memfs_block SET retired_at=? WHERE doc_id=? AND block_id=?",
                (now, doc_id, bid))
            if row["fact_id"]:
                con.execute(
                    "UPDATE facts SET invalid_at=? WHERE id=? AND invalid_at IS NULL",
                    (now, int(row["fact_id"])))
    return touched


def _mf_commit_updates(con, updates: list[dict], source: str,
                       message: str) -> tuple[int, str, list[dict], list[tuple[int, str]]]:
    """Один commit и все ревизии/реконсиляции пачки изменений."""
    parent = con.execute("SELECT max(id) AS m FROM memfs_commit").fetchone()["m"]
    now = _now()
    cur = con.execute(
        "INSERT INTO memfs_commit(parent_id,created_at,source,message,tree_hash,changes) "
        "VALUES(?,?,?,?,?,?) RETURNING id",
        (parent, now, source, message or "memfs: update", "", "[]"))
    commit_id = int(cur.fetchone()["id"])
    changes: list[dict] = []
    touched: list[tuple[int, str]] = []
    for u in updates:
        path = u["path"]
        old = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
        fm = u.get("fm") or {}
        title = str(fm.get("title") or "")
        if old is None:
            cur = con.execute(
                "INSERT INTO memfs_doc(path,kind,title,content,content_hash,rev,status,"
                "created_at,updated_at) VALUES(?,?,?,?,?,1,?,?,?) RETURNING id",
                (path, memfs_fmt.kind_for_path(path), title, u["content"], u["hash"],
                 u["status"], now, now))
            doc_id = int(cur.fetchone()["id"])
            rev = 1
            action = "created" if u["status"] == "live" else "deleted"
        else:
            doc_id = int(old["id"])
            rev = int(old["rev"]) + 1
            con.execute(
                "UPDATE memfs_doc SET kind=?, title=?, content=?, content_hash=?, "
                "rev=?, status=?, updated_at=? WHERE id=?",
                (memfs_fmt.kind_for_path(path), title, u["content"], u["hash"],
                 rev, u["status"], now, doc_id))
            action = "updated" if u["status"] == "live" else "deleted"
        con.execute(
            "INSERT INTO memfs_revision(doc_id,path,rev,content,content_hash,commit_id,"
            "created_at,source,note) VALUES(?,?,?,?,?,?,?,?,?)",
            (doc_id, path, rev, u["content"], u["hash"], commit_id, now, source,
             u.get("note") or ""))
        touched += _mf_reconcile(con, doc_id, path, u.get("blocks") or [], now)
        changes.append({"path": path, "action": action, "rev": rev,
                        "content_hash": u["hash"],
                        "blocks": len(u.get("blocks") or [])})
    docs = _mf_live_docs(con)
    tree_hash = memfs_fmt.tree_hash_for(docs)
    con.execute(
        "UPDATE memfs_commit SET tree_hash=?, changes=? WHERE id=?",
        (tree_hash, json.dumps(changes, ensure_ascii=False), commit_id))
    return commit_id, tree_hash, changes, touched


async def _mf_embed_touched(touched: list[tuple[int, str]]) -> None:
    if not touched or not _vec_ready or not EMBED_URL:
        return
    try:
        vecs = await _embed_many([t for _fid, t in touched])
        for (fid, _text), vec in zip(touched, vecs or []):
            if vec is not None:
                _store_vector(fid, vec)
    except Exception as exc:
        # Эмбеддинг — best-effort после коммита: markdown уже истина и без него.
        _log_best_effort("memfs embedding", exc)


def _mf_history_row(row) -> dict:
    return {"rev": int(row["rev"]), "content_hash": row["content_hash"],
            "commit_id": row["commit_id"], "created_at": row["created_at"],
            "source": row["source"], "note": row["note"],
            "size_bytes": len((row["content"] or "").encode("utf-8"))}


@app.get("/memfs/tree", dependencies=[Depends(require_token)])
def memfs_tree(prefix: str = Query("", max_length=240),
               include: str = Query("docs,service", max_length=80),
               limit: int = Query(500, ge=1, le=5000),
               offset: int = Query(0, ge=0)):
    inc = {x.strip() for x in include.split(",") if x.strip()}
    if "all" in inc:
        inc = {"docs", "service", "inbox", "sources", "streams"}
    if not inc:
        inc = {"docs", "service"}
    prefix = prefix.strip()
    con = _conn()
    try:
        docs = _mf_live_docs(con)
        items: list[dict] = []
        if "docs" in inc:
            for row in con.execute(
                    "SELECT * FROM memfs_doc WHERE status='live' ORDER BY path").fetchall():
                if prefix and not row["path"].startswith(prefix):
                    continue
                items.append({"path": row["path"], "zone": "editable",
                              "readonly": False, "kind": row["kind"],
                              "title": row["title"], "rev": int(row["rev"]),
                              "size_bytes": len((row["content"] or "").encode("utf-8")),
                              "content_hash": row["content_hash"],
                              "updated_at": row["updated_at"]})
        if inc & {"service", "inbox", "sources", "streams"}:
            ro = _mf_readonly_files(con, docs)
            for p, content in sorted(ro.items()):
                if prefix and not p.startswith(prefix):
                    continue
                if p.startswith("inbox/"):
                    zone = "inbox"
                elif p.startswith("sources/"):
                    zone = "sources"
                elif p.startswith("streams/"):
                    zone = "streams"
                else:
                    zone = "service"
                if zone not in inc:
                    continue
                items.append({"path": p, "zone": zone, "readonly": True,
                              "kind": "readonly", "title": "",
                              "rev": None, "size_bytes": len(content.encode("utf-8")),
                              "content_hash": memfs_fmt.content_hash(content),
                              "updated_at": ""})
        items.sort(key=lambda x: x["path"])
        c = _mf_commit(con)
    finally:
        con.close()
    total = len(items)
    return {"ok": True, "count": len(items[offset:offset + limit]),
            "total": total, "limit": limit, "offset": offset,
            "commit": int(c["id"]) if c else 0,
            "tree_hash": c["tree_hash"] if c else memfs_fmt.tree_hash_for({}),
            "items": items[offset:offset + limit]}


@app.get("/memfs/file", dependencies=[Depends(require_token)])
def memfs_file(path: str = Query(..., max_length=240),
               rev: int | None = Query(None, ge=1)):
    path = _mf_path(path)
    con = _conn()
    try:
        if memfs_fmt.is_readonly_path(path):
            if rev is not None:
                raise _mf_err(404, "not_found", "read-only file has no revisions")
            ro = _mf_readonly_files(con)
            if path not in ro:
                raise _mf_err(404, "not_found", "file not found")
            content = ro[path]
            c = _mf_commit(con)
            return {"ok": True, "path": path, "readonly": True, "rev": None,
                    "content": content, "content_hash": memfs_fmt.content_hash(content),
                    "commit": int(c["id"]) if c else 0}
        path = _mf_path(path, editable=True)
        doc = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
        if doc is None:
            raise _mf_err(404, "not_found", "document not found")
        if rev is not None:
            r = con.execute(
                "SELECT * FROM memfs_revision WHERE doc_id=? AND rev=?",
                (int(doc["id"]), rev)).fetchone()
            if r is None:
                raise _mf_err(404, "not_found", "revision not found")
            return {"ok": True, "path": path, "readonly": False, "rev": rev,
                    "content": r["content"], "content_hash": r["content_hash"],
                    "commit_id": r["commit_id"], "created_at": r["created_at"],
                    "source": r["source"], "note": r["note"],
                    "status": "deleted" if r["content"] == "" else "live"}
        if doc["status"] != "live":
            raise _mf_err(404, "not_found", "document is deleted")
        return {"ok": True, "path": path, "readonly": False,
                "rev": int(doc["rev"]), "content": doc["content"],
                "content_hash": doc["content_hash"], "status": doc["status"],
                "kind": doc["kind"], "title": doc["title"],
                "updated_at": doc["updated_at"]}
    finally:
        con.close()


@app.put("/memfs/file", dependencies=[Depends(require_token)])
async def memfs_put(path: str = Query(..., max_length=240),
                    body: MemfsPutIn = ...):
    path = _mf_path(path, editable=True)
    fm, blocks, canonical, chash = _mf_parse(body.content, path)
    with _lock:
        con = _conn()
        try:
            old = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
            if old is not None:
                if not body.force:
                    if body.base_rev is None:
                        raise _mf_err(400, "base_rev_required",
                                      "base_rev is required for an existing file")
                    if int(body.base_rev) != int(old["rev"]):
                        raise _mf_err(409, "rev_conflict", "revision changed",
                                      current_rev=int(old["rev"]),
                                      current_hash=old["content_hash"])
                if old["status"] == "live" and old["content"] == canonical:
                    return {"ok": True, "action": "unchanged", "path": path,
                            "rev": int(old["rev"]), "content_hash": chash,
                            "content": canonical, "blocks": len(blocks)}
            elif body.base_rev not in (None, 0) and not body.force:
                raise _mf_err(409, "rev_conflict", "file does not exist",
                              current_rev=0, current_hash="")
            cid, th, changes, touched = _mf_commit_updates(
                con, [{"path": path, "fm": fm, "blocks": blocks,
                       "content": canonical, "hash": chash, "status": "live",
                       "note": body.message or ""}],
                "api", body.message or f"memfs: write {path}")
            con.commit()
        except HTTPException:
            con.rollback(); raise
        except DB_ERRORS:
            con.rollback(); raise
        finally:
            con.close()
    await _mf_embed_touched(touched)
    return {"ok": True, "action": changes[0]["action"], "path": path,
            "rev": changes[0]["rev"], "content_hash": chash, "content": canonical,
            "blocks": len(blocks), "commit_id": cid, "tree_hash": th}


@app.delete("/memfs/file", dependencies=[Depends(require_token)])
def memfs_delete(path: str = Query(..., max_length=240),
                 base_rev: int | None = Query(None, ge=0),
                 force: bool = Query(False),
                 message: str = Query("", max_length=500)):
    path = _mf_path(path, editable=True)
    with _lock:
        con = _conn()
        try:
            old = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
            if old is None or old["status"] != "live":
                return {"ok": True, "action": "unchanged", "deleted": 0,
                        "path": path, "rev": int(old["rev"]) if old else 0}
            if not force:
                if base_rev is None:
                    raise _mf_err(400, "base_rev_required",
                                  "base_rev is required for an existing file")
                if int(base_rev) != int(old["rev"]):
                    raise _mf_err(409, "rev_conflict", "revision changed",
                                  current_rev=int(old["rev"]),
                                  current_hash=old["content_hash"])
            try:
                fm, _blocks = memfs_fmt.parse_markdown(
                    old["content"], default_kind=old["kind"])
            except memfs_fmt.MemfsFormatError:
                fm = {"kind": old["kind"], "title": old["title"]}
            cid, th, changes, touched = _mf_commit_updates(
                con, [{"path": path, "fm": fm, "blocks": [], "content": "",
                       "hash": memfs_fmt.content_hash(""), "status": "deleted",
                       "note": message}],
                "api", message or f"memfs: delete {path}")
            con.commit()
        except HTTPException:
            con.rollback(); raise
        except DB_ERRORS:
            con.rollback(); raise
        finally:
            con.close()
    return {"ok": True, "action": "deleted", "deleted": 1, "path": path,
            "rev": changes[0]["rev"], "commit_id": cid, "tree_hash": th}


@app.get("/memfs/history", dependencies=[Depends(require_token)])
def memfs_history(path: str = Query(..., max_length=240),
                  limit: int = Query(50, ge=1, le=500),
                  offset: int = Query(0, ge=0)):
    path = _mf_path(path, editable=True)
    con = _conn()
    try:
        doc = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
        if doc is None:
            raise _mf_err(404, "not_found", "document not found")
        total = int(con.execute(
            "SELECT count(*) c FROM memfs_revision WHERE doc_id=?",
            (int(doc["id"]),)).fetchone()["c"])
        rows = con.execute(
            "SELECT * FROM memfs_revision WHERE doc_id=? ORDER BY rev DESC LIMIT ? OFFSET ?",
            (int(doc["id"]), limit, offset)).fetchall()
    finally:
        con.close()
    return {"ok": True, "path": path, "current_rev": int(doc["rev"]),
            "status": doc["status"], "total": total, "count": len(rows),
            "items": [_mf_history_row(r) for r in rows]}


@app.get("/memfs/diff", dependencies=[Depends(require_token)])
def memfs_diff(path: str = Query(..., max_length=240),
               from_rev: int = Query(0, ge=0),
               to_rev: int = Query(0, ge=0),
               context_lines: int = Query(3, ge=0, le=50)):
    path = _mf_path(path, editable=True)
    con = _conn()
    try:
        doc = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
        if doc is None:
            raise _mf_err(404, "not_found", "document not found")
        to = to_rev or int(doc["rev"])
        if to > int(doc["rev"]):
            raise _mf_err(404, "not_found", "revision not found")
        if not from_rev:
            prev = con.execute(
                "SELECT max(rev) m FROM memfs_revision WHERE doc_id=? AND rev<?",
                (int(doc["id"]), to)).fetchone()["m"]
            fr = int(prev or 0)
        else:
            fr = from_rev
        def _content(revno: int) -> str:
            if revno == 0:
                return ""
            r = con.execute(
                "SELECT content FROM memfs_revision WHERE doc_id=? AND rev=?",
                (int(doc["id"]), revno)).fetchone()
            if r is None:
                raise _mf_err(404, "not_found", "revision not found")
            return r["content"] or ""
        a, b = _content(fr), _content(to)
    finally:
        con.close()
    diff_lines = list(difflib.unified_diff(
        a.splitlines(), b.splitlines(), fromfile=f"{path}@r{fr}",
        tofile=f"{path}@r{to}", n=context_lines, lineterm=""))
    added = sum(1 for x in diff_lines if x.startswith("+") and not x.startswith("+++"))
    removed = sum(1 for x in diff_lines if x.startswith("-") and not x.startswith("---"))
    return {"ok": True, "path": path, "from_rev": fr, "to_rev": to,
            "changed": a != b, "diff": "\n".join(diff_lines),
            "added": added, "removed": removed}


@app.post("/memfs/rollback", dependencies=[Depends(require_token)])
async def memfs_rollback(path: str = Query(..., max_length=240),
                         body: MemfsRollbackIn = ...):
    path = _mf_path(path, editable=True)
    with _lock:
        con = _conn()
        try:
            doc = con.execute("SELECT * FROM memfs_doc WHERE path=?", (path,)).fetchone()
            if doc is None:
                raise _mf_err(404, "not_found", "document not found")
            if not body.force:
                if body.base_rev is None:
                    raise _mf_err(400, "base_rev_required",
                                  "base_rev is required for rollback")
                if int(body.base_rev) != int(doc["rev"]):
                    raise _mf_err(409, "rev_conflict", "revision changed",
                                  current_rev=int(doc["rev"]),
                                  current_hash=doc["content_hash"])
            target = con.execute(
                "SELECT * FROM memfs_revision WHERE doc_id=? AND rev=?",
                (int(doc["id"]), int(body.to_rev))).fetchone()
            if target is None:
                raise _mf_err(404, "not_found", "target revision not found")
            content = target["content"] or ""
            if doc["status"] == "live" and doc["content"] == content:
                return {"ok": True, "action": "unchanged", "changed": False,
                        "path": path, "rev": int(doc["rev"]),
                        "content_hash": doc["content_hash"]}
            if content == "":
                try:
                    fm, _b = memfs_fmt.parse_markdown(doc["content"], default_kind=doc["kind"])
                except memfs_fmt.MemfsFormatError:
                    fm = {"kind": doc["kind"], "title": doc["title"]}
                blocks, status = [], "deleted"
                hash_ = memfs_fmt.content_hash("")
            else:
                fm, blocks, content, hash_ = _mf_parse(content, path)
                status = "live"
            cid, th, changes, touched = _mf_commit_updates(
                con, [{"path": path, "fm": fm, "blocks": blocks,
                       "content": content, "hash": hash_, "status": status,
                       "note": body.message or f"rollback to rev {body.to_rev}"}],
                "rollback", body.message or f"memfs: rollback {path} to r{body.to_rev}")
            con.commit()
        except HTTPException:
            con.rollback(); raise
        except DB_ERRORS:
            con.rollback(); raise
        finally:
            con.close()
    await _mf_embed_touched(touched)
    return {"ok": True, "action": "updated", "changed": True, "path": path,
            "rev": changes[0]["rev"], "to_rev": int(body.to_rev),
            "content_hash": hash_, "commit_id": cid, "tree_hash": th}


@app.get("/memfs/search", dependencies=[Depends(require_token)])
def memfs_search(q: str = Query("", max_length=200),
                 path: str = Query("", max_length=240),
                 limit: int = Query(20, ge=1, le=100)):
    qs = q.strip()
    if not qs:
        return {"ok": True, "query": qs, "count": 0, "items": []}
    tokens = [w for w in qs.casefold().split() if w]
    prefix = path.strip()
    con = _conn()
    try:
        rows = con.execute(
            "SELECT path,kind,title,content FROM memfs_doc WHERE status='live' "
            "ORDER BY path").fetchall()
        docs = [(r, r["content"] or "") for r in rows
                if not prefix or r["path"].startswith(prefix)]
        fact_map: dict[tuple[str, str], int] = {}
        if docs:
            for r in con.execute(
                    "SELECT d.path, b.block_id, b.fact_id FROM memfs_block b "
                    "JOIN memfs_doc d ON d.id=b.doc_id WHERE b.retired_at IS NULL").fetchall():
                fact_map[(r["path"], r["block_id"])] = int(r["fact_id"])
    finally:
        con.close()
    items: list[dict] = []
    for row, content in docs:
        try:
            _fm, blocks = memfs_fmt.parse_markdown(
                content, default_kind=memfs_fmt.kind_for_path(row["path"]))
        except memfs_fmt.MemfsFormatError:
            continue
        for b in blocks:
            hay = (b.get("text") or "") + "\n" + " ".join(b.get("tags") or [])
            low = hay.casefold()
            if not all(t in low for t in tokens):
                continue
            bid = b.get("id") or ""
            items.append({"path": row["path"], "block_id": bid,
                          "fact_id": fact_map.get((row["path"], bid)),
                          "kind": b.get("kind"), "tags": b.get("tags") or [],
                          "text": b.get("text") or "",
                          "snippet": _shorten(b.get("text") or "", 240)})
            if len(items) >= limit:
                break
        if len(items) >= limit:
            break
    return {"ok": True, "query": qs, "count": len(items), "items": items}


@app.get("/memfs/export", dependencies=[Depends(require_token)])
def memfs_export(format: str = Query("json", max_length=20),
                 scope: str = Query("docs", max_length=10)):
    if format not in ("json", "tar", "tar.gz", "zip", "git-bare-tar"):
        raise HTTPException(422, "format must be json, tar, tar.gz, zip or git-bare-tar")
    if scope not in ("docs", "all"):
        raise HTTPException(422, "scope must be docs or all")
    tenant = _current_tenant() or "default"
    con = _conn()
    try:
        docs = _mf_live_docs(con)
        c = _mf_commit(con)
        cid = int(c["id"]) if c else 0
        th = c["tree_hash"] if c else memfs_fmt.tree_hash_for(docs)
        if format == "json":
            files = ({**docs, **_mf_readonly_files(con, docs)} if scope == "all"
                     else {**docs, **_mf_service_files(con, docs)})
            return {"ok": True, "format": "json", "scope": scope, "tenant": tenant,
                    "commit": cid, "tree_hash": th, "files": files}
        if format == "git-bare-tar":
            commits = con.execute(
                "SELECT * FROM memfs_commit ORDER BY id").fetchall()
            snaps = []
            for cm in commits:
                rows = con.execute(
                    "SELECT r.path, r.content FROM memfs_revision r WHERE r.id = ("
                    "SELECT r2.id FROM memfs_revision r2 WHERE r2.path=r.path "
                    "AND r2.commit_id IS NOT NULL AND r2.commit_id<=? "
                    "ORDER BY r2.id DESC LIMIT 1)", (int(cm["id"]),)).fetchall()
                snap_docs = {r["path"]: r["content"] for r in rows if r["content"]}
                snap_docs.update(_mf_service_files(con, snap_docs))
                snaps.append({"message": cm["message"] or "update",
                              "created_at": cm["created_at"],
                              "source": cm["source"], "docs": snap_docs})
            if scope == "all" and snaps:
                snaps[-1]["docs"].update(_mf_readonly_files(con, docs))
            data = memfs_fmt.build_git_bare_tar(tenant, snaps)
            return Response(content=data, media_type="application/gzip", headers={
                "Content-Disposition": f'attachment; filename="memfs-{tenant}.git.tar.gz"',
                "X-Memfs-Commit": str(cid), "X-Memfs-Tree-Hash": th})
        files = ({**docs, **_mf_readonly_files(con, docs)} if scope == "all"
                 else {**docs, **_mf_service_files(con, docs)})
        data = memfs_fmt.build_snapshot(files, format)
        ext = format
        mt = {"tar": "application/x-tar", "tar.gz": "application/gzip",
              "zip": "application/zip"}[format]
        return Response(content=data, media_type=mt, headers={
            "Content-Disposition": f'attachment; filename="memfs-{tenant}.{ext}"',
            "X-Memfs-Commit": str(cid), "X-Memfs-Tree-Hash": th})
    finally:
        con.close()


def _mf_extract_archive(data: bytes, ctype: str) -> tuple[list[dict], list[str]]:
    import io
    import stat
    import tarfile
    import zipfile
    if len(data) > 32 * 1024 * 1024:
        raise _mf_err(413, "archive_too_large", "archive exceeds 32 MiB")
    raw: list[tuple[str, str]] = []
    try:
        if ctype == "application/zip" or zipfile.is_zipfile(io.BytesIO(data)):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for zi in zf.infolist():
                    if zi.is_dir():
                        continue
                    mode = (zi.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(mode):
                        raise _mf_err(400, "invalid_archive", "symlinks are not allowed")
                    if zi.file_size > memfs_fmt.MAX_FILE_BYTES:
                        raise _mf_err(413, "file_too_large", zi.filename)
                    raw.append((zi.filename, zf.read(zi).decode("utf-8")))
        else:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                for m in tf.getmembers():
                    if m.isdir():
                        continue
                    if m.issym() or m.islnk():
                        raise _mf_err(400, "invalid_archive", "links are not allowed")
                    if not m.isfile():
                        raise _mf_err(400, "invalid_archive", "not a regular file")
                    if m.size > memfs_fmt.MAX_FILE_BYTES:
                        raise _mf_err(413, "file_too_large", m.name)
                    f = tf.extractfile(m)
                    raw.append((m.name, f.read().decode("utf-8") if f else ""))
    except UnicodeDecodeError:
        raise _mf_err(400, "invalid_archive", "file is not valid UTF-8")
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
        raise _mf_err(400, "invalid_archive", f"broken archive: {exc}")
    files: list[dict] = []
    ignored: list[str] = []
    for name, content in raw:
        p = name.replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if p.startswith("/") or any(x in ("", ".", "..") for x in p.split("/")):
            raise _mf_err(400, "invalid_path", f"unsafe archive path {name!r}")
        try:
            memfs_fmt.validate_path(p)
        except memfs_fmt.MemfsFormatError as exc:
            raise _mf_err(400, "invalid_path", str(exc))
        if memfs_fmt.is_readonly_path(p):
            ignored.append(p)
            continue
        files.append({"path": p, "content": content})
    return files, ignored


@app.post("/memfs/import", dependencies=[Depends(require_token)])
async def memfs_import(request: Request,
                       mode: str = Query("merge", max_length=10),
                       base_commit: int | None = Query(None, ge=0),
                       force: bool = Query(False), dry_run: bool = Query(False),
                       message: str = Query("", max_length=500)):
    ct = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    ignored: list[str] = []
    raw_files: list = []
    if ct == "application/json":
        try:
            data = await request.json()
        except Exception:
            raise _mf_err(400, "invalid_json", "body is not valid JSON")
        if not isinstance(data, dict):
            raise _mf_err(400, "invalid_json", "body must be an object")
        mode = str(data.get("mode", mode))
        if data.get("base_commit") is not None:
            base_commit = data["base_commit"]
        force = bool(data.get("force", force))
        dry_run = bool(data.get("dry_run", dry_run))
        message = str(data.get("message", message) or "")
        raw_files = data.get("files") or []
        if not isinstance(raw_files, list):
            raise _mf_err(400, "invalid_json", "files must be a list")
        archive = False
    elif ct in ("application/zip", "application/x-tar", "application/tar"):
        body = await request.body()
        raw_files, ignored = _mf_extract_archive(body, ct)
        archive = True
    else:
        raise HTTPException(415, "use application/json, application/zip or application/x-tar")
    if mode not in ("merge", "replace"):
        raise _mf_err(400, "invalid_mode", "mode must be merge or replace")
    if base_commit is not None:
        try:
            base_commit = int(base_commit)
        except (TypeError, ValueError):
            raise _mf_err(400, "invalid_base_commit", "base_commit must be an integer")
    prepared: dict[str, dict] = {}
    seen_cf: set[str] = set()
    total_bytes = 0
    for item in raw_files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) \
                or not isinstance(item.get("content"), str):
            raise _mf_err(400, "invalid_json", "each file needs path and content strings")
        p = item["path"]
        try:
            memfs_fmt.validate_path(p)
        except memfs_fmt.MemfsFormatError as exc:
            raise _mf_err(400, "invalid_path", str(exc))
        if memfs_fmt.is_readonly_path(p):
            if archive:
                ignored.append(p)
                continue
            raise _mf_err(400, "invalid_path", f"read-only path in JSON files: {p}")
        p = _mf_path(p, editable=True)
        if p.casefold() in seen_cf:
            raise _mf_err(400, "duplicate_path", p)
        seen_cf.add(p.casefold())
        total_bytes += len(item["content"].encode("utf-8"))
        if total_bytes > 32 * 1024 * 1024:
            raise _mf_err(413, "import_too_large", "import exceeds 32 MiB")
        fm, blocks, canonical, chash = _mf_parse(item["content"], p)
        prepared[p] = {"path": p, "fm": fm, "blocks": blocks,
                       "content": canonical, "hash": chash, "status": "live"}
    if len(prepared) + len(ignored) > 2000:
        raise _mf_err(413, "too_many_files", "at most 2000 files per import")
    with _lock:
        con = _conn()
        try:
            cur_commit = _mf_commit(con)
            current = int(cur_commit["id"]) if cur_commit else 0
            if base_commit is not None and not force and int(base_commit) != current:
                raise _mf_err(409, "base_commit_conflict", "commit changed",
                              current_commit=current,
                              current_tree_hash=cur_commit["tree_hash"] if cur_commit else "")
            old_rows = {r["path"]: r for r in con.execute(
                "SELECT * FROM memfs_doc WHERE status='live' ORDER BY path").fetchall()}
            updates: list[dict] = []
            changes: list[dict] = []
            for p, u in prepared.items():
                old = old_rows.get(p)
                if old is not None and old["content"] == u["content"]:
                    continue
                updates.append({**u, "note": message})
                changes.append({"path": p, "action": "updated" if old else "created"})
            if mode == "replace":
                for p in sorted(old_rows):
                    if p in prepared:
                        continue
                    try:
                        fm, _b = memfs_fmt.parse_markdown(
                            old_rows[p]["content"], default_kind=old_rows[p]["kind"])
                    except memfs_fmt.MemfsFormatError:
                        fm = {"kind": old_rows[p]["kind"], "title": old_rows[p]["title"]}
                    updates.append({"path": p, "fm": fm, "blocks": [], "content": "",
                                    "hash": memfs_fmt.content_hash(""),
                                    "status": "deleted", "note": message})
                    changes.append({"path": p, "action": "deleted"})
            changes.sort(key=lambda x: x["path"])
            result = {"ok": True, "mode": mode, "dry_run": bool(dry_run),
                      "base_commit": base_commit, "current_commit": current,
                      "changes": changes, "changed": len(changes),
                      "unchanged": len(prepared) - sum(
                          1 for c in changes if c["action"] == "updated"),
                      "ignored": ignored}
            if dry_run:
                return result
            if not updates:
                result.update({"action": "noop", "commit": current})
                return result
            cid, th, real_changes, touched = _mf_commit_updates(
                con, updates, "import", message or f"memfs: import ({mode})")
            con.commit()
            result.update({"action": "imported", "commit_id": cid,
                           "tree_hash": th, "changes": real_changes,
                           "changed": len(real_changes)})
        except HTTPException:
            con.rollback(); raise
        except DB_ERRORS:
            con.rollback(); raise
        finally:
            con.close()
    await _mf_embed_touched(touched)
    return result


# --- профиль -----------------------------------------------------------------

@app.post("/profile/slot", dependencies=[Depends(require_token)])
def profile_slot_set(body: ProfileSlotIn):
    """Upsert текущего значения слота (topic, sub_topic).

    Слоты — отдельное от facts пространство: они не попадают в recall, не
    протухают по TTL и не переписываются консолидацией. ``unchanged`` не
    двигает version и updated_at.
    """
    topic = body.topic.strip()
    sub_topic = body.sub_topic.strip()
    value = body.value.strip()
    if not topic or not sub_topic or not value:
        raise HTTPException(400, "topic, sub_topic and value must be non-empty")
    fields = body.model_fields_set
    with _lock:
        con = _conn()
        try:
            cur = con.execute(
                "SELECT * FROM profile_slot WHERE topic=? AND sub_topic=?",
                (topic, sub_topic)).fetchone()
            now = _now()
            if cur is None:
                kind = (body.kind.strip() if body.kind is not None else "fact") or "fact"
                source = (body.source.strip() if body.source is not None else "manual") or "manual"
                confidence = 1.0 if body.confidence is None else float(body.confidence)
                sf = body.source_fact_id if "source_fact_id" in fields else None
                if sf is not None:
                    ok = con.execute("SELECT 1 FROM facts WHERE id=?", (sf,)).fetchone()
                    if not ok:
                        raise HTTPException(404, "fact not found")
                con.execute(
                    "INSERT INTO profile_slot(topic,sub_topic,kind,value,confidence,"
                    "source,source_fact_id,version,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,1,?,?)",
                    (topic, sub_topic, kind, value, confidence, source, sf, now, now))
                con.commit()
                row = con.execute(
                    "SELECT * FROM profile_slot WHERE topic=? AND sub_topic=?",
                    (topic, sub_topic)).fetchone()
                return {"ok": True, "action": "inserted", "slot": _slot_out(row)}
            new_kind = cur["kind"]
            new_confidence = float(cur["confidence"])
            new_source = cur["source"]
            new_sf = cur["source_fact_id"]
            if "kind" in fields and body.kind is not None:
                new_kind = body.kind.strip() or "fact"
            if "confidence" in fields and body.confidence is not None:
                new_confidence = float(body.confidence)
            if "source" in fields and body.source is not None:
                new_source = body.source.strip() or "manual"
            if "source_fact_id" in fields:
                new_sf = body.source_fact_id
                if new_sf is not None:
                    ok = con.execute("SELECT 1 FROM facts WHERE id=?", (new_sf,)).fetchone()
                    if not ok:
                        raise HTTPException(404, "fact not found")
            same = (cur["value"] == value and cur["kind"] == new_kind
                    and float(cur["confidence"]) == new_confidence
                    and cur["source"] == new_source
                    and cur["source_fact_id"] == new_sf)
            if same:
                return {"ok": True, "action": "unchanged", "slot": _slot_out(cur)}
            con.execute(
                "UPDATE profile_slot SET value=?, kind=?, confidence=?, source=?, "
                "source_fact_id=?, version=version+1, updated_at=? "
                "WHERE topic=? AND sub_topic=?",
                (value, new_kind, new_confidence, new_source, new_sf, now,
                 topic, sub_topic))
            con.commit()
            row = con.execute(
                "SELECT * FROM profile_slot WHERE topic=? AND sub_topic=?",
                (topic, sub_topic)).fetchone()
            return {"ok": True, "action": "updated", "slot": _slot_out(row)}
        except HTTPException:
            con.rollback()
            raise
        except DB_ERRORS:
            con.rollback()
            raise
        finally:
            con.close()


@app.get("/profile/slot", dependencies=[Depends(require_token)])
def profile_slot_get(topic: str = Query(..., max_length=200),
                     sub_topic: str = Query(..., max_length=200)):
    topic, sub_topic = topic.strip(), sub_topic.strip()
    if not topic or not sub_topic:
        raise HTTPException(400, "topic and sub_topic must be non-empty")
    con = _conn()
    try:
        row = con.execute(
            "SELECT * FROM profile_slot WHERE topic=? AND sub_topic=?",
            (topic, sub_topic)).fetchone()
    finally:
        con.close()
    if not row:
        raise HTTPException(404, "slot not found")
    return {"ok": True, "slot": _slot_out(row)}


@app.get("/profile", dependencies=[Depends(require_token)])
def profile_list(topic: str = Query("", max_length=200),
                 topic_prefix: str = Query("", max_length=200),
                 kind: str = Query("", max_length=32),
                 limit: int = Query(200, ge=1, le=500),
                 cursor: str = Query("", max_length=512),
                 order: str = Query("asc", pattern="^(asc|desc)$")):
    topic, topic_prefix, kind = topic.strip(), topic_prefix.strip(), kind.strip()
    if topic and topic_prefix:
        raise HTTPException(400, "topic and topic_prefix are mutually exclusive")
    where: list[str] = []
    params: list = []
    if topic:
        where.append("topic=?"); params.append(topic)
    if topic_prefix:
        where.append("topic LIKE ? ESCAPE '\\'")
        params.append(_like_escape(topic_prefix) + "%")
    if kind:
        where.append("kind=?"); params.append(kind)
    if cursor:
        c = _decode_cursor(cursor)
        if c.get("o") != order or not isinstance(c.get("t"), str) or not isinstance(c.get("s"), str):
            raise HTTPException(400, "cursor does not match order")
        if order == "asc":
            where.append("(topic>? OR (topic=? AND sub_topic>?))")
        else:
            where.append("(topic<? OR (topic=? AND sub_topic<?))")
        params.extend([c["t"], c["t"], c["s"]])
    sql = "SELECT * FROM profile_slot"
    if where:
        sql += " WHERE " + " AND ".join(where)
    d = "ASC" if order == "asc" else "DESC"
    sql += f" ORDER BY topic {d}, sub_topic {d} LIMIT ?"
    params.append(limit + 1)
    con = _conn()
    try:
        rows = con.execute(sql, tuple(params)).fetchall()
    finally:
        con.close()
    has_more = len(rows) > limit
    page = rows[:limit]
    nxt = None
    if has_more and page:
        last = page[-1]
        nxt = _encode_cursor({"v": 1, "o": order, "t": last["topic"], "s": last["sub_topic"]})
    return {"ok": True, "count": len(page), "order": order, "has_more": has_more,
            "next_cursor": nxt, "items": [_slot_out(r) for r in page]}


@app.delete("/profile/slot", dependencies=[Depends(require_token)])
def profile_slot_delete(topic: str = Query(..., max_length=200),
                        sub_topic: str = Query(..., max_length=200)):
    topic, sub_topic = topic.strip(), sub_topic.strip()
    if not topic or not sub_topic:
        raise HTTPException(400, "topic and sub_topic must be non-empty")
    with _lock:
        con = _conn()
        try:
            cur = con.execute(
                "DELETE FROM profile_slot WHERE topic=? AND sub_topic=?",
                (topic, sub_topic))
            deleted = int(cur.rowcount or 0)
            con.commit()
        finally:
            con.close()
    return {"ok": True, "deleted": deleted, "topic": topic, "sub_topic": sub_topic}


@app.delete("/profile", dependencies=[Depends(require_token)])
def profile_clear(topic: str = Query("", max_length=200),
                  all_: bool = Query(False, alias="all")):
    topic = topic.strip()
    if topic and all_:
        raise HTTPException(400, "topic and all are mutually exclusive")
    if not topic and not all_:
        raise HTTPException(400, "topic or all=true is required")
    with _lock:
        con = _conn()
        try:
            if topic:
                cur = con.execute("DELETE FROM profile_slot WHERE topic=?", (topic,))
            else:
                cur = con.execute("DELETE FROM profile_slot")
            deleted = int(cur.rowcount or 0)
            con.commit()
        finally:
            con.close()
    return {"ok": True, "deleted": deleted, "topic": topic or None, "all": bool(all_)}


# --- таймлайн ----------------------------------------------------------------

def _timeline_ids(raw) -> list[int] | None:
    if raw is None:
        return None
    ids = sorted(set(int(x) for x in raw))
    if any(x < 1 for x in ids):
        raise HTTPException(400, "fact_ids must be positive")
    if len(ids) > 50:
        raise HTTPException(422, "too many fact_ids")
    return ids


def _check_timeline_facts(con, ids: list[int]) -> None:
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    got = {int(r["id"]) for r in con.execute(
        f"SELECT id FROM facts WHERE id IN ({marks})", tuple(ids)).fetchall()}
    missing = [x for x in ids if x not in got]
    if missing:
        raise HTTPException(404, f"fact not found: {missing[0]}")


def _timeline_fact_ids(con, event_id: int) -> list[int]:
    return [int(r["fact_id"]) for r in con.execute(
        "SELECT fact_id FROM timeline_fact WHERE event_id=? ORDER BY fact_id",
        (event_id,)).fetchall()]


def _timeline_fact_map(con, event_ids: list[int]) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {i: [] for i in event_ids}
    if not event_ids:
        return out
    marks = ",".join("?" * len(event_ids))
    for r in con.execute(
            f"SELECT event_id, fact_id FROM timeline_fact WHERE event_id IN ({marks}) "
            "ORDER BY event_id, fact_id", tuple(event_ids)).fetchall():
        out.setdefault(int(r["event_id"]), []).append(int(r["fact_id"]))
    return out


def _timeline_event_out(con, row) -> dict:
    return _event_out(row, _timeline_fact_ids(con, int(row["id"])))


@app.post("/timeline", dependencies=[Depends(require_token)])
def timeline_create(body: TimelineEventIn):
    """Добавить событие в хронологию. Это не факт: TTL и recall его не трогают."""
    start, end, gran = _parse_occurred(body.occurred_at, body.granularity)
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "title must be non-empty")
    detail = body.detail.strip()
    source = (body.source.strip() if body.source is not None else "manual") or "manual"
    topic = body.topic.strip() if body.topic is not None else ""
    dedupe = body.dedupe_key.strip() if body.dedupe_key is not None else ""
    ids = _timeline_ids(body.fact_ids) or []
    with _lock:
        con = _conn()
        try:
            if dedupe:
                old = con.execute(
                    "SELECT * FROM timeline_event WHERE dedupe_key=?", (dedupe,)).fetchone()
                if old:
                    return {"ok": True, "action": "duplicate", "id": int(old["id"]),
                            "event": _timeline_event_out(con, old)}
            _check_timeline_facts(con, ids)
            now = _now()
            search_text = (title + "\n" + detail).casefold()
            cur = con.execute(
                "INSERT INTO timeline_event(occurred_at,occurred_end,granularity,title,"
                "detail,source,topic,dedupe_key,search_text,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,1,?,?) RETURNING id",
                (start, end, gran, title, detail, source, topic, dedupe,
                 search_text, now, now))
            eid = int(cur.fetchone()["id"])
            for fid in ids:
                con.execute(
                    "INSERT INTO timeline_fact(event_id,fact_id) VALUES(?,?)", (eid, fid))
            con.commit()
            row = con.execute("SELECT * FROM timeline_event WHERE id=?", (eid,)).fetchone()
            return {"ok": True, "action": "inserted", "id": eid,
                    "event": _timeline_event_out(con, row)}
        except HTTPException:
            con.rollback(); raise
        except DB_ERRORS as exc:
            con.rollback()
            # гонка по dedupe_key: второй писатель получает существующее событие
            if dedupe:
                old = con.execute(
                    "SELECT * FROM timeline_event WHERE dedupe_key=?", (dedupe,)).fetchone()
                if old:
                    return {"ok": True, "action": "duplicate", "id": int(old["id"]),
                            "event": _timeline_event_out(con, old)}
            raise HTTPException(409, f"timeline conflict: {exc}")
        finally:
            con.close()


@app.get("/timeline", dependencies=[Depends(require_token)])
def timeline_list(from_: str = Query("", alias="from", max_length=40),
                  to: str = Query("", max_length=40),
                  q: str = Query("", max_length=200),
                  source: str = Query("", max_length=64),
                  topic: str = Query("", max_length=200),
                  topic_prefix: str = Query("", max_length=200),
                  fact_id: int | None = Query(None, ge=1),
                  limit: int = Query(50, ge=1, le=200),
                  cursor: str = Query("", max_length=512),
                  order: str = Query("desc", pattern="^(asc|desc)$")):
    topic, topic_prefix, q, source = topic.strip(), topic_prefix.strip(), q.strip(), source.strip()
    if topic and topic_prefix:
        raise HTTPException(400, "topic and topic_prefix are mutually exclusive")
    where: list[str] = []
    params: list = []
    if from_:
        start = _parse_occurred(from_)[0]
        where.append("occurred_end > ?"); params.append(start)
    if to:
        end = _parse_occurred(to)[1]
        where.append("occurred_at < ?"); params.append(end)
        if from_ and _parse_occurred(from_)[0] >= end:
            raise HTTPException(400, "from must be before to")
    if source:
        where.append("source=?"); params.append(source)
    if topic:
        where.append("topic=?"); params.append(topic)
    if topic_prefix:
        where.append("topic LIKE ? ESCAPE '\\'")
        params.append(_like_escape(topic_prefix) + "%")
    if q:
        where.append("search_text LIKE ? ESCAPE '\\'")
        params.append("%" + _like_escape(q.casefold()) + "%")
    if fact_id is not None:
        where.append("EXISTS (SELECT 1 FROM timeline_fact tf WHERE tf.event_id=timeline_event.id "
                     "AND tf.fact_id=?)")
        params.append(int(fact_id))
    if cursor:
        c = _decode_cursor(cursor)
        if (c.get("o") != order or not isinstance(c.get("t"), str)
                or not isinstance(c.get("i"), int)):
            raise HTTPException(400, "cursor does not match order")
        if order == "desc":
            where.append("(occurred_at<? OR (occurred_at=? AND id<?))")
        else:
            where.append("(occurred_at>? OR (occurred_at=? AND id>?))")
        params.extend([c["t"], c["t"], c["i"]])
    sql = "SELECT * FROM timeline_event"
    if where:
        sql += " WHERE " + " AND ".join(where)
    d = "DESC" if order == "desc" else "ASC"
    sql += f" ORDER BY occurred_at {d}, id {d} LIMIT ?"
    params.append(limit + 1)
    con = _conn()
    try:
        rows = con.execute(sql, tuple(params)).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        fmap = _timeline_fact_map(con, [int(r["id"]) for r in page])
    finally:
        con.close()
    nxt = None
    if has_more and page:
        last = page[-1]
        nxt = _encode_cursor({"v": 1, "o": order, "t": last["occurred_at"],
                              "i": int(last["id"])})
    items = [_event_out(r, fmap.get(int(r["id"]), [])) for r in page]
    return {"ok": True, "count": len(items), "order": order, "has_more": has_more,
            "next_cursor": nxt, "items": items}


@app.get("/timeline/event", dependencies=[Depends(require_token)])
def timeline_get(id: int = Query(..., ge=1)):
    con = _conn()
    try:
        row = con.execute("SELECT * FROM timeline_event WHERE id=?", (id,)).fetchone()
        if not row:
            raise HTTPException(404, "event not found")
        ids = _timeline_fact_ids(con, id)
        event = _event_out(row, ids)
        facts = []
        if ids:
            marks = ",".join("?" * len(ids))
            frows = con.execute(
                f"SELECT id,topic,kind,text,invalid_at,expires_at,archived_at FROM facts "
                f"WHERE id IN ({marks}) ORDER BY id", tuple(ids)).fetchall()
            now = _now()
            for fr in frows:
                exp = fr["expires_at"] or ""
                facts.append({
                    "id": int(fr["id"]), "topic": fr["topic"], "kind": fr["kind"],
                    "text": _shorten(fr["text"], 240),
                    "live": ((not fr["invalid_at"]) and (not exp or exp > now)
                             and not (fr["archived_at"] or "")),
                    "invalid_at": fr["invalid_at"], "expires_at": fr["expires_at"],
                    "archived_at": fr["archived_at"] or ""})
    finally:
        con.close()
    return {"ok": True, "event": event, "facts": facts}


@app.patch("/timeline/event", dependencies=[Depends(require_token)])
def timeline_update(id: int = Query(..., ge=1), body: TimelineEventPatch = ...):
    fields = body.model_fields_set
    with _lock:
        con = _conn()
        try:
            row = con.execute("SELECT * FROM timeline_event WHERE id=?", (id,)).fetchone()
            if not row:
                raise HTTPException(404, "event not found")
            updates: dict = {}
            if "occurred_at" in fields and body.occurred_at is not None:
                g = body.granularity if ("granularity" in fields and body.granularity) else None
                start, end, gran = _parse_occurred(body.occurred_at, g)
                updates.update({"occurred_at": start, "occurred_end": end, "granularity": gran})
            elif "granularity" in fields and body.granularity is not None:
                raise HTTPException(400, "granularity requires occurred_at")
            if "title" in fields and body.title is not None:
                title = body.title.strip()
                if not title:
                    raise HTTPException(400, "title must be non-empty")
                updates["title"] = title
            if "detail" in fields and body.detail is not None:
                updates["detail"] = body.detail.strip()
            if "source" in fields and body.source is not None:
                updates["source"] = body.source.strip() or "manual"
            if "topic" in fields and body.topic is not None:
                updates["topic"] = body.topic.strip()
            if "dedupe_key" in fields and body.dedupe_key is not None:
                dedupe = body.dedupe_key.strip()
                if dedupe:
                    clash = con.execute(
                        "SELECT id FROM timeline_event WHERE dedupe_key=? AND id<>?",
                        (dedupe, id)).fetchone()
                    if clash:
                        raise HTTPException(409, "dedupe_key already used")
                updates["dedupe_key"] = dedupe
            new_ids = None
            if "fact_ids" in fields and body.fact_ids is not None:
                new_ids = _timeline_ids(body.fact_ids) or []
            changed_cols = [k for k, v in updates.items() if row[k] != v]
            old_ids = _timeline_fact_ids(con, id)
            links_changed = new_ids is not None and sorted(old_ids) != sorted(new_ids)
            if "title" in updates or "detail" in updates:
                wanted_title = updates.get("title", row["title"])
                wanted_detail = updates.get("detail", row["detail"])
                wanted_search = (wanted_title + "\n" + wanted_detail).casefold()
                if wanted_search != row["search_text"]:
                    updates["search_text"] = wanted_search
                    if "search_text" not in changed_cols:
                        changed_cols.append("search_text")
            if not changed_cols and not links_changed:
                return {"ok": True, "changed": False, "action": "unchanged",
                        "event": _timeline_event_out(con, row)}
            _check_timeline_facts(con, new_ids or [])
            now = _now()
            sets = ["version=version+1", "updated_at=?"]
            vals: list = [now]
            # обновляем только изменившиеся колонки + search_text при смене title/detail
            for k in ("occurred_at", "occurred_end", "granularity", "title", "detail",
                      "source", "topic", "dedupe_key", "search_text"):
                if k in updates and row[k] != updates[k]:
                    sets.append(f"{k}=?")
                    vals.append(updates[k])
            vals.append(id)
            con.execute(f"UPDATE timeline_event SET {', '.join(sets)} WHERE id=?", tuple(vals))
            if new_ids is not None and links_changed:
                con.execute("DELETE FROM timeline_fact WHERE event_id=?", (id,))
                for fid in new_ids:
                    con.execute("INSERT INTO timeline_fact(event_id,fact_id) VALUES(?,?)",
                                (id, fid))
            con.commit()
            row2 = con.execute("SELECT * FROM timeline_event WHERE id=?", (id,)).fetchone()
            return {"ok": True, "changed": True, "action": "updated", "id": id,
                    "event": _timeline_event_out(con, row2)}
        except HTTPException:
            con.rollback(); raise
        except DB_ERRORS as exc:
            con.rollback()
            msg = str(exc).lower()
            if "dedupe" in msg or "unique" in msg:
                raise HTTPException(409, "dedupe_key already used")
            raise
        finally:
            con.close()


@app.delete("/timeline/event", dependencies=[Depends(require_token)])
def timeline_delete(id: int = Query(..., ge=1)):
    with _lock:
        con = _conn()
        try:
            con.execute("DELETE FROM timeline_fact WHERE event_id=?", (id,))
            cur = con.execute("DELETE FROM timeline_event WHERE id=?", (id,))
            deleted = int(cur.rowcount or 0)
            con.commit()
        finally:
            con.close()
    return {"ok": True, "deleted": deleted, "id": id}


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
        archived = con.execute(
            "SELECT count(*) c FROM facts WHERE archived_at<>''").fetchone()["c"]
        live = con.execute(
            "SELECT count(*) c FROM facts WHERE invalid_at IS NULL "
            "AND archived_at=''").fetchone()["c"]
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
        # EMBED_* — настройка процесса, а не store: другой модели в соседнем
        # store быть не может. Модель при этом записана в meta каждого store;
        # показываем запись текущего store, чтобы расхождение было видно и там,
        # где глобальный mismatch (он считается по default) ничего не заметил.
        store_model = _meta_get(con, "embed_model")
        store_dim = _meta_get(con, "embed_dim")
        same_model = ((not store_model or store_model == EMBED_MODEL)
                      and (not store_dim or store_dim == str(EMBED_DIM)))
        add("embed_scope", same_model,
            f"env {EMBED_MODEL}/{EMBED_DIM} — одна на процесс и все store; "
            f"в этом store записано {store_model or '—'}/{store_dim or '—'}",
            "другая модель для отдельного store не поддерживается: нужен второй "
            "экземпляр Anamnesis со своими env и БД; после смены модели в этом "
            "store — POST /reindex?force=true",
            False)

        by_path: dict[str, set] = {}
        for row in con.execute(
                "SELECT source_path path, source_hash hash FROM facts "
                "WHERE invalid_at IS NULL AND archived_at='' "
                "AND coalesce(source_path,'')<>'' "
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
            "WHERE invalid_at IS NULL AND archived_at='' "
            "AND coalesce(source_path,'')<>'' "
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
            "AND archived_at='' "
            "AND coalesce(review_after,'')<>'' AND review_after<=?",
            (_now(),)).fetchone()["c"]
        add("review", True, f"просрочено перепроверить: {due} из {live}",
            "GET /stale — список, POST /verify confirm|outdated — решение", False)
        add("archive", True,
            f"в архиве {archived}, активных {facts - archived}",
            "архив не участвует в recall/dedupe/maintenance; "
            "вернуть: POST /restore, стереть навсегда: DELETE /forget", False)

        size_mb = 0
        if BACKEND == "postgres":
            try:
                size_mb = round(float(con.execute(
                    "SELECT pg_database_size(current_database()) sz").fetchone()["sz"])
                    / (1024 * 1024), 1)
            except DB_ERRORS as exc:
                LOG.debug("doctor: pg_database_size failed: %s", exc)
        else:
            try:
                size_mb = round(os.path.getsize(DB_PATH) / (1024 * 1024), 1)
            except OSError as exc:
                LOG.debug("doctor: database file size failed: %s", exc)
        add("size", True,
            f"база {size_mb} МБ, фактов {facts}, живых {live}, в архиве {archived}",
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


@app.get("/llm/status", dependencies=[Depends(require_token)])
def llm_status():
    """Состояние LLM-консолидации без раскрытия ключа/URL/промптов."""
    con = _conn()
    try:
        states = {str(r["state"]): int(r["c"]) for r in con.execute(
            "SELECT state, count(*) c FROM llm_job GROUP BY state")}
        last = con.execute("SELECT * FROM llm_job ORDER BY id DESC LIMIT 1").fetchone()
        last_item = None
        if last is not None:
            last_item = {k: last[k] for k in
                         ("id", "kind", "fact_id", "state", "tries", "err", "created_at",
                          "started_at", "finished_at", "next_try_at")}
        cursor = _meta_get(con, "llm_dream_topic_cursor")
    finally:
        con.close()
    return {"ok": True, "enabled": LLM_ENABLED, "auto": bool(LLM_ENABLED and LLM_AUTO),
            "provider_configured": bool(LLM_URL and LLM_MODEL),
            "model": LLM_MODEL if LLM_ENABLED else "",
            "queue": states, "last_job": last_item,
            "dream_every": LLM_DREAM_EVERY or None,
            "dream_topic_cursor": cursor,
            "min_confidence": LLM_MIN_CONF,
            "candidates": LLM_CANDIDATES}


@app.get("/llm/jobs", dependencies=[Depends(require_token)])
def llm_jobs(limit: int = Query(50, ge=1, le=500),
             state: str = Query("", max_length=16),
             kind: str = Query("", max_length=16)):
    """Аудит запусков LLM: решение, причина, id кандидатов и результат."""
    sql = "SELECT * FROM llm_job"
    where: list[str] = []
    params: list = []
    if state.strip():
        where.append("state=?"); params.append(state.strip())
    if kind.strip():
        where.append("kind=?"); params.append(kind.strip())
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    con = _conn()
    try:
        total = con.execute("SELECT count(*) c FROM llm_job").fetchone()["c"]
        items = []
        for row in con.execute(sql, tuple(params)):
            d = dict(row)
            try:
                d["result"] = json.loads(d.get("result") or "{}")
            except ValueError:
                d["result"] = {}
            items.append(d)
    finally:
        con.close()
    return {"ok": True, "count": len(items), "total": int(total), "items": items}


@app.post("/llm/consolidate", dependencies=[Depends(require_token)])
async def llm_consolidate(fact_id: int = Query(..., ge=1),
                          dry_run: bool = Query(False)):
    """Консолидировать один факт через LLM (dry_run только спрашивает модель).

    Синхронный по вызову, но не по умолчанию для /remember: обычная запись
    ставит задание в очередь, а этот эндпоинт удобен для аудита и отладки.
    """
    if not LLM_ENABLED:
        raise HTTPException(status_code=503, detail="LLM не настроена")
    con = _conn()
    try:
        exists = con.execute("SELECT id FROM facts WHERE id=?", (int(fact_id),)).fetchone()
    finally:
        con.close()
    if exists is None:
        raise HTTPException(status_code=404, detail="факт не найден")
    async with _llm_lock:
        if dry_run:
            try:
                res = await _llm_consolidate_fact(int(fact_id), dry_run=True)
            except LLMError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from None
            return {"ok": True, **res}
        job_id = _llm_start_job("consolidate", int(fact_id))
        try:
            res = await _llm_consolidate_fact(int(fact_id), dry_run=False)
        except Exception as exc:
            msg = str(exc) if isinstance(exc, LLMError) else type(exc).__name__
            await asyncio.to_thread(_llm_finish_job, job_id, None, msg, False)
            code = 502 if isinstance(exc, LLMError) else 500
            raise HTTPException(status_code=code, detail=msg) from None
        await asyncio.to_thread(_llm_finish_job, job_id, res, "", False)
    return {"ok": True, "job_id": job_id, **res}


@app.post("/llm/dream", dependencies=[Depends(require_token)])
async def llm_dream(dry_run: bool = Query(False)):
    """Один Dream-проход по очередной теме (dry_run показывает предложения)."""
    if not LLM_ENABLED:
        raise HTTPException(status_code=503, detail="LLM не настроена")
    async with _llm_lock:
        if dry_run:
            try:
                res = await _llm_dream_run(dry_run=True)
            except LLMError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from None
            return {"ok": True, **res}
        job_id = _llm_start_job("dream", 0)
        try:
            res = await _llm_dream_run(dry_run=False)
        except Exception as exc:
            msg = str(exc) if isinstance(exc, LLMError) else type(exc).__name__
            await asyncio.to_thread(_llm_finish_job, job_id, None, msg, False)
            code = 502 if isinstance(exc, LLMError) else 500
            raise HTTPException(status_code=code, detail=msg) from None
        await asyncio.to_thread(_llm_finish_job, job_id, res, "", False)
    return {"ok": True, "job_id": job_id, **res}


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
                          "AND archived_at='' "
                          "AND coalesce(review_after,'')<>'' AND review_after<=?",
                          (_now(),)).fetchone()["c"]
    finally:
        con.close()
    next_run_in = None
    if ANAMNESIS_MAINTENANCE_EVERY > 0 and rows:
        try:
            last = datetime.fromisoformat(rows[0]["started_at"])
            nxt = last + timedelta(seconds=ANAMNESIS_MAINTENANCE_EVERY)
            next_run_in = max(0, int((nxt - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError):
            next_run_in = None
    return {"ok": True, "runs": rows,
            "every_seconds": ANAMNESIS_MAINTENANCE_EVERY or None,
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
                                   confidence=1.0, note=body.note or "",
                                   source="manual")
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
            row = con.execute("SELECT * FROM fact_link WHERE id=?", (int(id),)).fetchone()
            updated = con.execute(
                "UPDATE fact_link SET invalid_at=? WHERE id=? AND invalid_at IS NULL",
                (_now(), int(id))).rowcount
            if updated and row is not None:
                try:
                    _graph_link_sync(con, int(row["src_id"]), int(row["dst_id"]),
                                     str(row["kind"]), invalidate=True)
                except DB_ERRORS:
                    _bump("graph_sync_failed")
            con.commit()
    finally:
        con.close()
    return {"ok": True, "updated": updated}


@app.get("/links", dependencies=[Depends(require_token)])
def links(id: int = Query(..., ge=1), limit: int = Query(50, ge=1, le=200)):
    """Связи записи в обе стороны."""
    con = _conn()
    try:
        center = con.execute("SELECT archived_at FROM facts WHERE id=?",
                             (int(id),)).fetchone()
        if center is not None and (center["archived_at"] or ""):
            return {"ok": True, "id": int(id), "count": 0, "links": []}
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM fact_link WHERE invalid_at IS NULL "
            "AND (src_id=? OR dst_id=?) ORDER BY confidence DESC, id DESC LIMIT ?",
            (int(id), int(id), limit))]
        shown = []
        for row in rows:
            other = int(row["dst_id"]) if int(row["src_id"]) == int(id) else int(row["src_id"])
            fact = con.execute("SELECT id, topic, text, archived_at FROM facts WHERE id=?",
                               (other,)).fetchone()
            if fact is not None and (fact["archived_at"] or ""):
                continue
            row["direction"] = "out" if int(row["src_id"]) == int(id) else "in"
            row["other"] = {"id": other,
                            "topic": (fact["topic"] if fact else ""),
                            "text": ((fact["text"] or "")[:160] if fact else "")}
            shown.append(row)
        rows = shown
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
        center = con.execute("SELECT archived_at FROM facts WHERE id=?",
                             (int(id),)).fetchone()
        if center is not None and (center["archived_at"] or ""):
            return {"ok": True, "id": int(id), "count": 0, "items": []}
        items = []
        for row in con.execute(sql, tuple(params)):
            row = dict(row)
            other = int(row["dst_id"]) if int(row["src_id"]) == int(id) else int(row["src_id"])
            fact = con.execute(
                "SELECT id, topic, kind, text FROM facts WHERE id=? "
                "AND invalid_at IS NULL AND archived_at=''",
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
def conflicts(limit: int = Query(20, ge=1, le=200),
              status: str = Query("open", max_length=16)):
    """Карточки конфликтов. status=open|resolved|dismissed|all (по умолчанию open)."""
    wanted = (status or "open").strip().lower()
    if wanted not in {"open", "resolved", "dismissed", "all"}:
        raise HTTPException(status_code=400,
                            detail="status: open|resolved|dismissed|all")
    con = _conn()
    try:
        sql = "SELECT * FROM fact_conflict"
        params: list = []
        if wanted != "all":
            sql += " WHERE status=?"
            params.append(wanted)
        sql += " ORDER BY confidence DESC, id DESC LIMIT ?"
        params.append(int(limit))
        rows = [dict(r) for r in con.execute(sql, tuple(params))]
        items = []
        for row in rows:
            facts = {int(r["id"]): dict(r) for r in con.execute(
                "SELECT id, topic, kind, text, invalid_at, archived_at FROM facts "
                "WHERE id IN (?,?)",
                (int(row["fact_a"]), int(row["fact_b"])))}
            a, b = facts.get(int(row["fact_a"])), facts.get(int(row["fact_b"]))
            if not a or not b:
                continue
            if wanted == "open" and (a["invalid_at"] or b["invalid_at"]
                                     or a["archived_at"] or b["archived_at"]):
                continue
            link = con.execute(
                "SELECT id FROM fact_link WHERE kind='contradicts' AND "
                "((src_id=? AND dst_id=?) OR (src_id=? AND dst_id=?)) "
                "ORDER BY id DESC LIMIT 1",
                (int(row["fact_a"]), int(row["fact_b"]),
                 int(row["fact_b"]), int(row["fact_a"]))).fetchone()
            item = dict(row)
            item["id"] = int(item["id"])
            item["link_id"] = int(link["id"]) if link else None
            for key, side in (("a", a), ("b", b)):
                item[key] = {k: side[k] for k in ("id", "topic", "kind", "invalid_at")}
                item[key]["text"] = (side["text"] or "")[:240]
            items.append(item)
    finally:
        con.close()
    return {"ok": True, "count": len(items), "items": items, "status": wanted}


@app.post("/conflicts/{conflict_id}/resolve", dependencies=[Depends(require_token)])
def conflict_resolve(conflict_id: int, body: ConflictResolveIn):
    """Разрешить конфликт: keep_a/keep_b (погасить проигравшего), both, dismiss."""
    action = (body.action or "").strip().lower()
    if action not in {"keep_a", "keep_b", "both", "dismiss"}:
        raise HTTPException(status_code=400, detail="action: keep_a|keep_b|both|dismiss")
    con = _conn()
    try:
        with _lock:
            row = con.execute("SELECT * FROM fact_conflict WHERE id=?",
                              (int(conflict_id),)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="конфликт не найден")
            if row["status"] != "open":
                raise HTTPException(status_code=409,
                                    detail=f"конфликт уже в статусе {row['status']}")
            a, b = int(row["fact_a"]), int(row["fact_b"])
            now = _now()
            winner = loser = None
            if action in {"keep_a", "keep_b"}:
                winner, loser = (a, b) if action == "keep_a" else (b, a)
                # Погасить проигравшего, только если он ещё жив. История и
                # связи остаются; выбор пишется в superseded_by и журнал.
                old = con.execute("SELECT revision_count FROM facts WHERE id=?",
                                  (winner,)).fetchone()
                con.execute(
                    "UPDATE facts SET invalid_at=?, superseded_by=? "
                    "WHERE id=? AND invalid_at IS NULL", (now, winner, loser))
                _link_upsert(con, winner, loser, "supersedes", 1.0,
                             f"разрешён конфликт #{conflict_id}: выбран этот факт",
                             "manual")
                con.execute(
                    "UPDATE facts SET revision_count=CASE WHEN revision_count < ? "
                    "THEN ? ELSE revision_count END WHERE id=?",
                    (int(old["revision_count"] or 0) + 1 if old else 1,
                     int(old["revision_count"] or 0) + 1 if old else 1, winner))
            new_status = "dismissed" if action == "dismiss" else "resolved"
            note = (body.note or "").strip()[:500]
            con.execute(
                "UPDATE fact_conflict SET status=?, resolution=?, resolution_note=?, "
                "resolved_at=?, updated_at=? WHERE id=?",
                (new_status, action, note, now, now, int(conflict_id)))
            _log_consolidation(con, "conflict-resolve", a, b, row["confidence"],
                               f"{action}: {note}"[:500])
            con.commit()
            updated = dict(con.execute("SELECT * FROM fact_conflict WHERE id=?",
                                       (int(conflict_id),)).fetchone())
    finally:
        con.close()
    return {"ok": True, "conflict": updated, "winner_id": winner, "loser_id": loser,
            "action": action}


def _graph_resolve_token(con: sqlite3.Connection, token: str,
                         kind_hint: str = "concept") -> int:
    """'fact:<id>' или имя сущности → id узла (создаёт сущность при необходимости)."""
    token = (token or "").strip()
    m = re.fullmatch(r"fact:(\d+)", token)
    if m:
        node = _graph_ensure_fact_node(con, int(m.group(1)))
        if node is None:
            raise HTTPException(status_code=404, detail="факт не найден")
        return node
    name = token[len("entity:"):] if token.startswith("entity:") else token
    norm = _enorm(name)
    if not norm:
        raise HTTPException(status_code=400, detail="пустое имя узла")
    key = "entity:" + norm
    row = con.execute("SELECT id FROM graph_node WHERE key=?", (key,)).fetchone()
    if row is not None:
        return int(row["id"])
    return _graph_node_upsert(con, key, _graph_node_kind(kind_hint, "concept"), norm)


@app.post("/graph/node", dependencies=[Depends(require_token)])
def graph_node_create(body: GraphNodeIn):
    """Создать типизированный узел (идемпотентно по нормализованному имени)."""
    kind = _graph_node_kind(body.kind, "concept")
    if kind == "fact":
        raise HTTPException(status_code=400, detail="fact-узлы создаются фактами")
    norm = _enorm(body.name)
    if not norm:
        raise HTTPException(status_code=400, detail="пустое имя узла")
    con = _conn()
    try:
        with _lock:
            nid = _graph_node_upsert(con, "entity:" + norm, kind, norm)
            con.commit()
        node = dict(con.execute("SELECT * FROM graph_node WHERE id=?", (nid,)).fetchone())
    finally:
        con.close()
    return {"ok": True, "node": node}


@app.post("/graph/edge", dependencies=[Depends(require_token)])
def graph_edge_create(body: GraphEdgeIn):
    """Создать типизированное ребро. Если оба конца — факты, зеркалить в fact_link."""
    kind = (body.kind or "").strip().lower()
    if kind not in GRAPH_RELATIONS or kind == "mentions":
        raise HTTPException(status_code=400,
                            detail="kind: " + ", ".join(sorted(GRAPH_RELATIONS - {"mentions"})))
    con = _conn()
    try:
        with _lock:
            src = _graph_resolve_token(con, body.src)
            dst = _graph_resolve_token(con, body.dst)
            if src == dst:
                raise HTTPException(status_code=400, detail="src и dst совпадают")
            srow = con.execute("SELECT * FROM graph_node WHERE id=?", (src,)).fetchone()
            drow = con.execute("SELECT * FROM graph_node WHERE id=?", (dst,)).fetchone()
            edge_id = None
            if srow and drow and srow["fact_id"] and drow["fact_id"]:
                lid = _link_upsert(con, int(srow["fact_id"]), int(drow["fact_id"]),
                                   kind, body.confidence, body.evidence, "manual")
                if lid:
                    graph = con.execute(
                        "SELECT id FROM graph_edge WHERE src_id=? AND dst_id=? AND kind=? "
                        "AND fact_id=0 AND invalid_at IS NULL ORDER BY id DESC LIMIT 1",
                        (src, dst, kind)).fetchone()
                    if graph is None and kind == "related":
                        graph = con.execute(
                            "SELECT id FROM graph_edge WHERE src_id=? AND dst_id=? AND kind=? "
                            "AND fact_id=0 AND invalid_at IS NULL ORDER BY id DESC LIMIT 1",
                            (dst, src, kind)).fetchone()
                    edge_id = int(graph["id"]) if graph else None
            else:
                edge_id = _graph_edge_upsert(con, src, dst, kind, 0,
                                             body.confidence, body.evidence)
            con.commit()
    finally:
        con.close()
    return {"ok": True, "id": edge_id, "src_id": src, "dst_id": dst, "kind": kind}


@app.delete("/graph/edge", dependencies=[Depends(require_token)])
def graph_edge_delete(id: int = Query(..., ge=1)):
    con = _conn()
    try:
        with _lock:
            row = con.execute("SELECT * FROM graph_edge WHERE id=?", (int(id),)).fetchone()
            updated = con.execute(
                "UPDATE graph_edge SET invalid_at=?, updated_at=? "
                "WHERE id=? AND invalid_at IS NULL", (_now(), _now(), int(id))).rowcount
            if updated and row is not None and int(row["fact_id"] or 0) == 0:
                # Зеркальное fact_link между фактами тоже мягко снимаем.
                s = con.execute("SELECT fact_id FROM graph_node WHERE id=?",
                                (int(row["src_id"]),)).fetchone()
                d = con.execute("SELECT fact_id FROM graph_node WHERE id=?",
                                (int(row["dst_id"]),)).fetchone()
                if s and d and s["fact_id"] and d["fact_id"]:
                    con.execute(
                        "UPDATE fact_link SET invalid_at=? WHERE invalid_at IS NULL "
                        "AND kind=? AND src_id=? AND dst_id=?",
                        (_now(), row["kind"], int(s["fact_id"]), int(d["fact_id"])))
            con.commit()
    finally:
        con.close()
    return {"ok": True, "updated": updated}


@app.get("/graph/search", dependencies=[Depends(require_token)])
def graph_search(q: str = Query(..., min_length=1, max_length=200),
                 kind: str = Query("", max_length=32),
                 limit: int = Query(20, ge=1, le=100)):
    needle = "%" + q.strip().lower().replace("%", "").replace("_", "") + "%"
    sql = ("SELECT n.*, (SELECT count(*) FROM graph_edge e WHERE e.invalid_at IS NULL "
           "AND (e.src_id=n.id OR e.dst_id=n.id)) AS degree FROM graph_node n "
           "WHERE (lower(n.name) LIKE ? OR lower(n.key) LIKE ?)")
    params: list = [needle, needle]
    if kind.strip():
        sql += " AND n.kind=?"
        params.append(_graph_node_kind(kind))
    sql += " ORDER BY degree DESC, n.id LIMIT ?"
    params.append(int(limit))
    con = _conn()
    try:
        items = [dict(r) for r in con.execute(sql, tuple(params))]
    finally:
        con.close()
    return {"ok": True, "count": len(items), "items": items}


@app.get("/graph/node/{node_id}", dependencies=[Depends(require_token)])
def graph_node_get(node_id: int, limit: int = Query(100, ge=1, le=500)):
    con = _conn()
    try:
        info = _graph_node_info(con, [int(node_id)]).get(int(node_id))
        if info is None:
            raise HTTPException(status_code=404, detail="узел не найден")
        edges = []
        for r in con.execute(
                "SELECT * FROM graph_edge WHERE invalid_at IS NULL "
                "AND (src_id=? OR dst_id=?) ORDER BY confidence DESC, id DESC LIMIT ?",
                (int(node_id), int(node_id), int(limit))):
            d = dict(r)
            other = int(d["dst_id"]) if int(d["src_id"]) == int(node_id) else int(d["src_id"])
            ninfo = _graph_node_info(con, [other]).get(other)
            if ninfo:
                d["direction"] = "out" if int(d["src_id"]) == int(node_id) else "in"
                d["neighbor"] = {k: ninfo.get(k) for k in
                                 ("id", "key", "kind", "name", "fact_id", "live")}
            edges.append(d)
        fact = None
        if info.get("fact_id"):
            fr = con.execute("SELECT * FROM facts WHERE id=?", (int(info["fact_id"]),)).fetchone()
            if fr:
                fact = dict(fr)
                fact["text"] = _shorten(fact.get("text") or "", 400)
    finally:
        con.close()
    return {"ok": True, "node": info, "fact": fact, "edges": edges,
            "count": len(edges)}


@app.get("/graph/neighbors", dependencies=[Depends(require_token)])
def graph_neighbors(id: int = Query(..., ge=1),
                    hops: int = Query(1, ge=1, le=4),
                    limit: int = Query(50, ge=1, le=500),
                    directed: bool = Query(False),
                    relation: str = Query("", max_length=32)):
    if relation.strip() and relation.strip() not in GRAPH_RELATIONS:
        raise HTTPException(status_code=400,
                            detail="relation: " + ", ".join(sorted(GRAPH_RELATIONS)))
    con = _conn()
    try:
        if _graph_node_info(con, [int(id)]).get(int(id)) is None:
            raise HTTPException(status_code=404, detail="узел не найден")
        walk = _graph_walk(con, [int(id)], int(hops), directed=directed,
                           kinds={relation.strip()} if relation.strip() else None,
                           live_only=True, limit_nodes=int(limit) + 1)
        info = _graph_node_info(con, list(walk))
        items = []
        for nid, n in info.items():
            step = walk[nid]
            items.append({**n, "distance": int(step["distance"]),
                          "via_node": step["prev"], "via_edge_id": step["edge_id"],
                          "via_edge_kind": step["edge_kind"],
                          "via_confidence": step["confidence"]})
        items.sort(key=lambda x: (x["distance"], -x["via_confidence"], x["id"]))
        items = items[:int(limit)]
    finally:
        con.close()
    return {"ok": True, "id": int(id), "hops": int(hops), "count": len(items),
            "items": items}


@app.get("/graph/path", dependencies=[Depends(require_token)])
def graph_path(src: int = Query(..., ge=1), dst: int = Query(..., ge=1),
               max_hops: int = Query(4, ge=1, le=4),
               directed: bool = Query(False),
               relation: str = Query("", max_length=32)):
    """Кратчайший путь между узлами (BFS, до 4 шагов)."""
    if relation.strip() and relation.strip() not in GRAPH_RELATIONS:
        raise HTTPException(status_code=400,
                            detail="relation: " + ", ".join(sorted(GRAPH_RELATIONS)))
    con = _conn()
    try:
        known = _graph_node_info(con, [int(src), int(dst)])
        if int(src) not in known or int(dst) not in known:
            raise HTTPException(status_code=404, detail="узел не найден")
        walk = _graph_walk(con, [int(src)], int(max_hops), directed=directed,
                           kinds={relation.strip()} if relation.strip() else None,
                           live_only=True, limit_nodes=500)
        if int(dst) not in walk:
            return {"ok": True, "found": False, "src": int(src), "dst": int(dst),
                    "distance": None, "node_ids": [], "edges": [], "nodes": []}
        chain = []
        cur = int(dst)
        while cur != int(src) and walk[cur]["prev"] is not None:
            step = walk[cur]
            chain.append({"src": int(step["prev"]), "dst": cur,
                          "edge_id": step["edge_id"], "kind": step["edge_kind"],
                          "confidence": step["confidence"]})
            cur = int(step["prev"])
        chain.reverse()
        node_ids = [int(src)] + [e["dst"] for e in chain]
        infos = _graph_node_info(con, node_ids)
        nodes = [{k: infos[i].get(k) for k in
                  ("id", "key", "kind", "name", "fact_id", "live")}
                 for i in node_ids if i in infos]
    finally:
        con.close()
    return {"ok": True, "found": True, "src": int(src), "dst": int(dst),
            "distance": len(chain), "node_ids": node_ids, "edges": chain, "nodes": nodes}


@app.get("/graph/facts", dependencies=[Depends(require_token)])
def graph_facts(id: int = Query(..., ge=1), limit: int = Query(50, ge=1, le=500),
                include_invalid: bool = Query(False),
                include_archived: bool = Query(False)):
    """Факты, связанные с узлом (для сущности — все упоминания).

    Архивные факты скрыты, пока явно не запрошен ``include_archived=true``.
    """
    con = _conn()
    try:
        info = _graph_node_info(con, [int(id)]).get(int(id))
        if info is None:
            raise HTTPException(status_code=404, detail="узел не найден")
        ids: list[int] = []
        if info.get("fact_id"):
            ids.append(int(info["fact_id"]))
        for r in con.execute(
                "SELECT DISTINCT gn.fact_id FROM graph_edge e JOIN graph_node gn ON "
                "gn.id=CASE WHEN e.src_id=? THEN e.dst_id ELSE e.src_id END "
                "WHERE (e.src_id=? OR e.dst_id=?) AND e.invalid_at IS NULL "
                "AND gn.fact_id IS NOT NULL", (int(id), int(id), int(id))):
            fid = int(r["fact_id"])
            if fid not in ids:
                ids.append(fid)
        if not ids:
            return {"ok": True, "id": int(id), "count": 0, "items": []}
        marks = ",".join("?" * len(ids))
        sql = (f"SELECT id, topic, kind, text, invalid_at, source, updated_at, "
               f"occurred_at, "
               f"archived_at FROM facts WHERE id IN ({marks})")
        if not include_invalid:
            sql += " AND invalid_at IS NULL"
        if not include_archived:
            sql += " AND archived_at=''"
        sql += " LIMIT ?"
        items = []
        for r in con.execute(sql, (*ids, int(limit))):
            d = dict(r)
            d["text"] = _shorten(d.get("text") or "", 300)
            items.append(d)
    finally:
        con.close()
    return {"ok": True, "id": int(id), "count": len(items), "items": items}


@app.get("/graph/stats", dependencies=[Depends(require_token)])
def graph_stats():
    con = _conn()
    try:
        nodes = con.execute("SELECT count(*) c FROM graph_node").fetchone()["c"]
        edges = con.execute("SELECT count(*) c FROM graph_edge WHERE invalid_at IS NULL").fetchone()["c"]
        by_kind = {str(r["kind"]): int(r["c"]) for r in con.execute(
            "SELECT kind, count(*) c FROM graph_node GROUP BY kind ORDER BY c DESC")}
        by_rel = {str(r["kind"]): int(r["c"]) for r in con.execute(
            "SELECT kind, count(*) c FROM graph_edge WHERE invalid_at IS NULL "
            "GROUP BY kind ORDER BY c DESC")}
        pending = con.execute(
            "SELECT count(*) c FROM facts f LEFT JOIN graph_node gn ON gn.fact_id=f.id "
            "WHERE gn.id IS NULL AND f.archived_at='' AND f.kind NOT IN (?,?,?)",
            tuple(sorted(TRACE_KINDS))).fetchone()["c"]
        conflicts_open = con.execute(
            "SELECT count(*) c FROM fact_conflict WHERE status='open'").fetchone()["c"]
    finally:
        con.close()
    return {"ok": True, "nodes": int(nodes), "edges": int(edges),
            "nodes_by_kind": by_kind, "edges_by_kind": by_rel,
            "pending_facts": int(pending), "open_conflicts": int(conflicts_open)}


@app.post("/graph/backfill", dependencies=[Depends(require_token)])
async def graph_backfill(max_batches: int = Query(5, ge=1, le=100)):
    """Достроить граф для существующих фактов; идемпотентно, порциями."""
    return {"ok": True, **await asyncio.to_thread(_graph_backfill,
                                                 GRAPH_BACKFILL_BATCH, int(max_batches))}


@app.get("/stale", dependencies=[Depends(require_token)])
def stale(limit: int = Query(50, ge=1, le=1000),
          topic: str = Query("", max_length=200)):
    """Живые записи, у которых срок перепроверки прошёл (старые, но не мёртвые)."""
    now = _now()
    where = ("WHERE invalid_at IS NULL AND coalesce(review_after,'')<>'' "
             "AND review_after <= ? AND archived_at=''")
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
    if path.startswith("memfs://"):
        raise HTTPException(400, {"code": "memfs_owned",
                                  "message": "memfs source is owned by markdown"})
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
    agent_id: str = "",
    episode_id: str = "",
):
    """Проставить срок задним числом следовым записям — архив, не удаление.

    TTL работает только для новых записей: ставить `expires_at` старым фактам
    при миграции значило бы разом погасить часть памяти, которую никто не просил
    трогать. Это отдельное решение и отдельный вызов, по умолчанию `dry_run`.

    Записи не удаляются: у них появляется `expires_at`, и дальше их не видно в
    выдаче, но `/source`, `sqlite3` и повторный `/expire` с `days` побольше
    вернут их обратно. `pinned` не трогаем — закреплённое переживает срок.

    `agent_id`/`episode_id` сужают выборку до области: без них — весь store
    (в пределах тенанта/профиля/команды токена), с ними — только записи этой
    области. Требуется право записи (роль editor/admin), как и раньше.
    """
    kl = [k.strip() for k in kinds.split(",") if k.strip()]
    if not kl:
        raise HTTPException(status_code=400, detail="give kinds")
    scope_agent = _agent_id_arg(agent_id)
    scope_episode = _episode_id_arg(episode_id)
    scope_sql = ""
    scope_args: list = []
    if scope_agent:
        scope_sql += " AND agent_id=?"
        scope_args.append(scope_agent)
    if scope_episode:
        scope_sql += " AND episode_id=?"
        scope_args.append(scope_episode)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    marks = ",".join("?" * len(kl))
    con = _conn()
    try:
        where = (f"kind IN ({marks}) AND pinned=0 "
                 f"AND source<>'memfs' "
                 f"AND archived_at='' "
                 f"AND (expires_at IS NULL OR expires_at='') AND created_at < ?"
                 + scope_sql)
        args = [*kl, cutoff, *scope_args]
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
            row = con.execute("SELECT source, archived_at FROM facts WHERE id=?",
                              (id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="no such fact")
            if (row["source"] or "") == "memfs":
                raise HTTPException(409, {"code": "memfs_owned",
                                          "message": "memfs fact is owned by markdown"})
            if (row["archived_at"] or ""):
                raise HTTPException(409, {"code": "archived",
                                          "message": "fact is archived; POST /restore first"})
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
async def forget(id: int | None = None, topic: str | None = None,
                 agent_id: str = "", episode_id: str = "",
                 dry_run: bool = Query(False)):
    """Жёстко стереть запись или тему. `dry_run=true` только показывает, что уйдёт.

    Это не архив: /forget физически удаляет строки facts и их следы (векторы,
    ключи, сущности, ссылки, sha) — в том числе уже архивные записи. Обратимая
    альтернатива — POST /archive; вернуть ошибочно забытое можно только из
    резервной копии.

    `agent_id` и/или `episode_id` задают область: удаляются только записи
    этой области внутри текущего стора (тенант/профиль/команда по токену).
    Селектор обязателен: id, topic или хотя бы одна область. Если id/topic
    указывает на запись вне области, она не удаляется (deleted=0).
    """
    scope_agent = _agent_id_arg(agent_id)
    scope_episode = _episode_id_arg(episode_id)
    if id is None and not topic and not (scope_agent or scope_episode):
        raise HTTPException(
            status_code=400, detail="give id, topic, agent_id or episode_id")
    scope_sql = ""
    scope_args: list = []
    if scope_agent:
        scope_sql += " AND agent_id=?"
        scope_args.append(scope_agent)
    if scope_episode:
        scope_sql += " AND episode_id=?"
        scope_args.append(scope_episode)
    con = _conn()
    deleted = 0
    ids: list[int] = []
    try:
        with _lock:
            if id is not None:
                where_sql, where_args = "id=?" + scope_sql, [id, *scope_args]
            elif topic:
                where_sql, where_args = "topic=?" + scope_sql, [topic, *scope_args]
            else:
                where_sql, where_args = "1=1" + scope_sql, list(scope_args)
            rows = con.execute(
                f"SELECT id, source FROM facts WHERE {where_sql} ORDER BY id",
                where_args).fetchall()
            ids = [int(r["id"]) for r in rows]
            if any((r["source"] or "") == "memfs" for r in rows):
                raise HTTPException(409, {"code": "memfs_owned",
                                          "message": "memfs fact is owned by markdown"})
            if dry_run:
                return {"ok": True, "dry_run": True, "would_delete": len(ids),
                        "count": len(ids), "ids": ids[:100],
                        "truncated": len(ids) > 100}
            cur = con.execute(f"DELETE FROM facts WHERE {where_sql}", where_args)
            deleted = cur.rowcount
            con.commit()
            for fid in ids:
                try:
                    con.execute("DELETE FROM fact_meta WHERE fact_id=?", (fid,))
                except Exception as exc:
                    _log_best_effort(f"delete fact_meta fact_id={fid}", exc)
                try:
                    # В vec0 нет колонки rowid — только объявленный PRIMARY KEY.
                    con.execute("DELETE FROM fact_vec WHERE fact_id=?", (fid,))
                except Exception as exc:
                    _log_best_effort(f"delete fact_vec fact_id={fid}", exc)
                try:
                    con.execute("DELETE FROM fact_keys WHERE fact_id=?", (fid,))
                except Exception as exc:
                    _log_best_effort(f"delete fact_keys fact_id={fid}", exc)
                try:
                    con.execute("DELETE FROM fact_entity WHERE fact_id=?", (fid,))
                except Exception as exc:
                    _log_best_effort(f"delete fact_entity fact_id={fid}", exc)
                try:
                    con.execute("DELETE FROM fact_link WHERE src_id=? OR dst_id=?",
                                (fid, fid))
                except Exception as exc:
                    _log_best_effort(f"delete fact_link fact_id={fid}", exc)
                try:
                    # sha-строка переживала удаление: повторная запись того же
                    # текста не могла занять своё место в fact_hash и теряла
                    # sha-дедуп навсегда.
                    con.execute("DELETE FROM fact_hash WHERE fact_id=?", (fid,))
                except Exception as exc:
                    _log_best_effort(f"delete fact_hash fact_id={fid}", exc)
            try:
                _graph_purge(con, ids)
            except Exception as exc:
                _log_best_effort("graph purge", exc)
            _cleanup_profile_timeline(con)
            con.commit()
    finally:
        con.close()
    return {"ok": True, "deleted": deleted, "count": deleted}


def _parse_fact_ids(raw) -> list[int]:
    """Разобрать селектор id в список положительных id без повторов.

    Принимает строку ``"1,2,3"`` (запятая или точка с запятой), одно целое
    или список целых/строк — чтобы /archive и /restore одинаково работали и из
    query-параметров, и из JSON-тела.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, bool):
        raise HTTPException(status_code=400, detail="ids: ожидается список id")
    if isinstance(raw, int):
        parts = [str(raw)]
    elif isinstance(raw, str):
        parts = raw.replace(";", ",").split(",")
    elif isinstance(raw, (list, tuple, set)):
        parts = []
        for item in raw:
            if isinstance(item, bool):
                raise HTTPException(status_code=400, detail="ids: ожидается список id")
            if isinstance(item, int):
                parts.append(str(item))
            elif isinstance(item, str):
                parts.extend(item.replace(";", ",").split(","))
            else:
                raise HTTPException(status_code=400, detail="ids: ожидается список id")
    else:
        raise HTTPException(status_code=400, detail="ids: ожидается список id")
    out: list[int] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        try:
            fid = int(part)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="ids: ожидается список целых id через запятую") from None
        if fid < 1:
            raise HTTPException(status_code=400,
                                detail="ids: id должны быть положительными")
        if fid not in out:
            out.append(fid)
    return out


class ArchiveIn(BaseModel):
    """JSON-селектор для /archive и /restore (query-параметры тоже работают)."""

    ids: list[int] | int | str | None = None
    id: int | None = None
    topic: str = ""
    dry_run: bool | None = None


@app.post("/archive", dependencies=[Depends(require_token)])
def archive(ids: str = Query("", max_length=8000),
            id: int | None = None,
            topic: str = Query("", max_length=200),
            dry_run: bool = Query(False),
            body: ArchiveIn | None = None):
    """Обратимо убрать записи из рабочей памяти; POST /restore вернёт их.

    В отличие от DELETE /forget строки не удаляются: выставляется archived_at,
    и запись перестаёт участвовать в recall/источнике/дедупликации/уборке.
    `/forget` по-прежнему стирает физически, в том числе архивные записи.
    MemFS-факты принадлежат markdown — 409 memfs_owned, как у /forget.

    Селектор: `ids=1,2,3` (или `id=N`, или JSON `{"ids":[1,2]}`), и/или
    `topic=...` (все активные записи темы, включая погашенные/протухшие;
    селекторы объединяются). Уже архивные id попадают в `skipped`, отсутствующие
    — в `missing`. `dry_run=true` ничего не меняет.
    """
    id_list = _parse_fact_ids(ids)
    topic = (topic or "").strip()
    if id is not None:
        id_list.extend(_parse_fact_ids(id))
    if body is not None:
        id_list.extend(_parse_fact_ids(body.ids))
        if body.id is not None:
            id_list.extend(_parse_fact_ids(body.id))
        if (body.topic or "").strip():
            topic = body.topic.strip()
        if body.dry_run is not None:
            dry_run = bool(body.dry_run)
    seen_ids: set[int] = set()
    id_list = [x for x in id_list if not (x in seen_ids or seen_ids.add(x))]
    if not id_list and not topic:
        raise HTTPException(status_code=400, detail="give ids or topic")
    con = _conn()
    archived = 0
    targets: list[int] = []
    skipped: list[int] = []
    try:
        with _lock:
            conds: list[str] = []
            params: list = []
            if id_list:
                conds.append(f"id IN ({','.join('?' * len(id_list))})")
                params.extend(id_list)
            if topic:
                conds.append("topic=?")
                params.append(topic)
            rows = con.execute(
                "SELECT id, source, archived_at FROM facts WHERE "
                + " OR ".join(conds) + " ORDER BY id", tuple(params)).fetchall()
            found = {int(r["id"]) for r in rows}
            missing = [x for x in id_list if x not in found]
            targets = sorted(int(r["id"]) for r in rows if not (r["archived_at"] or ""))
            skipped = sorted(int(r["id"]) for r in rows if (r["archived_at"] or ""))
            if any((r["source"] or "") == "memfs" for r in rows):
                raise HTTPException(409, {"code": "memfs_owned",
                                          "message": "memfs fact is owned by markdown"})
            if dry_run:
                return {"ok": True, "dry_run": True, "count": len(targets),
                        "would_archive": len(targets), "ids": targets,
                        "skipped": skipped, "missing": missing}
            if targets:
                stamp = _now()
                marks = ",".join("?" * len(targets))
                cur = con.execute(
                    f"UPDATE facts SET archived_at=? WHERE id IN ({marks}) "
                    "AND archived_at=''", (stamp, *targets))
                archived = int(cur.rowcount or 0)
                con.commit()
    finally:
        con.close()
    return {"ok": True, "dry_run": False, "count": archived, "archived": archived,
            "ids": targets, "skipped": skipped, "missing": missing}


@app.post("/restore", dependencies=[Depends(require_token)])
def restore(ids: str = Query("", max_length=8000),
            id: int | None = None,
            topic: str = Query("", max_length=200),
            dry_run: bool = Query(False),
            body: ArchiveIn | None = None):
    """Вернуть архивные записи в рабочую память (снять archived_at).

    Если для архивной записи уже есть активный дубль с тем же
    (topic, kind, text, source_path), запись не восстанавливается: пара
    попадает в `conflicts` как {id, active_id}, архивная строка остаётся в
    архиве. Селектор: `ids=1,2,3` или `topic=...`; `dry_run=true` только
    показывает план. MemFS-факты — 409 memfs_owned.
    """
    id_list = _parse_fact_ids(ids)
    topic = (topic or "").strip()
    if id is not None:
        id_list.extend(_parse_fact_ids(id))
    if body is not None:
        id_list.extend(_parse_fact_ids(body.ids))
        if body.id is not None:
            id_list.extend(_parse_fact_ids(body.id))
        if (body.topic or "").strip():
            topic = body.topic.strip()
        if body.dry_run is not None:
            dry_run = bool(body.dry_run)
    seen_ids: set[int] = set()
    id_list = [x for x in id_list if not (x in seen_ids or seen_ids.add(x))]
    if not id_list and not topic:
        raise HTTPException(status_code=400, detail="give ids or topic")
    con = _conn()
    targets: list[int] = []
    skipped: list[int] = []
    conflicts: list[dict] = []
    try:
        with _lock:
            conds: list[str] = []
            params: list = []
            if id_list:
                conds.append(f"id IN ({','.join('?' * len(id_list))})")
                params.extend(id_list)
            if topic:
                conds.append("topic=?")
                params.append(topic)
            rows = con.execute(
                "SELECT id, source, archived_at, topic, kind, text, source_path "
                "FROM facts WHERE " + " OR ".join(conds) + " ORDER BY id",
                tuple(params)).fetchall()
            found = {int(r["id"]) for r in rows}
            missing = [x for x in id_list if x not in found]
            if any((r["source"] or "") == "memfs" for r in rows):
                raise HTTPException(409, {"code": "memfs_owned",
                                          "message": "memfs fact is owned by markdown"})
            claimed: dict[tuple, int] = {}
            for r in rows:
                fid = int(r["id"])
                if not (r["archived_at"] or ""):
                    skipped.append(fid)
                    continue
                key = (r["topic"], r["kind"], r["text"], r["source_path"])
                active = con.execute(
                    "SELECT id FROM facts WHERE topic=? AND kind=? AND text=? "
                    "AND source_path=? AND archived_at='' LIMIT 1",
                    (r["topic"], r["kind"], r["text"], r["source_path"])).fetchone()
                if active is not None or key in claimed:
                    active_id = int(active["id"]) if active is not None else claimed[key]
                    conflicts.append({"id": fid, "active_id": active_id})
                    continue
                claimed[key] = fid
                targets.append(fid)
                if not dry_run:
                    con.execute(
                        "UPDATE facts SET archived_at='' WHERE id=? AND archived_at<>''",
                        (fid,))
            if dry_run:
                return {"ok": True, "dry_run": True, "count": len(targets),
                        "would_restore": len(targets), "ids": targets,
                        "skipped": skipped, "conflicts": conflicts,
                        "missing": missing}
            con.commit()
    finally:
        con.close()
    return {"ok": True, "dry_run": False, "count": len(targets),
            "restored": len(targets), "ids": targets,
            "skipped": skipped, "conflicts": conflicts, "missing": missing}


@app.post("/dedupe", dependencies=[Depends(require_token)])
def dedupe(apply: bool = Query(False), garbage: bool = Query(True),
           limit: int = Query(20000, ge=1, le=200000)):
    """Разовая уборка того, что уже накопилось.

    Группирует факты по нормализованному ключу (тот же текст без обёртки
    «U:»/«>» и без «[ran tool: …]») и оставляет одну запись из группы —
    самую длинную, при равенстве самую старую. С garbage=true дополнительно
    сносит записи, состоящие из вызовов тулов и оборванных ходов.

    Группа ограничена темой и kind: одинаковый текст в разных темах — разные
    утверждения. Архивные записи (archived_at<>'') не группируются, не
    удаляются и не считаются мусором; memfs-факты не трогаются, как раньше.
    """
    con = _conn()
    groups, victims = [], []
    try:
        ids_sql = ("string_agg(CAST(fact_id AS TEXT), ',' ORDER BY fact_id)"
                   if BACKEND == "postgres" else "group_concat(fact_id)")
        groups = con.execute(
            f"SELECT k.nkey, f.topic, f.kind, count(*) c, "
            f"{ids_sql.replace('fact_id', 'k.fact_id')} ids "
            "FROM fact_keys k JOIN facts f ON f.id=k.fact_id "
            "WHERE f.source<>'memfs' AND f.archived_at='' "
            "GROUP BY k.nkey, f.topic, f.kind HAVING count(*) > 1 "
            "ORDER BY count(*) DESC LIMIT ?", (limit,)
        ).fetchall()
        for g in groups:
            ids = [int(x) for x in str(g["ids"]).split(",") if x]
            rows = con.execute(
                f"SELECT id, length(text) l, pinned FROM facts "
                f"WHERE source<>'memfs' AND archived_at='' "
                f"AND id IN ({','.join('?'*len(ids))})",
                ids,
            ).fetchall()
            if len(rows) < 2:
                continue
            rows.sort(key=lambda r: (-(r["pinned"] or 0), -(r["l"] or 0), r["id"]))
            keep = rows[0]["id"]
            victims += [r["id"] for r in rows[1:]]
        if garbage:
            for r in con.execute(
                    "SELECT id, text, kind FROM facts "
                    "WHERE source<>'memfs' AND archived_at=''"):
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
                    con.execute(f"DELETE FROM fact_meta WHERE fact_id IN ({ph})", part)
                except Exception as exc:
                    _log_best_effort("prune fact_meta", exc)
                try:
                    con.execute(f"DELETE FROM fact_hash WHERE fact_id IN ({ph})", part)
                except Exception as exc:
                    _log_best_effort("prune fact_hash", exc)
                try:
                    con.execute(f"DELETE FROM fact_entity WHERE fact_id IN ({ph})", part)
                except Exception as exc:
                    _log_best_effort("prune fact_entity", exc)
                try:
                    con.execute(f"DELETE FROM fact_vec WHERE fact_id IN ({ph})", part)
                except Exception as exc:
                    _log_best_effort("prune fact_vec", exc)
                con.commit()
            _cleanup_profile_timeline(con)
            con.commit()
            if BACKEND != "postgres":
                con.execute("INSERT INTO facts_fts(facts_fts) VALUES('optimize')")
                con.commit()
    finally:
        con.close()
    return {"ok": True, "dry_run": False, "deleted": len(victims), "groups": len(groups)}


# --- навигация по коду --------------------------------------------------------

def _code_repo_or_404(con, repo: str) -> int:
    row = con.execute("SELECT id FROM code_repo WHERE name=?", (repo,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"code repo not found: {repo}")
    return int(row["id"])


def _code_clean_symbol(row) -> dict:
    d = _code_symbol_dict(row)
    d.pop("content", None)
    return d


def _code_search_data(con, repo: str, query: str, kind: str = "",
                      limit: int = 20) -> list[dict]:
    rid = _code_repo_or_404(con, repo)
    q = str(query or "").strip()
    limit = max(1, min(100, int(limit)))
    qt = identifier_tokens(q)[:16]
    base = _code_symbol_select() + "WHERE s.repo_id=? "
    params: list = [rid]
    if kind:
        base += "AND s.kind=? "
        params.append(kind)
    if qt:
        clauses = []
        for tok in qt:
            like = f"%{tok}%"
            clauses.append(
                "(LOWER(s.name) LIKE ? OR LOWER(s.qualified_name) LIKE ? "
                "OR LOWER(s.tokens) LIKE ? OR LOWER(s.docstring) LIKE ?)"
            )
            params.extend([like, like, like, like])
        base += "AND (" + " OR ".join(clauses) + ") "
    base += "ORDER BY s.is_exported DESC, s.id LIMIT ?"
    params.append(4000 if qt else limit)
    rows = con.execute(base, params).fetchall()
    qlow = q.lower()
    scored = []
    for row in rows:
        d = _code_clean_symbol(row)
        nl = str(d["name"]).lower()
        ql = str(d["qualified_name"]).lower()
        nt = set(identifier_tokens(d["name"]))
        stored = set(str(d.get("tokens", "")).split())
        doc = str(d.get("docstring", "")).lower()
        score = 0.0
        for tok in qt:
            if tok in nt:
                score += 5.0
            elif tok in ql:
                score += 3.0
            elif tok in stored:
                score += 2.0
            elif tok in doc:
                score += 1.0
            else:
                continue
        if qt:
            score /= max(1, len(qt)) * 5.0
        if qlow and (nl == qlow or ql == qlow):
            score += 1.0
        if d.get("is_exported"):
            score += 0.05
        if qt and score <= 0:
            continue
        d["score"] = round(score, 4)
        scored.append(d)
    if qt:
        scored.sort(key=lambda d: (
            -d["score"], 0 if d["name"].lower() == qlow or d["qualified_name"].lower() == qlow else 1,
            d["path"], d["start_line"], d["id"],
        ))
    return scored[:limit]


def _code_definition_data(con, repo: str, name: str, path: str = "",
                          limit: int = 10) -> list[dict]:
    rid = _code_repo_or_404(con, repo)
    target = str(name or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="name is required")
    limit = max(1, min(100, int(limit)))
    path = _code_norm_path(path) if path else ""
    variants = [(target, "s.name=? OR s.qualified_name=?"), ]
    sql = (
        _code_symbol_select() + "WHERE s.repo_id=? AND (s.name=? OR s.qualified_name=?) "
    )
    params: list = [rid, target, target]
    if path:
        sql += "AND f.path=? "
        params.append(path)
    sql += "ORDER BY s.is_exported DESC, s.id LIMIT ?"
    params.append(limit)
    rows = con.execute(sql, params).fetchall()
    if not rows:
        # Регистронезависимый fallback и хвост qualified-имени.
        tail = target.rsplit(".", 1)[-1]
        sql = _code_symbol_select() + (
            "WHERE s.repo_id=? AND (LOWER(s.name)=LOWER(?) "
            "OR LOWER(s.qualified_name)=LOWER(?) OR s.name=?) "
        )
        params = [rid, target, target, tail]
        if path:
            sql += "AND f.path=? "
            params.append(path)
        sql += "ORDER BY s.is_exported DESC, s.id LIMIT ?"
        params.append(limit)
        rows = con.execute(sql, params).fetchall()
    out = []
    for row in rows:
        d = _code_symbol_dict(row)
        code, trunc = _code_snippet(
            d.get("content", ""), d["start_line"], d["end_line"],
            max_lines=80, max_chars=4000,
        )
        d.pop("content", None)
        d["code"] = code
        d["truncated"] = trunc
        out.append(d)
    return out


def _code_outline_data(con, repo: str, path: str = "") -> dict:
    rid = _code_repo_or_404(con, repo)
    clean_path = _code_norm_path(path) if path else ""
    if not clean_path:
        files = con.execute(
            "SELECT f.path, f.language, f.line_count, f.content_hash, f.parse_error, "
            "(SELECT count(*) FROM code_symbol s WHERE s.file_id=f.id) AS symbol_count "
            "FROM code_file f WHERE f.repo_id=? ORDER BY f.path",
            (rid,),
        ).fetchall()
        return {
            "repo": repo, "files": [dict(r) for r in files], "symbols": [],
        }
    frow = con.execute(
        "SELECT id, path, language, line_count, content_hash, parse_error "
        "FROM code_file WHERE repo_id=? AND path=?",
        (rid, clean_path),
    ).fetchone()
    if not frow:
        raise HTTPException(status_code=404, detail=f"file not found: {clean_path}")
    rows = con.execute(
        _code_symbol_select() + "WHERE s.repo_id=? AND s.file_id=? "
        "ORDER BY s.start_line, s.end_line DESC, s.id",
        (rid, frow["id"]),
    ).fetchall()
    syms = [_code_clean_symbol(r) for r in rows]
    return {
        "repo": repo, "path": clean_path, "language": frow["language"],
        "line_count": frow["line_count"], "content_hash": frow["content_hash"],
        "parse_error": frow["parse_error"], "symbols": syms,
    }


def _code_symbol_by_id(con, repo: str, symbol_id: int) -> dict | None:
    rid = _code_repo_or_404(con, repo)
    row = con.execute(
        _code_symbol_select() + "WHERE s.repo_id=? AND s.id=?",
        (rid, int(symbol_id)),
    ).fetchone()
    if not row:
        return None
    d = _code_symbol_dict(row)
    code, trunc = _code_snippet(d.get("content", ""), d["start_line"], d["end_line"])
    d.pop("content", None)
    d["code"] = code
    d["truncated"] = trunc
    return d


def _code_find_root(con, repo: str, symbol: str = "", symbol_id: int = 0,
                    path: str = "") -> dict:
    rid = _code_repo_or_404(con, repo)
    if symbol_id:
        row = con.execute(
            _code_symbol_select() + "WHERE s.repo_id=? AND s.id=?",
            (rid, int(symbol_id)),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="symbol not found")
        return _code_clean_symbol(row)
    target = str(symbol or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="symbol or symbol_id is required")
    clean_path = _code_norm_path(path) if path else ""
    sql = (
        _code_symbol_select() + "WHERE s.repo_id=? AND (s.name=? OR s.qualified_name=?) "
    )
    params: list = [rid, target, target]
    if clean_path:
        sql += "AND f.path=? "
        params.append(clean_path)
    sql += "ORDER BY s.is_exported DESC, s.id LIMIT 1"
    row = con.execute(sql, params).fetchone()
    if not row and not clean_path:
        tail = target.rsplit(".", 1)[-1]
        row = con.execute(
            _code_symbol_select() + "WHERE s.repo_id=? AND s.name=? "
            "ORDER BY s.is_exported DESC, s.id LIMIT 1",
            (rid, tail),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"symbol not found: {target}")
    return _code_clean_symbol(row)


def _code_references_data(con, repo: str, name: str = "", symbol_id: int = 0,
                          path: str = "", limit: int = 50) -> dict:
    rid = _code_repo_or_404(con, repo)
    target_ids: list[int] = []
    target_symbols: list[dict] = []
    if symbol_id:
        root = _code_find_root(con, repo, symbol_id=symbol_id)
        target_ids = [int(root["id"])]
        target_symbols = [root]
    else:
        target = str(name or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="name or symbol_id is required")
        rows = con.execute(
            _code_symbol_select() + "WHERE s.repo_id=? AND (s.name=? OR s.qualified_name=?) "
            + ("AND f.path=? " if path else "")
            + "ORDER BY s.is_exported DESC, s.id LIMIT 20",
            [rid, target, target] + ([_code_norm_path(path)] if path else []),
        ).fetchall()
        target_symbols = [_code_clean_symbol(r) for r in rows]
        target_ids = [int(d["id"]) for d in target_symbols]
    if not target_ids:
        return {
            "repo": repo, "symbol": target_symbols[0] if target_symbols else None,
            "targets": [], "items": [], "count": 0,
        }
    limit = max(1, min(200, int(limit)))
    ph = ",".join("?" * len(target_ids))
    rows = con.execute(
        "SELECT e.id AS edge_id, e.kind, e.line, e.confidence, e.src_file_id, "
        "e.src_symbol_id, sf.path AS path, sf.language AS language, "
        "ss.id AS from_symbol_id, ss.name AS from_name, "
        "ss.qualified_name AS from_qualified_name, ss.kind AS from_kind, "
        "ss.start_line AS from_start_line, ss.end_line AS from_end_line "
        "FROM code_edge e JOIN code_file sf ON sf.id=e.src_file_id "
        "LEFT JOIN code_symbol ss ON ss.id=e.src_symbol_id "
        f"WHERE e.repo_id=? AND e.dst_symbol_id IN ({ph}) "
        "AND e.kind IN ('calls','inherits','implements','references') "
        "ORDER BY e.kind, sf.path, e.line, e.id LIMIT ?",
        [rid] + target_ids + [limit],
    ).fetchall()
    items = []
    for r in rows:
        item = {
            "edge_id": int(r["edge_id"]), "kind": r["kind"],
            "line": int(r["line"]), "confidence": float(r["confidence"]),
            "path": r["path"], "language": r["language"],
            "from": None,
        }
        if r["from_symbol_id"]:
            item["from"] = {
                "id": int(r["from_symbol_id"]), "name": r["from_name"],
                "qualified_name": r["from_qualified_name"],
                "kind": r["from_kind"],
                "start_line": int(r["from_start_line"]),
                "end_line": int(r["from_end_line"]),
                "path": r["path"],
            }
        items.append(item)
    return {
        "repo": repo, "symbol": target_symbols[0],
        "targets": target_symbols, "items": items, "count": len(items),
    }


def _code_node_rows(con, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    rows = con.execute(
        _code_symbol_select() + f"WHERE s.id IN ({ph})", ids,
    ).fetchall()
    return {int(r["id"]): _code_clean_symbol(r) for r in rows}


def _code_callgraph_data(con, repo: str, symbol: str = "", symbol_id: int = 0,
                         path: str = "", direction: str = "both",
                         depth: int = 2) -> dict:
    rid = _code_repo_or_404(con, repo)
    direction = str(direction or "both").lower()
    if direction not in ("callers", "callees", "both"):
        raise HTTPException(status_code=400, detail="direction: callers|callees|both")
    depth = max(1, min(4, int(depth)))
    root = _code_find_root(con, repo, symbol, symbol_id, path)
    root_id = int(root["id"])
    seen: dict[int, int] = {root_id: 0}
    frontier = {root_id}
    edge_rows: dict[int, object] = {}
    for level in range(1, depth + 1):
        if not frontier or len(seen) >= 200 or len(edge_rows) >= 500:
            break
        ids = list(frontier)
        ph = ",".join("?" * len(ids))
        queries = []
        if direction in ("callees", "both"):
            queries.append((
                f"SELECT id, src_symbol_id, dst_symbol_id, kind, line, confidence "
                f"FROM code_edge WHERE repo_id=? AND kind='calls' "
                f"AND src_symbol_id IN ({ph}) AND dst_symbol_id<>0 "
                f"ORDER BY id LIMIT 500",
                [rid] + ids,
            ))
        if direction in ("callers", "both"):
            queries.append((
                f"SELECT id, src_symbol_id, dst_symbol_id, kind, line, confidence "
                f"FROM code_edge WHERE repo_id=? AND kind='calls' "
                f"AND dst_symbol_id IN ({ph}) AND src_symbol_id<>0 "
                f"ORDER BY id LIMIT 500",
                [rid] + ids,
            ))
        nxt = set()
        for sql, params in queries:
            for e in con.execute(sql, params).fetchall():
                edge_rows[int(e["id"])] = e
                src, dst = int(e["src_symbol_id"]), int(e["dst_symbol_id"])
                other = dst if direction == "callees" else src if direction == "callers" else (
                    dst if src in frontier else src)
                if other not in seen and len(seen) < 200:
                    seen[other] = level
                    nxt.add(other)
        frontier = nxt
    nodes_map = _code_node_rows(con, list(seen))
    nodes = []
    for sid, dist in sorted(seen.items(), key=lambda kv: (kv[1], kv[0])):
        d = nodes_map.get(sid)
        if not d:
            continue
        d["distance"] = dist
        d["is_root"] = sid == root_id
        nodes.append(d)
    names = {d["id"]: d for d in nodes}
    edges = []
    for e in edge_rows.values():
        src, dst = int(e["src_symbol_id"]), int(e["dst_symbol_id"])
        if src not in seen or dst not in seen:
            continue
        edges.append({
            "id": int(e["id"]), "src": src, "dst": dst,
            "src_name": names.get(src, {}).get("qualified_name", ""),
            "dst_name": names.get(dst, {}).get("qualified_name", ""),
            "kind": e["kind"], "line": int(e["line"]),
            "confidence": float(e["confidence"]),
        })
    edges.sort(key=lambda e: (e["src"], e["dst"], e["line"]))
    return {
        "repo": repo, "root": root, "nodes": nodes, "edges": edges,
        "direction": direction, "depth": depth,
    }


def _code_impact_data(con, repo: str, symbol: str = "", symbol_id: int = 0,
                      path: str = "", depth: int = 2, limit: int = 100) -> dict:
    rid = _code_repo_or_404(con, repo)
    depth = max(1, min(4, int(depth)))
    limit = max(1, min(500, int(limit)))
    root = _code_find_root(con, repo, symbol, symbol_id, path)
    root_id = int(root["id"])
    seen: dict[int, int] = {root_id: 0}
    via: dict[int, tuple[str, int]] = {}
    frontier = {root_id}
    for level in range(1, depth + 1):
        if not frontier or len(seen) > limit + 1:
            break
        ids = list(frontier)
        ph = ",".join("?" * len(ids))
        rows = con.execute(
            "SELECT src_symbol_id, dst_symbol_id, kind FROM code_edge "
            f"WHERE repo_id=? AND dst_symbol_id IN ({ph}) AND src_symbol_id<>0 "
            "AND kind IN ('calls','inherits','implements','references') "
            "ORDER BY id LIMIT 5000",
            [rid] + ids,
        ).fetchall()
        nxt = set()
        for e in rows:
            src, dst = int(e["src_symbol_id"]), int(e["dst_symbol_id"])
            if src == root_id or src in seen:
                continue
            if len(seen) > limit:
                break
            seen[src] = level
            via[src] = (str(e["kind"]), dst)
            nxt.add(src)
        frontier = nxt
    nodes_map = _code_node_rows(con, [sid for sid in seen if sid != root_id])
    affected = []
    for sid, dist in sorted(seen.items(), key=lambda kv: (kv[1], kv[0])):
        if sid == root_id:
            continue
        d = nodes_map.get(sid)
        if not d:
            continue
        kind, parent = via.get(sid, ("", 0))
        d["distance"] = dist
        d["via_kind"] = kind
        d["via_symbol_id"] = parent
        d["direct"] = dist == 1
        affected.append(d)
        if len(affected) >= limit:
            break
    return {
        "repo": repo, "root": root, "affected": affected,
        "count": len(affected), "depth": depth,
    }


def _code_context_data(con, repo: str, query: str, budget: int = 800) -> dict:
    budget = max(120, min(4000, int(budget)))
    hits = _code_search_data(con, repo, query, "", 6)
    sections: list[str] = []
    items: list[dict] = []
    used = ""
    for hit in hits:
        rid = _code_repo_or_404(con, repo)
        row = con.execute(
            "SELECT content FROM code_file WHERE repo_id=? AND path=?",
            (rid, hit["path"]),
        ).fetchone()
        if not row:
            continue
        snippet, trunc = _code_snippet(
            row["content"], hit["start_line"], hit["end_line"],
            max_lines=80, max_chars=4500,
        )
        header = (
            f"## {hit['path']}:{hit['start_line']}-{hit['end_line']} "
            f"{hit['qualified_name']} [{hit['kind']}]\n"
        )
        fence = f"```{hit['language']}\n{snippet}\n```\n"
        block = header + fence
        if _tokens(used + block) > budget:
            room_chars = int(budget * 3.2) - len(used) - len(header) - 24
            if room_chars < 120:
                break
            cropped = snippet[:room_chars]
            block = header + f"```{hit['language']}\n{cropped}\n…\n```\n"
            if _tokens(used + block) > budget:
                break
        used += block
        sections.append(block.rstrip())
        items.append({
            "id": hit["id"], "path": hit["path"], "language": hit["language"],
            "name": hit["name"], "qualified_name": hit["qualified_name"],
            "kind": hit["kind"], "start_line": hit["start_line"],
            "end_line": hit["end_line"], "score": hit.get("score", 0),
        })
        if len(items) >= 6:
            break
    context = "\n\n".join(sections)
    return {
        "repo": repo, "query": query, "context": context,
        "items": items, "tokens_est": _tokens(context) if context else 0,
        "budget": budget,
    }


@app.post("/code/index", dependencies=[Depends(require_token)])
async def code_index(body: CodeIndexIn):
    repo = body.repo.strip()
    if not CODE_REPO_RE.fullmatch(repo):
        raise HTTPException(
            status_code=400,
            detail="repo: [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    if len(body.files) > CODE_MAX_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"too many files ({len(body.files)} > {CODE_MAX_FILES})")
    files = [{"path": f.path, "text": f.text} for f in body.files]
    total = sum(len(str(f["text"]).encode("utf-8", "replace")) for f in files)
    if total > CODE_MAX_TOTAL_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"payload too large ({total} > {CODE_MAX_TOTAL_BYTES} bytes)")
    res = await asyncio.to_thread(
        _code_index_payload, repo, files, bool(body.prune), bool(body.force))
    return res


@app.get("/code/repos", dependencies=[Depends(require_token)])
def code_repos():
    con = _conn()
    try:
        rows = con.execute(
            "SELECT r.name, r.description, r.created_at, r.updated_at, "
            "(SELECT count(*) FROM code_file f WHERE f.repo_id=r.id) AS files, "
            "(SELECT count(*) FROM code_symbol s WHERE s.repo_id=r.id) AS symbols, "
            "(SELECT count(*) FROM code_edge e WHERE e.repo_id=r.id) AS edges "
            "FROM code_repo r ORDER BY r.name"
        ).fetchall()
        return {"ok": True, "items": [dict(r) for r in rows]}
    finally:
        con.close()


@app.get("/code/status", dependencies=[Depends(require_token)])
def code_status():
    con = _conn()
    try:
        by_language = [dict(r) for r in con.execute(
            "SELECT language, count(*) AS files, sum(line_count) AS lines "
            "FROM code_file GROUP BY language ORDER BY files DESC, language"
        ).fetchall()]
        by_kind = [dict(r) for r in con.execute(
            "SELECT kind, count(*) AS count FROM code_symbol "
            "GROUP BY kind ORDER BY count DESC, kind"
        ).fetchall()]
        return {
            "ok": True,
            "languages": sorted(CODE_EXTENSIONS.values()),
            "repos": int(con.execute("SELECT count(*) c FROM code_repo").fetchone()["c"]),
            "files": int(con.execute("SELECT count(*) c FROM code_file").fetchone()["c"]),
            "symbols": int(con.execute("SELECT count(*) c FROM code_symbol").fetchone()["c"]),
            "edges": int(con.execute("SELECT count(*) c FROM code_edge").fetchone()["c"]),
            "by_language": by_language, "by_kind": by_kind,
            "limits": {
                "max_file_bytes": CODE_MAX_FILE_BYTES,
                "max_files": CODE_MAX_FILES,
                "max_total_bytes": CODE_MAX_TOTAL_BYTES,
            },
        }
    finally:
        con.close()


@app.delete("/code/repo", dependencies=[Depends(require_token)])
def code_delete_repo(name: str = Query(..., min_length=1, max_length=128)):
    con = _conn()
    try:
        rid = _code_repo_or_404(con, name)
        edges = int(con.execute(
            "SELECT count(*) c FROM code_edge WHERE repo_id=?", (rid,)).fetchone()["c"])
        symbols = int(con.execute(
            "SELECT count(*) c FROM code_symbol WHERE repo_id=?", (rid,)).fetchone()["c"])
        files = int(con.execute(
            "SELECT count(*) c FROM code_file WHERE repo_id=?", (rid,)).fetchone()["c"])
        con.execute("DELETE FROM code_edge WHERE repo_id=?", (rid,))
        con.execute("DELETE FROM code_symbol WHERE repo_id=?", (rid,))
        con.execute("DELETE FROM code_file WHERE repo_id=?", (rid,))
        con.execute("DELETE FROM code_repo WHERE id=?", (rid,))
        con.commit()
        return {
            "ok": True, "repo": name, "removed_files": files,
            "removed_symbols": symbols, "removed_edges": edges,
        }
    finally:
        con.close()


@app.get("/code/outline", dependencies=[Depends(require_token)])
def code_outline(repo: str = Query(..., min_length=1, max_length=128),
                 path: str = Query("", max_length=1024)):
    con = _conn()
    try:
        return _code_outline_data(con, repo, path)
    finally:
        con.close()


@app.get("/code/search", dependencies=[Depends(require_token)])
def code_search(repo: str = Query(..., min_length=1, max_length=128),
                q: str = Query("", max_length=300),
                kind: str = Query("", max_length=32),
                limit: int = Query(20, ge=1, le=100)):
    con = _conn()
    try:
        items = _code_search_data(con, repo, q, kind, limit)
        return {"ok": True, "repo": repo, "query": q, "items": items,
                "count": len(items)}
    finally:
        con.close()


@app.get("/code/definition", dependencies=[Depends(require_token)])
def code_definition(repo: str = Query(..., min_length=1, max_length=128),
                    name: str = Query(..., min_length=1, max_length=500),
                    path: str = Query("", max_length=1024),
                    limit: int = Query(10, ge=1, le=100)):
    con = _conn()
    try:
        items = _code_definition_data(con, repo, name, path, limit)
        return {"ok": True, "repo": repo, "name": name, "items": items,
                "count": len(items)}
    finally:
        con.close()


@app.get("/code/symbol", dependencies=[Depends(require_token)])
def code_symbol(id: int = Query(..., ge=1),
                repo: str = Query(..., min_length=1, max_length=128)):
    con = _conn()
    try:
        sym = _code_symbol_by_id(con, repo, id)
        if not sym:
            raise HTTPException(status_code=404, detail="symbol not found")
        return {"ok": True, "repo": repo, "symbol": sym}
    finally:
        con.close()


@app.get("/code/references", dependencies=[Depends(require_token)])
def code_references(repo: str = Query(..., min_length=1, max_length=128),
                    name: str = Query("", max_length=500),
                    symbol_id: int = Query(0, ge=0),
                    path: str = Query("", max_length=1024),
                    limit: int = Query(50, ge=1, le=200)):
    con = _conn()
    try:
        res = _code_references_data(con, repo, name, symbol_id, path, limit)
        return {"ok": True, **res}
    finally:
        con.close()


@app.get("/code/callgraph", dependencies=[Depends(require_token)])
def code_callgraph(repo: str = Query(..., min_length=1, max_length=128),
                   symbol: str = Query("", max_length=500),
                   symbol_id: int = Query(0, ge=0),
                   path: str = Query("", max_length=1024),
                   direction: str = Query("both", max_length=16),
                   depth: int = Query(2, ge=1, le=4)):
    con = _conn()
    try:
        res = _code_callgraph_data(con, repo, symbol, symbol_id, path, direction, depth)
        return {"ok": True, **res}
    finally:
        con.close()


@app.get("/code/impact", dependencies=[Depends(require_token)])
def code_impact(repo: str = Query(..., min_length=1, max_length=128),
                symbol: str = Query("", max_length=500),
                symbol_id: int = Query(0, ge=0),
                path: str = Query("", max_length=1024),
                depth: int = Query(2, ge=1, le=4),
                limit: int = Query(100, ge=1, le=500)):
    con = _conn()
    try:
        res = _code_impact_data(con, repo, symbol, symbol_id, path, depth, limit)
        return {"ok": True, **res}
    finally:
        con.close()


@app.get("/code/context", dependencies=[Depends(require_token)])
def code_context(repo: str = Query(..., min_length=1, max_length=128),
                 q: str = Query(..., min_length=1, max_length=300),
                 budget: int = Query(800, ge=120, le=4000)):
    con = _conn()
    try:
        res = _code_context_data(con, repo, q, budget)
        return {"ok": True, **res}
    finally:
        con.close()


# --- платформа: мультитенантность, токены и скоупы ---------------------------

def _require_identity_scope(scope: str) -> Identity:
    ident = _IDENTITY.get()
    if ident is None or ident.role == "anonymous" or not ident.tenant:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    if not ident.can(scope):
        raise HTTPException(status_code=403, detail=f"token scope '{scope}' required")
    return ident


def _require_root_identity() -> Identity:
    ident = _require_identity_scope("admin")
    if not ident.is_root:
        raise HTTPException(status_code=403, detail="root token required")
    return ident


# --- политики извлечения (этап 7) -------------------------------------------

def _policy_target(scope: str, scope_id: str,
                   ident: Identity) -> tuple[str, str, str]:
    """Логическая область API -> (scope_kind, id, physical store slug).

    scope_id в БД — физический store (``acme``, ``t_support``, ``u_alice``):
    политика неразрывно связана с данными, к которым применяется. В API
    команда/профиль адресуются коротким slug без префикса.
    """
    kind = (scope or "").strip().lower()
    sid = (scope_id or "").strip().lower()
    store = _current_tenant()
    if not kind:
        if store.startswith("t_"):
            kind, sid = "team", sid or store[2:]
        elif store.startswith("u_"):
            kind, sid = "profile", sid or store[2:]
        else:
            kind, sid = "tenant", sid or store
    elif not sid:
        if kind == "team" and store.startswith("t_"):
            sid = store[2:]
        elif kind == "profile" and store.startswith("u_"):
            sid = store[2:]
        elif kind == "tenant":
            sid = store
    if kind not in extract_policy.POLICY_SCOPES:
        raise HTTPException(status_code=400,
                            detail="scope: ожидается tenant, team или profile")
    if not sid:
        raise HTTPException(status_code=400, detail="id области обязателен")
    if kind == "tenant":
        if not _TENANT_SLUG_RE.fullmatch(sid):
            raise HTTPException(status_code=400, detail="invalid tenant id")
        store_slug = sid
    else:
        if not _WORKSPACE_SLUG_RE.fullmatch(sid) or sid == "default":
            raise HTTPException(status_code=400, detail=f"invalid {kind} id")
        store_slug = (_team_store_tenant(sid) if kind == "team"
                      else _profile_store_tenant(sid))
    return kind, sid, store_slug


def _authorize_policy_target(ident: Identity, kind: str, sid: str,
                             store_slug: str, con) -> None:
    """Проверить право менять/читать политику выбранной области."""
    if kind == "tenant":
        if con.execute(
                "SELECT 1 FROM platform_team WHERE tenant_slug=? UNION ALL "
                "SELECT 1 FROM platform_profile WHERE tenant_slug=? LIMIT 1",
                (store_slug, store_slug)).fetchone():
            raise HTTPException(
                status_code=400,
                detail="для store команды/профиля используйте scope=team или profile")
        if not con.execute("SELECT 1 FROM platform_tenant WHERE slug=?",
                           (store_slug,)).fetchone():
            raise HTTPException(status_code=404, detail="tenant not found")
        if not ident.is_root and ident.tenant != store_slug:
            raise HTTPException(status_code=403,
                                detail="cannot manage another tenant's policy")
        return
    if kind == "team":
        row = con.execute("SELECT slug, status, tenant_slug FROM platform_team "
                          "WHERE slug=?", (sid,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="team not found")
        if ident.is_root or ident.tenant == store_slug:
            return
        if _require_team_manager(ident, sid, con=con) is None:
            raise HTTPException(status_code=403, detail="team admin required")
        return
    row = con.execute("SELECT slug, status, tenant_slug FROM platform_profile "
                      "WHERE slug=?", (sid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="profile not found")
    if ident.is_root or ident.tenant == store_slug or ident.profile == sid:
        return
    raise HTTPException(status_code=403, detail="cannot manage another profile's policy")


def _policy_row_policy(row) -> dict | None:
    """Разобрать и провалидировать сохранённый JSON; битый — None."""
    try:
        raw = json.loads(row["policy"])
    except (TypeError, ValueError):
        LOG.warning("platform_policy id=%s: повреждён JSON", row["id"])
        return None
    try:
        return extract_policy.normalize_policy(raw)
    except extract_policy.PolicyError as exc:
        LOG.warning("platform_policy id=%s: невалидная политика (%s)",
                    row["id"], exc)
        return None


def _policy_latest_row(con, kind: str, scope_id: str):
    return con.execute(
        "SELECT id, version, policy, created_at, updated_by FROM platform_policy "
        "WHERE scope_kind=? AND scope_id=? ORDER BY version DESC LIMIT 1",
        (kind, scope_id)).fetchone()


def _policy_actor(ident: Identity) -> str:
    if ident.profile:
        who = ident.profile
    elif ident.token_name:
        who = ident.token_name
    elif ident.token_id:
        who = f"token:{ident.token_id}"
    elif ident.legacy:
        who = "legacy-admin"
    else:
        who = "admin"
    return who[:128]


def _effective_extraction_policy(store_slug: str | None = None,
                                 ident: Identity | None = None) -> dict:
    """Эффективная политика для текущего store и идентичности.

    Приоритет: профильная политика участника (если он в контексте команды) →
    командная политика → политика обычного тенанта. Найденная, но отключённая
    (enabled=false) политика остаётся выбранной и НЕ откатывается к родителю:
    так профиль может явно выключить командные правила. Без политики
    возвращается applied=false и policy=null — поведение прежнее.
    """
    store = (store_slug or _current_tenant() or "default").strip()
    ident = ident if ident is not None else _IDENTITY.get()
    candidates: list[tuple[str, str, str, str]] = []
    if store.startswith("t_"):
        team_slug = store[2:]
        if ident is not None and ident.profile:
            prof_store = _profile_store_tenant(ident.profile)
            candidates.append(("profile", ident.profile, prof_store,
                               "profile:" + prof_store))
        candidates.append(("team", team_slug, store, "team:" + store))
    elif store.startswith("u_"):
        candidates.append(("profile", store[2:], store, "profile:" + store))
    else:
        candidates.append(("tenant", store, store, "tenant:" + store))
    con = _control_conn()
    try:
        for kind, sid, scope_id, ref in candidates:
            row = _policy_latest_row(con, kind, scope_id)
            if row is None:
                continue
            policy = _policy_row_policy(row)
            if policy is None:
                continue
            applied = bool(policy.get("enabled", True))
            return {
                "applied": applied,
                "scope": kind, "id": sid, "scope_id": sid,
                "store": store, "ref": ref,
                "version": int(row["version"]),
                "created_at": row["created_at"],
                "updated_by": row["updated_by"] or "",
                "policy": policy,
                "reason": "applied" if applied else "disabled",
            }
    finally:
        con.close()
    kind, sid, scope_id, ref = candidates[0]
    return {
        "applied": False, "scope": kind, "id": sid, "scope_id": sid,
        "store": store, "ref": "", "version": 0, "created_at": "",
        "updated_by": "", "policy": None, "reason": "no_policy",
    }


def _policy_api_payload(con, kind: str, sid: str, store_slug: str) -> dict:
    row = _policy_latest_row(con, kind, store_slug)
    base = {
        "ok": True, "scope": kind, "id": sid, "scope_id": sid,
        "store": store_slug, "ref": f"{kind}:{store_slug}",
    }
    if row is None:
        return {**base, "exists": False, "version": 0, "created_at": "",
                "updated_by": "", "policy": extract_policy.default_policy()}
    policy = _policy_row_policy(row)
    if policy is None:
        return {**base, "exists": False, "version": 0, "created_at": "",
                "updated_by": "", "policy": extract_policy.default_policy()}
    return {**base, "exists": True, "version": int(row["version"]),
            "created_at": row["created_at"],
            "updated_by": row["updated_by"] or "", "policy": policy}


class PolicyPutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str = Field("", max_length=16)
    id: str = Field("", max_length=64)
    policy: dict = Field(default_factory=dict)
    expected_version: int | None = Field(None, ge=0, le=1_000_000)


@app.get("/platform/policy", dependencies=[Depends(require_token)])
def platform_get_policy(scope: str = Query("", max_length=16),
                        id: str = Query("", max_length=64)):
    """Текущая политика области (без наследования); права admin/root."""
    ident = _require_identity_scope("admin")
    kind, sid, store = _policy_target(scope, id, ident)
    con = _control_conn()
    try:
        _authorize_policy_target(ident, kind, sid, store, con)
        return _policy_api_payload(con, kind, sid, store)
    finally:
        con.close()


@app.get("/platform/policy/versions", dependencies=[Depends(require_token)])
def platform_policy_versions(scope: str = Query("", max_length=16),
                             id: str = Query("", max_length=64),
                             limit: int = Query(50, ge=1, le=500)):
    """История версий политики области, новые сначала."""
    ident = _require_identity_scope("admin")
    kind, sid, store = _policy_target(scope, id, ident)
    con = _control_conn()
    try:
        _authorize_policy_target(ident, kind, sid, store, con)
        total = con.execute(
            "SELECT count(*) c FROM platform_policy WHERE scope_kind=? AND scope_id=?",
            (kind, store)).fetchone()["c"]
        items = []
        for row in con.execute(
                "SELECT id, version, policy, created_at, updated_by "
                "FROM platform_policy WHERE scope_kind=? AND scope_id=? "
                "ORDER BY version DESC LIMIT ?", (kind, store, limit)):
            items.append({
                "version": int(row["version"]),
                "created_at": row["created_at"],
                "updated_by": row["updated_by"] or "",
                "policy": _policy_row_policy(row),
            })
        return {"ok": True, "scope": kind, "id": sid, "scope_id": sid,
                "store": store, "ref": f"{kind}:{store}", "total": int(total),
                "items": items}
    finally:
        con.close()


@app.put("/platform/policy", dependencies=[Depends(require_token)])
def platform_put_policy(body: PolicyPutIn):
    """Создать новую версию политики; старые версии остаются в истории."""
    ident = _require_identity_scope("admin")
    kind, sid, store = _policy_target(body.scope, body.id, ident)
    try:
        policy = extract_policy.normalize_policy(body.policy)
    except extract_policy.PolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    con = _control_conn()
    try:
        _authorize_policy_target(ident, kind, sid, store, con)
        now = _now()
        actor = _policy_actor(ident)
        doc = json.dumps(policy, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
        with _lock:
            for attempt in range(3):
                cur = con.execute(
                    "SELECT COALESCE(MAX(version),0) AS v FROM platform_policy "
                    "WHERE scope_kind=? AND scope_id=?", (kind, store)).fetchone()
                current = int(cur["v"] or 0)
                if body.expected_version is not None and \
                        int(body.expected_version) != current:
                    raise HTTPException(
                        status_code=409,
                        detail=f"policy version conflict: current {current}, "
                               f"expected {body.expected_version}")
                try:
                    row = con.execute(
                        "INSERT INTO platform_policy(scope_kind,scope_id,version,"
                        "policy,created_at,updated_by) VALUES(?,?,?,?,?,?) "
                        "RETURNING version, created_at, updated_by",
                        (kind, store, current + 1, doc, now, actor)).fetchone()
                    con.commit()
                    return {
                        "ok": True, "scope": kind, "id": sid, "scope_id": sid,
                        "store": store, "ref": f"{kind}:{store}",
                        "exists": True, "version": int(row["version"]),
                        "created_at": row["created_at"],
                        "updated_by": row["updated_by"] or "",
                        "policy": policy,
                    }
                except DB_ERRORS:
                    con.rollback()
                    if body.expected_version is not None:
                        raise HTTPException(
                            status_code=409,
                            detail="policy version conflict: concurrent update"
                        ) from None
                    if attempt == 2:
                        raise
        raise HTTPException(status_code=409,
                            detail="policy version conflict: concurrent update")
    finally:
        con.close()


@app.get("/policy/extraction", dependencies=[Depends(require_token)])
def extraction_policy_read():
    """Эффективная политика для текущего store; доступна read-токенам.

    Нужна извлекателям (session_ingest) и диагностике. Токен не может
    выбрать чужой store: область определяется его тенантом и X-Context-Team.
    """
    _require_identity_scope("read")
    return {"ok": True, **_effective_extraction_policy()}


def _platform_tenant_dict(row) -> dict:
    return {
        "slug": row["slug"], "name": row["name"], "status": row["status"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _platform_token_dict(row) -> dict:
    role = str(row["role"] or "reader")
    raw_scopes = [s.strip() for s in str(row["scopes"] or "").split(",") if s.strip()]
    scopes = raw_scopes if raw_scopes else list(ROLE_SCOPES.get(role, ("read",)))
    return {
        "id": int(row["id"]), "tenant": row["tenant_slug"], "name": row["name"],
        "role": role, "scopes": scopes, "prefix": row["token_prefix"],
        "created_at": row["created_at"], "last_used_at": row["last_used_at"],
        "expires_at": row["expires_at"] or "", "revoked_at": row["revoked_at"],
    }


def _platform_expiry(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(status_code=400, detail="expires_at must be ISO-8601")
    when = when.astimezone(timezone.utc)
    if when <= datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="expires_at must be in the future")
    return when.isoformat(timespec="seconds")


def _workspace_slug(value: str, what: str) -> str:
    slug = str(value or "").strip().lower()
    if not _WORKSPACE_SLUG_RE.fullmatch(slug) or slug == "default":
        raise HTTPException(
            status_code=400,
            detail=f"{what} slug: [a-z][a-z0-9_]{{1,29}}; 'default' зарезервирован")
    return slug


def _team_store_tenant(slug: str) -> str:
    return "t_" + slug


def _profile_store_tenant(slug: str) -> str:
    return "u_" + slug


def _platform_team_dict(row) -> dict:
    return {
        "slug": row["slug"], "name": row["name"], "status": row["status"],
        "tenant": row["tenant_slug"], "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _platform_profile_dict(row) -> dict:
    return {
        "slug": row["slug"], "name": row["name"], "status": row["status"],
        "tenant": row["tenant_slug"], "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _platform_member_dict(row) -> dict:
    out = {
        "team": row["team_slug"], "profile": row["profile_slug"],
        "role": row["role"], "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    try:
        out["source"] = row["source"] or "manual"
    except (KeyError, IndexError, TypeError):
        out["source"] = "manual"
    return out


def _require_team_manager(ident: Identity, team_slug: str, con=None):
    """Root или участник команды с ролью admin; возвращает строку команды."""
    own_con = con is None
    if own_con:
        con = _control_conn()
    try:
        row = con.execute(
            "SELECT t.slug, t.name, t.tenant_slug, t.status, "
            "p.status AS tenant_status, m.role AS member_role "
            "FROM platform_team t "
            "LEFT JOIN platform_tenant p ON p.slug=t.tenant_slug "
            "LEFT JOIN platform_member m ON m.team_slug=t.slug "
            "  AND m.profile_slug=? WHERE t.slug=?",
            (ident.profile if not ident.is_root else "", team_slug)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="team not found")
        if ident.is_root:
            return row
        if not ident.profile or str(row["member_role"] or "") != "admin":
            raise HTTPException(status_code=403,
                                detail="team admin membership required")
        return row
    finally:
        if own_con:
            con.close()


@app.get("/platform/whoami", dependencies=[Depends(require_token)])
def platform_whoami():
    ident = _require_identity_scope("read")
    out = {
        "tenant": ident.tenant, "role": ident.role,
        "scopes": list(ident.scopes), "is_root": ident.is_root,
        "legacy": ident.legacy, "token_id": ident.token_id,
        "auth": "legacy" if ident.legacy else "token",
        "profile": ident.profile or None,
        "team": ident.team or None,
        "space": "team" if ident.team else "personal",
        "store": ident.store_tenant or ident.tenant,
        "token_role": ident.token_role or ident.role,
    }
    teams: list[dict] = []
    if ident.profile:
        con = _control_conn()
        try:
            rows = con.execute(
                "SELECT m.team_slug, m.role, t.name, t.status, t.tenant_slug "
                "FROM platform_member m JOIN platform_team t ON t.slug=m.team_slug "
                "WHERE m.profile_slug=? ORDER BY m.team_slug",
                (ident.profile,)).fetchall()
            teams = [{
                "team": r["team_slug"], "name": r["name"], "role": r["role"],
                "status": r["status"], "tenant": r["tenant_slug"],
            } for r in rows]
        finally:
            con.close()
    out["teams"] = teams
    return out


@app.get("/platform/tenants", dependencies=[Depends(require_token)])
def platform_list_tenants():
    _require_root_identity()
    con = _control_conn()
    try:
        rows = con.execute(
            "SELECT slug, name, status, created_at, updated_at "
            "FROM platform_tenant ORDER BY slug").fetchall()
        return {"ok": True, "items": [_platform_tenant_dict(r) for r in rows]}
    finally:
        con.close()


@app.post("/platform/tenants", dependencies=[Depends(require_token)])
async def platform_create_tenant(body: PlatformTenantIn):
    _require_root_identity()
    slug = body.slug.strip()
    if not _TENANT_SLUG_RE.fullmatch(slug) or slug == "default":
        raise HTTPException(
            status_code=400,
            detail="slug: [a-z][a-z0-9_]{1,31}; 'default' зарезервирован")
    name = body.name.strip() or slug
    con = _control_conn()
    try:
        if con.execute("SELECT 1 FROM platform_tenant WHERE slug=?", (slug,)).fetchone():
            raise HTTPException(status_code=409, detail="tenant already exists")
        now = _now()
        con.execute(
            "INSERT INTO platform_tenant(slug, name, status, created_at, updated_at) "
            "VALUES(?, ?, 'active', ?, ?)", (slug, name, now, now))
        con.commit()
    finally:
        con.close()
    try:
        await asyncio.to_thread(_ensure_tenant_store, slug)
    except Exception as exc:
        con = _control_conn()
        try:
            con.execute("DELETE FROM platform_tenant WHERE slug=?", (slug,))
            con.commit()
        finally:
            con.close()
        raise HTTPException(
            status_code=500,
            detail=f"failed to initialize tenant store: {type(exc).__name__}")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, name, status, created_at, updated_at "
            "FROM platform_tenant WHERE slug=?", (slug,)).fetchone()
        return {"ok": True, **_platform_tenant_dict(row)}
    finally:
        con.close()


@app.patch("/platform/tenants/{slug}", dependencies=[Depends(require_token)])
def platform_update_tenant(slug: str, body: PlatformTenantPatch):
    _require_root_identity()
    if not _TENANT_SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=400, detail="invalid slug")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, name, status, created_at, updated_at "
            "FROM platform_tenant WHERE slug=?", (slug,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="tenant not found")
        name = row["name"]
        status = row["status"]
        if body.name is not None:
            name = body.name.strip() or row["name"]
        if body.status is not None:
            status = body.status.strip().lower()
            if status not in ("active", "disabled"):
                raise HTTPException(status_code=400, detail="status: active|disabled")
            if slug == "default" and status != "active":
                raise HTTPException(status_code=400, detail="default tenant cannot be disabled")
        con.execute(
            "UPDATE platform_tenant SET name=?, status=?, updated_at=? WHERE slug=?",
            (name, status, _now(), slug))
        con.commit()
        row = con.execute(
            "SELECT slug, name, status, created_at, updated_at "
            "FROM platform_tenant WHERE slug=?", (slug,)).fetchone()
        return {"ok": True, **_platform_tenant_dict(row)}
    finally:
        con.close()


@app.post("/platform/tokens", dependencies=[Depends(require_token)])
def platform_create_token(body: PlatformTokenIn):
    ident = _require_identity_scope("admin")
    profile_slug = body.profile.strip().lower()
    if profile_slug and body.tenant.strip():
        raise HTTPException(status_code=400,
                            detail="specify either tenant or profile, not both")
    target = (body.tenant or ident.tenant).strip()
    role = body.role.strip().lower()
    if role not in ROLE_SCOPES:
        raise HTTPException(status_code=400, detail="role: reader|editor|admin")
    allowed = set(ROLE_SCOPES[role])
    if body.scopes is None or not body.scopes:
        scopes: list[str] = []
    else:
        scopes = sorted({str(s).strip().lower() for s in body.scopes if str(s).strip()})
        bad = [s for s in scopes if s not in allowed]
        if not scopes or bad:
            raise HTTPException(
                status_code=400,
                detail=f"scopes must be a nonempty subset of {sorted(allowed)}")
    expires = _platform_expiry(body.expires_at)
    con = _control_conn()
    try:
        if profile_slug:
            prow = con.execute(
                "SELECT tenant_slug, status FROM platform_profile WHERE slug=?",
                (profile_slug,)).fetchone()
            if not prow:
                raise HTTPException(status_code=404, detail="profile not found")
            if prow["status"] != "active":
                raise HTTPException(status_code=400, detail="profile is disabled")
            target = str(prow["tenant_slug"])
        if target != ident.tenant and not ident.is_root:
            raise HTTPException(status_code=403,
                                detail="cannot create token for another tenant")
        trow = con.execute(
            "SELECT status FROM platform_tenant WHERE slug=?", (target,)).fetchone()
        if not trow:
            raise HTTPException(status_code=404, detail="tenant not found")
        if trow["status"] != "active":
            raise HTTPException(status_code=400, detail="tenant is disabled")
        raw = "ana_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        now = _now()
        con.execute(
            "INSERT INTO platform_token(tenant_slug, name, token_hash, token_prefix, "
            "role, scopes, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?)",
            (target, body.name.strip()[:200], digest, raw[:12], role,
             ",".join(scopes), now, expires or None),
        )
        con.commit()
        row = con.execute(
            "SELECT id, tenant_slug, name, token_prefix, role, scopes, created_at, "
            "last_used_at, expires_at, revoked_at FROM platform_token WHERE token_hash=?",
            (digest,),
        ).fetchone()
        out = _platform_token_dict(row)
        out["token"] = raw  # единственный раз; в БД хранится только sha256
        out["profile"] = profile_slug or None
        return {"ok": True, **out}
    finally:
        con.close()


@app.get("/platform/tokens", dependencies=[Depends(require_token)])
def platform_list_tokens(tenant: str = Query("", max_length=32),
                         include_revoked: bool = Query(False)):
    ident = _require_identity_scope("admin")
    target = tenant.strip()
    if target and target != ident.tenant and not ident.is_root:
        raise HTTPException(status_code=403, detail="cannot list another tenant's tokens")
    if not target and not ident.is_root:
        target = ident.tenant
    sql = (
        "SELECT id, tenant_slug, name, token_prefix, role, scopes, created_at, "
        "last_used_at, expires_at, revoked_at FROM platform_token WHERE 1=1 "
    )
    params: list = []
    if target:
        sql += "AND tenant_slug=? "
        params.append(target)
    if not include_revoked:
        sql += "AND revoked_at IS NULL "
    sql += "ORDER BY id DESC LIMIT 500"
    con = _control_conn()
    try:
        rows = con.execute(sql, params).fetchall()
        return {"ok": True, "items": [_platform_token_dict(r) for r in rows]}
    finally:
        con.close()


@app.delete("/platform/tokens/{token_id}", dependencies=[Depends(require_token)])
def platform_revoke_token(token_id: int):
    ident = _require_identity_scope("admin")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT id, tenant_slug, revoked_at FROM platform_token WHERE id=?",
            (token_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="token not found")
        if row["tenant_slug"] != ident.tenant and not ident.is_root:
            raise HTTPException(status_code=403, detail="cannot revoke another tenant's token")
        revoked = row["revoked_at"] or _now()
        con.execute("UPDATE platform_token SET revoked_at=? WHERE id=?",
                    (revoked, token_id))
        con.commit()
        return {"ok": True, "id": token_id, "tenant": row["tenant_slug"],
                "revoked_at": revoked}
    finally:
        con.close()


# --- команды и профили: личное хранилище + общие пространства ---------------

def _valid_member_role(role: str) -> str:
    value = str(role or "").strip().lower()
    if value not in ROLE_SCOPES:
        raise HTTPException(status_code=400, detail="role: reader|editor|admin")
    return value


@app.get("/platform/teams", dependencies=[Depends(require_token)])
def platform_list_teams():
    ident = _require_identity_scope("admin")
    con = _control_conn()
    try:
        if ident.is_root:
            rows = con.execute(
                "SELECT slug, name, tenant_slug, status, created_at, updated_at "
                "FROM platform_team ORDER BY slug").fetchall()
            return {"ok": True, "items": [_platform_team_dict(r) for r in rows]}
        if not ident.profile:
            raise HTTPException(status_code=403, detail="profile token required")
        rows = con.execute(
            "SELECT t.slug, t.name, t.tenant_slug, t.status, t.created_at, "
            "t.updated_at, m.role AS member_role FROM platform_team t "
            "JOIN platform_member m ON m.team_slug=t.slug "
            "WHERE m.profile_slug=? ORDER BY t.slug", (ident.profile,)).fetchall()
        return {"ok": True, "items": [
            {**_platform_team_dict(r), "role": r["member_role"]} for r in rows]}
    finally:
        con.close()


@app.post("/platform/teams", dependencies=[Depends(require_token)])
async def platform_create_team(body: PlatformTeamIn):
    _require_root_identity()
    slug = _workspace_slug(body.slug, "team")
    name = body.name.strip() or slug
    store = _team_store_tenant(slug)
    now = _now()
    con = _control_conn()
    try:
        if con.execute("SELECT 1 FROM platform_team WHERE slug=?", (slug,)).fetchone():
            raise HTTPException(status_code=409, detail="team already exists")
        if con.execute("SELECT 1 FROM platform_tenant WHERE slug=?", (store,)).fetchone():
            raise HTTPException(status_code=409, detail="tenant store already exists")
        con.execute(
            "INSERT INTO platform_tenant(slug, name, status, created_at, updated_at) "
            "VALUES(?, ?, 'active', ?, ?)", (store, f"team:{name}", now, now))
        con.execute(
            "INSERT INTO platform_team(slug, name, tenant_slug, status, "
            "created_at, updated_at) VALUES(?, ?, ?, 'active', ?, ?)",
            (slug, name, store, now, now))
        con.commit()
    finally:
        con.close()
    try:
        await asyncio.to_thread(_ensure_tenant_store, store)
    except Exception as exc:
        con = _control_conn()
        try:
            con.execute("DELETE FROM platform_team WHERE slug=?", (slug,))
            con.execute("DELETE FROM platform_tenant WHERE slug=?", (store,))
            con.commit()
        finally:
            con.close()
        raise HTTPException(
            status_code=500,
            detail=f"failed to initialize team store: {type(exc).__name__}")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, name, tenant_slug, status, created_at, updated_at "
            "FROM platform_team WHERE slug=?", (slug,)).fetchone()
        return {"ok": True, **_platform_team_dict(row)}
    finally:
        con.close()


@app.get("/platform/teams/{team_slug}", dependencies=[Depends(require_token)])
def platform_get_team(team_slug: str):
    ident = _require_identity_scope("admin")
    slug = _workspace_slug(team_slug, "team")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT t.slug, t.name, t.tenant_slug, t.status, t.created_at, "
            "t.updated_at, m.role AS member_role FROM platform_team t "
            "LEFT JOIN platform_member m ON m.team_slug=t.slug "
            "  AND m.profile_slug=? WHERE t.slug=?",
            (ident.profile if not ident.is_root else "", slug)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="team not found")
        out = _platform_team_dict(row)
        if ident.is_root:
            out["role"] = "root"
        elif not ident.profile or not row["member_role"]:
            raise HTTPException(status_code=403, detail="not a member of this team")
        else:
            out["role"] = row["member_role"]
        return {"ok": True, **out}
    finally:
        con.close()


@app.patch("/platform/teams/{team_slug}", dependencies=[Depends(require_token)])
def platform_update_team(team_slug: str, body: PlatformTeamPatch):
    _require_root_identity()
    slug = _workspace_slug(team_slug, "team")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, name, tenant_slug, status FROM platform_team WHERE slug=?",
            (slug,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="team not found")
        name = row["name"]
        status = row["status"]
        if body.name is not None:
            name = body.name.strip() or row["name"]
        if body.status is not None:
            status = body.status.strip().lower()
            if status not in ("active", "disabled"):
                raise HTTPException(status_code=400, detail="status: active|disabled")
        now = _now()
        con.execute(
            "UPDATE platform_team SET name=?, status=?, updated_at=? WHERE slug=?",
            (name, status, now, slug))
        con.execute(
            "UPDATE platform_tenant SET name=?, status=?, updated_at=? WHERE slug=?",
            (f"team:{name}", status, now, row["tenant_slug"]))
        con.commit()
        row = con.execute(
            "SELECT slug, name, tenant_slug, status, created_at, updated_at "
            "FROM platform_team WHERE slug=?", (slug,)).fetchone()
        return {"ok": True, **_platform_team_dict(row)}
    finally:
        con.close()


@app.get("/platform/profiles", dependencies=[Depends(require_token)])
def platform_list_profiles():
    _require_root_identity()
    con = _control_conn()
    try:
        rows = con.execute(
            "SELECT slug, name, tenant_slug, status, created_at, updated_at "
            "FROM platform_profile ORDER BY slug").fetchall()
        return {"ok": True, "items": [_platform_profile_dict(r) for r in rows]}
    finally:
        con.close()


@app.post("/platform/profiles", dependencies=[Depends(require_token)])
async def platform_create_profile(body: PlatformProfileIn):
    _require_root_identity()
    slug = _workspace_slug(body.slug, "profile")
    name = body.name.strip() or slug
    store = _profile_store_tenant(slug)
    team_slug = body.team.strip().lower()
    role = _valid_member_role(body.role)
    if team_slug and not _WORKSPACE_SLUG_RE.fullmatch(team_slug):
        raise HTTPException(status_code=400, detail="invalid team slug")
    now = _now()
    con = _control_conn()
    try:
        if con.execute("SELECT 1 FROM platform_profile WHERE slug=?", (slug,)).fetchone():
            raise HTTPException(status_code=409, detail="profile already exists")
        if con.execute("SELECT 1 FROM platform_tenant WHERE slug=?", (store,)).fetchone():
            raise HTTPException(status_code=409, detail="tenant store already exists")
        if team_slug:
            team = con.execute(
                "SELECT slug, status FROM platform_team WHERE slug=?",
                (team_slug,)).fetchone()
            if not team:
                raise HTTPException(status_code=404, detail="team not found")
            if team["status"] != "active":
                raise HTTPException(status_code=400, detail="team is disabled")
        con.execute(
            "INSERT INTO platform_tenant(slug, name, status, created_at, updated_at) "
            "VALUES(?, ?, 'active', ?, ?)", (store, f"profile:{name}", now, now))
        con.execute(
            "INSERT INTO platform_profile(slug, name, tenant_slug, status, "
            "created_at, updated_at) VALUES(?, ?, ?, 'active', ?, ?)",
            (slug, name, store, now, now))
        if team_slug:
            con.execute(
                "INSERT INTO platform_member(team_slug, profile_slug, role, "
                "created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
                (team_slug, slug, role, now, now))
        con.commit()
    finally:
        con.close()
    try:
        await asyncio.to_thread(_ensure_tenant_store, store)
    except Exception as exc:
        con = _control_conn()
        try:
            con.execute("DELETE FROM platform_member WHERE profile_slug=?", (slug,))
            con.execute("DELETE FROM platform_profile WHERE slug=?", (slug,))
            con.execute("DELETE FROM platform_tenant WHERE slug=?", (store,))
            con.commit()
        finally:
            con.close()
        raise HTTPException(
            status_code=500,
            detail=f"failed to initialize profile store: {type(exc).__name__}")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, name, tenant_slug, status, created_at, updated_at "
            "FROM platform_profile WHERE slug=?", (slug,)).fetchone()
        out = {"ok": True, **_platform_profile_dict(row)}
        out["membership"] = (
            {"team": team_slug, "role": role} if team_slug else None)
        return out
    finally:
        con.close()


@app.patch("/platform/profiles/{profile_slug}", dependencies=[Depends(require_token)])
def platform_update_profile(profile_slug: str, body: PlatformProfilePatch):
    _require_root_identity()
    slug = _workspace_slug(profile_slug, "profile")
    con = _control_conn()
    try:
        row = con.execute(
            "SELECT slug, name, tenant_slug, status FROM platform_profile WHERE slug=?",
            (slug,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="profile not found")
        name = row["name"]
        status = row["status"]
        if body.name is not None:
            name = body.name.strip() or row["name"]
        if body.status is not None:
            status = body.status.strip().lower()
            if status not in ("active", "disabled"):
                raise HTTPException(status_code=400, detail="status: active|disabled")
        if status == "disabled" and row["status"] != "disabled":
            # Профиль последнего активного root-аккаунта не выключаем: иначе
            # администратор теряет доступ к управлению (кроме CLI/токена).
            root_account = con.execute(
                "SELECT 1 FROM platform_account WHERE profile_slug=? "
                "AND is_root=1 AND status='active'", (slug,)).fetchone()
            if root_account:
                active_roots = int(con.execute(
                    "SELECT count(*) AS c FROM platform_account a "
                    "JOIN platform_profile p ON p.slug=a.profile_slug "
                    "WHERE a.is_root=1 AND a.status='active' "
                    "AND p.status='active'").fetchone()["c"])
                if active_roots <= 1:
                    raise HTTPException(
                        status_code=409,
                        detail="cannot disable the profile of the last active "
                               "root account")
        now = _now()
        con.execute(
            "UPDATE platform_profile SET name=?, status=?, updated_at=? WHERE slug=?",
            (name, status, now, slug))
        con.execute(
            "UPDATE platform_tenant SET name=?, status=?, updated_at=? WHERE slug=?",
            (f"profile:{name}", status, now, row["tenant_slug"]))
        con.commit()
        row = con.execute(
            "SELECT slug, name, tenant_slug, status, created_at, updated_at "
            "FROM platform_profile WHERE slug=?", (slug,)).fetchone()
        return {"ok": True, **_platform_profile_dict(row)}
    finally:
        con.close()


@app.get("/platform/teams/{team_slug}/members",
         dependencies=[Depends(require_token)])
def platform_list_team_members(team_slug: str):
    ident = _require_identity_scope("admin")
    slug = _workspace_slug(team_slug, "team")
    con = _control_conn()
    try:
        _require_team_manager(ident, slug, con)
        rows = con.execute(
            "SELECT m.team_slug, m.profile_slug, m.role, m.source, m.created_at, "
            "m.updated_at, p.name AS profile_name, p.status AS profile_status "
            "FROM platform_member m LEFT JOIN platform_profile p "
            "  ON p.slug=m.profile_slug WHERE m.team_slug=? "
            "ORDER BY m.profile_slug", (slug,)).fetchall()
        items = []
        for r in rows:
            item = _platform_member_dict(r)
            item["name"] = r["profile_name"] or ""
            item["profile_status"] = r["profile_status"] or ""
            items.append(item)
        return {"ok": True, "team": slug, "items": items}
    finally:
        con.close()


@app.post("/platform/teams/{team_slug}/members",
          dependencies=[Depends(require_token)])
def platform_add_team_member(team_slug: str, body: PlatformMemberIn):
    ident = _require_identity_scope("admin")
    slug = _workspace_slug(team_slug, "team")
    profile_slug = _workspace_slug(body.profile, "profile")
    role = _valid_member_role(body.role)
    con = _control_conn()
    try:
        team = _require_team_manager(ident, slug, con)
        if team["status"] != "active":
            raise HTTPException(status_code=400, detail="team is disabled")
        prow = con.execute(
            "SELECT slug, status FROM platform_profile WHERE slug=?",
            (profile_slug,)).fetchone()
        if not prow:
            raise HTTPException(status_code=404, detail="profile not found")
        if prow["status"] != "active":
            raise HTTPException(status_code=400, detail="profile is disabled")
        if con.execute(
                "SELECT 1 FROM platform_member WHERE team_slug=? AND profile_slug=?",
                (slug, profile_slug)).fetchone():
            raise HTTPException(status_code=409, detail="already a team member")
        now = _now()
        con.execute(
            "INSERT INTO platform_member(team_slug, profile_slug, role, source, "
            "created_at, updated_at) VALUES(?, ?, ?, 'manual', ?, ?)",
            (slug, profile_slug, role, now, now))
        con.commit()
        row = con.execute(
            "SELECT team_slug, profile_slug, role, source, created_at, updated_at "
            "FROM platform_member WHERE team_slug=? AND profile_slug=?",
            (slug, profile_slug)).fetchone()
        return {"ok": True, **_platform_member_dict(row)}
    finally:
        con.close()


@app.patch("/platform/teams/{team_slug}/members/{profile_slug}",
           dependencies=[Depends(require_token)])
def platform_update_team_member(team_slug: str, profile_slug: str,
                                body: PlatformMemberPatch):
    ident = _require_identity_scope("admin")
    slug = _workspace_slug(team_slug, "team")
    profile_slug = _workspace_slug(profile_slug, "profile")
    role = _valid_member_role(body.role)
    con = _control_conn()
    try:
        _require_team_manager(ident, slug, con)
        row = con.execute(
            "SELECT team_slug, profile_slug, role, source, created_at, updated_at "
            "FROM platform_member WHERE team_slug=? AND profile_slug=?",
            (slug, profile_slug)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="team member not found")
        con.execute(
            "UPDATE platform_member SET role=?, source='manual', updated_at=? "
            "WHERE team_slug=? AND profile_slug=?",
            (role, _now(), slug, profile_slug))
        con.commit()
        row = con.execute(
            "SELECT team_slug, profile_slug, role, source, created_at, updated_at "
            "FROM platform_member WHERE team_slug=? AND profile_slug=?",
            (slug, profile_slug)).fetchone()
        return {"ok": True, **_platform_member_dict(row)}
    finally:
        con.close()


@app.delete("/platform/teams/{team_slug}/members/{profile_slug}",
            dependencies=[Depends(require_token)])
def platform_remove_team_member(team_slug: str, profile_slug: str):
    ident = _require_identity_scope("admin")
    slug = _workspace_slug(team_slug, "team")
    profile_slug = _workspace_slug(profile_slug, "profile")
    con = _control_conn()
    try:
        _require_team_manager(ident, slug, con)
        row = con.execute(
            "SELECT 1 FROM platform_member WHERE team_slug=? AND profile_slug=?",
            (slug, profile_slug)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="team member not found")
        con.execute(
            "DELETE FROM platform_member WHERE team_slug=? AND profile_slug=?",
            (slug, profile_slug))
        con.commit()
        return {"ok": True, "team": slug, "profile": profile_slug,
                "deleted": True}
    finally:
        con.close()


# =============================================================================
# Этап 3. Аутентификация: локальные аккаунты, сессии, OIDC, администрирование
# =============================================================================

class LocalLoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=1, max_length=1024)


class AccountCreateIn(BaseModel):
    username: str = Field(min_length=2, max_length=48)
    password: str | None = Field(None, max_length=1024)
    email: str = Field("", max_length=254)
    display_name: str = Field("", max_length=128)
    is_root: bool = False


class AccountPatchIn(BaseModel):
    display_name: str | None = Field(None, max_length=128)
    email: str | None = Field(None, max_length=254)
    status: str | None = Field(None, max_length=16)
    is_root: bool | None = None


class AccountPasswordIn(BaseModel):
    password: str | None = Field(None, max_length=1024)


class IdentityLinkIn(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    subject: str = Field(min_length=1, max_length=255)
    email: str = Field("", max_length=254)
    email_verified: bool = False


class GroupMapIn(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    group_name: str = Field(min_length=1, max_length=255)
    team_slug: str = Field("", max_length=30)
    role: str = Field("reader", max_length=16)
    grant_root: bool = False
    enabled: bool = True


class GroupMapPatchIn(BaseModel):
    group_name: str | None = Field(None, max_length=255)
    team_slug: str | None = Field(None, max_length=30)
    role: str | None = Field(None, max_length=16)
    grant_root: bool | None = None
    enabled: bool | None = None


def _auth_meta(request: Request) -> tuple[str, str]:
    """(sha256 IP, user-agent) для аудита; сырой IP нигде не сохраняется."""
    ip = ""
    if os.environ.get("ANAMNESIS_TRUSTED_PROXY", "0").strip() == "1":
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            ip = xff.split(",")[0].strip()
    if not ip:
        ip = request.client.host if request.client else "-"
    ua = request.headers.get("user-agent", "") or ""
    return auth.hash_ip(ip[:128]), ua[:255]


def _same_origin(request: Request) -> bool:
    """Сверка Origin/Referer с Host запроса. Схему не сравниваем: за reverse
    proxy TLS терминируется, а Host прокси обычно сохраняет."""
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return False
    for header in ("origin", "referer"):
        raw = (request.headers.get(header) or "").strip()
        if not raw:
            continue
        try:
            parts = urlsplit(raw)
        except Exception:
            return False
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return False
        return parts.netloc.lower() == host
    return False


def _require_ui_origin(request: Request) -> None:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin request rejected")


def _ui_require_session(request: Request):
    ident = _IDENTITY.get()
    session = _UI_SESSION.get()
    if not session or ident is None or ident.role == "anonymous":
        raise HTTPException(status_code=401, detail="authentication required")
    return ident, session


def _ui_require_csrf(request: Request, session) -> None:
    header = (request.headers.get("x-csrf-token")
              or request.headers.get("x-anamnesis-csrf") or "").strip()
    cookie = request.cookies.get(auth.csrf_cookie_name(), "")
    if not auth.verify_csrf(session, header, cookie):
        raise HTTPException(status_code=403, detail="csrf check failed")


def _session_payload(row, csrf_token: str, ident: Identity | None = None) -> dict:
    account = {
        "id": int(row["account_id"]), "username": row["username"],
        "display_name": row["display_name"] or "",
        "email": row["email"] or "", "is_root": bool(row["is_root"]),
        "root_source": row["root_source"] or "",
        "profile": row["profile_slug"], "profile_name": row["profile_name"] or "",
    }
    ident = ident or _IDENTITY.get()
    active_ident = ident if ident is not None and ident.role != "anonymous" else None
    role = active_ident.role if active_ident is not None else "admin"
    team = active_ident.team if active_ident is not None else ""
    return {
        "ok": True, "authenticated": True, "account": account,
        "is_root": bool(row["is_root"]), "role": role,
        "team": team or None, "space": "team" if team else "personal",
        "profile": row["profile_slug"], "csrf_token": csrf_token,
        "session": {
            "id": int(row["session_id"]), "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "last_seen_at": row["last_seen_at"],
        },
    }


def _set_session_cookies(response, session: dict) -> None:
    secure = auth.cookie_secure()
    common = {"path": "/", "secure": secure, "samesite": "lax"}
    max_age = auth.session_ttl_seconds()
    response.set_cookie(auth.session_cookie_name(), session["token"],
                        httponly=True, max_age=max_age, **common)
    response.set_cookie(auth.csrf_cookie_name(), session["csrf_token"],
                        httponly=False, max_age=max_age, **common)


def _clear_session_cookies(response) -> None:
    secure = auth.cookie_secure()
    response.delete_cookie(auth.session_cookie_name(), path="/", secure=secure,
                           httponly=True, samesite="lax")
    response.delete_cookie(auth.csrf_cookie_name(), path="/", secure=secure,
                           httponly=False, samesite="lax")


def _clear_state_cookie(response) -> None:
    response.delete_cookie(auth.state_cookie_name(), path="/",
                           secure=auth.cookie_secure(), httponly=True,
                           samesite="lax")


def _auth_json(payload: dict, status_code: int = 200,
               session: dict | None = None, clear_session: bool = False):
    response = JSONResponse(payload, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    if session is not None:
        _set_session_cookies(response, session)
    if clear_session:
        _clear_session_cookies(response)
    return response


def _auth_methods_info(con) -> dict:
    local = bool(con.execute(
        "SELECT 1 FROM platform_account WHERE password_hash<>'' LIMIT 1"
    ).fetchone()) and auth.argon2_available()
    oidc = False
    provider = ""
    try:
        settings = auth.oidc_settings()
        if settings is not None:
            oidc = True
            provider = settings.provider
    except auth.AuthError:
        oidc = False
    return {"local": local, "oidc": oidc, "oidc_provider": provider or None}


def _login_rate_key(username: str, ip_hash: str) -> str:
    raw = str(username or "").strip().lower()[:128]
    return hashlib.sha256((raw + "|" + str(ip_hash or "")).encode("utf-8")).hexdigest()


def _local_login_sync(username: str, password: str, ip_hash: str, ua: str) -> dict:
    """Проверить логин/пароль и выдать сессию. Выполняется в рабочем потоке."""
    con = _control_conn()
    try:
        if not auth.argon2_available():
            return {"status": 503, "detail": "local authentication is unavailable"}
        rate_key = _login_rate_key(username, ip_hash)
        locked, retry = auth.login_locked(con, rate_key)
        if locked:
            auth.audit_event(
                con, "login_locked", actor_name=str(username)[:128],
                detail="rate_limit", rate_key=rate_key, ip_hash=ip_hash,
                user_agent=ua)
            return {"status": 429, "detail": "too many login attempts",
                    "retry": retry}
        account, reason, new_hash = auth.authenticate_password(
            con, username, password)
        if reason != "ok" or account is None:
            if reason == "ok":
                reason = "invalid"
            auth.audit_event(
                con, "login_fail",
                account_id=int(account["id"]) if account is not None else None,
                actor_name=(account["username"] if account is not None
                            else str(username)[:128]),
                detail=reason, rate_key=rate_key, ip_hash=ip_hash,
                user_agent=ua)
            return {"status": 401, "detail": "invalid username or password"}
        if new_hash:
            con.execute(
                "UPDATE platform_account SET password_hash=?, updated_at=? WHERE id=?",
                (new_hash, _now(), int(account["id"])))
            con.commit()
        session = auth.create_session(
            con, int(account["id"]), user_agent=ua, ip_hash=ip_hash)
        auth.audit_event(
            con, "login_ok", account_id=int(account["id"]),
            actor_name=account["username"], detail="local",
            ip_hash=ip_hash, user_agent=ua)
        row = auth.resolve_session(con, session["token"], touch=False)
        if row is None:
            return {"status": 500, "detail": "session could not be created"}
        return {"status": 200, "session": session, "row": dict(row)}
    except auth.AuthError as exc:
        LOG.warning("local login failed: %s", exc)
        return {"status": 503, "detail": "local authentication is unavailable"}
    finally:
        con.close()


def _oidc_login_sync(settings, userinfo: dict, ip_hash: str, ua: str) -> dict:
    """Завершить OIDC-вход: аккаунт/группы, tenant store, сессия, аудит."""
    con = _control_conn()
    provider = settings.provider
    subject = str(userinfo.get("sub") or "")
    try:
        try:
            res = auth.resolve_or_provision_oidc(con, settings, userinfo)
        except auth.OidcLoginError as exc:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{provider}",
                provider=provider, subject=subject, detail=exc.code,
                ip_hash=ip_hash, user_agent=ua)
            return {"ok": False, "code": exc.code}
        account = res["account"]
        if res["created"]:
            try:
                _ensure_tenant_store(account["profile_tenant"])
            except Exception as exc:
                LOG.exception("OIDC: не создан tenant store для %s", account["profile"])
                auth.audit_event(
                    con, "oidc_fail", account_id=account["id"],
                    actor_name=f"oidc:{provider}", provider=provider,
                    subject=subject, detail="store_init_failed",
                    ip_hash=ip_hash, user_agent=ua)
                return {"ok": False, "code": "store_init_failed"}
        session = auth.create_session(
            con, account["id"], user_agent=ua, ip_hash=ip_hash)
        detail = ("created" if res["created"]
                  else ("linked" if res["linked"] else "login"))
        auth.audit_event(
            con, "oidc_login_ok", account_id=account["id"],
            actor_name=account["username"], provider=provider,
            subject=subject, detail=detail, ip_hash=ip_hash, user_agent=ua)
        row = auth.resolve_session(con, session["token"], touch=False)
        if row is None:
            return {"ok": False, "code": "session_failed"}
        return {"ok": True, "session": session, "row": dict(row),
                "created": res["created"], "linked": res["linked"]}
    finally:
        con.close()


def _safe_error_code(value: str) -> str:
    raw = str(value or "")
    return raw if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", raw) else "auth_failed"


def _oidc_error_redirect(code: str):
    response = RedirectResponse(
        "/ui/?auth_error=" + _safe_error_code(code), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    _clear_state_cookie(response)
    return response


@app.get("/ui/auth/methods")
def ui_auth_methods():
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    con = _control_conn()
    try:
        methods = _auth_methods_info(con)
    finally:
        con.close()
    return _auth_json({"ok": True, **methods})


@app.post("/ui/auth/local")
async def ui_auth_local(body: LocalLoginIn, request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    _require_ui_origin(request)
    ip_hash, ua = _auth_meta(request)
    result = await asyncio.to_thread(
        _local_login_sync, body.username, body.password, ip_hash, ua)
    if result["status"] != 200:
        response = JSONResponse({"detail": result["detail"]},
                                status_code=int(result["status"]))
        response.headers["Cache-Control"] = "no-store"
        if result.get("retry"):
            response.headers["Retry-After"] = str(result["retry"])
        return response
    session = result["session"]
    payload = _session_payload(result["row"], session["csrf_token"], ident=None)
    return _auth_json(payload, session=session)


@app.post("/ui/auth/logout")
def ui_auth_logout(request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    _require_ui_origin(request)
    ident, row = _ui_require_session(request)
    _ui_require_csrf(request, row)
    ip_hash, ua = _auth_meta(request)
    token = request.cookies.get(auth.session_cookie_name(), "")
    con = _control_conn()
    try:
        auth.revoke_session_by_token(con, token)
        auth.audit_event(
            con, "logout", account_id=int(row["account_id"]),
            actor_name=row["username"], ip_hash=ip_hash, user_agent=ua)
    finally:
        con.close()
    return _auth_json({"ok": True}, clear_session=True)


@app.post("/ui/auth/logout-all")
def ui_auth_logout_all(request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    _require_ui_origin(request)
    ident, row = _ui_require_session(request)
    _ui_require_csrf(request, row)
    ip_hash, ua = _auth_meta(request)
    account_id = int(row["account_id"])
    con = _control_conn()
    try:
        revoked = auth.revoke_all_sessions(con, account_id)
        auth.audit_event(
            con, "logout_all", account_id=account_id,
            actor_name=row["username"], detail=f"revoked={revoked}",
            ip_hash=ip_hash, user_agent=ua)
    finally:
        con.close()
    return _auth_json({"ok": True, "revoked": revoked}, clear_session=True)


@app.get("/ui/auth/session")
def ui_auth_session(request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    ident = _IDENTITY.get()
    row = _UI_SESSION.get()
    if not row or ident is None or ident.role == "anonymous":
        return _auth_json({"ok": True, "authenticated": False, "account": None})
    csrf_cookie = request.cookies.get(auth.csrf_cookie_name(), "")
    new_csrf = ""
    stored = str(row["csrf_hash"] or "")
    valid_cookie = (bool(csrf_cookie) and bool(stored)
                    and secrets.compare_digest(
                        auth.hash_token(csrf_cookie), stored))
    if not valid_cookie:
        # Cookie CSRF потерян/не совпал: выдаём новый токен и обновляем хеш
        # в сессии. Старый токен становится недействительным.
        new_csrf = auth.new_csrf_token()
        con = _control_conn()
        try:
            con.execute("UPDATE platform_session SET csrf_hash=? WHERE id=?",
                        (auth.hash_token(new_csrf), int(row["session_id"])))
            con.commit()
        finally:
            con.close()
        csrf_cookie = new_csrf
        row = dict(row)
        row["csrf_hash"] = auth.hash_token(new_csrf)
    payload = _session_payload(row, csrf_cookie, ident=ident)
    response = _auth_json(payload)
    if new_csrf:
        response.set_cookie(
            auth.csrf_cookie_name(), new_csrf,
            max_age=auth.session_ttl_seconds(), path="/",
            secure=auth.cookie_secure(), httponly=False, samesite="lax")
    return response


@app.get("/ui/auth/sessions")
def ui_auth_sessions(request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    ident, row = _ui_require_session(request)
    con = _control_conn()
    try:
        items = auth.list_sessions(con, int(row["account_id"]))
    finally:
        con.close()
    current_id = int(row["session_id"])
    for item in items:
        item["current"] = item["id"] == current_id
    return _auth_json({"ok": True, "items": items})


@app.delete("/ui/auth/sessions/{session_id}")
def ui_auth_revoke_session(session_id: int, request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    _require_ui_origin(request)
    ident, row = _ui_require_session(request)
    _ui_require_csrf(request, row)
    ip_hash, ua = _auth_meta(request)
    account_id = int(row["account_id"])
    current_id = int(row["session_id"])
    con = _control_conn()
    try:
        target = con.execute(
            "SELECT id FROM platform_session WHERE id=? AND account_id=? "
            "AND revoked_at IS NULL", (int(session_id), account_id)).fetchone()
        if target is None:
            raise HTTPException(status_code=404, detail="session not found")
        auth.revoke_session(con, int(session_id), account_id=account_id)
        auth.audit_event(
            con, "session_revoke", account_id=account_id,
            actor_name=row["username"], subject=f"session:{int(session_id)}",
            detail="self", ip_hash=ip_hash, user_agent=ua)
    finally:
        con.close()
    current = int(session_id) == current_id
    response = _auth_json(
        {"ok": True, "revoked": True, "current": current},
        clear_session=current)
    return response


@app.post("/ui/auth/password")
def ui_auth_password_change(body: PasswordChangeIn, request: Request):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    _require_ui_origin(request)
    ident, row = _ui_require_session(request)
    _ui_require_csrf(request, row)
    if not auth.argon2_available():
        raise HTTPException(status_code=503,
                            detail="local authentication is unavailable")
    ip_hash, ua = _auth_meta(request)
    account_id = int(row["account_id"])
    con = _control_conn()
    try:
        account = auth.get_account(con, account_id)
        if account is None:
            raise HTTPException(status_code=401, detail="authentication required")
        if not account["password_hash"]:
            raise HTTPException(
                status_code=400,
                detail="password login is not configured for this account")
        ok, _needs = auth.verify_password(
            body.current_password, account["password_hash"])
        if not ok:
            auth.audit_event(
                con, "password_change_fail", account_id=account_id,
                actor_name=account["username"], detail="bad_current_password",
                ip_hash=ip_hash, user_agent=ua)
            raise HTTPException(status_code=403,
                                detail="current password is incorrect")
        if secrets.compare_digest(body.new_password, body.current_password):
            raise HTTPException(status_code=400,
                                detail="new password must differ from current")
        try:
            new_hash = auth.hash_password(body.new_password)
        except auth.AuthError as exc:
            auth.audit_event(
                con, "password_change_fail", account_id=account_id,
                actor_name=account["username"], detail="policy",
                ip_hash=ip_hash, user_agent=ua)
            raise HTTPException(status_code=400, detail=str(exc))
        now_iso = _now()
        con.execute(
            "UPDATE platform_account SET password_hash=?, updated_at=? WHERE id=?",
            (new_hash, now_iso, account_id))
        auth.revoke_all_sessions(
            con, account_id, now=now_iso, except_id=int(row["session_id"]),
            commit=False)
        con.commit()
        new_session = auth.rotate_session(
            con, row, now=now_iso, user_agent=ua, ip_hash=ip_hash)
        auth.audit_event(
            con, "password_change_ok", account_id=account_id,
            actor_name=account["username"], detail="self",
            ip_hash=ip_hash, user_agent=ua)
        return _auth_json({
            "ok": True, "csrf_token": new_session["csrf_token"],
            "sessions_revoked": True,
            "session": {"id": new_session["id"],
                        "expires_at": new_session["expires_at"]},
        }, session=new_session)
    finally:
        con.close()


@app.get("/ui/auth/oidc/start")
async def ui_oidc_start(request: Request,
                        next: str | None = Query(None, max_length=512)):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    if origin and not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin request rejected")
    try:
        settings = auth.oidc_settings()
    except auth.AuthError as exc:
        LOG.warning("OIDC: ошибка конфигурации: %s", exc)
        raise HTTPException(status_code=503,
                            detail="OIDC is not configured correctly")
    if settings is None:
        raise HTTPException(status_code=404, detail="OIDC is not configured")
    ip_hash, ua = _auth_meta(request)
    try:
        discovery = await auth_oidc.discover(settings.config)
    except OidcError as exc:
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{settings.provider}",
                provider=settings.provider, detail=exc.code,
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _auth_json({"detail": "OIDC discovery failed",
                           "code": _safe_error_code(exc.code)}, status_code=502)
    verifier, challenge = auth_oidc.new_pkce()
    con = _control_conn()
    try:
        flow = auth.create_flow(
            con, settings.provider, verifier, settings.config.redirect_uri,
            auth.safe_next_path(next))
        auth.audit_event(
            con, "oidc_start", actor_name=f"oidc:{settings.provider}",
            provider=settings.provider, detail="started",
            ip_hash=ip_hash, user_agent=ua)
    finally:
        con.close()
    url = auth_oidc.build_authorization_url(
        settings.config, discovery, flow["state"], challenge)
    response = RedirectResponse(url, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        auth.state_cookie_name(), flow["state"],
        max_age=auth.oidc_flow_ttl_seconds(), path="/",
        secure=auth.cookie_secure(), httponly=True, samesite="lax")
    return response


@app.get("/ui/auth/oidc/callback")
async def ui_oidc_callback(
        request: Request,
        code: str | None = Query(None, max_length=4096),
        state: str | None = Query(None, max_length=512),
        error: str | None = Query(None, max_length=512)):
    if not auth.ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    ip_hash, ua = _auth_meta(request)
    provider = "oidc"
    settings = None
    try:
        settings = auth.oidc_settings()
        if settings is not None:
            provider = settings.provider
    except auth.AuthError:
        settings = None
    if settings is None:
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name="oidc", detail="oidc_not_configured",
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _oidc_error_redirect("oidc_not_configured")
    cookie_state = request.cookies.get(auth.state_cookie_name(), "")
    if (not state or not cookie_state or len(state) > 512
            or len(cookie_state) > 512
            or not secrets.compare_digest(state, cookie_state)):
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{provider}",
                provider=provider, detail="state_mismatch",
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _oidc_error_redirect("state_mismatch")
    con = _control_conn()
    try:
        flow = auth.consume_flow(con, state, provider)
    finally:
        con.close()
    if flow is None:
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{provider}",
                provider=provider, detail="state_invalid",
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _oidc_error_redirect("state_invalid")
    if error:
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{provider}",
                provider=provider, detail="idp_denied",
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _oidc_error_redirect("idp_denied")
    if not code or len(code) > 4096:
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{provider}",
                provider=provider, detail="missing_code",
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _oidc_error_redirect("missing_code")
    try:
        discovery = await auth_oidc.discover(settings.config)
        access_token = await auth_oidc.exchange_code(
            settings.config, discovery, code, flow["code_verifier"])
        userinfo = await auth_oidc.fetch_userinfo(
            settings.config, discovery, access_token)
    except OidcError as exc:
        con = _control_conn()
        try:
            auth.audit_event(
                con, "oidc_fail", actor_name=f"oidc:{provider}",
                provider=provider, detail=exc.code,
                ip_hash=ip_hash, user_agent=ua)
        finally:
            con.close()
        return _oidc_error_redirect(exc.code)
    result = await asyncio.to_thread(
        _oidc_login_sync, settings, userinfo, ip_hash, ua)
    if not result.get("ok"):
        return _oidc_error_redirect(result.get("code", "login_failed"))
    next_path = flow["next_path"] or "/ui/"
    response = RedirectResponse(next_path, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    _set_session_cookies(response, result["session"])
    _clear_state_cookie(response)
    return response


# --- административный API этапа 3 (только root-токен; сессии сюда не ходят) ---

def _auth_actor(ident: Identity) -> str:
    if ident.legacy:
        return "legacy-token"
    if ident.token_id is not None:
        return f"token:{int(ident.token_id)}"
    return "session"


def _admin_audit(con, request: Request, ident: Identity, kind: str, *,
                 account_id: int | None = None, subject: str = "",
                 detail: str = "", provider: str = "") -> None:
    ip_hash, ua = _auth_meta(request)
    auth.audit_event(
        con, kind, account_id=account_id, actor_name=_auth_actor(ident),
        provider=provider, subject=subject, detail=detail,
        ip_hash=ip_hash, user_agent=ua)


def _last_root_guard(con, target, *, new_status: str, new_is_root: bool) -> None:
    """Не дать отключить/разжаловать последний активный root-аккаунт."""
    was_active_root = (bool(target["is_root"]) and target["status"] == "active"
                       and target["profile_status"] == "active")
    will_be_active_root = (bool(new_is_root) and new_status == "active"
                           and target["profile_status"] == "active")
    if was_active_root and not will_be_active_root:
        count = con.execute(
            "SELECT count(*) AS c FROM platform_account a "
            "JOIN platform_profile p ON p.slug=a.profile_slug "
            "WHERE a.is_root=1 AND a.status='active' AND p.status='active'"
        ).fetchone()["c"]
        if int(count) <= 1:
            raise HTTPException(
                status_code=409,
                detail="cannot disable or demote the last active root account")


def _account_or_404(con, account_id: int):
    row = auth.get_account(con, int(account_id))
    if row is None:
        raise HTTPException(status_code=404, detail="account not found")
    return row


@app.get("/platform/accounts", dependencies=[Depends(require_token)])
def platform_list_accounts(
        status: str = Query("", max_length=16),
        query: str = Query("", max_length=128),
        limit: int = Query(200, ge=1, le=500),
        offset: int = Query(0, ge=0)):
    _require_root_identity()
    status_v = status.strip().lower()
    if status_v and status_v not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail="status: active|disabled")
    con = _control_conn()
    try:
        items = auth.list_accounts(
            con, limit=limit, offset=offset, status=status_v, query=query)
    finally:
        con.close()
    return {"ok": True, "items": items, "limit": limit, "offset": offset}


@app.post("/platform/accounts", dependencies=[Depends(require_token)])
async def platform_create_account(body: AccountCreateIn, request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        try:
            created = auth.create_account(
                con, body.username, body.password or None,
                email=body.email, display_name=body.display_name,
                is_root=bool(body.is_root), root_source="local")
        except auth.AuthError as exc:
            msg = str(exc)
            raise HTTPException(
                status_code=409 if "already" in msg else 400, detail=msg)
        except DB_ERRORS:
            raise HTTPException(
                status_code=409, detail="account or email already exists")
    finally:
        con.close()
    try:
        await asyncio.to_thread(_ensure_tenant_store, created["profile_tenant"])
    except Exception as exc:
        LOG.exception("platform account: tenant store init failed")
        con = _control_conn()
        try:
            auth.delete_account(con, created["id"])
        finally:
            con.close()
        raise HTTPException(
            status_code=500,
            detail=f"failed to initialize profile store: {type(exc).__name__}")
    con = _control_conn()
    try:
        _admin_audit(
            con, request, ident, "account_create",
            account_id=created["id"], subject=created["username"], detail="api")
    finally:
        con.close()
    return {"ok": True, "account": created}


@app.get("/platform/accounts/{account_id}", dependencies=[Depends(require_token)])
def platform_get_account(account_id: int):
    _require_root_identity()
    con = _control_conn()
    try:
        row = _account_or_404(con, account_id)
        out = auth.account_dict(row)
        out["identities"] = auth.identities_for_account(con, int(account_id))
        return {"ok": True, "account": out}
    finally:
        con.close()


@app.patch("/platform/accounts/{account_id}", dependencies=[Depends(require_token)])
def platform_update_account(account_id: int, body: AccountPatchIn,
                            request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        target = _account_or_404(con, account_id)
        changes: dict = {}
        if body.display_name is not None:
            changes["display_name"] = body.display_name
        if body.email is not None:
            changes["email"] = body.email
        if body.status is not None:
            status_v = body.status.strip().lower()
            if status_v not in ("active", "disabled"):
                raise HTTPException(status_code=400, detail="status: active|disabled")
            changes["status"] = status_v
        if body.is_root is not None:
            changes["is_root"] = bool(body.is_root)
        if not changes:
            raise HTTPException(status_code=400, detail="no fields to update")
        new_status = changes.get("status", target["status"])
        new_is_root = changes.get("is_root", bool(target["is_root"]))
        _last_root_guard(con, target, new_status=new_status,
                         new_is_root=bool(new_is_root))
        active_sessions = int(con.execute(
            "SELECT count(*) AS c FROM platform_session "
            "WHERE account_id=? AND revoked_at IS NULL",
            (int(account_id),)).fetchone()["c"])
        try:
            old, new = auth.update_account(con, int(account_id), **changes)
        except auth.AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except DB_ERRORS:
            raise HTTPException(
                status_code=409, detail="account or email already exists")
        if changes.get("status") is not None and new["status"] != old["status"]:
            if new["status"] == "disabled":
                _admin_audit(con, request, ident, "account_disable",
                             account_id=int(account_id),
                             subject=new["username"], detail="api")
                if active_sessions:
                    _admin_audit(
                        con, request, ident, "session_revoke_all",
                        account_id=int(account_id), subject=new["username"],
                        detail=f"account_disabled;revoked={active_sessions}")
            else:
                _admin_audit(con, request, ident, "account_enable",
                             account_id=int(account_id),
                             subject=new["username"], detail="api")
        if (changes.get("is_root") is not None
                and bool(new["is_root"]) != bool(old["is_root"])):
            _admin_audit(
                con, request, ident,
                "root_grant" if new["is_root"] else "root_revoke",
                account_id=int(account_id), subject=new["username"], detail="api")
        changed_fields = [k for k in ("display_name", "email") if k in changes]
        if changed_fields:
            _admin_audit(
                con, request, ident, "account_update",
                account_id=int(account_id), subject=new["username"],
                detail=json.dumps({"fields": changed_fields}, ensure_ascii=False))
        return {"ok": True, "account": auth.account_dict(new)}
    finally:
        con.close()


@app.post("/platform/accounts/{account_id}/password",
          dependencies=[Depends(require_token)])
def platform_account_password(account_id: int, body: AccountPasswordIn,
                              request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        target = _account_or_404(con, account_id)
        generated = False
        password = body.password
        if password is None or password == "":
            password = auth.generate_password()
            generated = True
        try:
            auth.set_account_password(
                con, int(account_id), password, revoke_sessions=True)
        except auth.AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        _admin_audit(
            con, request, ident, "password_reset",
            account_id=int(account_id), subject=target["username"],
            detail="generated" if generated else "provided")
        out = {"ok": True, "generated": generated, "sessions_revoked": True}
        if generated:
            out["password"] = password
        return _auth_json(out)
    finally:
        con.close()


@app.get("/platform/accounts/{account_id}/identities",
         dependencies=[Depends(require_token)])
def platform_account_identities(account_id: int):
    _require_root_identity()
    con = _control_conn()
    try:
        _account_or_404(con, account_id)
        return {"ok": True, "items": auth.identities_for_account(
            con, int(account_id))}
    finally:
        con.close()


@app.post("/platform/accounts/{account_id}/identities",
          dependencies=[Depends(require_token)])
def platform_account_link_identity(account_id: int, body: IdentityLinkIn,
                                   request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        _account_or_404(con, account_id)
        try:
            item = auth.link_identity(
                con, int(account_id), body.provider, body.subject,
                email=body.email, email_verified=bool(body.email_verified))
        except auth.AuthError as exc:
            msg = str(exc)
            raise HTTPException(
                status_code=409 if "already" in msg else 400, detail=msg)
        except DB_ERRORS:
            raise HTTPException(status_code=409, detail="identity already linked")
        _admin_audit(
            con, request, ident, "identity_link", account_id=int(account_id),
            provider=item["provider"], subject=item["subject"], detail="api")
        return {"ok": True, "identity": item}
    finally:
        con.close()


@app.delete("/platform/accounts/{account_id}/identities/{identity_id}",
            dependencies=[Depends(require_token)])
def platform_account_unlink_identity(account_id: int, identity_id: int,
                                     request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        _account_or_404(con, account_id)
        row = con.execute(
            "SELECT provider, subject FROM platform_identity "
            "WHERE id=? AND account_id=?",
            (int(identity_id), int(account_id))).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="identity not found")
        if not auth.unlink_identity(con, int(account_id), int(identity_id)):
            raise HTTPException(status_code=404, detail="identity not found")
        _admin_audit(
            con, request, ident, "identity_unlink", account_id=int(account_id),
            provider=row["provider"], subject=row["subject"], detail="api")
        return {"ok": True, "unlinked": True}
    finally:
        con.close()


@app.get("/platform/accounts/{account_id}/sessions",
         dependencies=[Depends(require_token)])
def platform_account_sessions(account_id: int):
    _require_root_identity()
    con = _control_conn()
    try:
        _account_or_404(con, account_id)
        items = auth.list_sessions(con, int(account_id))
        return {"ok": True, "items": items}
    finally:
        con.close()


@app.delete("/platform/accounts/{account_id}/sessions",
            dependencies=[Depends(require_token)])
def platform_account_revoke_sessions(account_id: int, request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        target = _account_or_404(con, account_id)
        revoked = auth.revoke_all_sessions(con, int(account_id))
        _admin_audit(
            con, request, ident, "session_revoke_all",
            account_id=int(account_id), subject=target["username"],
            detail=f"api;revoked={revoked}")
        return {"ok": True, "revoked": revoked}
    finally:
        con.close()


@app.delete("/platform/accounts/{account_id}/sessions/{session_id}",
            dependencies=[Depends(require_token)])
def platform_account_revoke_session(account_id: int, session_id: int,
                                     request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        target = _account_or_404(con, account_id)
        ok = auth.revoke_session(
            con, int(session_id), account_id=int(account_id))
        if not ok:
            raise HTTPException(status_code=404, detail="session not found")
        _admin_audit(
            con, request, ident, "session_revoke",
            account_id=int(account_id), subject=target["username"],
            detail=f"api;session={int(session_id)}")
        return {"ok": True, "revoked": True}
    finally:
        con.close()


@app.get("/platform/auth/events", dependencies=[Depends(require_token)])
def platform_auth_events(
        limit: int = Query(100, ge=1, le=500),
        kind: str = Query("", max_length=48),
        account_id: int | None = Query(None, ge=1),
        before_id: int | None = Query(None, ge=1),
        provider: str = Query("", max_length=32)):
    _require_root_identity()
    if kind and not re.fullmatch(r"[a-z0-9_]{1,48}", kind):
        raise HTTPException(status_code=400, detail="invalid kind")
    provider_v = provider.strip().lower()
    if provider_v and not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,31}", provider_v):
        raise HTTPException(status_code=400, detail="invalid provider")
    con = _control_conn()
    try:
        items = auth.list_events(
            con, limit=limit, kind=kind, account_id=account_id,
            before_id=before_id, provider=provider_v)
    finally:
        con.close()
    return {"ok": True, "items": items, "limit": limit}


@app.get("/platform/group-map", dependencies=[Depends(require_token)])
def platform_list_group_map(provider: str = Query("", max_length=32)):
    _require_root_identity()
    con = _control_conn()
    try:
        try:
            items = auth.list_group_maps(con, provider.strip().lower())
        except auth.AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "items": items}
    finally:
        con.close()


@app.post("/platform/group-map", dependencies=[Depends(require_token)])
def platform_create_group_map(body: GroupMapIn, request: Request):
    ident = _require_root_identity()
    team = body.team_slug.strip().lower()
    con = _control_conn()
    try:
        if team and not con.execute(
                "SELECT 1 FROM platform_team WHERE slug=?", (team,)).fetchone():
            raise HTTPException(status_code=404, detail="team not found")
        try:
            item = auth.create_group_map(
                con, body.provider, body.group_name, team, body.role,
                bool(body.grant_root), bool(body.enabled))
        except auth.AuthError as exc:
            msg = str(exc)
            raise HTTPException(
                status_code=409 if "already exists" in msg else 400, detail=msg)
        except DB_ERRORS:
            raise HTTPException(status_code=409, detail="group map already exists")
        _admin_audit(
            con, request, ident, "group_map_create", provider=item["provider"],
            subject=item["group_name"], detail=json.dumps({
                "team": item["team_slug"], "role": item["role"],
                "grant_root": item["grant_root"], "enabled": item["enabled"],
            }, ensure_ascii=False))
        return {"ok": True, "item": item}
    finally:
        con.close()


@app.patch("/platform/group-map/{map_id}", dependencies=[Depends(require_token)])
def platform_update_group_map(map_id: int, body: GroupMapPatchIn,
                              request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        current = auth.get_group_map(con, int(map_id))
        if not current:
            raise HTTPException(status_code=404, detail="group map not found")
        changes: dict = {}
        if body.group_name is not None:
            changes["group_name"] = body.group_name
        if body.team_slug is not None:
            changes["team_slug"] = body.team_slug.strip().lower()
        if body.role is not None:
            changes["role"] = body.role
        if body.grant_root is not None:
            changes["grant_root"] = bool(body.grant_root)
        if body.enabled is not None:
            changes["enabled"] = bool(body.enabled)
        if not changes:
            raise HTTPException(status_code=400, detail="no fields to update")
        new_team = str(changes.get("team_slug", current["team_slug"])).strip().lower()
        if new_team and not con.execute(
                "SELECT 1 FROM platform_team WHERE slug=?", (new_team,)).fetchone():
            raise HTTPException(status_code=404, detail="team not found")
        try:
            item = auth.update_group_map(con, int(map_id), **changes)
        except auth.AuthError as exc:
            msg = str(exc)
            if "not found" in msg:
                raise HTTPException(status_code=404, detail=msg)
            raise HTTPException(
                status_code=409 if "already exists" in msg else 400, detail=msg)
        except DB_ERRORS:
            raise HTTPException(status_code=409, detail="group map already exists")
        _admin_audit(
            con, request, ident, "group_map_update", provider=item["provider"],
            subject=item["group_name"], detail=json.dumps({
                "fields": sorted(changes.keys()),
                "team": item["team_slug"], "role": item["role"],
                "grant_root": item["grant_root"], "enabled": item["enabled"],
            }, ensure_ascii=False))
        return {"ok": True, "item": item}
    finally:
        con.close()


@app.delete("/platform/group-map/{map_id}", dependencies=[Depends(require_token)])
def platform_delete_group_map(map_id: int, request: Request):
    ident = _require_root_identity()
    con = _control_conn()
    try:
        current = auth.get_group_map(con, int(map_id))
        if not current:
            raise HTTPException(status_code=404, detail="group map not found")
        deleted = auth.delete_group_map(con, int(map_id))
        if not deleted:
            raise HTTPException(status_code=404, detail="group map not found")
        _admin_audit(
            con, request, ident, "group_map_delete",
            provider=current["provider"], subject=current["group_name"],
            detail=json.dumps({"team": current["team_slug"]},
                              ensure_ascii=False))
        return {"ok": True, "deleted": True}
    finally:
        con.close()


# ============================================================================
# Этап 4. Задачи, сессии и журнал процесса: REST /work/*
# ============================================================================
# Данные живут в текущем store (профиль/команда) через _conn(); роли и
# членства проверяет require_token/_required_scope, а владелец/админ — здесь.
# Маршруты только добавляют ok=True к ответам work.*; ошибки WorkError
# переводятся в HTTPException с тем же кодом и detail.


class WorkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkProjectIn(WorkInput):
    key: str = Field(..., min_length=1, max_length=64)
    name: str = Field("", max_length=200)
    description: str = Field("", max_length=20000)


class WorkProjectPatch(WorkInput):
    name: str | None = Field(None, max_length=200)
    description: str | None = Field(None, max_length=20000)
    status: str | None = Field(None, max_length=16)


class WorkTaskIn(WorkInput):
    project: str = Field("", max_length=64)
    project_id: int | None = Field(None, ge=1)
    parent_id: int | None = Field(None, ge=1)
    kind: str = Field("task", max_length=16)
    title: str = Field(..., min_length=1, max_length=300)
    description: str = Field("", max_length=20000)
    acceptance: str = Field("", max_length=20000)
    status: str = Field("pending", max_length=16)
    priority: int = Field(0, ge=0, le=100)
    stage: str = Field("", max_length=64)
    owner_profile_slug: str = Field("", max_length=30)
    assignee_agent: str = Field("", max_length=64)
    progress_current: int = Field(0, ge=0)
    progress_total: int = Field(0, ge=0)


class WorkTaskPatch(WorkInput):
    parent_id: int | None = Field(None, ge=1)
    kind: str | None = Field(None, max_length=16)
    title: str | None = Field(None, max_length=300)
    description: str | None = Field(None, max_length=20000)
    acceptance: str | None = Field(None, max_length=20000)
    status: str | None = Field(None, max_length=16)
    priority: int | None = Field(None, ge=0, le=100)
    stage: str | None = Field(None, max_length=64)
    owner_profile_slug: str | None = Field(None, max_length=30)
    assignee_agent: str | None = Field(None, max_length=64)
    progress_current: int | None = Field(None, ge=0)
    progress_total: int | None = Field(None, ge=0)
    version: int | None = Field(None, ge=1)


class WorkVersionIn(WorkInput):
    version: int | None = Field(None, ge=1)


class WorkClaimIn(WorkInput):
    agent: str = Field("", max_length=128)
    ttl_seconds: int | None = Field(None, ge=30, le=604800)
    force: bool = False
    version: int | None = Field(None, ge=1)


class WorkReleaseIn(WorkInput):
    agent: str = Field("", max_length=128)
    force: bool = False
    version: int | None = Field(None, ge=1)


class WorkEventIn(WorkInput):
    kind: str = Field(..., min_length=1, max_length=32)
    body: str = Field("", max_length=50000)
    data: dict = Field(default_factory=dict)
    episode_id: str = Field("", max_length=128)
    version: int | None = Field(None, ge=1)


class WorkDependencyIn(WorkInput):
    depends_on: int | None = Field(None, ge=1)
    depends_on_id: int | None = Field(None, ge=1)
    relation: str = Field("blocks", max_length=16)

    @model_validator(mode="after")
    def _check_target(self):
        if self.depends_on is None and self.depends_on_id is None:
            raise ValueError("depends_on or depends_on_id is required")
        if (self.depends_on is not None and self.depends_on_id is not None
                and self.depends_on != self.depends_on_id):
            raise ValueError("depends_on and depends_on_id disagree")
        return self


class WorkSessionIn(WorkInput):
    episode_id: str = Field(..., min_length=1, max_length=128)
    agent_id: str = Field("", max_length=64)
    title: str = Field("", max_length=300)
    status: str = Field("active", max_length=16)


class WorkSessionPatch(WorkInput):
    agent_id: str | None = Field(None, max_length=64)
    title: str | None = Field(None, max_length=300)
    status: str | None = Field(None, max_length=16)


class WorkLinkSessionIn(WorkInput):
    episode_id: str = Field(..., min_length=1, max_length=128)
    role: str = Field("primary", max_length=16)
    agent_id: str = Field("", max_length=64)
    title: str = Field("", max_length=300)
    version: int | None = Field(None, ge=1)


class WorkFactIn(WorkInput):
    fact_id: int = Field(..., ge=1)


@contextmanager
def _work_store():
    """Соединение с текущим store; WorkError → HTTPException."""
    con = _conn()
    try:
        yield con
    except work.WorkError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    finally:
        con.close()


def _work_auth(scope: str) -> tuple[Identity, dict, bool]:
    ident = _require_identity_scope(scope)
    return ident, _work_actor(), bool(ident.can("admin"))


def _work_actor() -> dict:
    """Актор для created_by/событий и claim.

    UI-сессия → account:N, platform-токен → token:N (agent),
    legacy/корневой токен → system. UI-сессия в /work/* сейчас не
    используется (страницы /ui — этап 5), но резолвер готов к /ui/api.
    """
    ident = _IDENTITY.get()
    if ident is None or ident.role == "anonymous" or not ident.tenant:
        raise HTTPException(status_code=401, detail="invalid or missing token")
    session = _UI_SESSION.get()
    if session and session.get("account_id") is not None:
        aid = int(session["account_id"])
        name = str(session.get("username") or "").strip()
        return {"kind": "account", "id": f"account:{aid}",
                "name": name or f"account:{aid}"}
    if ident.legacy:
        return {"kind": "system", "id": "legacy-token",
                "name": "legacy-token"}
    if ident.token_id is not None:
        tid = int(ident.token_id)
        name = str(getattr(ident, "token_name", "") or "").strip()
        return {"kind": "agent", "id": f"token:{tid}",
                "name": name or f"token:{tid}"}
    if ident.is_root:
        return {"kind": "system", "id": "root", "name": "root"}
    return {"kind": "system", "id": "system", "name": "system"}


def _work_version(request: Request,
                  body_version: int | None = None) -> int | None:
    """Ожидаемая версия задачи: If-Match (целое, можно в кавычках) или тело."""
    raw = (request.headers.get("if-match") or "").strip()
    if not raw:
        return body_version
    value = raw
    if value[:2] in ("W/", "w/"):
        value = value[2:].strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1].strip()
    try:
        parsed = int(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="If-Match must be a task version (positive integer)") from exc
    if parsed < 1:
        raise HTTPException(
            status_code=400,
            detail="If-Match must be a task version (positive integer)")
    if body_version is not None and int(body_version) != parsed:
        raise HTTPException(status_code=400,
                            detail="version and If-Match disagree")
    return parsed


# --- проекты ------------------------------------------------------------------


@app.get("/work/projects", dependencies=[Depends(require_token)])
def work_projects(status: str = Query("", max_length=16),
                  include_archived: bool = False,
                  limit: int = Query(50, ge=1, le=200),
                  offset: int = Query(0, ge=0)):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_projects(
            con, status=status, include_archived=include_archived,
            limit=limit, offset=offset)}


@app.post("/work/projects", dependencies=[Depends(require_token)])
def work_project_create(body: WorkProjectIn):
    _, actor, _ = _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.create_project(
            con, body.model_dump(), actor)}


@app.get("/work/projects/{project_key}", dependencies=[Depends(require_token)])
def work_project_get(project_key: str):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.get_project(con, project_key)}


@app.patch("/work/projects/{project_key}",
           dependencies=[Depends(require_token)])
def work_project_update(project_key: str, body: WorkProjectPatch):
    _, actor, admin = _work_auth("write")
    data = body.model_dump(exclude_unset=True)
    with _work_store() as con:
        return {"ok": True, **work.update_project(
            con, project_key, data, actor, can_admin=admin)}


@app.delete("/work/projects/{project_key}",
            dependencies=[Depends(require_token)])
def work_project_archive(project_key: str):
    _, actor, admin = _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.archive_project(
            con, project_key, actor, can_admin=admin)}


@app.get("/work/projects/{project_key}/events",
         dependencies=[Depends(require_token)])
def work_project_events(project_key: str,
                        kind: str = Query("", max_length=32),
                        actor_id: str = Query("", max_length=128),
                        limit: int = Query(100, ge=1, le=500),
                        before_id: int | None = Query(None, ge=1),
                        order: str = Query("desc", pattern="^(asc|desc)$")):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_events(
            con, project=project_key, kind=kind, actor_id=actor_id,
            limit=limit, before_id=before_id, order=order)}


# --- задачи -------------------------------------------------------------------


@app.get("/work/tasks", dependencies=[Depends(require_token)])
def work_tasks(project: str = Query("", max_length=64),
               project_id: int | None = Query(None, ge=1),
               status: str = Query("", max_length=16),
               kind: str = Query("", max_length=16),
               assignee_agent: str = Query("", max_length=64),
               agent_id: str = Query("", max_length=64),
               owner_profile_slug: str = Query("", max_length=30),
               episode_id: str = Query("", max_length=128),
               parent_id: int | None = Query(None, ge=1),
               ready: bool | None = None,
               blocked: bool | None = None,
               include_archived: bool = False,
               limit: int = Query(50, ge=1, le=200),
               offset: int = Query(0, ge=0),
               order: str = Query("id", pattern="^(id|ready)$")):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_tasks(
            con, project=project, project_id=project_id, status=status,
            kind=kind, assignee_agent=assignee_agent, agent_id=agent_id,
            owner_profile_slug=owner_profile_slug, episode_id=episode_id,
            parent_id=parent_id, ready=ready, blocked=blocked,
            include_archived=include_archived, limit=limit, offset=offset,
            order=order)}


@app.post("/work/tasks", dependencies=[Depends(require_token)])
def work_task_create(body: WorkTaskIn):
    _, actor, _ = _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.create_task(
            con, body.model_dump(exclude_unset=True), actor)}


@app.get("/work/ready", dependencies=[Depends(require_token)])
def work_ready(project: str = Query("", max_length=64),
               kind: str = Query("", max_length=16),
               assignee_agent: str = Query("", max_length=64),
               agent_id: str = Query("", max_length=64),
               owner_profile_slug: str = Query("", max_length=30),
               episode_id: str = Query("", max_length=128),
               parent_id: int | None = Query(None, ge=1),
               limit: int = Query(50, ge=1, le=200),
               offset: int = Query(0, ge=0)):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_tasks(
            con, project=project, kind=kind, assignee_agent=assignee_agent,
            agent_id=agent_id, owner_profile_slug=owner_profile_slug,
            episode_id=episode_id, parent_id=parent_id, ready=True,
            include_archived=False, limit=limit, offset=offset,
            order="ready")}


@app.get("/work/tasks/{task_id}", dependencies=[Depends(require_token)])
def work_task_get(task_id: int):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.get_task(con, task_id)}


@app.patch("/work/tasks/{task_id}", dependencies=[Depends(require_token)])
def work_task_update(task_id: int, request: Request, body: WorkTaskPatch):
    _, actor, _ = _work_auth("write")
    expected = _work_version(request, body.version)
    data = body.model_dump(exclude_unset=True, exclude={"version"})
    with _work_store() as con:
        return {"ok": True, **work.update_task(
            con, task_id, data, actor, expected_version=expected)}


@app.delete("/work/tasks/{task_id}", dependencies=[Depends(require_token)])
def work_task_archive(task_id: int, request: Request,
                      version: int | None = Query(None, ge=1)):
    _, actor, admin = _work_auth("write")
    expected = _work_version(request, version)
    with _work_store() as con:
        return {"ok": True, **work.archive_task(
            con, task_id, actor, can_admin=admin,
            expected_version=expected)}


@app.post("/work/tasks/{task_id}/restore",
          dependencies=[Depends(require_token)])
def work_task_restore(task_id: int, request: Request,
                      body: WorkVersionIn | None = None):
    _, actor, admin = _work_auth("write")
    expected = _work_version(request, body.version if body else None)
    with _work_store() as con:
        return {"ok": True, **work.restore_task(
            con, task_id, actor, can_admin=admin,
            expected_version=expected)}


@app.post("/work/tasks/{task_id}/claim",
          dependencies=[Depends(require_token)])
def work_task_claim(task_id: int, request: Request,
                    body: WorkClaimIn | None = None):
    _, actor, admin = _work_auth("write")
    body = body or WorkClaimIn()
    expected = _work_version(request, body.version)
    with _work_store() as con:
        return {"ok": True, **work.claim_task(
            con, task_id, actor, agent=body.agent, ttl_seconds=body.ttl_seconds,
            force=body.force, can_admin=admin, expected_version=expected)}


@app.post("/work/tasks/{task_id}/release",
          dependencies=[Depends(require_token)])
def work_task_release(task_id: int, request: Request,
                      body: WorkReleaseIn | None = None):
    _, actor, admin = _work_auth("write")
    body = body or WorkReleaseIn()
    expected = _work_version(request, body.version)
    with _work_store() as con:
        return {"ok": True, **work.release_task(
            con, task_id, actor, agent=body.agent, force=body.force,
            can_admin=admin, expected_version=expected)}


@app.get("/work/tasks/{task_id}/events",
         dependencies=[Depends(require_token)])
def work_task_events(task_id: int,
                     limit: int = Query(100, ge=1, le=500),
                     before_id: int | None = Query(None, ge=1),
                     order: str = Query("desc", pattern="^(asc|desc)$"),
                     kind: str = Query("", max_length=32),
                     actor_id: str = Query("", max_length=128)):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_task_events(
            con, task_id, limit=limit, before_id=before_id, order=order,
            kind=kind, actor_id=actor_id)}


@app.post("/work/tasks/{task_id}/events",
          dependencies=[Depends(require_token)])
def work_task_event_add(task_id: int, request: Request, body: WorkEventIn):
    _, actor, _ = _work_auth("write")
    expected = _work_version(request, body.version)
    data = body.model_dump(exclude_unset=True, exclude={"version"})
    with _work_store() as con:
        return {"ok": True, **work.add_event(
            con, task_id, data, actor, expected_version=expected)}


# --- зависимости --------------------------------------------------------------


@app.get("/work/tasks/{task_id}/dependencies",
         dependencies=[Depends(require_token)])
def work_task_dependencies(task_id: int):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_dependencies(con, task_id)}


@app.post("/work/tasks/{task_id}/dependencies",
          dependencies=[Depends(require_token)])
def work_task_dependency_add(task_id: int, body: WorkDependencyIn):
    _, actor, _ = _work_auth("write")
    data = body.model_dump(exclude_none=True)
    with _work_store() as con:
        return {"ok": True, **work.add_dependency(con, task_id, data, actor)}


@app.delete("/work/tasks/{task_id}/dependencies/{depends_on_id}",
            dependencies=[Depends(require_token)])
def work_task_dependency_remove(task_id: int, depends_on_id: int,
                                relation: str = Query("blocks", max_length=16)):
    _, actor, _ = _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.remove_dependency(
            con, task_id, depends_on_id, relation, actor)}


# --- сессии задач -------------------------------------------------------------


@app.get("/work/tasks/{task_id}/sessions",
         dependencies=[Depends(require_token)])
def work_task_sessions(task_id: int):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_task_sessions(con, task_id)}


@app.post("/work/tasks/{task_id}/sessions",
          dependencies=[Depends(require_token)])
def work_task_session_link(task_id: int, request: Request,
                           body: WorkLinkSessionIn):
    _, actor, _ = _work_auth("write")
    expected = _work_version(request, body.version)
    data = body.model_dump(exclude_unset=True, exclude={"version"})
    with _work_store() as con:
        return {"ok": True, **work.link_session(
            con, task_id, data, actor, expected_version=expected)}


@app.delete("/work/tasks/{task_id}/sessions/{episode_id}",
            dependencies=[Depends(require_token)])
def work_task_session_unlink(task_id: int, episode_id: str,
                             request: Request,
                             version: int | None = Query(None, ge=1)):
    _, actor, _ = _work_auth("write")
    expected = _work_version(request, version)
    with _work_store() as con:
        return {"ok": True, **work.unlink_session(
            con, task_id, episode_id, actor, expected_version=expected)}


# --- факты задач --------------------------------------------------------------


@app.get("/work/tasks/{task_id}/facts",
         dependencies=[Depends(require_token)])
def work_task_facts(task_id: int):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_task_facts(con, task_id)}


@app.post("/work/tasks/{task_id}/facts",
          dependencies=[Depends(require_token)])
def work_task_fact_link(task_id: int, body: WorkFactIn):
    _, actor, _ = _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.link_task_fact(
            con, task_id, {"fact_id": body.fact_id}, actor)}


@app.delete("/work/tasks/{task_id}/facts/{fact_id}",
            dependencies=[Depends(require_token)])
def work_task_fact_unlink(task_id: int, fact_id: int):
    _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.unlink_task_fact(con, task_id, fact_id)}


# --- сессии -------------------------------------------------------------------


@app.get("/work/sessions", dependencies=[Depends(require_token)])
def work_sessions(agent_id: str = Query("", max_length=64),
                  status: str = Query("", max_length=16),
                  limit: int = Query(50, ge=1, le=200),
                  offset: int = Query(0, ge=0)):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_sessions(
            con, agent_id=agent_id, status=status, limit=limit, offset=offset)}


@app.post("/work/sessions", dependencies=[Depends(require_token)])
def work_session_create(body: WorkSessionIn):
    _, actor, _ = _work_auth("write")
    data = body.model_dump(exclude_unset=True)
    with _work_store() as con:
        return {"ok": True, **work.create_session(con, data, actor)}


@app.get("/work/sessions/{episode_id}",
         dependencies=[Depends(require_token)])
def work_session_get(episode_id: str):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.get_session(con, episode_id)}


@app.patch("/work/sessions/{episode_id}",
           dependencies=[Depends(require_token)])
def work_session_update(episode_id: str, body: WorkSessionPatch):
    _, actor, _ = _work_auth("write")
    data = body.model_dump(exclude_unset=True)
    with _work_store() as con:
        return {"ok": True, **work.update_session(
            con, episode_id, data, actor)}


# --- журнал событий и факты событий -------------------------------------------


@app.get("/work/events", dependencies=[Depends(require_token)])
def work_events(task_id: int | None = Query(None, ge=1),
                project: str = Query("", max_length=64),
                project_id: int | None = Query(None, ge=1),
                episode_id: str = Query("", max_length=128),
                kind: str = Query("", max_length=32),
                actor_id: str = Query("", max_length=128),
                limit: int = Query(100, ge=1, le=500),
                before_id: int | None = Query(None, ge=1),
                order: str = Query("desc", pattern="^(asc|desc)$")):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_events(
            con, task_id=task_id, project=project, project_id=project_id,
            episode_id=episode_id, kind=kind, actor_id=actor_id,
            limit=limit, before_id=before_id, order=order)}


@app.get("/work/events/{event_id}", dependencies=[Depends(require_token)])
def work_event_get(event_id: int):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.get_event(con, event_id)}


@app.get("/work/events/{event_id}/facts",
         dependencies=[Depends(require_token)])
def work_event_facts(event_id: int):
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.list_event_facts(con, event_id)}


@app.post("/work/events/{event_id}/facts",
          dependencies=[Depends(require_token)])
def work_event_fact_link(event_id: int, body: WorkFactIn):
    _, actor, _ = _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.link_event_fact(
            con, event_id, {"fact_id": body.fact_id}, actor)}


@app.delete("/work/events/{event_id}/facts/{fact_id}",
            dependencies=[Depends(require_token)])
def work_event_fact_unlink(event_id: int, fact_id: int):
    _work_auth("write")
    with _work_store() as con:
        return {"ok": True, **work.unlink_event_fact(con, event_id, fact_id)}


@app.get("/work/stats", dependencies=[Depends(require_token)])
def work_stats():
    _work_auth("read")
    with _work_store() as con:
        return {"ok": True, **work.stats(con)}
