#!/usr/bin/env python3
"""bench/gold_real.py — gold-раннер для РЕАЛЬНЫХ вопросов через живой /recall.

Зачем отдельный раннер. `bench/recall_bench.py` умеет то же, но живёт внутри
одного процесса и по умолчанию смотрит в localhost; здесь — инструмент для
живого сервиса (LAN), с сохранением прогона, сравнением с прошлым прогоном,
CI-гейтом по hits@5 и сухой проверкой файла без единого запроса.

Использование
-------------

    # прогон (limit/budget/max_chars — флаги, дефолты 5/400/250)
    python bench/gold_real.py --gold bench/gold-real/gold-50.json

    # сохранить полный результат: по кейсам позиция, id, score, латентность
    python bench/gold_real.py --gold bench/gold-real/gold-50.json --json /tmp/base.json

    # сравнить конфигурацию с сохранённым прогоном (дефолт против весов)
    python bench/gold_real.py --gold bench/gold-real/gold-50.json \\
        --fts-w 0.3 --vec-w 1.0 --baseline /tmp/base.json
    # --compare PATH — синоним --baseline PATH в режиме живого прогона

    # сравнить два УЖЕ сохранённых прогона, без сети
    python bench/gold_real.py --baseline /tmp/base.json --compare /tmp/new.json

    # CI-гейт: exit 1, если hits@5 ниже порога
    python bench/gold_real.py --gold bench/gold-real/gold-50.json --fail-under 0.8

    # только проверить файл и параметры, без запросов (токен и сеть не нужны)
    python bench/gold_real.py --gold bench/gold-real/gold-50.json --dry

Токен: `--token`, затем `CTXD_TOKEN` / `CONTEXTD_TOKEN` в окружении, затем
`--env-file` (по умолчанию `~/.hermes_srv_ai.env`; понимает `export K=V`,
кавычки и комментарии). URL: `--url`, затем `CONTEXTD_URL`, затем живой
`http://192.168.88.161:8090`.

Формат gold-файла
-----------------
JSON-список объектов; на кейс обязательны вопрос и хотя бы одна проверка:

    [{"q": "какое сопло для PETG",
      "needle": "сопл",              # или "text", или "expect" (строка/список)
      "topic": "settings",           # метаданные, не влияют на проверку
      "must_id": 15496},             # опционально: искать по id факта
     ...]

`needle`/`text`/`expect` — подстрока, которая обязана прийти в выдаче:
сравнение регистронезависимое, пробелы нормализуются; `expect` может быть
списком (достаточно любого). Старые наборы помнят id факта под именами
`fact_id` (gold-human) и `id` (gold-v2) — они приняты как синонимы `must_id`.
Если задан id, позиция считается по нему, а не по подстроке. Неизвестные
ключи не ломают прогон: печатается предупреждение.

Что считается попаданием
------------------------
Позиция первого элемента `items`, где найдена игла (id факта либо подстрока в
text+topic+tags). hits@1 / hits@5 — доли кейсов, MRR — среднее 1/позиция.
«Пустой» ответ — в выдаче ноль записей (`reason=no_channel_hit` и т.п.).
Прогон только читающий: `track_hits=false` уходит всегда, `/remember` не
вызывается.

Режимы и коды возврата
----------------------
0 — прогон/сравнение прошли; 1 — hits@5 ниже `--fail-under`; 2 — ошибка
входа (файл, параметры, токен, недоступный /health, все запросы упали).
В режиме сравнения двух файлов гейт применяется ко второму (текущему).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SCHEMA = "gold_real/1"
HITS_K = 5
DEFAULT_URL = "http://192.168.88.161:8090"
DEFAULT_ENV_FILE = "~/.hermes_srv_ai.env"
NEEDLE_KEYS = ("needle", "text", "expect")
ID_KEYS = ("must_id", "fact_id", "id")
META_KEYS = {"topic", "kind", "why", "source", "note", "case_id", "comment", "tags"}
KNOWN_KEYS = {"q", *NEEDLE_KEYS, *ID_KEYS, *META_KEYS}


class CliError(Exception):
    """Ошибка входа: печатается без трейсбека, код возврата 2."""


# --- окружение ---------------------------------------------------------------

def configure_stdio() -> None:
    """В пайп/файл писать UTF-8: иначе cp1251-байты ломают кириллицу у читателя."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty() and (stream.encoding or "").lower() not in ("utf-8", "utf8"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def token_from_env_file(path: str) -> str:
    """Читает CTXD_TOKEN / CONTEXTD_TOKEN из env-файла (shell-подобный формат)."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, sep, value = line.partition("=")
                if not sep:
                    continue
                key, value = key.strip(), value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if key in ("CTXD_TOKEN", "CONTEXTD_TOKEN") and value:
                    return value
    except OSError:
        return ""
    return ""


def resolve_token(args: argparse.Namespace) -> tuple[str, str]:
    """Возвращает (токен, откуда взят). Пустая пара — токена нет."""
    if args.token:
        return args.token, "--token"
    for name in ("CTXD_TOKEN", "CONTEXTD_TOKEN"):
        value = os.environ.get(name, "")
        if value:
            return value, f"окружение {name}"
    path = os.path.normpath(os.path.expanduser(args.env_file)) if args.env_file else ""
    if path:
        value = token_from_env_file(path)
        if value:
            return value, path
    return "", ""


# --- разбор gold-файла -------------------------------------------------------

def read_json(path: str) -> object:
    try:
        with open(path, encoding="utf-8-sig") as fh:  # utf-8-sig: файлы из PowerShell/Блокнота с BOM
            text = fh.read()
    except OSError as exc:
        raise CliError(f"{path}: не читается ({exc})") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(f"{path}: не JSON ({exc.msg}, строка {exc.lineno}, "
                       f"колонка {exc.colno})") from exc


def norm_ws(value: object) -> str:
    """Нижний регистр, любые пробельные серии — в один пробел."""
    return " ".join(str(value or "").lower().split())


def needles_of(case: dict) -> list[str]:
    value = case.get("needles")
    if isinstance(value, list):
        return [str(x) for x in value if str(x).strip()]
    value = case.get("needle")
    if isinstance(value, str) and value.strip():
        return [value]
    return []


def parse_gold(path: str) -> tuple[list[dict], list[str]]:
    """Проверяет и нормализует набор. Ошибки — CliError, предупреждения — список."""
    data = read_json(path)
    if not isinstance(data, list):
        raise CliError(f"{path}: ожидался JSON-список кейсов, "
                       f"пришло {type(data).__name__}")
    if not data:
        raise CliError(f"{path}: пустой список кейсов")

    cases: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []
    for index, raw in enumerate(data, 1):
        where = f"кейс {index}"
        if not isinstance(raw, dict):
            errors.append(f"{where}: ожидался объект, пришло {type(raw).__name__}")
            continue

        q = raw.get("q")
        if not isinstance(q, str) or not q.strip():
            errors.append(f"{where}: нет непустой строки q")
            q = q if isinstance(q, str) else ""

        present_needle = [k for k in NEEDLE_KEYS if k in raw]
        needles: list[str] = []
        if len(present_needle) > 1:
            errors.append(f"{where}: одновременно {', '.join(present_needle)} — "
                          f"нужен ровно один ключ иглы")
        elif present_needle:
            key = present_needle[0]
            value = raw[key]
            values = value if isinstance(value, list) else [value]
            for item in values:
                if not isinstance(item, str) or not item.strip():
                    errors.append(f"{where}: {key} должен быть непустой строкой "
                                  f"или списком строк, пришло {item!r}")
                else:
                    needles.append(item)

        present_id = [k for k in ID_KEYS if k in raw]
        must_id: int | None = None
        if len(present_id) > 1:
            errors.append(f"{where}: одновременно {', '.join(present_id)} — "
                          f"нужен ровно один id факта")
        elif present_id:
            key = present_id[0]
            value = raw[key]
            try:
                if isinstance(value, bool) or value is None:
                    raise ValueError
                must_id = int(value)
            except (TypeError, ValueError):
                errors.append(f"{where}: {key}={value!r} — не id факта")

        if not needles and must_id is None:
            errors.append(f"{where}: нет needle/text/expect и нет must_id")

        unknown = sorted(k for k in raw if k not in KNOWN_KEYS)
        if unknown:
            warnings.append(f"{where}: неизвестные ключи {', '.join(unknown)} "
                            f"(игнорируются)")
        cases.append({
            "i": index,
            "q": q.strip(),
            "needles": needles,
            "must_id": must_id,
            "topic": raw.get("topic") if isinstance(raw.get("topic"), str) else "",
        })

    if errors:
        shown = errors[:15]
        more = f"\n  ... ещё {len(errors) - len(shown)}" if len(errors) > len(shown) else ""
        raise CliError(f"{path}: gold-файл не прошёл проверку:\n  "
                       + "\n  ".join(shown) + more)
    warnings = list(dict.fromkeys(warnings))
    return cases, warnings


def emit_warnings(warnings: list[str]) -> None:
    for warning in warnings[:20]:
        print(f"предупреждение: {warning}", file=sys.stderr)
    if len(warnings) > 20:
        print(f"предупреждение: ... ещё {len(warnings) - 20}", file=sys.stderr)


def case_key(case: dict) -> str:
    """Ключ сравнения кейсов между прогонами: вопрос + проверка."""
    must_id = case.get("must_id")
    if must_id is not None:
        try:
            must_id = int(must_id)
        except (TypeError, ValueError):
            pass
        tag = f"id:{must_id}"
    else:
        tag = "needle:" + norm_ws(" | ".join(needles_of(case)))
    return norm_ws(case.get("q", "")) + "\x1f" + tag


def case_target(case: dict) -> str:
    needles = needles_of(case)
    must_id = case.get("must_id")
    if must_id is not None:
        target = f"id={must_id}"
        if needles:
            target += " / " + " | ".join(needles)
        return target
    return " | ".join(needles)


def case_label(case: dict) -> str:
    target = case_target(case)
    q = str(case.get("q", ""))
    return f"{q} -> {target}" if target else q


# --- параметры ---------------------------------------------------------------

def parse_params(args: argparse.Namespace) -> tuple[dict[str, float], dict[str, str]]:
    """Веса каналов и произвольные query-параметры из --param k=v."""
    weights = {k: v for k, v in (
        ("fts_w", args.fts_w), ("vec_w", args.vec_w),
        ("ent_w", args.ent_w), ("temporal_w", args.temporal_w),
    ) if v is not None}

    extra: dict[str, str] = {}
    for raw in args.param:
        key, sep, value = raw.partition("=")
        key = key.strip()
        if not sep or not key:
            raise CliError(f"--param {raw!r}: ожидается k=v")
        if key in ("q", "limit", "budget", "max_chars"):
            raise CliError(f"--param {key}: задаётся отдельным флагом")
        if key == "track_hits" and value.strip().lower() not in ("false", "0", "no"):
            raise CliError("track_hits принудительно false: прогон только читает")
        extra[key] = value.strip()
    return weights, extra


def validate_args(args: argparse.Namespace, weights: dict[str, float]) -> None:
    if not args.url.startswith(("http://", "https://")):
        raise CliError(f"--url {args.url!r}: нужен http(s)://")
    if not 1 <= args.limit <= 50:
        raise CliError(f"--limit {args.limit}: сервер принимает 1..50")
    if not 100 <= args.budget <= 8000:
        raise CliError(f"--budget {args.budget}: сервер принимает 100..8000")
    if not 60 <= args.max_chars <= 8000:
        raise CliError(f"--max-chars {args.max_chars}: сервер принимает 60..8000")
    limits = {"fts_w": (0.0, 5.0), "vec_w": (0.0, 5.0),
              "ent_w": (0.0, 5.0), "temporal_w": (0.0, 0.08)}
    for key, value in weights.items():
        low, high = limits[key]
        if not low <= value <= high:
            raise CliError(f"--{key.replace('_', '-')} {value:g}: допустимо "
                           f"{low:g}..{high:g}")
    if args.timeout <= 0:
        raise CliError("--timeout должен быть > 0")
    if not 0 <= args.retries <= 5:
        raise CliError("--retries: 0..5")
    if args.fail_under is not None and not 0.0 <= args.fail_under <= 1.0:
        raise CliError("--fail-under: доля 0..1")


def query_params(case: dict, args: argparse.Namespace,
                 weights: dict[str, float], extra: dict[str, str]) -> dict[str, str]:
    params = {
        "q": case["q"],
        "limit": str(args.limit),
        "budget": str(args.budget),
        "max_chars": str(args.max_chars),
        # Чтение: hits>0 переводит факт в свежий слой и меняет базу прогоном.
        "track_hits": "false",
    }
    params.update({key: f"{value:g}" for key, value in weights.items()})
    params.update(extra)
    return params


# --- HTTP --------------------------------------------------------------------

def recall_once(base: str, token: str, params: dict[str, str],
                timeout: float, retries: int,
                endpoint: str = "recall") -> tuple[dict | None, float, str | None]:
    """Один запрос к сервису: GET /recall или POST /recall_hook.

    `endpoint="hook"` нужен, чтобы мерить путь, которым реально ходит агент:
    у хука свои дефолты (limit/budget/max_chars) и своя пост-фильтрация по
    основам слов, поэтому подменять его `/recall` нельзя.
    """
    if endpoint == "hook":
        body_in = json.dumps({
            "q": params.get("q", ""),
            "limit": as_int(params.get("limit")) or 4,
            "budget": as_int(params.get("budget")) or 350,
            "max_chars": as_int(params.get("max_chars")) or 900,
            "min_score": float(params.get("min_score") or 0.015),
            "stem_boost": float(params.get("stem_boost") or 0.02),
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{base}/recall_hook", data=body_in, method="POST",
            headers={"X-Context-Token": token,
                     "Content-Type": "application/json"})
    else:
        url = f"{base}/recall?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"X-Context-Token": token})
    last_error = ""
    for attempt in range(retries + 1):
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            ms = (time.perf_counter() - started) * 1000.0
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                return None, ms, f"ответ /{endpoint} не JSON"
            if not isinstance(body, dict):
                return None, ms, f"ответ /{endpoint} не объект ({type(body).__name__})"
            return body, ms, None
        except urllib.error.HTTPError as exc:
            ms = (time.perf_counter() - started) * 1000.0
            detail = exc.read().decode("utf-8", "replace")[:300]
            last_error = f"HTTP {exc.code}: {detail}"
            if exc.code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(0.3 * (attempt + 1))
                continue
            return None, ms, last_error
        except OSError as exc:  # URLError, TimeoutError, обрывы
            ms = (time.perf_counter() - started) * 1000.0
            last_error = f"сеть: {exc}"
            if attempt < retries:
                time.sleep(0.3 * (attempt + 1))
                continue
            return None, ms, last_error
    return None, 0.0, last_error


def fetch_health(base: str, token: str, timeout: float) -> dict:
    request = urllib.request.Request(f"{base}/health",
                                     headers={"X-Context-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        hint = " (проверьте токен)" if exc.code == 401 else ""
        raise CliError(f"сервис недоступен: /health -> HTTP {exc.code}{hint}: "
                       f"{detail}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"сервис недоступен: /health -> {exc}") from exc
    if not isinstance(body, dict):
        raise CliError("/health вернул не объект JSON")
    return body


# --- сопоставление иглы и ответа --------------------------------------------

def item_haystack(item: dict) -> str:
    return " ".join(str(item.get(key) or "")
                    for key in ("topic", "text", "tags"))


def match_rank(items: list, case: dict) -> tuple[int, dict | None, str | None]:
    """Позиция иглы (1-based), элемент и способ проверки: 'id' или 'needle'."""
    must_id = case.get("must_id")
    if must_id is not None:
        for position, item in enumerate(items, 1):
            if not isinstance(item, dict):
                continue
            try:
                if int(item.get("id")) == int(must_id):
                    return position, item, "id"
            except (TypeError, ValueError):
                continue
        return 0, None, None

    needles = [norm_ws(value) for value in needles_of(case)]
    needles = [value for value in needles if value]
    for position, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        haystack = norm_ws(item_haystack(item))
        if any(needle in haystack for needle in needles):
            return position, item, "needle"
    return 0, None, None


def as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def as_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# --- прогон ------------------------------------------------------------------

def run_live(base: str, token: str, cases: list[dict],
             weights: dict[str, float], extra: dict[str, str],
             args: argparse.Namespace) -> dict:
    started = time.perf_counter()
    health = None if args.no_health else fetch_health(base, token, args.timeout)

    rows: list[dict] = []
    endpoint = getattr(args, "endpoint", "recall") or "recall"
    for case in cases:
        body, ms, error = recall_once(base, token,
                                      query_params(case, args, weights, extra),
                                      args.timeout, args.retries, endpoint)
        row: dict = {
            "i": case["i"],
            "q": case["q"],
            "needles": case["needles"],
            "must_id": case["must_id"],
            "rank": 0,
            "id": None,
            "score": None,
            "matched_by": None,
            "ms": round(ms, 1),
            "items": 0,
            "reason": None,
            "empty": False,
            "error": error,
            "top_id": None,
            "top_score": None,
        }
        if error is None and body is not None:
            if endpoint == "hook":
                # Хук отдаёт один текстовый блок, а не список записей: позиция
                # иглы в нём — 1, если вообще нашлась.
                context = str(body.get("context") or "")
                items = [{"text": context, "topic": "", "tags": ""}] if context else []
            else:
                items = body.get("items")
                items = items if isinstance(items, list) else []
            rank, item, how = match_rank(items, case)
            row.update({
                "rank": rank,
                "id": as_int(item.get("id")) if item else None,
                "score": as_float(item.get("score")) if item else None,
                "matched_by": how if rank else None,
                "items": len(items),
                "reason": body.get("reason") or "",
                "empty": not items,
                "top_id": as_int(items[0].get("id")) if items else None,
                "top_score": as_float(items[0].get("score")) if items else None,
            })
        rows.append(row)

    wall = time.perf_counter() - started
    k5 = min(HITS_K, args.limit)
    return {
        "mode": "live",
        "gold_path": args.gold,
        "url": base,
        "health": health,
        "rows": rows,
        "metrics": aggregate(rows, wall, k5),
        "wall_s": wall,
    }


def percentile(values: list[float], q: float) -> float | None:
    """Метод ближайшего ранга: p90 из 12 значений — 11-е по возрастанию."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(q * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def aggregate(rows: list[dict], wall_s: float | None = None,
              k5: int = HITS_K) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0, "hits@1": 0.0, "hits@5": 0.0, "mrr": 0.0, "k5": k5,
                "hits@1_n": 0, "hits@5_n": 0, "latency_ms": {},
                "empty": 0, "errors": 0, "wall_s": wall_s}

    ranks = [as_int(row.get("rank")) or 0 for row in rows]
    hits1 = sum(1 for rank in ranks if rank == 1)
    hits5 = sum(1 for rank in ranks if 0 < rank <= k5)
    mrr = sum(1.0 / rank for rank in ranks if rank > 0) / n

    latency = [float(row["ms"]) for row in rows
               if not row.get("error") and row.get("ms") is not None]
    return {
        "n": n,
        "hits@1": round(hits1 / n, 4),
        "hits@5": round(hits5 / n, 4),
        "mrr": round(mrr, 4),
        "k5": k5,
        "hits@1_n": hits1,
        "hits@5_n": hits5,
        "latency_ms": {
            "median": round(statistics.median(latency), 1) if latency else None,
            "p90": round(percentile(latency, 0.9), 1) if latency else None,
            "max": round(max(latency), 1) if latency else None,
        },
        "empty": sum(1 for row in rows if row.get("empty")),
        "errors": sum(1 for row in rows if row.get("error")),
        "wall_s": round(wall_s, 2) if wall_s is not None else None,
    }


