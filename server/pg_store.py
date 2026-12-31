#!/usr/bin/env python3
"""PostgreSQL/pgvector storage helpers for anamnesis.

The service keeps the same HTTP API and application logic.  This module only
supplies a small sqlite3-shaped connection wrapper (``execute`` returns a
cursor-like result, ``?`` placeholders are translated to psycopg ``%s``) and
the PostgreSQL schema for facts, full-text search and vectors.

Search schema:
  * ``fact_search.document`` is a tsvector built with the ``simple`` config
    (same idea as SQLite FTS5 unicode61: lower-case words, no stemming);
  * ``fact_vec.embedding`` is pgvector ``vector(EMBED_DIM)`` with an HNSW
    L2 index (the same distance sqlite-vec used by default).
"""
from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone

from logging_setup import LOG

PG_TEXT_CONFIG = "simple"
# Версия формата лексического индекса PostgreSQL. Меняется вместе с
# токенизатором/триггером; отсутствие или старое значение в meta запускает
# идемпотентную пересборку fact_search при старте (включая схемы тенантов).
PG_SEARCH_SCHEMA_VERSION = "4"
# Версия SQL-схемы PostgreSQL. Старые базы без записи в meta проходят
# нумерованные миграции из _PG_MIGRATIONS; новые таблицы создаются сразу
# актуальными, а сами миграции идемпотентны и проверяют фактическое состояние.
PG_SCHEMA_VERSION = 8

_PG_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_PG_NORM_CACHE: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def _pg_wire_value(value):
    """Привести значения БД к прежнему строковому контракту API.

    SQLite хранит время текстом, PostgreSQL timestamptz возвращает
    ``datetime``.  Наружу оба бэкенда обязаны отдавать одинаковые ISO-строки
    в UTC с суффиксом ``+00:00``; psycopg отдаёт зону как ZoneInfo, поэтому
    просто ``isoformat()`` дал бы ``Z``/иное имя зоны.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return value


def _pg_wire_row(row: dict) -> "PgRow":
    return PgRow((key, _pg_wire_value(value)) for key, value in row.items())


def _is_escape_string(sql: str, quote_at: int) -> bool:
    """Начинается ли строка с кавычки в ``E'...'``/``e'...'``."""
    if quote_at <= 0 or sql[quote_at - 1] not in "eE":
        return False
    before = quote_at - 2
    return before < 0 or not (sql[before].isalnum() or sql[before] in "_$")


def _translate_sql(sql: str) -> str:
    """Перевести sqlite-плейсхолдеры ``?`` в psycopg ``%s``.

    Простой ``str.replace``/регулярка ломаются на вопросительных знаках и
    процентах внутри строк, идентификаторов, комментариев и dollar-quoted
    тел.  Здесь небольшой лексер: он помнит контекст SQL, не трогает ``?``
    в литералах/комментариях и экранирует все литеральные ``%`` для
    psycopg (тот разбирает ``%`` по всей строке запроса независимо от SQL-
    контекста).  Уже удвоенные ``%%`` и явные ``%s``/``%b``/``%t`` в обычном
    SQL сохраняются.
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    state = "normal"
    dollar_tag = ""
    comment_depth = 0
    backslash_escapes = False

    def append_percent() -> None:
        nonlocal i
        # Внутри литерала/комментария psycopg всё равно увидит знак процента.
        # Пару %% оставляем как есть, одиночный знак удваиваем.
        if i + 1 < n and sql[i + 1] == "%":
            i += 2
        else:
            i += 1
        out.append("%%")

    while i < n:
        c = sql[i]
        if state == "normal":
            if c == "-" and sql.startswith("--", i):
                out.append("--")
                state = "line_comment"
                i += 2
                continue
            if c == "/" and sql.startswith("/*", i):
                out.append("/*")
                state = "block_comment"
                comment_depth = 1
                i += 2
                continue
            if c == "'":
                backslash_escapes = _is_escape_string(sql, i)
                out.append("'")
                state = "single"
                i += 1
                continue
            if c == '"':
                out.append('"')
                state = "double"
                i += 1
                continue
            if c == "$":
                match = _DOLLAR_TAG_RE.match(sql, i)
                if match:
                    dollar_tag = match.group(0)
                    out.append(dollar_tag)
                    state = "dollar"
                    i += len(dollar_tag)
                    continue
            if c == "?":
                out.append("%s")
                i += 1
                continue
            if c == "%":
                nxt = sql[i + 1] if i + 1 < n else ""
                if nxt == "%":
                    # Уже удвоенный литеральный процент — не трогаем пару.
                    out.append("%%")
                    i += 2
                    continue
                if nxt in "sbt(":
                    out.append("%")
                else:
                    out.append("%%")
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == "single":
            if backslash_escapes and c == "\\":
                out.append("\\")
                i += 1
                if i < n:
                    if sql[i] == "%":
                        append_percent()
                    else:
                        out.append(sql[i])
                        i += 1
                continue
            if c == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("''")
                    i += 2
                else:
                    out.append("'")
                    state = "normal"
                    i += 1
                continue
            if c == "%":
                append_percent()
                continue
            out.append(c)
            i += 1
            continue

        if state == "double":
            if c == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append('""')
                    i += 2
                else:
                    out.append('"')
                    state = "normal"
                    i += 1
                continue
            if c == "%":
                append_percent()
                continue
            out.append(c)
            i += 1
            continue

        if state == "line_comment":
            if c == "%":
                append_percent()
                continue
            out.append(c)
            i += 1
            if c == "\n":
                state = "normal"
            continue

        if state == "block_comment":
            if c == "/" and sql.startswith("/*", i):
                comment_depth += 1
                out.append("/*")
                i += 2
                continue
            if c == "*" and sql.startswith("*/", i):
                comment_depth -= 1
                out.append("*/")
                i += 2
                if comment_depth <= 0:
                    state = "normal"
                continue
            if c == "%":
                append_percent()
                continue
            out.append(c)
            i += 1
            continue

        # state == "dollar": до закрывающего тега это просто текст.
        if sql.startswith(dollar_tag, i):
            out.append(dollar_tag)
            i += len(dollar_tag)
            state = "normal"
            continue
        if c == "%":
            append_percent()
            continue
        out.append(c)
        i += 1
    return "".join(out)


