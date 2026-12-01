"""Считает «покрытие» запроса топ-документом fts — насколько лексика канала уверена.

Для каждого кейса: топ-1 (и топ-5) по bm25, доля idf-веса термов запроса,
которая реально присутствует в тексте. Высокое покрытие = лексика знает ответ,
можно доверять fts. Низкое = слова вопроса и ответа разошлись, нужен вектор.

Запуск: python bench/coverage_probe.py <db> <gold.json> <out.json>
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import sys

WORD = re.compile(r"[\w\.]+", re.UNICODE)
DB, GOLD, OUT = sys.argv[1], sys.argv[2], sys.argv[3]

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
N = con.execute("select count(*) from facts_fts").fetchone()[0]
con.execute("create virtual table temp.voc using fts5vocab(main, 'facts_fts', 'row')")
VOC = {r[0]: r[1] for r in con.execute("select term, doc from temp.voc")}


def idf(t: str) -> float:
    d = VOC.get(t)
    if d is None:
        # префиксный терм («сопл» для «сопла») — берём максимум по совпадающим
        cands = [v for k, v in VOC.items() if k.startswith(t) and len(t) >= 3]
        d = min(cands) if cands else N
    return math.log(1 + N / max(1, d))


def stems(t: str) -> list[str]:
    return [t] if len(t) <= 4 else [t, t[: len(t) - 2]]


def expr(q: str) -> str:
    ts = []
    for t in WORD.findall(q)[:12]:
        ts.append(t)
        if len(t) >= 6:
            ts.append(t[:-2])
        elif len(t) == 5:
            ts.append(t[:-1])
    return " OR ".join(f'"{t}"*' for t in ts)


def tokenize(s: str) -> list[str]:
    return [w.lower() for w in WORD.findall(s or "")]


def coverage(q: str, doc_tokens: set[str]) -> float:
    total = 0.0
    hit = 0.0
    for t in WORD.findall(q)[:12]:
        w = idf(t.lower())
        total += w
        if any(dt.startswith(s.lower()) for s in stems(t.lower()) for dt in doc_tokens if len(s) >= 3):
            hit += w
    return hit / total if total else 0.0


gold = json.load(open(GOLD, encoding="utf-8"))
out = []
for case in gold:
    rows = con.execute(
        "SELECT f.id, f.text, f.topic FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid "
        "WHERE facts_fts MATCH ? AND f.invalid_at IS NULL ORDER BY bm25(facts_fts) LIMIT 5",
        (expr(case["q"]),),
    ).fetchall()
    if not rows:
        out.append({"q": case["q"], "needle": case["needle"], "cov1": 0.0, "cov5": 0.0, "rank": 0})
        continue
    covs = [coverage(case["q"], set(tokenize((t or "") + " " + (tp or "")))) for _i, t, tp in rows]
    rank = next((i for i, (_i, t, tp) in enumerate(rows, 1) if case["needle"].lower() in ((t or "") + " " + (tp or "")).lower()), 0)
    out.append({"q": case["q"], "needle": case["needle"], "cov1": round(covs[0], 3),
                "cov5": round(max(covs), 3), "rank": rank})
json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
hi = [c["cov1"] for c in out if c["rank"]]
lo = [c["cov1"] for c in out if not c["rank"]]
import statistics
med_hi = f"{statistics.median(hi):.2f}" if hi else "—"
med_lo = f"{statistics.median(lo):.2f}" if lo else "—"
print(f"{len(out)} кейсов; покрытие топ-1: найдено медиана {med_hi}, промах {med_lo}")
for th in (0.4, 0.5, 0.6, 0.7, 0.8):
    keep = sum(1 for c in out if c["cov1"] >= th)
    print(f"  ≥{th}: канал «уверен» в {keep}/{len(out)}")