# --- печать прогона ----------------------------------------------------------

def weights_label(weights: dict[str, float]) -> str:
    return ", ".join(f"{key}={value:g}" for key, value in weights.items()) \
        or "дефолт сервера"


def print_run(result: dict, args: argparse.Namespace,
              weights: dict[str, float]) -> None:
    metrics = result["metrics"]
    rows = result["rows"]
    print(f"gold:    {result['gold_path']} ({metrics['n']} кейсов)")
    health = result.get("health") or {}
    facts = health.get("facts")
    vectors = health.get("vec_rows")
    extra_bits = []
    if facts is not None:
        extra_bits.append(f"facts={facts}")
    if vectors is not None:
        extra_bits.append(f"vec={vectors}")
    print(f"target:  {result['url']}" + ("  " + " ".join(extra_bits)
                                         if extra_bits else ""))
    print(f"recall:  limit={args.limit} budget={args.budget} "
          f"max_chars={args.max_chars} timeout={args.timeout:g}s")
    print(f"weights: {weights_label(weights)}")
    if args.param:
        print(f"extra:   {', '.join(args.param)}")
    if metrics["k5"] < HITS_K:
        print(f"примечание: limit={args.limit} < {HITS_K}, hits@5 фактически "
              f"считается по позиции <= {metrics['k5']}")

    print(f"попадания: hits@1 {metrics['hits@1']:.3f} "
          f"({metrics['hits@1_n']}/{metrics['n']})  "
          f"hits@{HITS_K} {metrics['hits@5']:.3f} "
          f"({metrics['hits@5_n']}/{metrics['n']})  "
          f"MRR {metrics['mrr']:.3f}")
    latency = metrics["latency_ms"]
    print(f"латентность, мс: медиана {latency.get('median')}  "
          f"p90 {latency.get('p90')}  max {latency.get('max')}")
    print(f"пустых ответов: {metrics['empty']}  ошибок: {metrics['errors']}")
    print(f"время прогона: {metrics.get('wall_s')} с")

    show_all = args.verbose or len(rows) <= 30
    shown = rows if show_all else [row for row in rows if not row.get("rank")]
    if show_all:
        print("по кейсам:")
    elif shown:
        print("по кейсам (только промахи; все строки — --verbose):")
    else:
        print(f"по кейсам: промахов нет (все {len(rows)} кейсов попали в топ-{metrics['k5']})")
    for row in shown:
        print(_format_row(row, metrics["k5"]))