_POOLS: dict[str, object] = {}
_POOLS_LOCK = threading.Lock()


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        LOG.warning("%s=%r is not an integer, using %s", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        LOG.warning("%s=%r is not a number, using %s", name, raw, default)
        return default


def _pool_limits() -> tuple[int, int, float]:
    minimum = max(0, _env_int("ANAMNESIS_PG_POOL_MIN", 1))
    maximum = max(1, _env_int("ANAMNESIS_PG_POOL_MAX", 10))
    if minimum > maximum:
        LOG.warning("ANAMNESIS_PG_POOL_MIN=%s > MAX=%s; using min=max",
                    minimum, maximum)
        minimum = maximum
    timeout = max(0.1, _env_float("ANAMNESIS_PG_POOL_TIMEOUT", 10.0))
    return minimum, maximum, timeout


def get_pg_pool(dsn: str):
    """Общий пул соединений для DSN (ленивое создание, потокобезопасно)."""
    try:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
    except ImportError as exc:  # pragma: no cover - зависит от установки
        raise RuntimeError(
            "anamnesis: для пула PostgreSQL установите psycopg-pool "
            "(pip install 'psycopg-pool>=3.2')") from exc
    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
        if pool is not None and not getattr(pool, "closed", False):
            return pool
        minimum, maximum, timeout = _pool_limits()
        pool = ConnectionPool(
            conninfo=dsn,
            min_size=minimum,
            max_size=maximum,
            timeout=timeout,
            kwargs={"row_factory": dict_row},
            open=False,
        )
        pool.open(wait=False)
        _POOLS[dsn] = pool
        return pool


def close_pg_pools() -> None:
    """Закрыть все пулы; вызывается на штатном завершении сервиса."""
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        try:
            pool.close()
        except Exception as exc:
            LOG.warning("PostgreSQL pool close failed (%s: %s)",
                        type(exc).__name__, exc)


def pg_search_tokens(text: str) -> list[str]:
    """Токены запроса так же, как их видит нормализованный simple-индекс.

    SQLite FTS5 unicode61 режет пунктуацию (включая точку, слэш, дефис и
    подчёркивание), убирает латинские диакритики и не считает пунктуацию
    частью слова.  PostgreSQL ``simple`` parser, наоборот, оставляет
    ``state.json``/``owner/date/link`` одной лексемой и сохраняет диакритику.
    Поэтому документ перед ``to_tsvector`` проходит
    ``anamnesis_search_normalize`` (unaccent + lower + пунктуация → пробел),
    а запрос режется этим же Python-нормализатором.  Для текста без
    Latin-диакритики результат совпадает с unicode61; ``unaccent`` также
    складывает ``ё``/``й``, что является осознанным расширением PG-поиска.
    """
    raw = unicodedata.normalize("NFKD", text or "")
    folded = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return _PG_TOKEN_RE.findall(folded.lower())


def pg_query_tokens(con, text: str) -> list[str]:
    """Токены запроса ровно той же SQL-функцией, что нормализует документ.

    Python-фолбэк ``pg_search_tokens`` полезен без соединения, но он не
    повторяет таблицу ``unaccent`` один в один (например, ``й``/``ß``/``ø``).
    В рабочем PG-поиске поэтому спрашиваем ``anamnesis_search_normalize`` у
    самой БД и кешируем результат по (db_key, term): запрос и документ не
    могут разойтись.  Кеш короткий, как и остальные кеши поиска.
    """
    if con is None:
        return pg_search_tokens(text)
    raw = str(text or "")
    key = (str(getattr(con, "db_key", "")), raw)
    now = time.monotonic()
    hit = _PG_NORM_CACHE.get(key)
    if hit and now - hit[0] < 300.0:
        return list(hit[1])
    row = con.execute(
        "SELECT anamnesis_search_normalize(?) AS n", (raw,)).fetchone()
    norm = str(row["n"] or "") if row else ""
    toks = tuple(norm.split())
    if len(_PG_NORM_CACHE) >= 4096:
        _PG_NORM_CACHE.clear()
    _PG_NORM_CACHE[key] = (now, toks)
    return list(toks)


class PgRow(dict):
    """dict with sqlite3.Row-style positional indexing and value iteration."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)

    def __iter__(self):
        return iter(self.values())


class PgResult:
    """Small DB-API cursor lookalike: eager rows + rowcount."""

    def __init__(self, rows=None, rowcount: int = -1):
        self._rows = list(rows or [])
        self._pos = 0
        self.rowcount = rowcount

    def __iter__(self):
        while self._pos < len(self._rows):
            row = self._rows[self._pos]
            self._pos += 1
            yield row

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self):
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows


class PgConnection:
    """sqlite3.Connection-shaped facade over psycopg.Connection.

    ``pooled=True`` берёт соединение из общего пула, а ``close()`` возвращает
    его обратно (с откатом незавершённой транзакции силами psycopg_pool).
    Без флага обёртка владеет одним прямым соединением — это удобно для
    одноразовых скриптов миграции.
    """

    def __init__(self, dsn: str, pooled: bool = False):
        import psycopg  # imported lazily: sqlite deployments need no psycopg
        from psycopg.rows import dict_row
        from psycopg import ClientCursor

        self._client_cursor = ClientCursor
        self._dict_row = dict_row
        self._pool = None
        self._closed = False
        if pooled:
            self._pool = get_pg_pool(dsn)
            try:
                self._conn = self._pool.getconn(timeout=_pool_limits()[2])
            except Exception:
                LOG.error("PostgreSQL pool checkout failed (max_size=%s)",
                          getattr(self._pool, "max_size", "?"))
                raise
        else:
            self._conn = psycopg.connect(dsn, row_factory=dict_row)
        self.db_key = "pg:" + dsn.split("@")[-1] if "@" in dsn else "pg:" + dsn

    @staticmethod
    def _translate(sql: str) -> str:
        return _translate_sql(sql)

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("PostgreSQL connection is closed")

    def _cursor(self):
        """Клиентский курсор: ``%s`` подставляется как типизированный литерал.

        Это важно для совместимости: приложение исторически передаёт даты
        строками, а timestamptz-колонки PostgreSQL не принимают параметр
        типа text.  ClientCursor, как libpq-литералы, оставляет тип unknown,
        и сервер сам выводит timestamptz/JSONB/text из контекста запроса.
        """
        return self._client_cursor(self._conn, row_factory=self._dict_row)

    def execute(self, sql: str, params=()):
        self._check_open()
        cur = self._cursor()
        try:
            try:
                cur.execute("SAVEPOINT ctxd_stmt")
            except Exception:
                self._full_rollback()
                raise
            try:
                if params is None:
                    params = ()
                cur.execute(self._translate(sql), params)
                desc = cur.description
                rows = [_pg_wire_row(dict(r)) for r in cur.fetchall()] if desc is not None else []
                rc = cur.rowcount
            except Exception:
                # SQLite callers sometimes catch sqlite3.Error and continue
                # (for example try FTS table -> fallback query).  PostgreSQL
                # aborts the whole transaction on error, so recover only this
                # statement via a savepoint and preserve earlier uncommitted
                # writes.  Rolling back the entire transaction here would
                # silently lose a successful INSERT when a later optional
                # step fails.
                try:
                    cur.close()
                except Exception:
                    LOG.debug("pg cursor close failed", exc_info=True)
                self._recover_statement_savepoint()
                raise
            try:
                cur.execute("RELEASE SAVEPOINT ctxd_stmt")
            except Exception:
                self._recover_statement_savepoint()
                raise
        finally:
            try:
                cur.close()
            except Exception:
                LOG.debug("pg cursor close failed", exc_info=True)
        return PgResult(rows, rc if rc is not None else -1)

    def executemany(self, sql: str, seq):
        self._check_open()
        cur = self._cursor()
        try:
            try:
                cur.execute("SAVEPOINT ctxd_stmt")
            except Exception:
                self._full_rollback()
                raise
            try:
                cur.executemany(self._translate(sql), seq)
                rc = cur.rowcount
            except Exception:
                try:
                    cur.close()
                except Exception:
                    LOG.debug("pg cursor close failed", exc_info=True)
                self._recover_statement_savepoint()
                raise
            try:
                cur.execute("RELEASE SAVEPOINT ctxd_stmt")
            except Exception:
                self._recover_statement_savepoint()
                raise
        finally:
            try:
                cur.close()
            except Exception:
                LOG.debug("pg cursor close failed", exc_info=True)
        return PgResult([], rc if rc is not None else -1)

    def _full_rollback(self):
        if not self._conn.closed:
            try:
                self._conn.rollback()
            except Exception:
                LOG.debug("pg full rollback failed", exc_info=True)

    def _recover_statement_savepoint(self):
        """ROLLBACK TO SAVEPOINT restores the transaction to just before one
        failed statement; then RELEASE removes it.  Fall back to full rollback
        only if the savepoint itself is gone."""
        rb = self._conn.cursor()
        try:
            try:
                rb.execute("ROLLBACK TO SAVEPOINT ctxd_stmt")
                rb.execute("RELEASE SAVEPOINT ctxd_stmt")
            except Exception:
                try:
                    self._conn.rollback()
                except Exception:
                    LOG.debug("pg fallback rollback failed", exc_info=True)
        finally:
            try:
                rb.close()
            except Exception:
                LOG.debug("pg rollback cursor close failed", exc_info=True)

    def executescript(self, script: str):
        self._check_open()
        cur = self._conn.cursor()
        try:
            cur.execute(script)
        finally:
            cur.close()

    def commit(self):
        self._check_open()
        self._conn.commit()

    def rollback(self):
        self._check_open()
        self._conn.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        conn = self._conn
        pool = self._pool
        try:
            if pool is not None:
                # Явный откат до возврата в пул: иначе psycopg_pool сам
                # откатывает INTRANS-соединение и пишет WARNING на каждый
                # читающий запрос.  Незакоммиченные изменения при закрытии
                # всё равно должны исчезнуть.
                try:
                    if not conn.closed and conn.info.transaction_status != 0:
                        conn.rollback()
                except Exception:
                    LOG.debug("PostgreSQL rollback before pool return failed",
                              exc_info=True)
                pool.putconn(conn)
            else:
                conn.close()
        except Exception:
            LOG.warning("PostgreSQL connection release failed", exc_info=True)
            try:
                conn.close()
            except Exception:
                LOG.debug("PostgreSQL fallback close failed", exc_info=True)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()
        return False


def pg_vec_literal(vec) -> str:
    """Python float sequence -> pgvector text input."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def pg_tsquery(terms, prefix: bool = False, con=None) -> str:
    """Безопасный OR-tsquery по нормализованным токенам, как в FTS5.

    Сырой терм режется ``pg_search_tokens`` (пунктуация — разделитель).
    Несколько токенов одного терма становятся фразой ``<->``, а ``prefix``
    добавляет ``:*`` только последнему токену — ровно так FTS5 трактует
    ``"state.json"*`` (фраза state→json, префикс у последнего).  Это
    устраняет старое расхождение, когда PG считал ``state.json`` одной
    лексемой, а SQLite искал state рядом с json.
    """
    parts = []
    for term in terms:
        raw = str(term).strip()
        tokens = pg_query_tokens(con, raw)
        if not tokens:
            continue
        pieces = []
        for pos, token in enumerate(tokens):
            piece = "'" + token.replace("'", "''") + "'"
            if prefix and pos == len(tokens) - 1:
                piece += ":*"
            pieces.append(piece)
        parts.append(" <-> ".join(pieces))
    return " | ".join(parts)


_PG_AUTH_TABLES = (
    """CREATE TABLE IF NOT EXISTS platform_account(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  email TEXT,
  display_name TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  is_root INTEGER NOT NULL DEFAULT 0,
  root_source TEXT NOT NULL DEFAULT '',
  profile_slug TEXT NOT NULL UNIQUE,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  last_login_at TIMESTAMPTZ
);""",
    """CREATE TABLE IF NOT EXISTS platform_identity(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  account_id BIGINT NOT NULL,
  provider TEXT NOT NULL,
  subject TEXT NOT NULL,
  email TEXT NOT NULL DEFAULT '',
  email_verified INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL,
  last_login_at TIMESTAMPTZ,
  UNIQUE(provider, subject)
);""",
    """CREATE TABLE IF NOT EXISTS platform_session(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,
  account_id BIGINT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  last_seen_at TIMESTAMPTZ NOT NULL,
  revoked_at TIMESTAMPTZ,
  csrf_hash TEXT NOT NULL,
  user_agent TEXT NOT NULL DEFAULT '',
  ip_hash TEXT NOT NULL DEFAULT ''
);""",
    """CREATE TABLE IF NOT EXISTS platform_auth_event(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL,
  kind TEXT NOT NULL,
  account_id BIGINT,
  actor_account_id BIGINT,
  actor_name TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  rate_key TEXT NOT NULL DEFAULT '',
  ip_hash TEXT NOT NULL DEFAULT '',
  user_agent TEXT NOT NULL DEFAULT ''
);""",
    """CREATE TABLE IF NOT EXISTS platform_auth_flow(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  state_hash TEXT NOT NULL UNIQUE,
  provider TEXT NOT NULL,
  code_verifier TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  next_path TEXT NOT NULL DEFAULT '/ui/',
  created_at TIMESTAMPTZ NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  used_at TIMESTAMPTZ
);""",
    """CREATE TABLE IF NOT EXISTS platform_group_map(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  provider TEXT NOT NULL,
  group_name TEXT NOT NULL,
  team_slug TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'reader',
  grant_root INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  UNIQUE(provider, group_name, team_slug)
);""",
)

_PG_AUTH_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_platform_account_email "
    "ON platform_account(email) WHERE email IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS ix_platform_account_status "
    "ON platform_account(status, id);",
    "CREATE INDEX IF NOT EXISTS ix_platform_identity_account "
    "ON platform_identity(account_id, id);",
    "CREATE INDEX IF NOT EXISTS ix_platform_session_account "
    "ON platform_session(account_id, id);",
    "CREATE INDEX IF NOT EXISTS ix_platform_session_expires "
    "ON platform_session(expires_at);",
    "CREATE INDEX IF NOT EXISTS ix_platform_auth_event_created "
    "ON platform_auth_event(created_at);",
    "CREATE INDEX IF NOT EXISTS ix_platform_auth_event_account "
    "ON platform_auth_event(account_id, created_at);",
    "CREATE INDEX IF NOT EXISTS ix_platform_auth_event_rate "
    "ON platform_auth_event(rate_key, created_at);",
    "CREATE INDEX IF NOT EXISTS ix_platform_auth_event_kind "
    "ON platform_auth_event(kind, created_at);",
    "CREATE INDEX IF NOT EXISTS ix_platform_auth_flow_expires "
    "ON platform_auth_flow(expires_at);",
    "CREATE INDEX IF NOT EXISTS ix_platform_group_map_provider "
    "ON platform_group_map(provider, group_name);",
)

