#!/usr/bin/env python3
"""Проверка инвариантов базы теми же формулами, что в /health.

Зачем отдельный скрипт: цифры «сирот векторов» в отчётах расходились, потому что
считались разными запросами (51 383 против 50 131). Здесь формула одна и та же,
что в сервере (`_vec_stats`), плюс сверка с живым `/health` по HTTP.

Запуск:
    python bench/integrity.py --db /path/to/context.db
    python bench/integrity.py --db ... --url http://192.168.88.161:8090 --token ...

Выход 0 — все инварианты сходятся, 1 — есть расхождение.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.request

DIM_DEFAULT = 1024


def sqlite_checks(db: str) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        facts = con.execute("SELECT count(*) FROM facts").fetchone()[0]
        keys = con.execute("SELECT count(*) FROM fact_keys").fetchone()[0]
        fts = con.execute("SELECT count(*) FROM facts_fts").fetchone()[0]
        # vec0 — виртуальная таблица расширения sqlite-vec: без него запрос
        # падает «no such module», и это не поломка базы, а отсутствие модуля.
        try:
            import sqlite_vec

            con.enable_load_extension(True)
            try:
                sqlite_vec.load(con)
            finally:
                con.enable_load_extension(False)
        except Exception:
            pass
        try:
            vec = con.execute("SELECT count(*) FROM fact_vec").fetchone()[0]
            orphans = con.execute(
                "SELECT count(*) FROM fact_vec WHERE fact_id NOT IN (SELECT id FROM facts)"
            ).fetchone()[0]
        except sqlite3.Error as exc:
            print(f"  (векторы недоступны: {exc} — запускать venv-питоном с sqlite-vec)")
            vec = orphans = None
        expired = con.execute(
            "SELECT count(*) FROM facts WHERE expires_at IS NOT NULL AND expires_at<>'' "
            "AND expires_at <= datetime('now')").fetchone()[0]
    finally:
        con.close()
    return {"facts": facts, "keys": keys, "fts": fts, "vec": vec,
            "vec_orphans": orphans, "expired": expired}


def health_checks(url: str, token: str) -> dict:
    req = urllib.request.Request(url.rstrip("/") + "/health",
                                 headers={"X-Context-Token": token})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def main() -> int:
    ap = argparse.ArgumentParser(description="инварианты базы: факты, ключи, FTS, векторы")
    ap.add_argument("--db", default=os.environ.get("CONTEXTD_DB", "/srv/contextd/context.db"))
    ap.add_argument("--url", default="", help="живой сервис для сверки с /health")
    ap.add_argument("--token", default="", help="токен (или CTXD_TOKEN из окружения)")
    args = ap.parse_args()

    local = sqlite_checks(args.db)
    print("база:", args.db)
    for key in ("facts", "keys", "fts", "vec", "vec_orphans", "expired"):
        print(f"  {key:12s} {local[key]}")

    problems = []
    if local["keys"] != local["facts"]:
        problems.append(f"keys {local['keys']} != facts {local['facts']}")
    if local["fts"] != local["facts"]:
        problems.append(f"fts {local['fts']} != facts {local['facts']}")
    if local["vec_orphans"]:
        problems.append(f"сирот векторов {local['vec_orphans']} — чистить (перезапись вектора)")

    if args.url:
        health = health_checks(args.url, args.token or os.environ.get("CTXD_TOKEN", ""))
        print("живой сервис:", args.url)
        print(f"  facts {health.get('facts')} | vec_rows {health.get('vec_rows')} | "
              f"vec_orphans {health.get('vec_orphans')}")
        if health.get("facts") != local["facts"]:
            problems.append(f"/health facts {health.get('facts')} != база {local['facts']}")
        if local["vec"] is None:
            print("  (сверка векторов пропущена: в этой базе нет доступа к sqlite-vec)")
        else:
            if health.get("vec_rows") != local["vec"]:
                problems.append(f"/health vec_rows {health.get('vec_rows')} != база {local['vec']}")
            if health.get("vec_orphans") != local["vec_orphans"]:
                problems.append(f"/health vec_orphans {health.get('vec_orphans')} != "
                                f"база {local['vec_orphans']}")

    if problems:
        print("РАСХОЖДЕНИЯ:")
        for problem in problems:
            print("  ✗", problem)
        return 1
    print("инварианты сходятся ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
