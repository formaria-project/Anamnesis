#!/usr/bin/env python3
"""Нейтральный микропример: точечный `/recall` против всего `/context`.

Набор `abstract-dataset.json` полностью синтетический (вымышленный проект
Meridian). Скрипт пишет его во временный ТЕСТОВЫЙ экземпляр Anamnesis, затем
сравнивает:

* `/context` — весь активный контекст;
* `/recall` — один точечный ответ на нейтральный вопрос о TTL кеша.

По умолчанию ничего не отправляет. Для запуска нужен явный `--url` и `--apply`;
скрипт откажется работать с непустой базой без `--allow-nonempty`. Используйте
только одноразовый тестовый экземпляр, а не рабочую память.

Пример:

    python examples/run_neutral_benchmark.py
    python examples/run_neutral_benchmark.py --apply \
        --url http://127.0.0.1:8090 --output benchmark-results.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DATASET = Path(__file__).with_name("abstract-dataset.json")
FOCUSED_QUERY = "focused-current-ttl"


def request(base_url: str, token: str, method: str, path: str,
            payload: dict | None = None, params: dict | None = None,
            timeout: float = 30.0) -> dict:
    url = base_url.rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {
        "Accept": "application/json",
        "User-Agent": "anamnesis-neutral-benchmark/0.0.1",
    }
    if token:
        headers["X-Context-Token"] = token
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"{method} {path}: HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {path}: нет соединения с {url}: {exc.reason}") from exc


def dry_run(doc: dict) -> None:
    focused = next((q for q in doc["queries"] if q["name"] == FOCUSED_QUERY), None)
    print("РЕЖИМ БЕЗ ЗАПИСИ. Набор полностью синтетический:", doc["name"])
    print(f"Записей: {len(doc['records'])}; вопросов: {len(doc['queries'])}")
    if focused:
        print("Нейтральный вопрос:", focused["q"])
        print(f"  budget={focused['budget']} limit={focused['limit']}")
    print("\nБудут записаны:")
    for rec in doc["records"]:
        print(f"  [{rec['kind']:10}] {rec['topic']}: {rec['text']}")
    print("\nДля запуска против ОДНОРАЗОВОГО ТЕСТОВОГО экземпляра:")
    print("  python examples/run_neutral_benchmark.py --apply \\")
    print("      --url http://127.0.0.1:8090 --output benchmark-results.json")


def run(doc: dict, base_url: str, token: str, allow_nonempty: bool) -> dict:
    health = request(base_url, token, "GET", "/health")
    if int(health.get("facts") or 0) != 0 and not allow_nonempty:
        raise RuntimeError(
            "тестовый экземпляр уже содержит факты; скрипт пишет 11 синтетических "
            "записей. Используйте пустую тестовую БД или явно добавьте "
            "--allow-nonempty (результаты на непустой БД несопоставимы)."
        )

    actions: dict[str, int] = {}
    for rec in doc["records"]:
        payload = {
            "text": rec["text"],
            "topic": rec["topic"],
            "kind": rec["kind"],
            "tags": rec.get("tags", ""),
            "priority": rec.get("priority"),
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        answer = request(base_url, token, "POST", "/remember", payload=payload)
        action = answer.get("action", "unknown")
        actions[action] = actions.get(action, 0) + 1
        if action == "skipped":
            raise RuntimeError(f"запись отклонена фильтром качества: {answer.get('reason')}")

    after_health = request(base_url, token, "GET", "/health")
    context = request(base_url, token, "GET", "/context")
    context_text = context.get("context") or ""
    context_records = sum(
        1 for line in context_text.splitlines() if line.startswith("- [")
    )

    queries: list[dict] = []
    for query in doc["queries"]:
        answer = request(base_url, token, "GET", "/recall", params={
            "q": query["q"],
            "budget": query["budget"],
            "limit": query["limit"],
            "track_hits": "false",
        })
        items = [
            {
                "id": item.get("id"),
                "topic": item.get("topic"),
                "kind": item.get("kind"),
                "text": item.get("text"),
            }
            for item in answer.get("items", [])
        ]
        expected_topics = query.get("expect_topics", [])
        queries.append({
            "name": query["name"],
            "q": query["q"],
            "budget": query["budget"],
            "limit": query["limit"],
            "tokens_est": answer.get("tokens_est"),
            "items": items,
            "expected_topics": expected_topics,
            "expected_topic_found": any(
                item["topic"] in expected_topics for item in items
            ),
            "matched": answer.get("matched"),
            "channels": answer.get("channels"),
            "dropped": answer.get("dropped"),
        })

    focused = next((q for q in queries if q["name"] == FOCUSED_QUERY), None)
    if focused is None:
        raise RuntimeError(f"в наборе нет вопроса {FOCUSED_QUERY!r}")

    baseline_records = context_records
    baseline_tokens = int(context.get("tokens_est") or 0)
    recall_records = len(focused["items"])
    recall_tokens = int(focused["tokens_est"] or 0)
    baseline_text = "\n".join(rec["text"] for rec in doc["records"])
    raw = {
        "records": len(doc["records"]),
        "text_chars": len(baseline_text),
        "tokens_est": math.ceil(len(baseline_text) / 3.2),
    }
    summary = {
        "raw_dataset": raw,
        "context": {"records": baseline_records, "tokens_est": baseline_tokens},
        "focused_recall": {
            "records": recall_records,
            "tokens_est": recall_tokens,
            "budget": focused["budget"],
        },
        "records_saved": baseline_records - recall_records,
        "tokens_saved": baseline_tokens - recall_tokens,
        "records_saved_pct": round(
            100 * (baseline_records - recall_records) / baseline_records, 1
        ) if baseline_records else None,
        "tokens_saved_pct": round(
            100 * (baseline_tokens - recall_tokens) / baseline_tokens, 1
        ) if baseline_tokens else None,
        "current_ttl_present": any(
            "TTL" in item["text"] and "15 минут" in item["text"]
            for item in focused["items"]
        ),
        "stale_ttl_absent_from_recall": not any(
            "TTL кеша заявок Meridian составляет 5 минут" in item["text"]
            for item in focused["items"]
        ),
        "stale_ttl_absent_from_context": "TTL кеша заявок Meridian составляет 5 минут" not in context_text,
        "expected_topic_found": focused["expected_topic_found"],
    }
    return {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "dataset": doc["name"],
        "query": focused["q"],
        "health": {
            "backend": after_health.get("backend"),
            "vectors": after_health.get("vectors"),
            "sqlite_vec": after_health.get("sqlite_vec"),
            "facts": after_health.get("facts"),
        },
        "write_actions": actions,
        "summary": summary,
        "queries": queries,
    }


def print_summary(result: dict) -> None:
    s = result["summary"]
    print(f"Набор: {result['dataset']} (полностью синтетический)")
    print(f"Исходный JSON: {s['raw_dataset']['records']} записей, "
          f"~{s['raw_dataset']['tokens_est']} токенов")
    print(f"/context: {s['context']['records']} записей, "
          f"{s['context']['tokens_est']} токенов")
    print(f"Нейтральный вопрос: {result['query']}")
    print(f"/recall: {s['focused_recall']['records']} запись, "
          f"{s['focused_recall']['tokens_est']} токенов "
          f"(budget={s['focused_recall']['budget']})")
    print(f"Экономия против /context: {s['tokens_saved']} токенов "
          f"({s['tokens_saved_pct']}%), {s['records_saved']} записей "
          f"({s['records_saved_pct']}%)")
    print("Актуальный TTL найден:", s["current_ttl_present"],
          "| устаревший TTL отсутствует:", s["stale_ttl_absent_from_recall"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--apply", action="store_true",
                        help="реально писать синтетический набор в тестовый Anamnesis")
    parser.add_argument("--url", default="",
                        help="адрес ТОЛЬКО тестового экземпляра; обязателен с --apply")
    parser.add_argument("--token", default=os.environ.get(
        "ANAMNESIS_TOKEN", os.environ.get("ANAMNESIS_TOKEN", "")))
    parser.add_argument("--output", type=Path,
                        help="куда сохранить результат в JSON")
    parser.add_argument("--allow-nonempty", action="store_true",
                        help="разрешить непустую тестовую БД (результаты будут несопоставимы)")
    args = parser.parse_args()
    try:
        doc = json.loads(args.dataset.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Не удалось прочитать набор: {exc}", file=sys.stderr)
        return 2
    if not args.apply:
        dry_run(doc)
        return 0
    if not args.url:
        print("Ошибка: с --apply нужен явный --url тестового экземпляра.", file=sys.stderr)
        return 2
    try:
        result = run(doc, args.url, args.token, args.allow_nonempty)
    except RuntimeError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    print_summary(result)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8", newline="\n")
        print(f"Результат: {args.output}")
    else:
        print("\n" + text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