# Этап 4: задачи, сессии и журнал процесса. Таблицы живут в каждом store
# (public/default и tenant_*); создаются в схеме по search_path. События
# только добавляются, поэтому ссылки work_event на задачу/проект — SET NULL,
# а не CASCADE. Связи с фактами исчезают вместе с фактом (CASCADE).
_PG_WORK_TABLES = (
    """CREATE TABLE IF NOT EXISTS work_project(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);""",
    """CREATE TABLE IF NOT EXISTS work_task(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  project_id BIGINT NOT NULL,
  parent_id BIGINT,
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
  claim_expires_at TIMESTAMPTZ,
  progress_current INTEGER NOT NULL DEFAULT 0 CHECK(progress_current >= 0),
  progress_total INTEGER NOT NULL DEFAULT 0 CHECK(progress_total >= 0),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  archived_at TIMESTAMPTZ,
  version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
  CHECK(progress_total = 0 OR progress_current <= progress_total),
  CHECK(progress_total > 0 OR progress_current = 0),
  CONSTRAINT work_task_project_fk FOREIGN KEY(project_id)
    REFERENCES work_project(id) ON DELETE RESTRICT,
  CONSTRAINT work_task_parent_fk FOREIGN KEY(parent_id)
    REFERENCES work_task(id) ON DELETE SET NULL
);""",
    """CREATE TABLE IF NOT EXISTS work_dependency(
  task_id BIGINT NOT NULL,
  depends_on_id BIGINT NOT NULL,
  relation TEXT NOT NULL DEFAULT 'blocks'
    CHECK(relation IN ('blocks','relates','duplicates','supersedes')),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  PRIMARY KEY(task_id, depends_on_id, relation),
  CHECK(task_id <> depends_on_id),
  CONSTRAINT work_dependency_task_fk FOREIGN KEY(task_id)
    REFERENCES work_task(id) ON DELETE CASCADE,
  CONSTRAINT work_dependency_depends_fk FOREIGN KEY(depends_on_id)
    REFERENCES work_task(id) ON DELETE CASCADE
);""",
    """CREATE TABLE IF NOT EXISTS work_session(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  episode_id TEXT NOT NULL UNIQUE,
  agent_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active'
    CHECK(status IN ('active','paused','ended')),
  started_at TIMESTAMPTZ NOT NULL,
  last_seen_at TIMESTAMPTZ NOT NULL,
  ended_at TIMESTAMPTZ,
  created_by TEXT NOT NULL DEFAULT ''
);""",
    """CREATE TABLE IF NOT EXISTS work_task_session(
  task_id BIGINT NOT NULL,
  episode_id TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'primary'
    CHECK(role IN ('primary','supporting')),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  PRIMARY KEY(task_id, episode_id),
  CONSTRAINT work_task_session_task_fk FOREIGN KEY(task_id)
    REFERENCES work_task(id) ON DELETE CASCADE,
  CONSTRAINT work_task_session_session_fk FOREIGN KEY(episode_id)
    REFERENCES work_session(episode_id) ON DELETE CASCADE
);""",
    """CREATE TABLE IF NOT EXISTS work_event(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  project_id BIGINT,
  task_id BIGINT,
  episode_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  data JSONB NOT NULL DEFAULT '{}'::jsonb,
  actor_kind TEXT NOT NULL DEFAULT 'system'
    CHECK(actor_kind IN ('account','agent','system')),
  actor_id TEXT NOT NULL DEFAULT '',
  actor_name TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  CONSTRAINT work_event_project_fk FOREIGN KEY(project_id)
    REFERENCES work_project(id) ON DELETE SET NULL,
  CONSTRAINT work_event_task_fk FOREIGN KEY(task_id)
    REFERENCES work_task(id) ON DELETE SET NULL
);""",
    """CREATE TABLE IF NOT EXISTS work_fact_link(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  task_id BIGINT,
  event_id BIGINT,
  fact_id BIGINT NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  CHECK ((task_id IS NOT NULL AND event_id IS NULL)
      OR (task_id IS NULL AND event_id IS NOT NULL)),
  CONSTRAINT work_fact_link_task_fk FOREIGN KEY(task_id)
    REFERENCES work_task(id) ON DELETE CASCADE,
  CONSTRAINT work_fact_link_event_fk FOREIGN KEY(event_id)
    REFERENCES work_event(id) ON DELETE CASCADE,
  CONSTRAINT work_fact_link_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);""",
)

_PG_WORK_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_work_project_status "
    "ON work_project(status, id);",
    "CREATE INDEX IF NOT EXISTS ix_work_task_project "
    "ON work_task(project_id, status, id);",
    "CREATE INDEX IF NOT EXISTS ix_work_task_parent "
    "ON work_task(parent_id) WHERE parent_id IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS ix_work_task_assignee "
    "ON work_task(assignee_agent, id) WHERE assignee_agent <> '';",
    "CREATE INDEX IF NOT EXISTS ix_work_task_claimed "
    "ON work_task(claimed_by, id) WHERE claimed_by <> '';",
    "CREATE INDEX IF NOT EXISTS ix_work_task_claim "
    "ON work_task(claim_expires_at) WHERE claim_expires_at IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS ix_work_task_archived "
    "ON work_task(archived_at) WHERE archived_at IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS ix_work_dependency_depends "
    "ON work_dependency(depends_on_id, relation, task_id);",
    "CREATE INDEX IF NOT EXISTS ix_work_session_agent "
    "ON work_session(agent_id, last_seen_at);",
    "CREATE INDEX IF NOT EXISTS ix_work_session_status "
    "ON work_session(status, last_seen_at);",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_work_task_session_primary "
    "ON work_task_session(task_id) WHERE role = 'primary';",
    "CREATE INDEX IF NOT EXISTS ix_work_task_session_episode "
    "ON work_task_session(episode_id, task_id);",
    "CREATE INDEX IF NOT EXISTS ix_work_event_task ON work_event(task_id, id);",
    "CREATE INDEX IF NOT EXISTS ix_work_event_project ON work_event(project_id, id);",
    "CREATE INDEX IF NOT EXISTS ix_work_event_episode "
    "ON work_event(episode_id, id) WHERE episode_id <> '';",
    "CREATE INDEX IF NOT EXISTS ix_work_event_kind ON work_event(kind, id);",
    "CREATE INDEX IF NOT EXISTS ix_work_event_created ON work_event(created_at);",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_work_fact_link_task "
    "ON work_fact_link(task_id, fact_id) WHERE task_id IS NOT NULL;",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_work_fact_link_event "
    "ON work_fact_link(event_id, fact_id) WHERE event_id IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS ix_work_fact_link_fact ON work_fact_link(fact_id);",
)

