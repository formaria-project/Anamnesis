#!/usr/bin/env python3
"""Copy an existing anamnesis SQLite database into PostgreSQL + pgvector.

The target database must be empty unless --reset is passed.  The script keeps
numeric ids, copies every table (including history, links, queue and vectors),
then rebuilds the search index, creates indexes/triggers and checks row counts.

Usage (from the repository root):
  ANAMNESIS_PG_DSN=postgresql://anamnesis:pass@127.0.0.1:5432/anamnesis \
      .venv/bin/python scripts/migrate_sqlite_to_pg.py \
      --sqlite /srv/anamnesis/context.db

For a live SQLite database make a consistent snapshot first (sqlite3 .backup
or the built-in backup API), then point --sqlite at the snapshot.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from pg_store import PgConnection, init_pg, rebuild_pg_search, pg_vec_literal  # noqa: E402

# Order matters for readability only: there are no foreign keys (same as SQLite).
COPY_TABLES = [
    "fact_keys", "fact_hash", "fact_entity", "meta", "source_version",
    "version_chunk", "consolidation_log", "fact_link", "maintenance_log",
    "ingest_queue",
]
ID_TABLES = ["facts", "source_version", "consolidation_log", "fact_link",
             "maintenance_log", "ingest_queue"]
ALL_TABLES = ["facts", "fact_vec", "fact_search"] + COPY_TABLES


def qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def pg_safe(row):
    """PostgreSQL text cannot contain NUL; replace stray NULs with spaces."""
    return tuple(v.replace("\x00", " ") if isinstance(v, str) else v for v in row)


def table_columns(sq: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in sq.execute(f"PRAGMA table_info({qi(table)})")]


def copy_query(pg: PgConnection, table: str, columns: list[str], query: str,
               params=(), transform=None) -> int:
    """COPY ... FROM STDIN from an iterable of sqlite rows; returns row count."""
    sql = f"COPY {qi(table)} ({','.join(qi(c) for c in columns)}) FROM STDIN"
    raw = pg._conn
    cur = raw.cursor()
    n = 0
    try:
        with cur.copy(sql) as cp:
            for row in query:
                cp.write_row(transform(row) if transform else tuple(row))
                n += 1
        cur.close()
    except Exception:
        cur.close()
        raise
    return n


def sqlite_connect(path: str) -> sqlite3.Connection:
    sq = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        import sqlite_vec
        sq.enable_load_extension(True)
        try:
            sqlite_vec.load(sq)
        finally:
            sq.enable_load_extension(False)
    except Exception as exc:  # vectors cannot be read without the extension
        print(f"WARN: sqlite-vec not loaded ({exc}); fact_vec will be skipped", file=sys.stderr)
    return sq


def reset_target(pg: PgConnection) -> None:
    pg.execute(
        "DROP TABLE IF EXISTS fact_vec, fact_search, fact_link, consolidation_log, "
        "maintenance_log, ingest_queue, version_chunk, source_version, fact_entity, "
        "fact_hash, fact_keys, meta, facts CASCADE"
    )
    pg.commit()


def reset_sequences(pg: PgConnection) -> None:
    for table in ID_TABLES:
        row = pg.execute(f"SELECT COALESCE(MAX(id), 0) m FROM {qi(table)}").fetchone()
        m = int(row["m"] or 0)
        pg.execute(
            "SELECT setval(pg_get_serial_sequence(?, 'id'), ?, ?)",
            (table, max(1, m), m > 0),
        )


def verify(pg: PgConnection, sq: sqlite3.Connection) -> dict:
    checks = {}
    for table in ALL_TABLES:
        n_pg = int(pg.execute(f"SELECT count(*) c FROM {qi(table)}").fetchone()["c"])
        if table == "fact_search":
            n_sq = int(sq.execute("SELECT count(*) c FROM facts").fetchone()[0])
        else:
            n_sq = int(sq.execute(f"SELECT count(*) c FROM {qi(table)}").fetchone()[0])
        checks[table] = {"sqlite": n_sq, "postgres": n_pg, "ok": n_sq == n_pg}
    facts = pg.execute(
        "SELECT count(*) c, COALESCE(sum(id),0) ids, COALESCE(sum(length(text)),0) chars, "
        "COALESCE(sum(length(tags)),0) tags, COALESCE(sum(pinned),0) pinned, "
        "COALESCE(sum(priority),0) prio, COALESCE(sum(hits),0) hits FROM facts"
    ).fetchone()
    sq_facts = sq.execute(
        "SELECT count(*), COALESCE(sum(id),0), "
        "COALESCE(sum(length(replace(text, char(0), ' '))),0), "
        "COALESCE(sum(length(tags)),0), COALESCE(sum(pinned),0), "
        "COALESCE(sum(priority),0), COALESCE(sum(hits),0) FROM facts"
    ).fetchone()
    pv = [int(facts[k] or 0) for k in ("c", "ids", "chars", "tags", "pinned", "prio", "hits")]
    sv = [int(x or 0) for x in sq_facts]
    # sqlite length(text) stops at the first NUL byte (16 legacy tool-output
    # rows contain those); PostgreSQL receives NULs replaced by spaces, so
    # compare character counts using the same sanitised form from Python.
    sv[2] = sum(len((t or "").replace("\x00", " "))
                for (t,) in sq.execute("SELECT text FROM facts"))
    checks["facts_totals"] = {"sqlite": sv, "postgres": pv, "ok": pv == sv}
    vec = pg.execute("SELECT count(*) c FROM fact_vec").fetchone()
    sqv = sq.execute("SELECT count(*) FROM fact_vec").fetchone()[0]
    checks["vectors"] = {"sqlite": sqv, "postgres": int(vec["c"]), "ok": sqv == int(vec["c"])}
    return checks


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sqlite", default=os.environ.get("ANAMNESIS_DB", "/srv/anamnesis/context.db"))
    ap.add_argument("--dsn", default=os.environ.get("ANAMNESIS_PG_DSN", ""))
    ap.add_argument("--dim", type=int, default=int(os.environ.get("ANAMNESIS_EMBED_DIM", "1024")))
    ap.add_argument("--reset", action="store_true", help="drop target anamnesis tables before import")
    ap.add_argument("--skip-vectors", action="store_true")
    args = ap.parse_args()
    if not args.dsn:
        ap.error("--dsn or ANAMNESIS_PG_DSN is required")
    if not Path(args.sqlite).exists():
        ap.error(f"SQLite database not found: {args.sqlite}")

    started = time.time()
    sq = sqlite_connect(args.sqlite)
    pg = PgConnection(args.dsn)
    try:
        if args.reset:
            reset_target(pg)
        init_pg(pg, args.dim, with_indexes=False)
        pg.commit()
        existing = pg.execute("SELECT count(*) c FROM facts").fetchone()["c"]
        if existing:
            raise SystemExit(f"target already has {existing} facts; use an empty database or --reset")

        # facts: copy columns dynamically so schema additions cannot silently be missed.
        cols = table_columns(sq, "facts")
        facts_query = f"SELECT {','.join(qi(c) for c in cols)} FROM facts ORDER BY id"
        nuls = sq.execute("SELECT count(*) FROM facts WHERE instr(text, char(0)) > 0").fetchone()[0]
        if nuls:
            print(f"facts: {nuls} rows contain NUL bytes; replacing NUL with space for PostgreSQL")
        n = copy_query(pg, "facts", cols, sq.execute(facts_query), transform=pg_safe)
        print(f"facts: {n} rows copied")
        for table in COPY_TABLES:
            cols = table_columns(sq, table)
            q = f"SELECT {','.join(qi(c) for c in cols)} FROM {qi(table)}"
            n = copy_query(pg, table, cols, sq.execute(q), transform=pg_safe)
            print(f"{table}: {n} rows copied")

        n_vec = 0
        if not args.skip_vectors:
            def vec_rows():
                cur = sq.execute("SELECT fact_id, embedding FROM fact_vec ORDER BY fact_id")
                for fid, blob in cur:
                    if isinstance(blob, (bytes, bytearray, memoryview)):
                        vec = struct.unpack(f"{args.dim}f", bytes(blob))
                    else:  # some sqlite-vec builds return already decoded values
                        vec = blob
                    yield (int(fid), pg_vec_literal(vec))
            n_vec = copy_query(pg, "fact_vec", ["fact_id", "embedding"], vec_rows())
            print(f"fact_vec: {n_vec} rows copied")

        rebuild_pg_search(pg)
        pg.commit()
        # Indexes (GIN/HNSW) and triggers are created after the bulk copy.
        pg.execute("SET maintenance_work_mem = '256MB'")
        init_pg(pg, args.dim, with_indexes=True)
        reset_sequences(pg)
        pg.commit()

        checks = verify(pg, sq)
        bad = [name for name, c in checks.items() if not c["ok"]]
        print(json.dumps({"ok": not bad, "seconds": round(time.time() - started, 1),
                          "checks": checks, "bad": bad}, ensure_ascii=False, indent=2))
        return 0 if not bad else 1
    finally:
        pg.close()
        sq.close()


if __name__ == "__main__":
    raise SystemExit(main())
