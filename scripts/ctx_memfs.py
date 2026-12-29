#!/usr/bin/env python3
"""ctx_memfs — MemFS из командной строки (ls/cat/write/rm/history/diff/rollback…)."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
from anamnesis import AnamnesisClient, AnamnesisError  # noqa: E402

ENV_FILE = pathlib.Path.home() / ".anamnesis.env"


def _env() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                out[key.strip()] = value.strip()
    except OSError:
        pass
    return out


def _client() -> AnamnesisClient:
    env = _env()
    url = os.environ.get("ANAMNESIS_URL") or env.get("ANAMNESIS_URL") or "http://127.0.0.1:8090"
    token = (os.environ.get("ANAMNESIS_TOKEN") or env.get("ANAMNESIS_TOKEN")
             or env.get("CTXD_TOKEN") or "")
    team = (os.environ.get("ANAMNESIS_TEAM") or env.get("ANAMNESIS_TEAM") or "")
    return AnamnesisClient(url, token=token, timeout=120, team=team or None)


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1))


def cmd_ls(args) -> int:
    res = _client().memfs_tree(prefix=args.prefix, include=args.include,
                               limit=args.limit, offset=args.offset)
    for item in res["items"]:
        rev = "" if item.get("rev") is None else f"r{item['rev']}"
        print(f"{item['path']:<55} {item.get('zone', ''):<10} {rev:<6} {item.get('size_bytes', 0)}")
    print(f"всего {res['total']}; показано {res['count']}; commit {res['commit']}")
    return 0


def cmd_cat(args) -> int:
    res = _client().memfs_read(args.path, args.rev)
    sys.stdout.write(res.get("content", ""))
    return 0


def cmd_write(args) -> int:
    if args.file:
        content = pathlib.Path(args.file).read_text(encoding="utf-8")
    else:
        content = sys.stdin.read()
    res = _client().memfs_write(args.path, content, base_rev=args.base_rev,
                                force=args.force, message=args.message or None)
    print(f"{res.get('action')}: {res.get('path')} r{res.get('rev')} "
          f"blocks={res.get('blocks', '?')} commit={res.get('commit_id', '-')}")
    if args.show:
        print(res.get("content", ""))
    return 0


def cmd_rm(args) -> int:
    res = _client().memfs_delete(args.path, base_rev=args.base_rev,
                                 force=args.force, message=args.message or "")
    print(f"deleted {res.get('deleted', 0)}; rev={res.get('rev')}")
    return 0


def cmd_history(args) -> int:
    res = _client().memfs_history(args.path, limit=args.limit)
    print(f"{res['path']} current r{res['current_rev']} status={res['status']}")
    for row in res["items"]:
        print(f"r{row['rev']:<4} {row['created_at']} {row['source']:<8} "
              f"{row['commit_id']} {row['note']}")
    return 0


def cmd_diff(args) -> int:
    res = _client().memfs_diff(args.path, args.from_rev, args.to_rev, args.context_lines)
    print(f"{res['path']} r{res['from_rev']} → r{res['to_rev']} "
          f"(+{res['added']} / -{res['removed']})")
    print(res["diff"])
    return 0


def cmd_rollback(args) -> int:
    res = _client().memfs_rollback(args.path, args.to, base_rev=args.base_rev,
                                   force=args.force, message=args.message or None)
    print(f"{res.get('action')}: rev={res.get('rev')} commit={res.get('commit_id')}")
    return 0


def cmd_search(args) -> int:
    res = _client().memfs_search(args.query, path=args.path, limit=args.limit)
    for item in res["items"]:
        print(f"{item['path']}#{item['block_id']}  [{item.get('kind')}] {item['text']}")
    print(f"найдено: {res['count']}")
    return 0


def cmd_export(args) -> int:
    res = _client().memfs_export(args.format, args.scope)
    if args.format == "json":
        data = json.dumps(res, ensure_ascii=False, indent=1).encode("utf-8")
        target = args.output or "-"
    else:
        data = res["data"]
        target = args.output or res.get("filename") or "memfs-export.bin"
    if target == "-":
        sys.stdout.buffer.write(data)
    else:
        pathlib.Path(target).write_bytes(data)
        print(f"записано {target} ({len(data)} байт)")
    return 0


def _raw_import(client: AnamnesisClient, archive: str, ctype: str,
                mode: str, base_commit: int | None, force: bool,
                dry_run: bool, message: str) -> dict:
    params = {"mode": mode, "force": str(force).lower(),
              "dry_run": str(dry_run).lower(), "message": message}
    if base_commit is not None:
        params["base_commit"] = base_commit
    url = client.base_url + "/memfs/import?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=pathlib.Path(archive).read_bytes(),
                                 method="POST", headers={
                                     "Content-Type": ctype,
                                     "X-Context-Token": client.token,
                                     "Authorization": f"Bearer {client.token}"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cmd_import(args) -> int:
    client = _client()
    if args.archive:
        ctype = args.content_type or ("application/zip" if args.archive.endswith(".zip")
                                      else "application/x-tar")
        res = _raw_import(client, args.archive, ctype, args.mode, args.base_commit,
                          args.force, args.dry_run, args.message or "")
    else:
        files = []
        for name in args.files:
            files.append({"path": name.replace("\\", "/"),
                          "content": pathlib.Path(name).read_text(encoding="utf-8")})
        res = client.memfs_import(files, mode=args.mode, base_commit=args.base_commit,
                                  force=args.force, dry_run=args.dry_run,
                                  message=args.message or None)
    _print_json(res)
    return 0


def cmd_verify_git(args) -> int:
    client = _client()
    res = client.memfs_export("git-bare-tar", args.scope)
    with tempfile.TemporaryDirectory(prefix="memfs-git-") as td:
        path = pathlib.Path(td) / "repo.tar.gz"
        path.write_bytes(res["data"])
        with tarfile.open(path, "r:gz") as tf:
            tf.extractall(td, filter="data")
        roots = [p for p in pathlib.Path(td).iterdir() if p.name.endswith(".git")]
        if len(roots) != 1:
            print(f"ожидался один .git, найдено {len(roots)}", file=sys.stderr)
            return 1
        repo = str(roots[0])
        rc = 0
        for argv in (["git", "--git-dir", repo, "fsck", "--full"],
                     ["git", "--git-dir", repo, "log", "--format=%h %s", "main"]):
            done = subprocess.run(argv, capture_output=True, text=True)
            sys.stdout.write(done.stdout)
            sys.stderr.write(done.stderr)
            rc = rc or done.returncode
        print(f"commit={res.get('commit')} tree_hash={res.get('tree_hash')}")
        return 0 if rc == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="ctx_memfs", description="MemFS Anamnesis")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ls")
    p.add_argument("prefix", nargs="?", default="")
    p.add_argument("--include", default="docs,service")
    p.add_argument("--limit", type=int, default=500)
    p.add_argument("--offset", type=int, default=0)
    p.set_defaults(func=cmd_ls)
    p = sub.add_parser("cat")
    p.add_argument("path")
    p.add_argument("--rev", type=int, default=None)
    p.set_defaults(func=cmd_cat)
    p = sub.add_parser("write")
    p.add_argument("path")
    p.add_argument("--file", default="")
    p.add_argument("--base-rev", dest="base_rev", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--message", default="")
    p.add_argument("--show", action="store_true")
    p.set_defaults(func=cmd_write)
    p = sub.add_parser("rm")
    p.add_argument("path")
    p.add_argument("--base-rev", dest="base_rev", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--message", default="")
    p.set_defaults(func=cmd_rm)
    p = sub.add_parser("history")
    p.add_argument("path")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_history)
    p = sub.add_parser("diff")
    p.add_argument("path")
    p.add_argument("--from", dest="from_rev", type=int, default=0)
    p.add_argument("--to", dest="to_rev", type=int, default=0)
    p.add_argument("--context-lines", dest="context_lines", type=int, default=3)
    p.set_defaults(func=cmd_diff)
    p = sub.add_parser("rollback")
    p.add_argument("path")
    p.add_argument("--to", type=int, required=True)
    p.add_argument("--base-rev", dest="base_rev", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--message", default="")
    p.set_defaults(func=cmd_rollback)
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--path", default="")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_search)
    p = sub.add_parser("export")
    p.add_argument("--format", default="json")
    p.add_argument("--scope", default="docs")
    p.add_argument("-o", "--output", default="")
    p.set_defaults(func=cmd_export)
    p = sub.add_parser("import")
    p.add_argument("files", nargs="*")
    p.add_argument("--archive", default="")
    p.add_argument("--content-type", dest="content_type", default="")
    p.add_argument("--mode", default="merge")
    p.add_argument("--base-commit", dest="base_commit", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--message", default="")
    p.set_defaults(func=cmd_import)
    p = sub.add_parser("verify-git")
    p.add_argument("--scope", default="docs")
    p.set_defaults(func=cmd_verify_git)
    args = ap.parse_args()
    try:
        return args.func(args)
    except AnamnesisError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
