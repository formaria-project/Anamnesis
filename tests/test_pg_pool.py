"""Пул соединений PostgreSQL: возврат, откат и сброс search_path."""
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("ANAMNESIS_TEST_PG_DSN"),
    reason="ANAMNESIS_TEST_PG_DSN not set (PostgreSQL integration tests)",
)
if os.environ.get("ANAMNESIS_BACKEND") != "postgres":
    pytest.skip("run with ANAMNESIS_BACKEND=postgres", allow_module_level=True)

import anamnesis  # noqa: E402
from pg_store import PgConnection, get_pg_pool  # noqa: E402


def test_pool_returns_clean_connection_and_close_is_idempotent():
    dsn = anamnesis.PG_DSN
    pool = get_pg_pool(dsn)
    assert get_pg_pool(dsn) is pool
    first = PgConnection(dsn, pooled=True)
    try:
        assert first.execute("SELECT 1 AS x").fetchone()["x"] == 1
    finally:
        first.close()
    # Соединение возвращено в пул в состоянии IDLE, а не с открытой
    # транзакцией (putconn не должен сам писать warning об откате).
    assert first._conn.info.transaction_status == 0
    assert pool.get_stats().get("pool_available", 0) >= 1
    first.close()  # повторный close не должен бросать
    with pytest.raises(RuntimeError):
        first.execute("SELECT 1")
    second = PgConnection(dsn, pooled=True)
    try:
        assert second.execute("SELECT 2 AS x").fetchone()["x"] == 2
    finally:
        second.close()


def test_uncommitted_transaction_is_rolled_back_on_return():
    dsn = anamnesis.PG_DSN
    table = "p0_pool_tx_c9f1"
    setup = PgConnection(dsn, pooled=True)
    try:
        setup.execute(f"DROP TABLE IF EXISTS {table}")
        setup.execute(f"CREATE TABLE {table}(x integer)")
        setup.commit()
    finally:
        setup.close()
    con = PgConnection(dsn, pooled=True)
    try:
        con.execute(f"INSERT INTO {table}(x) VALUES (1)")
        # Не коммитим и возвращаем в пул — транзакция должна откатиться.
    finally:
        con.close()
    check = PgConnection(dsn, pooled=True)
    try:
        assert check.execute(
            f"SELECT count(*) AS c FROM {table}").fetchone()["c"] == 0
        check.execute(f"DROP TABLE {table}")
        check.commit()
    finally:
        check.close()


def test_open_connection_resets_foreign_search_path():
    dsn = anamnesis.PG_DSN
    con = PgConnection(dsn, pooled=True)
    try:
        con.execute("SET search_path TO pg_catalog")
        con.commit()
    finally:
        con.close()
    fresh = anamnesis._open_pg("default")
    try:
        # Если search_path остался чужим, facts не найдётся.
        assert fresh.execute("SELECT count(*) AS c FROM facts").fetchone()["c"] >= 0
    finally:
        fresh.close()