def _format_row(row: dict, k5: int) -> str:
    q = row["q"]
    if len(q) > 52:
        q = q[:51] + "~"
    target = case_target(row)
    if row.get("error"):
        return (f"  {row['i']:>3} ОШИБКА  {q} -> {target}  ({row['error']})")
    mark = "ok  " if row.get("rank") else "MISS"
    position = f"{row['rank']}/{k5}" if row.get("rank") else f"0/{k5}"
    ident = row["id"] if row.get("id") is not None else "-"
    score = f"{row['score']:.5f}" if row.get("score") is not None else "-"
    line = (f"  {row['i']:>3} {mark:<5} позиция {position:<5} id {str(ident):<8} "
            f"score {score:<9} {row['ms']:>7.0f} мс  {q} -> {target}")
    if not row.get("rank") and row.get("top_id") is not None:
        top_score = f"{row['top_score']:.5f}" if row.get("top_score") is not None else "?"
        line += f"  [топ: id {row['top_id']}, score {top_score}]"
    if row.get("empty") and row.get("reason"):
        line += f"  (пусто: {row['reason']})"
    return line


# --- сравнение ---------------------------------------------------------------

def load_run(path: str) -> dict:
    """Читает прогон, сохранённый через --json этого раннера."""
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise CliError(f"{path}: не похоже на вывод --json этого раннера "
                       f"(нет списка cases)")
    schema = data.get("schema")
    if schema is not None and not str(schema).startswith("gold_real/"):
        raise CliError(f"{path}: чужой формат (schema={schema!r}), "
                       f"ожидался gold_real/*")
    cases: list[dict] = []
    for index, row in enumerate(data["cases"], 1):
        if not isinstance(row, dict) or not isinstance(row.get("q"), str):
            raise CliError(f"{path}: кейс {index} без строки q")
        rank = as_int(row.get("rank")) or 0
        cases.append({
            "i": as_int(row.get("i")) or index,
            "q": row["q"],
            "needles": needles_of(row),
            "must_id": row.get("must_id"),
            "rank": max(0, rank),
            "error": row.get("error"),
            "empty": bool(row.get("empty")),
        })
    if not cases:
        raise CliError(f"{path}: пустой список кейсов")
    gold_path = data.get("gold_path")
    if not gold_path and isinstance(data.get("gold"), dict):
        gold_path = data["gold"].get("path")
    return {"path": path, "cases": cases, "metrics": aggregate(cases),
            "gold_path": gold_path}


