#!/usr/bin/env python3
"""ctx — история памяти contextd глазами git: versions, diff, rollback, doctor.

Запуск с машины агента (не на сервере): читает адрес и токен из окружения или
`~/.hermes_srv_ai.env`, как остальные индексаторы.

    python scripts/ctx.py history  --path C:/skills/x/SKILL.md
    python scripts/ctx.py diff     --path C:/skills/x/SKILL.md --from 12 --to 15
    python scripts/ctx.py rollback --path C:/skills/x/SKILL.md --to 12
    python scripts/ctx.py rollback --path C:/skills/x/SKILL.md --as-of 2026-12-01
    python scripts/ctx.py doctor [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

ENV_FILE = os.path.join(os.path.expanduser("~"), ".hermes_srv_ai.env")


def _env() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(ENV_FILE, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    out[key.strip()] = value.strip()
    except OSError:
        pass
    return out


def _base() -> str:
    env = _env()
    return (os.environ.get("CONTEXTD_URL") or env.get("CONTEXTD_URL")
            or "http://127.0.0.1:8090").rstrip("/")


def _token() -> str:
    return os.environ.get("CTXD_TOKEN") or _env().get("CTXD_TOKEN", "")


def call(method: str, path: str, params: dict | None = None,
         body: dict | None = None) -> dict:
    url = _base() + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"X-Context-Token": _token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        print(f"HTTP {exc.code}: {detail}", file=sys.stderr)
        raise SystemExit(1)


def cmd_history(args) -> int:
    res = call("GET", "/history", {"path": args.path, "limit": args.limit})
    live = res.get("live") or {}
    print(f"{res['path']}")
    print(f"живая версия: {live.get('id')} · {str(live.get('hash'))[:12]} · "
          f"{live.get('created_at')} · чанков {live.get('n_chunks')}")
    if res.get("rollback_marker"):
        print(f"откат держит версию: {str(res['rollback_marker'])[:12]}")
    for row in res["versions"]:
        mark = "*" if row["status"] == "live" else " "
        note = f"  · {row['note']}" if row["note"] else ""
        print(f"{mark} v{row['id']:<4} {str(row['hash'])[:12]:<13} {row['created_at']}  "
              f"живых {row['chunks_live']}/{row['chunks_total']}{note}")
    return 0


def cmd_diff(args) -> int:
    res = call("GET", "/diff", {"path": args.path, "from_id": args.from_id,
                                "to_id": args.to_id})
    print(f"{res['path']}  v{args.from_id} → v{args.to_id}  "
          f"(+{res['added']} / -{res['removed']})")
    for line in res["lines"]:
        print(line)
    return 0


def cmd_rollback(args) -> int:
    params = {"path": args.path}
    if args.to_id:
        params["to_id"] = args.to_id
    if args.as_of:
        params["as_of"] = args.as_of
    res = call("POST", "/rollback", params)
    print(f"откат: восстановлено чанков {res['restored']}, погашено {res['superseded']}, "
          f"новая версия v{res['version_id']}")
    print(res["note"])
    return 0


def cmd_doctor(args) -> int:
    res = call("GET", "/doctor")
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res["healthy"] else 1
    print("память здорова" if res["healthy"] else "есть проблемы")
    for check in res["checks"]:
        mark = "ok  " if check["ok"] else "FAIL"
        critical = "" if check["critical"] else "  (инфо)"
        print(f"[{mark}] {check['name']:<14} {check['detail']}{critical}")
        if not check["ok"]:
            print(f"       → {check['hint']}")
    return 0 if res["healthy"] else 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="ctx", description="история памяти contextd")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("history", help="версии файла")
    p.add_argument("--path", required=True)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("diff", help="что изменилось между версиями")
    p.add_argument("--path", required=True)
    p.add_argument("--from", dest="from_id", type=int, required=True)
    p.add_argument("--to", dest="to_id", type=int, required=True)
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("rollback", help="откатить память по файлу")
    p.add_argument("--path", required=True)
    p.add_argument("--to", dest="to_id", type=int, default=0)
    p.add_argument("--as-of", dest="as_of", default="")
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("doctor", help="проверка целостности")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
