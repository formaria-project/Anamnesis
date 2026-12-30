#!/usr/bin/env python3
"""auth_admin — локальное администрирование аккаунтов Anamnesis (этап 3).

Работает напрямую с БД default-хранилища (SQLite или PostgreSQL): нужен,
когда войти через веб-консоль ещё нельзя (bootstrap первого root) или когда
администратор заблокирован. Для обычной работы используйте `/platform/...`
API-токеном root или саму консоль.

Перед запуском задайте те же ANAMNESIS_* переменные, что и сервису:
    set -a; . /etc/anamnesis/anamnesis.env; set +a
    python3 scripts/auth_admin.py bootstrap --username admin

Или укажите файл окружения: ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env.
Пароль не передавайте в командной строке без необходимости (он виден в
списке процессов); используйте интерактивный ввод или --password-stdin.
Сгенерированный пароль печатается один раз.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


def _load_env_file() -> None:
    """Загрузить KEY=VALUE из ANAMNESIS_ENV_FILE до импорта anamnesis."""
    path = os.environ.get("ANAMNESIS_ENV_FILE", "").strip()
    if not path:
        return
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise SystemExit(f"не удалось прочитать ANAMNESIS_ENV_FILE: {exc}")
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key.startswith("ANAMNESIS_"):
            os.environ.setdefault(key, value)


_load_env_file()

import anamnesis  # noqa: E402
import auth  # noqa: E402


class CliError(Exception):
    pass


_AUTH_MESSAGES = {
    "account already exists": "аккаунт с таким именем уже существует",
    "profile already exists": "профиль уже существует",
    "identity already linked": "identity уже привязана",
    "account not found": "аккаунт не найден",
    "group map already exists": "правило уже существует",
    "group map not found": "правило не найдено",
}


def _auth_message(exc: Exception) -> str:
    """Понятный русский текст для частых AuthError; прочие — как есть."""
    return _AUTH_MESSAGES.get(str(exc), str(exc))


def _audit(con, kind: str, **kwargs) -> None:
    auth.audit_event(con, kind, actor_name="cli", **kwargs)


def _read_password(args, *, allow_none: bool, generate_default: bool):
    """Вернуть (пароль | None, сгенерирован ли, откуда)."""
    if getattr(args, "no_password", False):
        if not allow_none:
            raise CliError("--no-password здесь недопустим")
        return None, False, "none"
    if getattr(args, "password", None):
        return args.password, False, "введён в аргументах"
    if getattr(args, "password_stdin", False):
        value = sys.stdin.readline().rstrip("\r\n")
        if not value:
            raise CliError("--password-stdin: пустой ввод")
        return value, False, "stdin"
    if getattr(args, "generate", False):
        return auth.generate_password(), True, "сгенерирован"
    if sys.stdin.isatty():
        first = getpass.getpass("Пароль: ")
        second = getpass.getpass("Повторите пароль: ")
        if first != second:
            raise CliError("пароли не совпадают")
        if not first:
            if allow_none:
                return None, False, "none"
            raise CliError("пустой пароль")
        return first, False, "интерактивный ввод"
    if allow_none and generate_default:
        return None, False, "none"
    if generate_default:
        return auth.generate_password(), True, "сгенерирован"
    raise CliError("пароль не задан: используйте --password/--password-stdin "
                   "или запустите в терминале")


def _active_root_count(con) -> int:
    return int(con.execute(
        "SELECT count(*) AS c FROM platform_account a "
        "JOIN platform_profile p ON p.slug=a.profile_slug "
        "WHERE a.is_root=1 AND a.status='active' AND p.status='active'"
    ).fetchone()["c"])


def _guard_last_root(con, target, *, new_status: str | None = None,
                     new_root: bool | None = None, force: bool = False) -> None:
    if not (target["is_root"] and target["status"] == "active"
            and target["profile_status"] == "active"):
        return
    losing = ((new_status is not None and new_status != "active")
              or (new_root is False))
    if losing and _active_root_count(con) <= 1 and not force:
        raise CliError(
            "это последний активный root-аккаунт; сначала создайте/включите "
            "другой root или укажите --force")


def _account_by_username(con, username: str):
    row = auth.get_account_by_username(con, username)
    if row is None:
        raise CliError(f"аккаунт {username!r} не найден")
    return row


def _print_account(account: dict) -> None:
    print(f"id={account['id']} username={account['username']} "
          f"profile={account['profile']} root={'yes' if account['is_root'] else 'no'} "
          f"status={account['status']} password={'yes' if account['has_password'] else 'no'}")


def _cmd_bootstrap(args) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        existing = con.execute(
            "SELECT id, username FROM platform_account WHERE is_root=1 "
            "ORDER BY id LIMIT 1").fetchone()
        if existing is not None and not args.force:
            raise CliError(
                f"root-аккаунт уже существует ({existing['username']}); "
                "используйте account/create или --force")
        password, generated, source = _read_password(
            args, allow_none=False, generate_default=True)
        try:
            created = auth.create_account(
                con, args.username, password, email=args.email,
                display_name=args.display_name, is_root=True, root_source="local")
        except auth.AuthError as exc:
            raise CliError(_auth_message(exc))
        except Exception as exc:  # IntegrityError и т.п.
            raise CliError(f"не удалось создать аккаунт: {type(exc).__name__}")
        account_id = created["id"]
        _audit(con, "account_create", account_id=account_id,
               subject=created["username"], detail="cli;bootstrap")
        _audit(con, "root_grant", account_id=account_id,
               subject=created["username"], detail="cli;bootstrap")
    finally:
        con.close()
    try:
        anamnesis._ensure_tenant_store(created["profile_tenant"])
    except Exception as exc:
        con = anamnesis._control_conn()
        try:
            auth.delete_account(con, account_id)
        finally:
            con.close()
        raise CliError(f"не удалось создать хранилище профиля: {type(exc).__name__}")
    print(f"Создан root-аккаунт {created['username']!r} (id={account_id}, "
          f"profile={created['profile']}).")
    if generated:
        print(f"Пароль (показывается один раз): {password}")
    else:
        print(f"Пароль задан ({source}).")
    return 0


def _cmd_account_create(args) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        password, generated, source = _read_password(
            args, allow_none=True, generate_default=True)
        try:
            created = auth.create_account(
                con, args.username, password, email=args.email,
                display_name=args.display_name, is_root=bool(args.root),
                root_source="local")
        except auth.AuthError as exc:
            raise CliError(_auth_message(exc))
        except Exception as exc:
            raise CliError(f"не удалось создать аккаунт: {type(exc).__name__}")
        account_id = created["id"]
        _audit(con, "account_create", account_id=account_id,
               subject=created["username"], detail="cli")
        if created["is_root"]:
            _audit(con, "root_grant", account_id=account_id,
                   subject=created["username"], detail="cli")
    finally:
        con.close()
    try:
        anamnesis._ensure_tenant_store(created["profile_tenant"])
    except Exception as exc:
        con = anamnesis._control_conn()
        try:
            auth.delete_account(con, account_id)
        finally:
            con.close()
        raise CliError(f"не удалось создать хранилище профиля: {type(exc).__name__}")
    _print_account(created)
    if password is None:
        print("Локальный пароль не задан: вход возможен только через OIDC.")
    elif generated:
        print(f"Пароль (показывается один раз): {password}")
    else:
        print(f"Пароль задан ({source}).")
    return 0


def _cmd_account_list(args) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        items = auth.list_accounts(con, limit=500)
    finally:
        con.close()
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
    else:
        for item in items:
            _print_account(item)
    return 0


def _cmd_account_passwd(args) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        target = _account_by_username(con, args.username)
        password, generated, source = _read_password(
            args, allow_none=False, generate_default=True)
        try:
            auth.set_account_password(con, target["id"], password,
                                     revoke_sessions=True)
        except auth.AuthError as exc:
            raise CliError(str(exc))
        _audit(con, "password_reset", account_id=target["id"],
               subject=target["username"],
               detail="cli;generated" if generated else "cli")
    finally:
        con.close()
    print(f"Пароль аккаунта {target['username']!r} изменён; все сессии отозваны.")
    if generated:
        print(f"Пароль (показывается один раз): {password}")
    return 0


def _cmd_account_status(args, enable: bool) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        target = _account_by_username(con, args.username)
        status = "active" if enable else "disabled"
        _guard_last_root(con, target, new_status=status, force=args.force)
        old, _new = auth.update_account(con, target["id"], status=status)
        kind = "account_enable" if enable else "account_disable"
        _audit(con, kind, account_id=target["id"],
               subject=target["username"], detail="cli")
        if not enable and old["status"] == "active":
            _audit(con, "session_revoke_all", account_id=target["id"],
                   subject=target["username"], detail="cli;account_disabled")
    finally:
        con.close()
    print(f"Аккаунт {target['username']!r}: {status}.")
    return 0


def _cmd_account_root(args, grant: bool) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        target = _account_by_username(con, args.username)
        if grant and target["is_root"]:
            print(f"Аккаунт {target['username']!r} уже root.")
            return 0
        if not grant and not target["is_root"]:
            print(f"Аккаунт {target['username']!r} не является root.")
            return 0
        _guard_last_root(con, target, new_root=grant, force=args.force)
        auth.update_account(
            con, target["id"], is_root=bool(grant),
            root_source="local" if grant else "")
        _audit(con, "root_grant" if grant else "root_revoke",
               account_id=target["id"], subject=target["username"],
               detail="cli")
    finally:
        con.close()
    print(f"Аккаунт {target['username']!r}: root={'yes' if grant else 'no'}.")
    return 0


def _cmd_identity_link(args) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        target = _account_by_username(con, args.username)
        try:
            item = auth.link_identity(
                con, target["id"], args.provider, args.subject,
                email=args.email, email_verified=bool(args.email_verified))
        except auth.AuthError as exc:
            raise CliError(str(exc))
        _audit(con, "identity_link", account_id=target["id"],
               provider=item["provider"], subject=item["subject"],
               detail="cli")
    finally:
        con.close()
    print(f"Identity {item['provider']}:{item['subject']} привязана к "
          f"{target['username']!r} (id={item['id']}).")
    return 0


def _cmd_identity_unlink(args) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        target = _account_by_username(con, args.username)
        row = auth.find_identity(con, args.provider, args.subject)
        if row is None or int(row["account_id"]) != int(target["id"]):
            raise CliError("identity не найдена у этого аккаунта")
        auth.unlink_identity(con, target["id"], int(row["id"]))
        _audit(con, "identity_unlink", account_id=target["id"],
               provider=row["provider"], subject=row["subject"], detail="cli")
    finally:
        con.close()
    print(f"Identity {args.provider}:{args.subject} отвязана от "
          f"{target['username']!r}.")
    return 0


def _cmd_sessions(args, revoke: bool) -> int:
    anamnesis.init_db()
    con = anamnesis._control_conn()
    try:
        target = _account_by_username(con, args.username)
        if not revoke:
            items = auth.list_sessions(con, target["id"])
            if args.json:
                print(json.dumps(items, ensure_ascii=False, indent=2))
            else:
                for item in items:
                    print(f"session={item['id']} created={item['created_at']} "
                          f"expires={item['expires_at']} ua={item['user_agent'][:60]}")
            return 0
        if args.session_id:
            ok = auth.revoke_session(con, int(args.session_id),
                                     account_id=target["id"])
            if not ok:
                raise CliError("активная сессия не найдена")
            _audit(con, "session_revoke", account_id=target["id"],
                   subject=target["username"], detail=f"cli;session={args.session_id}")
            print(f"Сессия {args.session_id} отозвана.")
        else:
            count = auth.revoke_all_sessions(con, target["id"])
            _audit(con, "session_revoke_all", account_id=target["id"],
                   subject=target["username"], detail=f"cli;revoked={count}")
            print(f"Отозвано сессий: {count}.")
    finally:
        con.close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auth_admin.py",
        description="Локальное администрирование аккаунтов Anamnesis (SQLite/PostgreSQL)")
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser("bootstrap", help="создать первый локальный root-аккаунт")
    boot.add_argument("--username", required=True)
    boot.add_argument("--email", default="")
    boot.add_argument("--display-name", default="")
    boot.add_argument("--password", default=None, help="не рекомендуется: виден в ps")
    boot.add_argument("--password-stdin", action="store_true")
    boot.add_argument("--force", action="store_true")
    boot.set_defaults(func=_cmd_bootstrap)

    account = sub.add_parser("account", help="управление аккаунтами")
    asub = account.add_subparsers(dest="account_command", required=True)
    create = asub.add_parser("create", help="создать локальный аккаунт")
    create.add_argument("--username", required=True)
    create.add_argument("--email", default="")
    create.add_argument("--display-name", default="")
    create.add_argument("--password", default=None)
    create.add_argument("--password-stdin", action="store_true")
    create.add_argument("--generate", action="store_true")
    create.add_argument("--no-password", action="store_true",
                        help="аккаунт только для OIDC (локальный вход выключен)")
    create.add_argument("--root", action="store_true")
    create.set_defaults(func=_cmd_account_create)
    ls = asub.add_parser("list", help="список аккаунтов")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=_cmd_account_list)
    pw = asub.add_parser("passwd", help="сменить/сбросить пароль и отозвать сессии")
    pw.add_argument("--username", required=True)
    pw.add_argument("--password", default=None)
    pw.add_argument("--password-stdin", action="store_true")
    pw.add_argument("--generate", action="store_true")
    pw.set_defaults(func=_cmd_account_passwd)
    dis = asub.add_parser("disable", help="заблокировать аккаунт и отозвать сессии")
    dis.add_argument("--username", required=True)
    dis.add_argument("--force", action="store_true")
    dis.set_defaults(func=lambda a: _cmd_account_status(a, False))
    en = asub.add_parser("enable", help="разблокировать аккаунт")
    en.add_argument("--username", required=True)
    en.add_argument("--force", action="store_true")
    en.set_defaults(func=lambda a: _cmd_account_status(a, True))

    root = sub.add_parser("root", help="выдать/снять глобальный root")
    rsub = root.add_subparsers(dest="root_command", required=True)
    rg = rsub.add_parser("grant", help="выдать root")
    rg.add_argument("--username", required=True)
    rg.add_argument("--force", action="store_true")
    rg.set_defaults(func=lambda a: _cmd_account_root(a, True))
    rr = rsub.add_parser("revoke", help="снять root")
    rr.add_argument("--username", required=True)
    rr.add_argument("--force", action="store_true")
    rr.set_defaults(func=lambda a: _cmd_account_root(a, False))

    identity = sub.add_parser("identity", help="привязка OIDC identity")
    isub = identity.add_subparsers(dest="identity_command", required=True)
    il = isub.add_parser("link", help="привязать provider/subject к аккаунту")
    il.add_argument("--username", required=True)
    il.add_argument("--provider", required=True)
    il.add_argument("--subject", required=True)
    il.add_argument("--email", default="")
    il.add_argument("--email-verified", action="store_true")
    il.set_defaults(func=_cmd_identity_link)
    iu = isub.add_parser("unlink", help="отвязать provider/subject")
    iu.add_argument("--username", required=True)
    iu.add_argument("--provider", required=True)
    iu.add_argument("--subject", required=True)
    iu.set_defaults(func=_cmd_identity_unlink)

    sess = sub.add_parser("sessions", help="просмотр/отзыв сессий аккаунта")
    ssub = sess.add_subparsers(dest="sessions_command", required=True)
    sl = ssub.add_parser("list", help="список активных сессий")
    sl.add_argument("--username", required=True)
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(func=lambda a: _cmd_sessions(a, False))
    sr = ssub.add_parser("revoke", help="отозвать все сессии или одну")
    sr.add_argument("--username", required=True)
    sr.add_argument("--session-id", type=int, default=None)
    sr.set_defaults(func=lambda a: _cmd_sessions(a, True))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except CliError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("прервано", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
