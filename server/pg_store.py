#!/usr/bin/env python3
"""PostgreSQL/pgvector storage helpers for contextd.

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

import re

PG_TEXT_CONFIG = "simple"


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
    """sqlite3.Connection-shaped facade over psycopg.Connection."""

    def __init__(self, dsn: str):
        import psycopg  # imported lazily: sqlite deployments need no psycopg
        from psycopg.rows import dict_row

        self._conn = psycopg.connect(dsn, row_factory=dict_row)
        self.db_key = "pg:" + dsn.split("@")[-1] if "@" in dsn else "pg:" + dsn

    @staticmethod
    def _translate(sql: str) -> str:
        # The application uses sqlite-style qmark placeholders.  None of its
        # SQL string literals contain a question mark; converting is safe and
        # keeps every existing query readable in one dialect.
        # psycopg parses ``%`` even in a query without parameters.  Literal
        # percent signs (LIKE 'prefix%', modulo) must therefore be doubled;
        # generated ``%s`` placeholders and already-doubled ``%%`` stay intact.
        translated = sql.replace("?", "%s")
        return re.sub(r"%(?![sbt%])", "%%", translated)

    def execute(self, sql: str, params=()):
        cur = self._conn.cursor()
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
                rows = [PgRow(r) for r in cur.fetchall()] if desc is not None else []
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
                    pass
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
                pass
        return PgResult(rows, rc if rc is not None else -1)

    def executemany(self, sql: str, seq):
        cur = self._conn.cursor()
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
                    pass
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
                pass
        return PgResult([], rc if rc is not None else -1)

    def _full_rollback(self):
        if not self._conn.closed:
            try:
                self._conn.rollback()
            except Exception:
                pass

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
                    pass
        finally:
            try:
                rb.close()
            except Exception:
                pass

    def executescript(self, script: str):
        cur = self._conn.cursor()
        try:
            cur.execute(script)
        finally:
            cur.close()

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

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


def pg_tsquery(terms, prefix: bool = False) -> str:
    """Build a safe OR tsquery, letting PostgreSQL tokenize each term itself.

    Do NOT split ``gosuslugi.ru`` or ``steps.append`` in Python: the simple
    parser keeps dotted host/identifier tokens as one lexeme, and splitting
    them changes a hit into a misses phrase.  Quoting the whole term and
    letting ``to_tsquery`` parse it reproduces exactly the document lexemes
    (underscored identifiers still split into the same adjacent phrase).
    """
    parts = []
    for term in terms:
        raw = str(term).strip()
        if not raw:
            continue
        piece = "'" + raw.replace("'", "''") + "'"
        if prefix:
            piece += ":*"
        parts.append(piece)
    return " | ".join(parts)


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
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  hits INTEGER NOT NULL DEFAULT 0,
  valid_from TEXT NOT NULL DEFAULT '',
  invalid_at TEXT,
  superseded_by BIGINT,
  expires_at TEXT,
  review_after TEXT,
  verified_at TEXT NOT NULL DEFAULT '',
  duplicate_count INTEGER NOT NULL DEFAULT 0,
  revision_count INTEGER NOT NULL DEFAULT 0,
  ent_at TEXT,
  source_path TEXT NOT NULL DEFAULT '',
  source_line INTEGER NOT NULL DEFAULT 0,
  episode_id TEXT NOT NULL DEFAULT '',
  source_hash TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS fact_keys(
  fact_id BIGINT PRIMARY KEY,
  nkey TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS fact_entity(
  fact_id BIGINT NOT NULL,
  entity TEXT NOT NULL,
  etype TEXT NOT NULL DEFAULT '',
  weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
  PRIMARY KEY(fact_id, entity)
);
CREATE TABLE IF NOT EXISTS fact_hash(
  sha TEXT PRIMARY KEY,
  fact_id BIGINT NOT NULL,
  kind TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_version(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  path TEXT NOT NULL,
  hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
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
  created_at TEXT NOT NULL,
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
  created_at TEXT NOT NULL,
  invalid_at TEXT
);
CREATE TABLE IF NOT EXISTS graph_node(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'concept',
  name TEXT NOT NULL DEFAULT '',
  fact_id BIGINT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_edge(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  src_id BIGINT NOT NULL,
  dst_id BIGINT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'related',
  fact_id BIGINT NOT NULL DEFAULT 0,
  confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
  evidence TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  invalid_at TEXT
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
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS llm_job(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'consolidate',
  fact_id BIGINT NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'new',
  tries INTEGER NOT NULL DEFAULT 0,
  err TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  next_try_at TEXT,
  result TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS maintenance_log(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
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
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS platform_tenant(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_token(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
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
CREATE TABLE IF NOT EXISTS code_repo(
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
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
  indexed_at TEXT NOT NULL,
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
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS fact_search(
  fact_id BIGINT PRIMARY KEY,
  document tsvector NOT NULL
);
CREATE TABLE IF NOT EXISTS fact_vec(
  fact_id BIGINT PRIMARY KEY,
  embedding vector({dim}) NOT NULL
);
"""

