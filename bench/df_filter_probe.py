"""Эксперимент: отбросить частые термы из OR-запроса и посмотреть на попадания.

Механика сервера: `_fts_match` строит OR по всем словам запроса с префиксом.
Слово, которое встречается в 15 % базы («что») или 26 % («про»), тянет в пул
документы, где оно есть, а нужного термина нет. Проверяем гипотезу: фильтр по
df вернёт в топ те документы, где совпал редкий терм.

Запуск: ./.venv/Scripts/python.exe bench/df_filter_probe.py <db> <gold.json>
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys

WORD = re.compile(r"[\w\.]+", re.UNICODE)
DB, GOLD = sys.argv[1], sys.argv[2]

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
TOTAL = con.execute("select count(*) from facts_fts").fetchone()[0]
DF_CACHE: dict[str, int] = {}


def df(term: str) -> int:
    if term not in DF_CACHE:
        try:
            DF_CACHE[term] = con.execute(
                "select count(*) from facts_fts where facts_fts match ?", (f'"{term}"*',)
            ).fetchone()[0]
        except sqlite3.Error:
            DF_CACHE[term] = TOTAL
    return DF_CACHE[term]


def terms_of(q: str) -> list[str]:
    out = []
    for t in WORD.findall(q)[:12]:
        out.append(t)
        if len(t) >= 6:
            out.append(t[:-2])
        elif len(t) == 5:
            out.append(t[:-1])
    return out


def match_expr(ts: list[str]) -> str:
    return " OR ".join(f'"{t.replace(chr(34), chr(34) * 2)}"*' for t in ts)


def top_texts(q: str, max_df_share: float | None, k: int = 5, pool: int = 60):
    ts = terms_of(q)
    if max_df_share is not None:
        kept = [t for t in ts if df(t) <= max_df_share * TOTAL]
        ts = kept or ts
    expr = match_expr(ts)
    try:
        rows = con.execute(
            "SELECT f.text, f.topic FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid "
            "WHERE facts_fts MATCH ? AND f.invalid_at IS NULL "
            "ORDER BY bm25(facts_fts) LIMIT ?",
            (expr, pool),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [(t or "") + " " + (tp or "") for t, tp in rows[:k]]


def run(gold, max_df_share):
    hits, ranks = 0, []
    for case in gold:
        texts = top_texts(case["q"], max_df_share)
        pos = 0
        for i, hay in enumerate(texts, 1):
            if case["needle"].lower() in hay.lower():
                pos = i
                break
        if pos:
            hits += 1
            ranks.append(pos)
    mrr = sum(1 / r for r in ranks) / len(gold) if gold else 0
    return hits, round(mrr, 3)


gold = json.load(open(GOLD, encoding="utf-8"))
print(f"база {DB}, {TOTAL} записей, {len(gold)} кейсов")
for share in (None, 0.10, 0.05, 0.02, 0.01):
    h, m = run(gold, share)
    label = "как есть" if share is None else f"df ≤ {share:.0%}"
    print(f"{label:12} hits@5 {h}/{len(gold)}  MRR {m}")

# сколько термов отбрасывается
import statistics
drop = []
for case in gold:
    ts = terms_of(case["q"])
    drop.append(sum(1 for t in ts if df(t) > 0.02 * TOTAL))
print("в среднем отбрасывается термов при df ≤ 2%:", round(statistics.mean(drop), 1))