def index_cases(cases: list[dict]) -> dict[str, dict]:
    """Ключ кейса + номер повтора: одинаковые вопросы не схлопываются."""
    seen: dict[str, int] = {}
    indexed: dict[str, dict] = {}
    for case in cases:
        base = case_key(case)
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        indexed[f"{base}\x1f#{occurrence}"] = case
    return indexed


def compare_runs(baseline: dict, current: dict) -> dict:
    old = index_cases(baseline["cases"])
    new = index_cases(current["cases"])

    only_baseline = [old[key] for key in old if key not in new]
    only_current = [new[key] for key in new if key not in old]
    gained: list[dict] = []
    lost: list[dict] = []
    moved: list[dict] = []

    for key, old_case in old.items():
        new_case = new.get(key)
        if new_case is None:
            continue
        old_rank = old_case["rank"]
        new_rank = new_case["rank"]
        if old_rank == 0 and new_rank > 0:
            gained.append({"q": new_case["q"], "needles": new_case["needles"],
                           "must_id": new_case["must_id"],
                           "old_rank": old_rank, "new_rank": new_rank})
        elif old_rank > 0 and new_rank == 0:
            lost.append({"q": new_case["q"], "needles": new_case["needles"],
                         "must_id": new_case["must_id"],
                         "old_rank": old_rank, "new_rank": new_rank})
        elif old_rank != new_rank:
            moved.append({"q": new_case["q"], "needles": new_case["needles"],
                          "must_id": new_case["must_id"],
                          "old_rank": old_rank, "new_rank": new_rank})

    old_metrics, new_metrics = baseline["metrics"], current["metrics"]
    return {
        "baseline_path": baseline.get("path"),
        "current_path": current.get("path"),
        "baseline_metrics": old_metrics,
        "current_metrics": new_metrics,
        "delta": {
            "hits@1": round(new_metrics["hits@1"] - old_metrics["hits@1"], 4),
            "hits@5": round(new_metrics["hits@5"] - old_metrics["hits@5"], 4),
            "mrr": round(new_metrics["mrr"] - old_metrics["mrr"], 4),
        },
        "only_baseline": only_baseline,
        "only_current": only_current,
        "gained": gained,
        "lost": lost,
        "moved": moved,
    }


