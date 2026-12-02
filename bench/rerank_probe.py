#!/usr/bin/env python3
"""Замер реранкера поверх выдачи /recall: hits@5 и MRR до и после.

Зачем: /recall сливает лексику и вектор через RRF, но порядок внутри топ-20
никуда не смотрит — ни на смысл, ни на формулировку. Реранкер (bge-reranker-v2-m3,
llama.cpp на :8083) смотрит на пару «запрос — запись» и переставляет кандидатов.

Меряется честно: кандидаты те же, меняется только порядок. Если hits@5 растёт —
это заслуга реранкера, а не более широкого пула.

    python bench/rerank_probe.py --url http://127.0.0.1:18296 --token bench \
        --gold bench/gold-200.json --limit 20 --budget 3000 --top 5 \
        --rerank http://127.0.0.1:8083 --json ~/bench/seria1/rerank-r1.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, __file__.rsplit("/", 2)[0] if "/" in __file__ else ".")
from bench.recall_bench import is_mirror, rank_of, token_from_env_file  # noqa: E402


def recall(base: str, token: str, q: str, limit: int, budget: int) -> tuple[list, float]:
    params = {"q": q, "track_hits": "false", "limit": limit, "budget": budget}
    url = f"{base}/recall?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-Context-Token": token})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode())
    return (body.get("items") or []), (time.perf_counter() - t0) * 1000


def rerank(url: str, query: str, docs: list[str]) -> tuple[list[int], float]:
    """Индексы документов по убыванию релевантности + время запроса."""
    payload = {"model": "bge-reranker", "query": query, "documents": docs}
    req = urllib.request.Request(url.rstrip("/") + "/v1/rerank",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode())
    ms = (time.perf_counter() - t0) * 1000
    scored = sorted(body.get("results") or [],
                    key=lambda r: r.get("relevance_score", -1e9), reverse=True)
    return [r["index"] for r in scored], ms


def rank_of_items(items: list[dict], needle: str) -> int:
    nq = needle.lower()
    for i, it in enumerate(items, 1):
        if nq in (it.get("text", "") + " " + it.get("topic", "")).lower():
            return i
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--token", default="")
    ap.add_argument("--env-file", default="~/.hermes_srv_ai.env")
    ap.add_argument("--gold", required=True)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--budget", type=int, default=3000)
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--rerank", default="http://127.0.0.1:8083")
    ap.add_argument("--json", metavar="PATH")
    args = ap.parse_args()

    token = args.token or token_from_env_file(args.env_file)
    gold = json.load(open(args.gold, encoding="utf-8"))

    rows = []
    for case in gold:
        try:
            items, ms_recall = recall(args.url, token, case["q"], args.limit, args.budget)
        except Exception as exc:  # noqa: BLE001
            print(f"recall упал на {case['q'][:40]}: {exc}", file=sys.stderr)
            return 2
        before = rank_of_items(items, case["needle"])
        mirrors = sum(1 for it in items if is_mirror(it, case["q"]))
        order, ms_rr = rerank(args.rerank, case["q"], [it.get("text", "") for it in items]) \
            if items else ([], 0.0)
        after_items = [items[i] for i in order if 0 <= i < len(items)]
        after = rank_of_items(after_items, case["needle"])
        rows.append({"q": case["q"], "needle": case["needle"], "items": len(items),
                     "before": before, "after": after, "mirrors": mirrors,
                     "ms_recall": round(ms_recall), "ms_rerank": round(ms_rr)})

    def agg(key: str) -> tuple[int, float]:
        ranks = [r[key] for r in rows]
        hits = sum(1 for x in ranks if 0 < x <= args.top)
        mrr = sum(1 / x for x in ranks if x) / len(ranks)
        return hits, round(mrr, 3)

    hb, mb = agg("before")
    ha, ma = agg("after")
    gain = sum(1 for r in rows if r["before"] == 0 and r["after"] > 0)
    loss = sum(1 for r in rows if 0 < r["before"] <= args.top and r["after"] == 0)
    up = sum(1 for r in rows if r["before"] and r["after"] and r["after"] < r["before"])
    down = sum(1 for r in rows if r["before"] and r["after"] and r["after"] > r["before"])
    med_rr = round(statistics.median([r["ms_rerank"] for r in rows]))
    med_rec = round(statistics.median([r["ms_recall"] for r in rows]))
    avg_items = round(statistics.mean([r["items"] for r in rows]), 1)

    print(f"кандидатов на кейс: {avg_items} (просили {args.limit}), top={args.top}")
    print(f"до реранка:   hits {hb}/{len(rows)}  MRR {mb}")
    print(f"после реранка: hits {ha}/{len(rows)}  MRR {ma}")
    print(f"перестановки: вверх {up}, вниз {down}; появилось в топ-{args.top}: {gain}, "
          f"выпало из топ-{args.top}: {loss}")
    print(f"латентность: recall med {med_rec} мс + реранк med {med_rr} мс")
    out = {"url": args.url, "limit": args.limit, "budget": args.budget, "top": args.top,
           "before": {"hits": hb, "mrr": mb}, "after": {"hits": ha, "mrr": ma},
           "up": up, "down": down, "gain": gain, "loss": loss,
           "med_recall": med_rec, "med_rerank": med_rr, "rows": rows}
    if args.json:
        json.dump(out, open(args.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"сырьё: {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