_PG_TABLES = """
CREATE TABLE IF NOT EXISTS facts(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  topic TEXT NOT NULL DEFAULT 'general',
  kind TEXT NOT NULL DEFAULT 'fact',
  text TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'manual',
  pinned INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 50,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  -- Время события (когда оно произошло); NULL = неизвестно. created_at —
  -- когда запись появилась в памяти. Старые записи не додумываются.
  occurred_at TIMESTAMPTZ,
  -- Область памяти: агент (короткий slug) и плоский JSON-объект metadata.
  -- NULL = область/метаданные не заданы; старые записи не переписываются.
  agent_id TEXT,
  metadata JSONB,
  hits INTEGER NOT NULL DEFAULT 0,
  -- Обращения для затухания (этап 6): счётчик и время последней реальной
  -- выдачи. У старых записей 0 и '' — историю обращений не выдумываем.
  use_count INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT NOT NULL DEFAULT '',
  useful_count INTEGER NOT NULL DEFAULT 0,
  wrong_count INTEGER NOT NULL DEFAULT 0,
  valid_from TEXT NOT NULL DEFAULT '',
  invalid_at TIMESTAMPTZ,
  superseded_by BIGINT,
  expires_at TEXT,
  review_after TEXT,
  verified_at TEXT NOT NULL DEFAULT '',
  duplicate_count INTEGER NOT NULL DEFAULT 0,
  revision_count INTEGER NOT NULL DEFAULT 0,
  ent_at TIMESTAMPTZ,
  source_path TEXT NOT NULL DEFAULT '',
  source_line INTEGER NOT NULL DEFAULT 0,
  episode_id TEXT NOT NULL DEFAULT '',
  source_hash TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  policy_version INTEGER NOT NULL DEFAULT 0,
  policy_ref TEXT NOT NULL DEFAULT '',
  archived_at TEXT NOT NULL DEFAULT '',
  CONSTRAINT facts_priority_chk CHECK (priority BETWEEN 1 AND 100),
  CONSTRAINT facts_pinned_chk CHECK (pinned IN (0, 1)),
  CONSTRAINT facts_counts_chk CHECK (
    hits >= 0 AND duplicate_count >= 0 AND revision_count >= 0
    AND source_line >= 0),
  CONSTRAINT facts_use_count_chk CHECK (use_count >= 0),
  CONSTRAINT facts_useful_count_chk CHECK (useful_count >= 0),
  CONSTRAINT facts_wrong_count_chk CHECK (wrong_count >= 0),
  CONSTRAINT facts_policy_version_chk CHECK (policy_version >= 0),
  CONSTRAINT facts_core_nonempty_chk CHECK (
    topic <> '' AND kind <> '' AND text <> ''),
  CONSTRAINT facts_agent_chk CHECK (
    agent_id IS NULL OR length(agent_id) BETWEEN 1 AND 64),
  CONSTRAINT facts_metadata_obj_chk CHECK (
    metadata IS NULL OR jsonb_typeof(metadata) = 'object'),
  CONSTRAINT facts_superseded_fk FOREIGN KEY(superseded_by)
    REFERENCES facts(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS fact_keys(
  fact_id BIGINT PRIMARY KEY,
  nkey TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  CONSTRAINT fact_keys_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS fact_entity(
  fact_id BIGINT NOT NULL,
  entity TEXT NOT NULL,
  etype TEXT NOT NULL DEFAULT '',
  weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
  PRIMARY KEY(fact_id, entity),
  CONSTRAINT fact_entity_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS fact_hash(
  sha TEXT PRIMARY KEY,
  fact_id BIGINT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  CONSTRAINT fact_hash_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);
-- Нормализованный metadata: одна строка на (факт, ключ). По ней строятся
-- индексные фильтры metadata.<key>=<value>, одинаковые в обоих бэкендах.
CREATE TABLE IF NOT EXISTS fact_meta(
  fact_id BIGINT NOT NULL,
  key TEXT NOT NULL,
  value_type TEXT NOT NULL,
  value_text TEXT NOT NULL,
  PRIMARY KEY(fact_id, key),
  CONSTRAINT fact_meta_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_version(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  path TEXT NOT NULL,
  hash TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  n_chunks INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'live',
  prev_id BIGINT,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS version_chunk(
  version_id BIGINT NOT NULL,
  fact_id BIGINT NOT NULL,
  PRIMARY KEY(version_id, fact_id)
);
CREATE TABLE IF NOT EXISTS consolidation_log(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL,
  action TEXT NOT NULL,
  fact_id BIGINT,
  other_id BIGINT,
  score DOUBLE PRECISION,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS fact_link(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  src_id BIGINT NOT NULL,
  dst_id BIGINT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'related',
  confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  invalid_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS graph_node(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'concept',
  name TEXT NOT NULL DEFAULT '',
  fact_id BIGINT,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_edge(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  src_id BIGINT NOT NULL,
  dst_id BIGINT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'related',
  fact_id BIGINT NOT NULL DEFAULT 0,
  confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
  evidence TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  invalid_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS fact_conflict(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  pair_key TEXT NOT NULL UNIQUE,
  fact_a BIGINT NOT NULL,
  fact_b BIGINT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  source TEXT NOT NULL DEFAULT 'semantic',
  confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  resolution TEXT NOT NULL DEFAULT '',
  resolution_note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  resolved_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS llm_job(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'consolidate',
  fact_id BIGINT NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'new',
  tries INTEGER NOT NULL DEFAULT 0,
  err TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  started_at TIMESTAMPTZ,
  finished_at TIMESTAMPTZ,
  next_try_at TIMESTAMPTZ,
  result TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS maintenance_log(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  started_at TIMESTAMPTZ NOT NULL,
  finished_at TIMESTAMPTZ,
  dry_run INTEGER NOT NULL DEFAULT 0,
  actions TEXT NOT NULL DEFAULT '{}',
  ok INTEGER NOT NULL DEFAULT 1,
  error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ingest_queue(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  payload TEXT NOT NULL,
  prio INTEGER NOT NULL DEFAULT 50,
  state TEXT NOT NULL DEFAULT 'new',
  tries INTEGER NOT NULL DEFAULT 0,
  err TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  started_at TIMESTAMPTZ,
  finished_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS platform_tenant(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_token(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  tenant_slug TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'reader',
  scopes TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  last_used_at TIMESTAMPTZ,
  expires_at TIMESTAMPTZ,
  revoked_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS platform_team(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  tenant_slug TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_profile(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  tenant_slug TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_member(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  team_slug TEXT NOT NULL,
  profile_slug TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'reader',
  source TEXT NOT NULL DEFAULT 'manual',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  UNIQUE(team_slug, profile_slug)
);
CREATE TABLE IF NOT EXISTS platform_policy(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  scope_kind TEXT NOT NULL CHECK(scope_kind IN ('tenant','team','profile')),
  scope_id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK(version > 0),
  policy TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  updated_by TEXT NOT NULL DEFAULT '',
  UNIQUE(scope_kind, scope_id, version)
);
CREATE TABLE IF NOT EXISTS code_repo(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS code_file(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  repo_id BIGINT NOT NULL,
  path TEXT NOT NULL,
  language TEXT NOT NULL DEFAULT 'text',
  content TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  size_bytes BIGINT NOT NULL DEFAULT 0,
  line_count INTEGER NOT NULL DEFAULT 1,
  parse_error TEXT NOT NULL DEFAULT '',
  parser TEXT NOT NULL DEFAULT '',
  indexed_at TIMESTAMPTZ NOT NULL,
  UNIQUE(repo_id, path)
);
CREATE TABLE IF NOT EXISTS code_symbol(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  repo_id BIGINT NOT NULL,
  file_id BIGINT NOT NULL,
  parent_id BIGINT,
  name TEXT NOT NULL,
  qualified_name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'function',
  start_line INTEGER NOT NULL DEFAULT 1,
  end_line INTEGER NOT NULL DEFAULT 1,
  signature TEXT NOT NULL DEFAULT '',
  docstring TEXT NOT NULL DEFAULT '',
  tokens TEXT NOT NULL DEFAULT '',
  is_exported INTEGER NOT NULL DEFAULT 1,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS code_edge(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  repo_id BIGINT NOT NULL,
  src_file_id BIGINT NOT NULL DEFAULT 0,
  src_symbol_id BIGINT NOT NULL DEFAULT 0,
  dst_name TEXT NOT NULL DEFAULT '',
  dst_symbol_id BIGINT NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT 'calls',
  line INTEGER NOT NULL DEFAULT 0,
  confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
  UNIQUE(repo_id, src_file_id, src_symbol_id, dst_name, kind, line)
);
CREATE TABLE IF NOT EXISTS profile_slot(
  topic TEXT NOT NULL,
  sub_topic TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'fact',
  value TEXT NOT NULL,
  confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
  source TEXT NOT NULL DEFAULT 'manual',
  source_fact_id BIGINT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  PRIMARY KEY(topic, sub_topic)
);
CREATE TABLE IF NOT EXISTS timeline_event(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  occurred_at TIMESTAMPTZ NOT NULL,
  occurred_end TIMESTAMPTZ NOT NULL,
  granularity TEXT NOT NULL,
  title TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'manual',
  topic TEXT NOT NULL DEFAULT '',
  dedupe_key TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS timeline_fact(
  event_id BIGINT NOT NULL,
  fact_id BIGINT NOT NULL,
  PRIMARY KEY(event_id, fact_id)
);
CREATE TABLE IF NOT EXISTS memfs_doc(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'topic',
  title TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  rev INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'live',
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS memfs_commit(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  parent_id BIGINT,
  created_at TIMESTAMPTZ NOT NULL,
  source TEXT NOT NULL DEFAULT 'api',
  message TEXT NOT NULL DEFAULT '',
  tree_hash TEXT NOT NULL DEFAULT '',
  changes TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS memfs_revision(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  doc_id BIGINT NOT NULL,
  path TEXT NOT NULL,
  rev INTEGER NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  commit_id BIGINT,
  created_at TIMESTAMPTZ NOT NULL,
  source TEXT NOT NULL DEFAULT 'api',
  note TEXT NOT NULL DEFAULT '',
  UNIQUE(doc_id, rev)
);
CREATE TABLE IF NOT EXISTS memfs_block(
  doc_id BIGINT NOT NULL,
  block_id TEXT NOT NULL,
  fact_id BIGINT NOT NULL DEFAULT 0,
  position INTEGER NOT NULL DEFAULT 0,
  retired_at TIMESTAMPTZ,
  PRIMARY KEY(doc_id, block_id)
);
CREATE TABLE IF NOT EXISTS fact_search(
  fact_id BIGINT PRIMARY KEY,
  document tsvector NOT NULL,
  doc_len INTEGER NOT NULL DEFAULT 0,
  CONSTRAINT fact_search_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS fact_vec(
  fact_id BIGINT PRIMARY KEY,
  embedding vector({dim}) NOT NULL,
  CONSTRAINT fact_vec_fact_fk FOREIGN KEY(fact_id)
    REFERENCES facts(id) ON DELETE CASCADE
);
""" + "\n" + "\n".join(_PG_AUTH_TABLES) + "\n" + "\n".join(_PG_WORK_TABLES)

