#!/usr/bin/env python3
"""Абстрактный сценарий работы с Anamnesis.

По умолчанию ничего не отправляет: показывает, какие вымышленные записи и
вопросы будут использованы. Для запуска против тестового экземпляра:

    export ANAMNESIS_URL=http://127.0.0.1:8090
    export ANAMNESIS_TOKEN=...          # или унаследованный ANAMNESIS_TOKEN
    python examples/run_abstract_demo.py --apply

Скрипт пишет только синтетические данные из abstract-dataset.json. Не
запускайте --apply против рабочей памяти, если не хотите оставить там demo-записи.
Используется только стандартная библиотека Python.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DATASET = Path(__file__).with_name("abstract-dataset.json")


def request(method: str, url: str, token: str, path: str,
            payload: dict | None = None, params: dict | None = None,
            timeout: float = 30.0) -> dict:
    if params:
        url = f"{url}{path}?{urllib.parse.urlencode(params)}"
    else:
        url = f"{url}{path}"
    data = None
    headers = {"Accept": "application/json", "User-Agent": "anamnesis-example/1.0"}
    if token:
        headers["X-Context-Token"] = token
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
    print("РЕЖИМ БЕЗ ЗАПИСИ. Вымышленный проект:", doc["name"])
    print("Пространство тем:", doc["namespace"])
    print(f"Записей в наборе: {len(doc['records'])}; вопросов: {len(doc['queries'])}\n")
    print("Будут записаны записи:")
    for number, rec in enumerate(doc["records"], 1):
        print(f"{number:2}. [{rec['kind']:10}] {rec['topic']}: {rec['text']}")
    print("\nБудут заданы вопросы:")
    for number, query in enumerate(doc["queries"], 1):
        print(f"{number:2}. {query['name']}: {query['q']}")
        print(f"    budget={query['budget']} limit={query['limit']}")
    print("\nДля реального прогона против ТЕСТОВОГО инстанса:")
    print("  python examples/run_abstract_demo.py --apply")


def apply(doc: dict, url: str, token: str, compact: bool) -> None:
    base = url.rstrip("/")
    health = request("GET", base, "", "/health")
    print(f"Anamnesis: {base} — ok={health.get('ok')} facts={health.get('facts')} backend={health.get('backend', 'sqlite')}")
    print("\nЗапись абстрактных фактов:")
    written = []
    for rec in doc["records"]:
        payload = {
            "text": rec["text"],
            "topic": rec["topic"],
            "kind": rec["kind"],
            "tags": rec.get("tags", ""),
            "priority": rec.get("priority"),
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        answer = request("POST", base, token, "/remember", payload=payload)
        written.append(answer)
        reason = f" reason={answer.get('reason')}" if answer.get("reason") else ""
        print(f"  id={answer.get('id')} action={answer.get('action')}{reason} kind={rec['kind']} topic={rec['topic']}")
    if any(w.get("action") == "skipped" for w in written):
        print("Внимание: часть записей отклонена фильтром качества — смотрите reason выше.")
    print("\nПоиск контекста под задачу:")
    for query in doc["queries"]:
        params = {
            "q": query["q"],
            "budget": query["budget"],
            "limit": query["limit"],
            "track_hits": "false",
        }
        answer = request("GET", base, token, "/recall", params=params)
        print(f"\n=== {query['name']} ===")
        print("Вопрос:", query["q"])
        print("Зачем:", query["why"])
        print("Каналы:", answer.get("channels"), "| токенов:", answer.get("tokens_est"), "/", query["budget"])
        if compact:
            for item in answer.get("items", []):
                print(f"  - [{item.get('kind')}/{item.get('topic')}] {item.get('text')}")
        else:
            print(answer.get("context") or "(пустой контекст)")
            if not answer.get("context"):
                print("items:", json.dumps(answer.get("items", []), ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, default=DATASET, help="путь к абстрактному JSON-набору")
    parser.add_argument("--apply", action="store_true", help="реально писать в тестовый Anamnesis и искать")
    parser.add_argument("--url", default=os.environ.get("ANAMNESIS_URL", os.environ.get("ANAMNESIS_URL", "http://127.0.0.1:8090")))
    parser.add_argument("--token", default=os.environ.get("ANAMNESIS_TOKEN", os.environ.get("ANAMNESIS_TOKEN", "")))
    parser.add_argument("--compact", action="store_true", help="печатать items вместо поля context")
    args = parser.parse_args()
    try:
        doc = json.loads(args.dataset.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Не удалось прочитать набор: {exc}", file=sys.stderr)
        return 2
    if not args.apply:
        dry_run(doc)
        return 0
    try:
        apply(doc, args.url, args.token, args.compact)
    except RuntimeError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