_PG_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS ux_facts
  ON facts(topic, kind, (md5(text)), source_path);
CREATE INDEX IF NOT EXISTS ix_facts_topic ON facts(topic);
CREATE INDEX IF NOT EXISTS ix_facts_priority ON facts(priority DESC);
CREATE INDEX IF NOT EXISTS ix_facts_valid ON facts(invalid_at);
CREATE INDEX IF NOT EXISTS ix_facts_expires ON facts(expires_at);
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
CREATE INDEX IF NOT EXISTS ix_iq_state ON ingest_queue(state, prio DESC, id);
CREATE INDEX IF NOT EXISTS ix_fact_search_document ON fact_search USING GIN(document);
CREATE INDEX IF NOT EXISTS ix_fact_vec_embedding ON fact_vec USING hnsw (embedding vector_l2_ops);
"""

_PG_SEARCH_FN = """
CREATE OR REPLACE FUNCTION contextd_search_sync() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    DELETE FROM fact_search WHERE fact_id = OLD.id;
    RETURN OLD;
  END IF;
  INSERT INTO fact_search(fact_id, document)
  VALUES (NEW.id, to_tsvector('simple',
      coalesce(NEW.text, '') || ' ' || coalesce(NEW.topic, '') || ' ' || coalesce(NEW.tags, '')))
  ON CONFLICT (fact_id) DO UPDATE SET document = excluded.document;
  RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS facts_search_ai ON facts;
CREATE TRIGGER facts_search_ai AFTER INSERT ON facts
  FOR EACH ROW EXECUTE FUNCTION contextd_search_sync();
DROP TRIGGER IF EXISTS facts_search_au ON facts;
CREATE TRIGGER facts_search_au AFTER UPDATE OF text, topic, tags ON facts
  FOR EACH ROW EXECUTE FUNCTION contextd_search_sync();
DROP TRIGGER IF EXISTS facts_search_ad ON facts;
CREATE TRIGGER facts_search_ad AFTER DELETE ON facts
  FOR EACH ROW EXECUTE FUNCTION contextd_search_sync();
"""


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
    tables = _PG_TABLES.replace("{dim}", str(int(dim)))
    if schema:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,62}", schema):
            raise ValueError("invalid PostgreSQL schema name")
        quoted = '"' + schema + '"'
        con.execute(f"SET search_path TO {quoted}, public")
        tables = re.sub(
            r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)",
            lambda m: f"CREATE TABLE IF NOT EXISTS {quoted}.{m.group(1)}",
            tables,
        )
        con.executescript(tables)
        if with_indexes:
            # Индексы создаются в схеме таблицы; opclass vector_l2_ops ищется
            # в public, который остаётся в search_path.
            con.executescript(_PG_INDEXES)
            # Триггерная функция — строго в схеме тенанта.
            con.execute(f"SET search_path TO {quoted}")
            con.executescript(_PG_SEARCH_FN)
            con.execute(f"SET search_path TO {quoted}, public")
    else:
        con.executescript(tables)
        if with_indexes:
            con.executescript(_PG_INDEXES)
            con.executescript(_PG_SEARCH_FN)


def rebuild_pg_search(con: PgConnection) -> None:
    """Rebuild tsvector rows from facts (used by migration / repair)."""
    con.execute("TRUNCATE fact_search")
    con.execute(
        "INSERT INTO fact_search(fact_id, document) "
        "SELECT id, to_tsvector('simple', coalesce(text,'') || ' ' || coalesce(topic,'') || ' ' || coalesce(tags,'')) "
        "FROM facts"
    )