_PG_INDEXES = """
-- Уникальность только среди активных записей: архивный дубль не блокирует
-- новую активную запись с тем же ключом (см. docs/storage.md).
CREATE UNIQUE INDEX IF NOT EXISTS ux_facts
  ON facts(topic, kind, (md5(text)), source_path) WHERE archived_at = '';
CREATE INDEX IF NOT EXISTS ix_facts_topic ON facts(topic);
CREATE INDEX IF NOT EXISTS ix_facts_occurred ON facts(occurred_at);
CREATE INDEX IF NOT EXISTS ix_facts_agent ON facts(agent_id)
  WHERE agent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_facts_category ON facts(category)
  WHERE category <> '';
CREATE INDEX IF NOT EXISTS ix_facts_created ON facts(created_at);
CREATE INDEX IF NOT EXISTS ix_fact_meta_lookup
  ON fact_meta(key, value_type, value_text, fact_id);
CREATE INDEX IF NOT EXISTS ix_facts_priority ON facts(priority DESC);
CREATE INDEX IF NOT EXISTS ix_facts_valid ON facts(invalid_at);
CREATE INDEX IF NOT EXISTS ix_facts_expires ON facts(expires_at);
CREATE INDEX IF NOT EXISTS ix_facts_archived ON facts(archived_at);
CREATE INDEX IF NOT EXISTS ix_facts_ent ON facts(id) WHERE ent_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_facts_episode ON facts(episode_id) WHERE episode_id <> '';
CREATE INDEX IF NOT EXISTS ix_fact_keys ON fact_keys(nkey);
CREATE INDEX IF NOT EXISTS ix_fact_entity ON fact_entity(entity);
CREATE INDEX IF NOT EXISTS ix_source_version_path ON source_version(path, created_at);
CREATE INDEX IF NOT EXISTS ix_version_chunk_fact ON version_chunk(fact_id);
CREATE INDEX IF NOT EXISTS ix_consolidation_created ON consolidation_log(created_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_fact_link ON fact_link(src_id, dst_id, kind);
CREATE INDEX IF NOT EXISTS ix_fact_link_src ON fact_link(src_id);
CREATE INDEX IF NOT EXISTS ix_fact_link_dst ON fact_link(dst_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_graph_node_fact
  ON graph_node(fact_id) WHERE fact_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_graph_node_kind ON graph_node(kind);
CREATE INDEX IF NOT EXISTS ix_graph_node_name ON graph_node(name);
CREATE UNIQUE INDEX IF NOT EXISTS ux_graph_edge
  ON graph_edge(src_id, dst_id, kind, fact_id);
CREATE INDEX IF NOT EXISTS ix_graph_edge_src ON graph_edge(src_id);
CREATE INDEX IF NOT EXISTS ix_graph_edge_dst ON graph_edge(dst_id);
CREATE INDEX IF NOT EXISTS ix_graph_edge_kind ON graph_edge(kind);
CREATE INDEX IF NOT EXISTS ix_fact_conflict_status ON fact_conflict(status, id);
CREATE INDEX IF NOT EXISTS ix_fact_conflict_a ON fact_conflict(fact_a);
CREATE INDEX IF NOT EXISTS ix_fact_conflict_b ON fact_conflict(fact_b);
CREATE INDEX IF NOT EXISTS ix_llm_job_state ON llm_job(state, id);
CREATE INDEX IF NOT EXISTS ix_llm_job_fact ON llm_job(kind, fact_id, id);
CREATE INDEX IF NOT EXISTS ix_platform_token_tenant
  ON platform_token(tenant_slug, id);
CREATE INDEX IF NOT EXISTS ix_platform_member_team
  ON platform_member(team_slug, id);
CREATE INDEX IF NOT EXISTS ix_platform_member_profile
  ON platform_member(profile_slug, team_slug);
CREATE INDEX IF NOT EXISTS ix_code_file_repo ON code_file(repo_id, path);
CREATE INDEX IF NOT EXISTS ix_code_symbol_file ON code_symbol(file_id);
CREATE INDEX IF NOT EXISTS ix_code_symbol_repo_name ON code_symbol(repo_id, name);
CREATE INDEX IF NOT EXISTS ix_code_symbol_repo_qname
  ON code_symbol(repo_id, qualified_name);
CREATE INDEX IF NOT EXISTS ix_code_edge_dst
  ON code_edge(repo_id, kind, dst_name);
CREATE INDEX IF NOT EXISTS ix_code_edge_src
  ON code_edge(repo_id, src_symbol_id, kind);
CREATE INDEX IF NOT EXISTS ix_code_edge_file
  ON code_edge(repo_id, src_file_id);
CREATE INDEX IF NOT EXISTS ix_profile_slot_updated
  ON profile_slot(updated_at DESC, topic, sub_topic);
CREATE INDEX IF NOT EXISTS ix_profile_slot_kind
  ON profile_slot(kind, topic, sub_topic);
CREATE INDEX IF NOT EXISTS ix_profile_slot_source_fact
  ON profile_slot(source_fact_id) WHERE source_fact_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_timeline_dedupe
  ON timeline_event(dedupe_key) WHERE dedupe_key <> '';
CREATE INDEX IF NOT EXISTS ix_timeline_time
  ON timeline_event(occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS ix_timeline_end ON timeline_event(occurred_end);
CREATE INDEX IF NOT EXISTS ix_timeline_source
  ON timeline_event(source, occurred_at DESC);
CREATE INDEX IF NOT EXISTS ix_timeline_topic
  ON timeline_event(topic, occurred_at DESC) WHERE topic <> '';
CREATE INDEX IF NOT EXISTS ix_timeline_fact_fact ON timeline_fact(fact_id);
CREATE INDEX IF NOT EXISTS ix_memfs_doc_status ON memfs_doc(status, path);
CREATE INDEX IF NOT EXISTS ix_memfs_commit_parent ON memfs_commit(parent_id);
CREATE INDEX IF NOT EXISTS ix_memfs_revision_path
  ON memfs_revision(path, rev);
CREATE INDEX IF NOT EXISTS ix_memfs_revision_commit
  ON memfs_revision(commit_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_memfs_block_fact
  ON memfs_block(fact_id) WHERE fact_id > 0;
CREATE INDEX IF NOT EXISTS ix_memfs_block_doc
  ON memfs_block(doc_id, position);
CREATE INDEX IF NOT EXISTS ix_memfs_block_fact ON memfs_block(fact_id);
CREATE INDEX IF NOT EXISTS ix_iq_state ON ingest_queue(state, prio DESC, id);
CREATE INDEX IF NOT EXISTS ix_fact_search_document ON fact_search USING GIN(document);
CREATE INDEX IF NOT EXISTS ix_fact_vec_embedding
  ON fact_vec USING hnsw (embedding {hnsw_ops})
  WITH (m = {hnsw_m}, ef_construction = {hnsw_efc});
""" + "\n" + "\n".join(_PG_AUTH_INDEXES) + "\n" + "\n".join(_PG_WORK_INDEXES)

_PG_NORMALIZE_FN = """
CREATE OR REPLACE FUNCTION anamnesis_search_normalize(raw text) RETURNS text
LANGUAGE sql STABLE STRICT PARALLEL SAFE AS $$
  SELECT btrim(regexp_replace(
      lower(public.unaccent(coalesce(raw, ''))),
      '[^[:alnum:]]+', ' ', 'g'))
$$;
"""

