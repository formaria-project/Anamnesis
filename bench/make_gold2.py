#!/usr/bin/env python3
"""Сборка честного gold-набора: вопрос называет термин, который есть в игле.

Зачем новый набор. Старый gold-200 сгенерирован так, что вопрос нередко не
содержит искомого: «что написано в скиле windows-host-config про
windows-host-config», а игла — фрагмент `обрывы` из случайного чанка. Такой
кейс меряет не поиск, а удачу: указателя на фрагмент в вопросе нет, и любой
чанк темы равно прав. Из 36 промахов старого набора 24 прошли фильтр «игла
редкая», но лишь единицы называют её в вопросе.

Здесь наоборот: берём рабочий факт, вытаскиваем из него редкий термин (df в
базе не больше --max-df), и спрашиваем именно про него. Попадание проверяется
по id записи, а не по подстроке: термин может встречаться в нескольких фактах,
и «нашёл любое вхождение» — не то же, что «нашёл нужный факт».

    python bench/make_gold2.py --db /home/user/bench-copy.db --out bench/gold-v2.json
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3

TERM = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{5,}|[А-Яа-яЁё]{7,}")
STOP = {
    "который", "которая", "которые", "которого", "котором", "которая",
    "поэтому", "например", "потому", "также", "можно", "нужно", "должно",
    "сделать", "делать", "получить", "получать", "использ", "проверя",
    "которы", "если", "чтобы", "потом", "после", "сейчас", "теперь",
    "contextd", "context", "работа", "рабочий", "значение", "значения",
}
KINDS = ("skill", "decision", "constraint", "settings", "fact", "code")
TEMPLATES = [
    "что сказано про {term}",
    "что известно про {term}",
    "где написано про {term}",
    "напомни, что было про {term}",
    "как обстоит дело с {term}",
]


def df_of(con, term: str) -> int:
    row = con.execute("SELECT count(*) FROM facts_fts WHERE facts_fts MATCH ?",
                      ('"' + term.replace('"', "") + '"',)).fetchone()
    return int(row[0] or 0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/home/user/bench-copy.db")
    ap.add_argument("--out", default="bench/gold-v2.json")
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--max-df", type=int, default=6)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    q = ("SELECT id, topic, kind, tags, text FROM facts "
         f"WHERE kind IN ({','.join('?' * len(KINDS))}) AND length(text) > 120 "
         "AND invalid_at IS NULL ORDER BY RANDOM() LIMIT 40000")
    pool = con.execute(q, KINDS).fetchall()

    rnd = random.Random(args.seed)
    cases, used_terms, used_ids = [], set(), set()
    for row in pool:
        if len(cases) >= args.n:
            break
        text = row["text"] or ""
        topic = row["topic"] or ""
        cands = []
        for m in TERM.findall(text):
            t = m.strip("._")
            if len(t) < 6 or t.lower() in STOP or t.lower() in topic.lower():
                continue
            if t in used_terms:
                continue
            cands.append(t)
        if not cands:
            continue
        rnd.shuffle(cands)
        term = None
        for t in cands[:8]:
            # df=0 значит термин вырезан из середины токена (`f742a4a6b` внутри
            # `local-538f742a4a6b`): FTS такой токен не содержит, и кейс меряет
            # не поиск, а токенизатор. Берём только настоящие токены.
            d = df_of(con, t)
            if 0 < d <= args.max_df:
                term = t
                break
        if not term or row["id"] in used_ids:
            continue
        used_terms.add(term)
        used_ids.add(row["id"])
        cases.append({
            "q": rnd.choice(TEMPLATES).format(term=term),
            "needle": term,
            "id": int(row["id"]),
            "topic": topic,
            "kind": row["kind"],
        })

    json.dump(cases, open(args.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    by_kind: dict[str, int] = {}
    for c in cases:
        by_kind[c["kind"]] = by_kind.get(c["kind"], 0) + 1
    print(f"собрано {len(cases)} кейсов → {args.out}; по kind: {by_kind}")
    print(f"уникальных терминов {len(used_terms)}, записей {len(used_ids)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