def _signed(value: float) -> str:
    return f"{value:+.3f}"


def _emit(cases: list[dict], formatter) -> None:
    for case in cases[:15]:
        print("    " + formatter(case))
    if len(cases) > 15:
        print(f"    ... ещё {len(cases) - 15}")


def print_comparison(diff: dict, baseline_label: str,
                     current_label: str) -> None:
    old = diff["baseline_metrics"]
    new = diff["current_metrics"]
    delta = diff["delta"]

    print("сравнение прогонов:")
    print(f"  baseline: {baseline_label}  ({old['n']} кейсов)")
    print(f"  текущий:  {current_label}  ({new['n']} кейсов)")
    print(f"  hits@5:   {old['hits@5']:.3f} -> {new['hits@5']:.3f}  "
          f"({_signed(delta['hits@5'])})")
    print(f"  hits@1:   {old['hits@1']:.3f} -> {new['hits@1']:.3f}  "
          f"({_signed(delta['hits@1'])})")
    print(f"  MRR:      {old['mrr']:.3f} -> {new['mrr']:.3f}  "
          f"({_signed(delta['mrr'])})")
    print(f"  набор кейсов: появились {len(diff['only_current'])}, "
          f"пропали {len(diff['only_baseline'])}")
    if diff["only_current"]:
        print("    + новые кейсы (нет в baseline):")
        _emit(diff["only_current"], lambda c: case_label(c))
    if diff["only_baseline"]:
        print("    - пропавшие кейсы (нет в текущем):")
        _emit(diff["only_baseline"], lambda c: case_label(c))

    print(f"  попадания: появились {len(diff['gained'])}, "
          f"пропали {len(diff['lost'])}, "
          f"смена позиции {len(diff['moved'])}")
    if diff["gained"]:
        print("    + попадание (было промахом):")
        _emit(diff["gained"], lambda c: f"{case_label(c)}: rank 0 -> {c['new_rank']}")
    if diff["lost"]:
        print("    - попадание пропало (было на позиции):")
        _emit(diff["lost"], lambda c: f"{case_label(c)}: rank {c['old_rank']} -> 0")
    if diff["moved"]:
        print("    ~ позиция изменилась:")
        _emit(diff["moved"], lambda c: f"{case_label(c)}: "
                                       f"rank {c['old_rank']} -> {c['new_rank']}")
    if not (diff["gained"] or diff["lost"] or diff["moved"]):
        print("  изменений по общим кейсам нет")