_PG_SEARCH_FN = """
CREATE OR REPLACE FUNCTION anamnesis_search_sync() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  nt text; np text; ng text;
  norm text; plain text;
BEGIN
  IF TG_OP = 'DELETE' THEN
    DELETE FROM fact_search WHERE fact_id = OLD.id;
    RETURN OLD;
  END IF;
  -- Фразы в FTS5 не пересекают границы колонок text/topic/tags.  В
  -- PostgreSQL один document, поэтому между полями вставляем служебный
  -- токен: он занимает позицию и не даёт фразе склеить конец одного поля
  -- с началом другого.  Одинаковые sentinel-токены есть в документе у всех
  -- записей и не встречаются в запросах пользователя.
  nt := anamnesis_search_normalize(coalesce(NEW.text, ''));
  np := anamnesis_search_normalize(coalesce(NEW.topic, ''));
  ng := anamnesis_search_normalize(coalesce(NEW.tags, ''));
  norm := nt ||
      ' anamnesisfieldboundary ' ||
      np ||
      ' anamnesisfieldboundary ' ||
      ng;
  -- Длина документа для BM25 не включает служебные sentinel-токены:
  -- она должна остаться прежней (сумма слов трёх полей).
  plain := btrim(nt || ' ' || np || ' ' || ng);
  INSERT INTO fact_search(fact_id, document, doc_len)
  VALUES (NEW.id, to_tsvector('simple', norm),
      CASE WHEN plain = '' THEN 0
           ELSE length(plain) - length(replace(plain, ' ', '')) + 1 END)
  ON CONFLICT (fact_id) DO UPDATE
    SET document = excluded.document, doc_len = excluded.doc_len;
  RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS facts_search_ai ON facts;
CREATE TRIGGER facts_search_ai AFTER INSERT ON facts
  FOR EACH ROW EXECUTE FUNCTION anamnesis_search_sync();
DROP TRIGGER IF EXISTS facts_search_au ON facts;
CREATE TRIGGER facts_search_au AFTER UPDATE OF text, topic, tags ON facts
  FOR EACH ROW EXECUTE FUNCTION anamnesis_search_sync();
DROP TRIGGER IF EXISTS facts_search_ad ON facts;
CREATE TRIGGER facts_search_ad AFTER DELETE ON facts
  FOR EACH ROW EXECUTE FUNCTION anamnesis_search_sync();
"""


_PG_TIMESTAMPTZ_COLUMNS = (
    ("facts", "created_at"), ("facts", "updated_at"),
    ("facts", "invalid_at"), ("facts", "ent_at"),
    ("fact_hash", "created_at"), ("source_version", "created_at"),
    ("consolidation_log", "created_at"),
    ("fact_link", "created_at"), ("fact_link", "invalid_at"),
    ("graph_node", "created_at"), ("graph_node", "updated_at"),
    ("graph_edge", "created_at"), ("graph_edge", "updated_at"),
    ("graph_edge", "invalid_at"),
    ("fact_conflict", "created_at"), ("fact_conflict", "updated_at"),
    ("fact_conflict", "resolved_at"),
    ("llm_job", "created_at"), ("llm_job", "started_at"),
    ("llm_job", "finished_at"), ("llm_job", "next_try_at"),
    ("maintenance_log", "started_at"), ("maintenance_log", "finished_at"),
    ("ingest_queue", "created_at"), ("ingest_queue", "started_at"),
    ("ingest_queue", "finished_at"),
    ("platform_tenant", "created_at"), ("platform_tenant", "updated_at"),
    ("platform_token", "created_at"), ("platform_token", "last_used_at"),
    ("platform_token", "expires_at"), ("platform_token", "revoked_at"),
    ("platform_team", "created_at"), ("platform_team", "updated_at"),
    ("platform_profile", "created_at"), ("platform_profile", "updated_at"),
    ("platform_member", "created_at"), ("platform_member", "updated_at"),
    ("code_repo", "created_at"), ("code_repo", "updated_at"),
    ("code_file", "indexed_at"),
    ("code_symbol", "created_at"), ("code_symbol", "updated_at"),
    ("profile_slot", "created_at"), ("profile_slot", "updated_at"),
    ("timeline_event", "occurred_at"), ("timeline_event", "occurred_end"),
    ("timeline_event", "created_at"), ("timeline_event", "updated_at"),
    ("memfs_doc", "created_at"), ("memfs_doc", "updated_at"),
    ("memfs_commit", "created_at"), ("memfs_revision", "created_at"),
    ("memfs_block", "retired_at"),
)

_FACTS_CHECKS = (
    ("facts_priority_chk", "priority BETWEEN 1 AND 100"),
    ("facts_pinned_chk", "pinned IN (0, 1)"),
    ("facts_counts_chk",
     "hits >= 0 AND duplicate_count >= 0 AND revision_count >= 0 "
     "AND source_line >= 0"),
    ("facts_core_nonempty_chk", "topic <> '' AND kind <> '' AND text <> ''"),
)

_FACTS_FOREIGN_KEYS = (
    ("facts_superseded_fk", "facts", "superseded_by", "facts(id)",
     "ON DELETE SET NULL"),
    ("fact_keys_fact_fk", "fact_keys", "fact_id", "facts(id)",
     "ON DELETE CASCADE"),
    ("fact_hash_fact_fk", "fact_hash", "fact_id", "facts(id)",
     "ON DELETE CASCADE"),
    ("fact_entity_fact_fk", "fact_entity", "fact_id", "facts(id)",
     "ON DELETE CASCADE"),
    ("fact_search_fact_fk", "fact_search", "fact_id", "facts(id)",
     "ON DELETE CASCADE"),
    ("fact_vec_fact_fk", "fact_vec", "fact_id", "facts(id)",
     "ON DELETE CASCADE"),
    # fact_meta_fact_fk создаётся вместе с таблицей в v3 (CREATE TABLE), а не
    # здесь: на legacy-базе до v3 таблицы ещё нет, и v1 не должна её трогать.
)

_FACT_ORPHAN_CLEANUPS = (
    ("fact_search",
     "DELETE FROM fact_search s WHERE NOT EXISTS "
     "(SELECT 1 FROM facts f WHERE f.id = s.fact_id)"),
    ("fact_keys",
     "DELETE FROM fact_keys k WHERE NOT EXISTS "
     "(SELECT 1 FROM facts f WHERE f.id = k.fact_id)"),
    ("fact_hash",
     "DELETE FROM fact_hash h WHERE NOT EXISTS "
     "(SELECT 1 FROM facts f WHERE f.id = h.fact_id)"),
    ("fact_entity",
     "DELETE FROM fact_entity e WHERE NOT EXISTS "
     "(SELECT 1 FROM facts f WHERE f.id = e.fact_id)"),
    ("fact_vec",
     "DELETE FROM fact_vec v WHERE NOT EXISTS "
     "(SELECT 1 FROM facts f WHERE f.id = v.fact_id)"),
    ("facts.superseded_by",
     "UPDATE facts f SET superseded_by = NULL WHERE superseded_by IS NOT NULL "
     "AND NOT EXISTS (SELECT 1 FROM facts p WHERE p.id = f.superseded_by)"),
)


def _pg_hnsw_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        LOG.warning("%s=%r is not an integer, using %s", name, raw, default)
        return default
    if value < low or value > high:
        LOG.warning("%s=%s is outside %s..%s, using %s",
                    name, value, low, high, default)
        return default
    return value


def _pg_hnsw_settings() -> dict:
    """Параметры HNSW из окружения (читаются на старте/создании индекса)."""
    metric = os.environ.get("ANAMNESIS_PG_VEC_METRIC", "l2").strip().lower()
    if metric in ("cos", "cosine"):
        metric = "cosine"
    elif metric in ("l2", "euclid", "euclidean", ""):
        metric = "l2"
    else:
        LOG.warning("ANAMNESIS_PG_VEC_METRIC=%r is unknown, using l2", metric)
        metric = "l2"
    return {
        "m": _pg_hnsw_int("ANAMNESIS_PG_HNSW_M", 16, 2, 100),
        "ef_construction": _pg_hnsw_int(
            "ANAMNESIS_PG_HNSW_EF_CONSTRUCTION", 64, 4, 1000),
        "ef_search": _pg_hnsw_int(
            "ANAMNESIS_PG_HNSW_EF_SEARCH", 40, 1, 1000),
        "metric": metric,
    }


def pg_vector_operator() -> str:
    """SQL-оператор расстояния, согласованный с выбранным HNSW-индексом."""
    return "<=>" if _pg_hnsw_settings()["metric"] == "cosine" else "<->"


def _pg_hnsw_opclass(metric: str) -> str:
    return "vector_cosine_ops" if metric == "cosine" else "vector_l2_ops"


def _pg_hnsw_create_sql(settings: dict) -> str:
    opclass = _pg_hnsw_opclass(str(settings["metric"]))
    return (
        "CREATE INDEX ix_fact_vec_embedding ON fact_vec USING hnsw "
        f"(embedding {opclass}) WITH (m = {int(settings['m'])}, "
        f"ef_construction = {int(settings['ef_construction'])})"
    )