# --- запись JSON -------------------------------------------------------------

def write_json(path: str, document: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    try:
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(document, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
    except OSError as exc:
        raise CliError(f"--json {path}: не записывается ({exc})") from exc
    print(f"JSON: {path}")


def generated_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- dry ---------------------------------------------------------------------

def print_dry(gold_path: str | None, cases: list[dict], base: str,
              args: argparse.Namespace, weights: dict[str, float],
              token: str, token_source: str,
              baseline: dict | None, compare: dict | None) -> int:
    print("--dry: запросы не отправляются")
    if gold_path:
        with_needle = sum(1 for case in cases if case["needles"])
        with_id = sum(1 for case in cases if case["must_id"] is not None)
        both = sum(1 for case in cases
                   if case["needles"] and case["must_id"] is not None)
        print(f"gold:    {gold_path} — OK, {len(cases)} кейсов "
              f"(needle: {with_needle}, must_id: {with_id}, оба: {both})")
    if baseline is not None:
        print(f"baseline: {baseline['path']} — OK, "
              f"{len(baseline['cases'])} кейсов")
    if compare is not None:
        print(f"compare:  {compare['path']} — OK, "
              f"{len(compare['cases'])} кейсов")
    print(f"target:  {base}")
    if token:
        print(f"токен:   есть ({token_source})")
    else:
        print("токен:   не найден — для живого прогона нужен, для --dry не нужен")
    print(f"recall:  limit={args.limit} budget={args.budget} "
          f"max_chars={args.max_chars} timeout={args.timeout:g}s "
          f"retries={args.retries}")
    print(f"weights: {weights_label(weights)}")
    if args.param:
        print(f"extra:   {', '.join(args.param)}")
    if args.fail_under is not None:
        print(f"гейт:    hits@{HITS_K} >= {args.fail_under:.3f} (проверится "
              f"на прогоне)")
    print(f"проверка параметров: OK, кейсов к запросу: {len(cases)}")
    return 0


def dry_document(gold_path: str | None, cases: list[dict], base: str,
                 args: argparse.Namespace, weights: dict[str, float],
                 extra: dict[str, str], baseline: dict | None,
                 compare: dict | None) -> dict:
    document: dict = {
        "schema": SCHEMA,
        "mode": "dry",
        "generated_at": generated_at(),
        "url": base,
        "params": {"limit": args.limit, "budget": args.budget,
                   "max_chars": args.max_chars, "weights": weights,
                   "extra": extra, "track_hits": False},
        "gold": {"path": gold_path, "n": len(cases), "cases": cases},
        "dry": True,
    }
    if baseline is not None:
        document["baseline"] = {"path": baseline["path"],
                                "n": len(baseline["cases"]),
                                "metrics": baseline["metrics"]}
    if compare is not None:
        document["compare"] = {"path": compare["path"],
                               "n": len(compare["cases"]),
                               "metrics": compare["metrics"]}
    return document


# --- CLI ---------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gold_real.py",
        description="Gold-раннер реальных вопросов через живой /recall: "
                    "hits@1/hits@5, MRR, латентность, сравнение прогонов, "
                    "гейт hits@5.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--gold", metavar="PATH",
                        help="JSON-набор [{q, needle|text|expect, must_id?}, ...]")
    parser.add_argument("--url", default=os.environ.get("CONTEXTD_URL") or DEFAULT_URL,
                        help=f"база сервиса (по умолчанию {DEFAULT_URL})")
    parser.add_argument("--token", default="",
                        help="токен; иначе CTXD_TOKEN/CONTEXTD_TOKEN или --env-file")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE,
                        help=f"env-файл с CTXD_TOKEN (по умолчанию {DEFAULT_ENV_FILE})")
    parser.add_argument("--limit", type=int, default=5,
                        help="сколько записей просить у /recall (5)")
    parser.add_argument("--budget", type=int, default=400,
                        help="бюджет ответа /recall (400)")
    parser.add_argument("--max-chars", type=int, default=250,
                        help="обрезка текста записи /recall (250)")
    parser.add_argument("--fts-w", type=float, default=None,
                        help="вес FTS-канала (по умолчанию — серверный)")
    parser.add_argument("--vec-w", type=float, default=None,
                        help="вес векторного канала (по умолчанию — серверный)")
    parser.add_argument("--ent-w", type=float, default=None,
                        help="вес канала сущностей (по умолчанию — серверный)")
    parser.add_argument("--temporal-w", type=float, default=None,
                        help="вес свежести 0..0.08 (по умолчанию — серверный)")
    parser.add_argument("--param", action="append", default=[], metavar="K=V",
                        help="доп. query-параметр /recall (можно несколько), "
                             "например layers=false; для --endpoint hook это "
                             "min_score/stem_boost")
    parser.add_argument("--endpoint", choices=("recall", "hook"), default="recall",
                        help="что мерить: GET /recall (по умолчанию) или "
                             "POST /recall_hook — реальный путь агента")
    parser.add_argument("--baseline", metavar="PATH",
                        help="сохранённый прогон (--json) для сравнения; "
                             "с --compare — первый из двух файлов")
    parser.add_argument("--compare", metavar="PATH",
                        help="в живом режиме синоним --baseline; вместе с "
                             "--baseline — второй сохранённый прогон (без сети)")
    parser.add_argument("--json", metavar="PATH",
                        help="сохранить полный результат прогона/сравнения")
    parser.add_argument("--fail-under", type=float, default=None, metavar="0..1",
                        help="exit 1, если hits@5 ниже порога")
    parser.add_argument("--dry", action="store_true",
                        help="проверить файл и параметры без запросов")
    parser.add_argument("--no-health", action="store_true",
                        help="не звать /health перед прогоном")
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="таймаут одного запроса, с (60)")
    parser.add_argument("--retries", type=int, default=1,
                        help="повторы на сеть/5xx, 0..5 (1)")
    parser.add_argument("--verbose", action="store_true",
                        help="печатать все кейсы, а не только промахи (на больших наборах)")
    return parser