def _pg_ensure_hnsw_index(con: PgConnection) -> None:
    """Создать HNSW с нужной метрикой/параметрами или пересобрать при смене.

    HNSW-индекс старого образца без явных WITH использует те же дефолты
    (m=16, ef_construction=64), поэтому его не трогаем.  При смене метрики
    или параметров через ANAMNESIS_* индекс пересобирается один раз; это
    может занять время на большой базе и требует бэкапа.
    """
    settings = _pg_hnsw_settings()
    row = con.execute(
        "SELECT c.reloptions, pg_get_indexdef(c.oid) AS definition "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() "
        "AND c.relname = 'ix_fact_vec_embedding'").fetchone()
    opclass = _pg_hnsw_opclass(str(settings["metric"]))
    if row is None:
        con.execute(_pg_hnsw_create_sql(settings))
        return
    definition = str(row["definition"] or "").lower()
    raw_options = row["reloptions"] or []
    options = {}
    for part in raw_options:
        if isinstance(part, str) and "=" in part:
            key, value = part.split("=", 1)
            options[key] = value
    try:
        current_m = int(options.get("m", "16"))
        current_efc = int(options.get("ef_construction", "64"))
    except (TypeError, ValueError):
        current_m, current_efc = -1, -1
    if (opclass in definition
            and current_m == int(settings["m"])
            and current_efc == int(settings["ef_construction"])):
        return
    LOG.info("HNSW: пересборка индекса (metric=%s, m=%s, ef_construction=%s)",
             settings["metric"], settings["m"], settings["ef_construction"])
    con.execute("DROP INDEX IF EXISTS ix_fact_vec_embedding")
    con.execute(_pg_hnsw_create_sql(settings))


def pg_apply_hnsw_search(con) -> None:
    """Применить ef_search к текущему соединению перед векторным запросом."""
    ef_search = _pg_hnsw_settings()["ef_search"]
    con.execute("SET hnsw.ef_search = " + str(ef_search))


def _pg_column_data_type(con: PgConnection, table: str, column: str) -> str:
    row = con.execute(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = ? AND column_name = ?", (table, column)).fetchone()
    return str(row["data_type"] or "") if row else ""


def _pg_cleanup_fact_orphans_for_fk(con: PgConnection) -> None:
    """Убрать сирот перед включением FK (как это уже делает SQLite-миграция)."""
    for label, sql in _FACT_ORPHAN_CLEANUPS:
        try:
            cur = con.execute(sql)
            removed = int(cur.rowcount or 0)
            if removed:
                LOG.info("миграция: очищено %s сирот (%s)", removed, label)
        except Exception as exc:
            LOG.warning("миграция: не удалось очистить %s (%s: %s)",
                        label, type(exc).__name__, exc)
            raise


def _pg_constraint_exists(con: PgConnection, table: str, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class r ON r.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = r.relnamespace "
        "WHERE n.nspname = current_schema() AND r.relname = ? "
        "AND c.conname = ?", (table, name)).fetchone()
    return row is not None


def _pg_migrate_schema_v1(con: PgConnection) -> None:
    """Нумерованная миграция 1: timestamptz, CHECK и FK вокруг facts.

    Текстовые поля со старым пустым значением как признаком «нет даты»
    (facts.valid_from/verified_at/archived_at/expires_at/review_after)
    сознательно остаются TEXT: перевод их в NULL изменил бы публичный
    контракт и потребовал бы правки всех запросов.  Остальные даты
    переводятся в timestamptz; ClientCursor передаёт строки как unknown-
    литералы, поэтому старый код продолжает работать без правок SQL.
    """
    for table, column in _PG_TIMESTAMPTZ_COLUMNS:
        data_type = _pg_column_data_type(con, table, column)
        if data_type in ("text", "character varying", "character"):
            con.execute(
                f"ALTER TABLE {table} ALTER COLUMN {column} TYPE TIMESTAMPTZ "
                # NULLIF: старые nullable-колонки могли хранить '' вместо
                # NULL (например platform_token.expires_at).  Для NOT NULL
                # пустая дата останется ошибкой, и это правильно.
                f"USING NULLIF({column}, '')::timestamptz")
            LOG.info("миграция: %s.%s -> timestamptz", table, column)

    # FK добавляем после очистки сирот.  На уже мигрированной базе все
    # ограничения существуют, поэтому очистка не выполняется.
    missing_fks = [item for item in _FACTS_FOREIGN_KEYS
                   if not _pg_constraint_exists(con, item[1], item[0])]
    if missing_fks:
        _pg_cleanup_fact_orphans_for_fk(con)
    for name, table, column, target, action in missing_fks:
        con.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} "
            f"FOREIGN KEY ({column}) REFERENCES {target} {action} NOT VALID")
    for name, table, _column, _target, _action in _FACTS_FOREIGN_KEYS:
        con.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")

    for name, expression in _FACTS_CHECKS:
        if not _pg_constraint_exists(con, "facts", name):
            con.execute(
                f"ALTER TABLE facts ADD CONSTRAINT {name} "
                f"CHECK ({expression}) NOT VALID")
        con.execute(f"ALTER TABLE facts VALIDATE CONSTRAINT {name}")


def _pg_migrate_schema_v2(con: PgConnection) -> None:
    """Время события: nullable occurred_at у facts и индекс по нему.

    Старые записи получают NULL: created_at — время появления записи, а не
    события, поэтому backfill запрещён. ``ALTER ... IF NOT EXISTS`` делает
    шаг идемпотентным и на свежей базе, где колонка уже в CREATE TABLE.
    """
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS occurred_at TIMESTAMPTZ")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_occurred ON facts(occurred_at)")


def _pg_migrate_schema_v3(con: PgConnection) -> None:
    """Области памяти: agent_id, metadata jsonb, fact_meta и индексы фильтров.

    Старые записи получают NULL (область и metadata не заданы), backfill не
    выполняется. ``IF NOT EXISTS`` делает шаг идемпотентным и на свежей базе,
    где колонки/таблица уже описаны в CREATE TABLE. Ограничения agent_id и
    jsonb-объекта — только здесь (не в _FACTS_CHECKS), чтобы v1 на старой
    базе не пыталась их добавить до появления колонок.
    """
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS agent_id TEXT")
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS metadata JSONB")
    con.execute(
        "CREATE TABLE IF NOT EXISTS fact_meta("
        "fact_id BIGINT NOT NULL, key TEXT NOT NULL, value_type TEXT NOT NULL, "
        "value_text TEXT NOT NULL, PRIMARY KEY(fact_id, key), "
        "CONSTRAINT fact_meta_fact_fk FOREIGN KEY(fact_id) "
        "REFERENCES facts(id) ON DELETE CASCADE)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_agent "
                "ON facts(agent_id) WHERE agent_id IS NOT NULL")
    con.execute("CREATE INDEX IF NOT EXISTS ix_facts_created "
                "ON facts(created_at)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_fact_meta_lookup "
                "ON fact_meta(key, value_type, value_text, fact_id)")
    for name, expression in (
            ("facts_agent_chk",
             "agent_id IS NULL OR length(agent_id) BETWEEN 1 AND 64"),
            ("facts_metadata_obj_chk",
             "metadata IS NULL OR jsonb_typeof(metadata) = 'object'")):
        if not _pg_constraint_exists(con, "facts", name):
            con.execute(
                f"ALTER TABLE facts ADD CONSTRAINT {name} "
                f"CHECK ({expression}) NOT VALID")
        con.execute(f"ALTER TABLE facts VALIDATE CONSTRAINT {name}")


def _pg_migrate_schema_v4(con: PgConnection) -> None:
    """Этап 3: аккаунты, identity, сессии, аудит, OIDC-потоки и group-map.

    Новые таблицы создаются с ``IF NOT EXISTS`` и сразу с нужными типами
    TIMESTAMPTZ; на существующей схеме остаётся только добавить колонку
    ``platform_member.source`` (старые назначения становятся ``manual``).
    Повторный запуск идемпотентен, данные не переписываются.
    """
    con.execute(
        "ALTER TABLE platform_member ADD COLUMN IF NOT EXISTS "
        "source TEXT NOT NULL DEFAULT 'manual'")
    for statement in _PG_AUTH_TABLES:
        con.execute(statement)
    for statement in _PG_AUTH_INDEXES:
        con.execute(statement)


def _pg_migrate_schema_v5(con: PgConnection) -> None:
    """Этап 4: проекты, задачи, зависимости, сессии, события и связи с фактами.

    Только аддитивные ``CREATE TABLE/INDEX IF NOT EXISTS`` в текущей схеме
    (search_path уже указывает на public или tenant_*). Существующие данные
    не меняются; повторный запуск идемпотентен.
    """
    for statement in _PG_WORK_TABLES:
        con.execute(statement)
    for statement in _PG_WORK_INDEXES:
        con.execute(statement)


def _pg_migrate_schema_v6(con: PgConnection) -> None:
    """Этап 6: счётчик обращений и время последнего использования факта.

    Только аддитивные колонки ``use_count`` (0) и ``last_used_at`` ('') плюс
    CHECK ``use_count >= 0``. Старые записи не получают выдуманную историю
    обращений; ``IF NOT EXISTS`` делает шаг идемпотентным и на свежей базе,
    где колонки уже описаны в CREATE TABLE.
    """
    con.execute(
        "ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
        "use_count INTEGER NOT NULL DEFAULT 0")
    con.execute(
        "ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
        "last_used_at TEXT NOT NULL DEFAULT ''")
    if not _pg_constraint_exists(con, "facts", "facts_use_count_chk"):
        con.execute(
            "ALTER TABLE facts ADD CONSTRAINT facts_use_count_chk "
            "CHECK (use_count >= 0) NOT VALID")
    con.execute("ALTER TABLE facts VALIDATE CONSTRAINT facts_use_count_chk")


def _pg_migrate_schema_v7(con: PgConnection) -> None:
    """Этап 7: категория, провенанс политики и таблица версий политик.

    Только аддитивные изменения: три колонки ``facts`` (пустая категория,
    версия 0) и ``platform_policy`` в текущей схеме. Старые факты не
    переписываются; повторный запуск идемпотентен.
    """
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
                "category TEXT NOT NULL DEFAULT ''")
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
                "policy_version INTEGER NOT NULL DEFAULT 0")
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
                "policy_ref TEXT NOT NULL DEFAULT ''")
    if not _pg_constraint_exists(con, "facts", "facts_policy_version_chk"):
        con.execute(
            "ALTER TABLE facts ADD CONSTRAINT facts_policy_version_chk "
            "CHECK (policy_version >= 0) NOT VALID")
    con.execute("ALTER TABLE facts VALIDATE CONSTRAINT facts_policy_version_chk")
    con.execute(
        "CREATE TABLE IF NOT EXISTS platform_policy("
        "id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,"
        "scope_kind TEXT NOT NULL CHECK(scope_kind IN ('tenant','team','profile')),"
        "scope_id TEXT NOT NULL,"
        "version INTEGER NOT NULL CHECK(version > 0),"
        "policy TEXT NOT NULL,"
        "created_at TIMESTAMPTZ NOT NULL,"
        "updated_by TEXT NOT NULL DEFAULT '',"
        "UNIQUE(scope_kind, scope_id, version))")
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_platform_policy_scope "
        "ON platform_policy(scope_kind, scope_id, version DESC)")
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_facts_category ON facts(category) "
        "WHERE category <> ''")


def _pg_migrate_schema_v8(con: PgConnection) -> None:
    """P1 поиска: явная оценка полезности факта.

    Только аддитивные колонки ``useful_count``/``wrong_count`` (0) и CHECK
    ``>= 0``. Старые записи получают нейтральные нули, множитель 1.0;
    ``IF NOT EXISTS`` делает шаг идемпотентным и на свежей базе.
    """
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
                "useful_count INTEGER NOT NULL DEFAULT 0")
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS "
                "wrong_count INTEGER NOT NULL DEFAULT 0")
    for name in ("facts_useful_count_chk", "facts_wrong_count_chk"):
        column = "useful_count" if "useful" in name else "wrong_count"
        if not _pg_constraint_exists(con, "facts", name):
            con.execute(
                f"ALTER TABLE facts ADD CONSTRAINT {name} "
                f"CHECK ({column} >= 0) NOT VALID")
        con.execute(f"ALTER TABLE facts VALIDATE CONSTRAINT {name}")


_PG_MIGRATIONS = (
    (1, _pg_migrate_schema_v1),
    (2, _pg_migrate_schema_v2),
    (3, _pg_migrate_schema_v3),
    (4, _pg_migrate_schema_v4),
    (5, _pg_migrate_schema_v5),
    (6, _pg_migrate_schema_v6),
    (7, _pg_migrate_schema_v7),
    (8, _pg_migrate_schema_v8),
)


def _pg_apply_schema_migrations(con: PgConnection) -> None:
    row = con.execute(
        "SELECT value FROM meta WHERE key = 'pg_schema_version'").fetchone()
    try:
        current = int(row["value"]) if row and row["value"] is not None else 0
    except (TypeError, ValueError):
        current = 0
    for version, migrate in _PG_MIGRATIONS:
        if version <= current:
            continue
        migrate(con)
        con.execute(
            "INSERT INTO meta(key, value) VALUES('pg_schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(version),))
        LOG.info("миграция схемы PostgreSQL: версия %s применена", version)


def _pg_migrate_facts_archive(con: PgConnection, with_indexes: bool = True) -> None:
    """Довести facts до схемы обратимого архива (идемпотентно).

    ``CREATE TABLE IF NOT EXISTS`` старую таблицу не меняет, поэтому колонку
    ``archived_at`` добавляем ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS``.
    Старый полный ``ux_facts`` (без ``archived_at`` в определении) не даёт
    вставить новую активную запись рядом с архивной, а ``CREATE UNIQUE INDEX
    IF NOT EXISTS`` его не пересоберёт — поэтому явно сносим и создаём
    частичный индекс в ``_PG_INDEXES``. Работает в схеме тенанта:
    search_path уже указывает на неё.
    """
    con.execute("ALTER TABLE facts ADD COLUMN IF NOT EXISTS archived_at TEXT NOT NULL DEFAULT ''")
    if not with_indexes:
        return
    try:
        row = con.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = 'ux_facts'").fetchone()
    except Exception as exc:
        LOG.warning("не удалось проверить ux_facts (%s: %s)",
                    type(exc).__name__, exc)
        return
    if row is not None and "archived_at" not in str(row["indexdef"] or "").lower():
        con.execute("DROP INDEX IF EXISTS ux_facts")


def init_pg(con: PgConnection, dim: int = 1024, with_indexes: bool = True,
            schema: str | None = None) -> None:
    """Create extensions, tables, indexes and search-sync triggers (idempotent).

    ``schema`` задан для тенанта: таблицы создаются с квалификатором схемы,
    иначе ``CREATE TABLE IF NOT EXISTS`` при search_path ``tenant_x, public``
    увидел бы одноимённые таблицы в public и молча пропустил создание.
    Функция триггера создаётся при search_path только тенантной схемы, чтобы
    ``CREATE OR REPLACE`` не заменил функцию default/public.
    """
    con.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # unaccent нужен для паритета с FTS5 unicode61 (латинские диакритики);
    # EXTENSION database-wide, поэтому в схемах тенантов создаётся один раз.
    con.execute("CREATE EXTENSION IF NOT EXISTS unaccent")
    tables = _PG_TABLES.replace("{dim}", str(int(dim)))
    hnsw = _pg_hnsw_settings()
    indexes_sql = (
        _PG_INDEXES
        .replace("{hnsw_ops}", _pg_hnsw_opclass(str(hnsw["metric"])))
        .replace("{hnsw_m}", str(int(hnsw["m"])))
        .replace("{hnsw_efc}", str(int(hnsw["ef_construction"])))
    )
    if schema:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,62}", schema):
            raise ValueError("invalid PostgreSQL schema name")
        quoted = '"' + schema + '"'
        con.execute(f"SET search_path TO {quoted}, public")
        con.executescript(_PG_NORMALIZE_FN)
        tables = re.sub(
            r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)",
            lambda m: f"CREATE TABLE IF NOT EXISTS {quoted}.{m.group(1)}",
            tables,
        )
        con.executescript(tables)
        _pg_migrate_facts_archive(con, with_indexes)
        _pg_apply_schema_migrations(con)
        if with_indexes:
            # Индексы создаются в схеме таблицы; opclass vector_l2_ops ищется
            # в public, который остаётся в search_path.
            con.executescript(indexes_sql)
            _pg_ensure_hnsw_index(con)
            # Триггерная функция — строго в схеме тенанта.
            con.execute(f"SET search_path TO {quoted}")
            con.executescript(_PG_SEARCH_FN)
            con.execute(f"SET search_path TO {quoted}, public")
    else:
        con.executescript(_PG_NORMALIZE_FN)
        con.executescript(tables)
        _pg_migrate_facts_archive(con, with_indexes)
        _pg_apply_schema_migrations(con)
        if with_indexes:
            con.executescript(indexes_sql)
            _pg_ensure_hnsw_index(con)
            con.executescript(_PG_SEARCH_FN)
    if with_indexes:
        # Старые базы уже имеют fact_search без doc_len и с сырым simple-
        # tsvector. ALTER идемпотентен; версия в meta ниже запускает ровно
        # одну пересборку под новую нормализацию (и для tenant-схем тоже).
        con.execute("ALTER TABLE fact_search ADD COLUMN IF NOT EXISTS doc_len INTEGER NOT NULL DEFAULT 0")
        _ensure_pg_search_norm(con)


def _ensure_pg_search_norm(con: PgConnection) -> None:
    """Один раз пересобрать лексический индекс под текущий токенизатор."""
    try:
        row = con.execute(
            "SELECT value FROM meta WHERE key='pg_search_schema'").fetchone()
    except Exception:
        row = None
    if row and str(row["value"]) == PG_SEARCH_SCHEMA_VERSION:
        return
    rebuild_pg_search(con)


def rebuild_pg_search(con: PgConnection) -> None:
    """Rebuild tsvector rows from facts (used by migration / repair)."""
    con.execute("TRUNCATE fact_search")
    con.execute(
        "INSERT INTO fact_search(fact_id, document, doc_len) "
        "SELECT id, to_tsvector('simple', nt || ' anamnesisfieldboundary ' || np || "
        "' anamnesisfieldboundary ' || ng), "
        "CASE WHEN plain = '' THEN 0 "
        "ELSE length(plain) - length(replace(plain, ' ', '')) + 1 END "
        "FROM (SELECT id, nt, np, ng, btrim(nt || ' ' || np || ' ' || ng) AS plain "
        "FROM (SELECT id, anamnesis_search_normalize(coalesce(text,'')) AS nt, "
        "anamnesis_search_normalize(coalesce(topic,'')) AS np, "
        "anamnesis_search_normalize(coalesce(tags,'')) AS ng FROM facts) p) s"
    )
    con.execute(
        "INSERT INTO meta(key, value) VALUES('pg_search_schema', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (PG_SEARCH_SCHEMA_VERSION,),
    )