def run_document(result: dict, args: argparse.Namespace,
                 weights: dict[str, float], extra: dict[str, str]) -> dict:
    return {
        "schema": SCHEMA,
        "mode": "live",
        "generated_at": generated_at(),
        "url": result["url"],
        "health": result.get("health"),
        "params": {"limit": args.limit, "budget": args.budget,
                   "max_chars": args.max_chars, "weights": weights,
                   "extra": extra, "track_hits": False},
        "gold": {"path": result["gold_path"], "n": len(result["rows"])},
        "metrics": result["metrics"],
        "cases": result["rows"],
    }


def apply_gate(metrics: dict, fail_under: float | None) -> int:
    if fail_under is None:
        return 0
    value = float(metrics.get("hits@5") or 0.0)
    passed = value + 1e-12 >= fail_under
    print(f"гейт: hits@{HITS_K} {value:.3f} "
          f"{'>=' if passed else '<'} {fail_under:.3f} — "
          f"{'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    args = build_parser().parse_args(argv)
    try:
        weights, extra = parse_params(args)
        validate_args(args, weights)

        compare_files_mode = bool(args.baseline and args.compare)
        if compare_files_mode and args.gold:
            print("примечание: в режиме сравнения двух файлов --gold не "
                  "используется", file=sys.stderr)
        if not compare_files_mode and not args.gold:
            raise CliError("нужен --gold (или --baseline и --compare — два "
                           "сохранённых прогона для сравнения без сети)")

        base = args.url.rstrip("/")
        cases: list[dict] = []
        warnings: list[str] = []
        if args.gold and not compare_files_mode:
            cases, warnings = parse_gold(args.gold)

        baseline_run: dict | None = None
        if compare_files_mode:
            baseline_run = load_run(args.baseline)
            compare_run = load_run(args.compare)
        elif args.baseline or args.compare:
            baseline_run = load_run(args.baseline or args.compare)
            compare_run = None
        else:
            compare_run = None

        if args.dry:
            token, token_source = resolve_token(args)
            emit_warnings(warnings)
            code = print_dry(args.gold if not compare_files_mode else None,
                             cases, base, args, weights,
                             token, token_source, baseline_run, compare_run)
            if args.json:
                write_json(args.json, dry_document(
                    args.gold if not compare_files_mode else None, cases, base,
                    args, weights, extra, baseline_run, compare_run))
            return code

        if compare_files_mode:
            diff = compare_runs(baseline_run, compare_run)
            print_comparison(diff, baseline_run["path"], compare_run["path"])
            document = {
                "schema": SCHEMA,
                "mode": "compare_files",
                "generated_at": generated_at(),
                "params": {"limit": args.limit, "budget": args.budget,
                           "max_chars": args.max_chars, "weights": weights,
                           "extra": extra, "track_hits": False},
                "baseline": {"path": baseline_run["path"],
                             "metrics": baseline_run["metrics"],
                             "cases": baseline_run["cases"]},
                "current": {"path": compare_run["path"],
                            "metrics": compare_run["metrics"],
                            "cases": compare_run["cases"]},
                "comparison": diff,
            }
            if args.json:
                write_json(args.json, document)
            return apply_gate(compare_run["metrics"], args.fail_under)

        token, token_source = resolve_token(args)
        if not token:
            raise CliError("нет токена: --token, CTXD_TOKEN / CONTEXTD_TOKEN "
                           "или CTXD_TOKEN= в --env-file")
        emit_warnings(warnings)

        result = run_live(base, token, cases, weights, extra, args)
        print_run(result, args, weights)
        metrics = result["metrics"]
        if metrics["errors"] == len(cases) and cases:
            # Ноль запросов ≠ нулевое качество: падать громко, а не отдавать
            # CI-гейту «hits@5=0.000», будто поиск сломался.
            if args.json:
                write_json(args.json, run_document(result, args, weights, extra))
            first = next((row["error"] for row in result["rows"] if row.get("error")), "")
            raise CliError(f"все {len(cases)} запросов к /recall упали: {first}")
        if metrics["errors"]:
            print(f"предупреждение: {metrics['errors']} запрос(ов) упали — "
                  f"в метриках они считаны промахами", file=sys.stderr)

        document = run_document(result, args, weights, extra)
        if baseline_run is not None:
            current_run = {"path": "текущий прогон", "cases": result["rows"],
                           "metrics": result["metrics"]}
            diff = compare_runs(baseline_run, current_run)
            print_comparison(diff, baseline_run["path"], "текущий прогон")
            document["comparison"] = diff
        if args.json:
            write_json(args.json, document)
        return apply_gate(result["metrics"], args.fail_under)
    except CliError as exc:
        print(f"gold_real: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("gold_real: прервано", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
