"""РћР±С‰Р°СЏ РѕР±РІСЏР·РєР° С‚РµСЃС‚РѕРІ: РёР·РѕР»РёСЂРѕРІР°РЅРЅР°СЏ Р‘Р”, РїРѕРґРЅСЏС‚РѕРµ РїСЂРёР»РѕР¶РµРЅРёРµ, С‡РёСЃС‚С‹Р№ СЃС‚Р°СЂС‚.

РњРѕРґСѓР»СЊ С‡РёС‚Р°РµС‚ РѕРєСЂСѓР¶РµРЅРёРµ РЅР° РёРјРїРѕСЂС‚Рµ, РїРѕСЌС‚РѕРјСѓ РїРµСЂРµРјРµРЅРЅС‹Рµ РІС‹СЃС‚Р°РІР»СЏСЋС‚СЃСЏ Р·РґРµСЃСЊ вЂ”
pytest РёРјРїРѕСЂС‚РёСЂСѓРµС‚ conftest СЂР°РЅСЊС€Рµ С‚РµСЃС‚РѕРІС‹С… РјРѕРґСѓР»РµР№.
"""
import os
import pathlib
import shutil
import sys
import tempfile

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "server"))

_TMP = tempfile.mkdtemp(prefix="anamnesis-test-")
os.environ["ANAMNESIS_DB"] = os.path.join(_TMP, "context.db")
os.environ["ANAMNESIS_TOKEN"] = ""
# Пустой токен теперь требует явного opt-in; тесты работают в открытом
# тестовом режиме и не должны упираться в rate limit, проверяемый отдельно.
os.environ["ANAMNESIS_ALLOW_INSECURE"] = "1"
os.environ["ANAMNESIS_RATE_LIMIT"] = "0"
os.environ.pop("ANAMNESIS_EMBED_URL", None)
# PostgreSQL integration tests opt in explicitly:
#   ANAMNESIS_BACKEND=postgres ANAMNESIS_TEST_PG_DSN=... pytest tests/test_postgres_backend.py
if os.environ.get("ANAMNESIS_BACKEND") == "postgres":
    os.environ.setdefault("ANAMNESIS_PG_DSN", os.environ.get("ANAMNESIS_TEST_PG_DSN", ""))
    from urllib.parse import unquote, urlsplit
    _pg_name = unquote(urlsplit(os.environ.get("ANAMNESIS_PG_DSN", "")).path).lstrip("/")
    if _pg_name in ("", "anamnesis", "postgres") or "test" not in _pg_name:
        raise RuntimeError(
            "refusing destructive PostgreSQL tests: database name must contain "
            f"'test' (got {_pg_name!r}); use ANAMNESIS_TEST_PG_DSN")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import anamnesis  # noqa: E402


def _wipe() -> None:
    con = anamnesis._conn()
    try:
        # Задачи этапа 4 чистятся до facts/platform_*: внешние ключи ссылаются
        # на проекты, задачи, сессии и факты, а события — на задачи/проекты.
        con.execute("DELETE FROM work_fact_link")
        con.execute("DELETE FROM work_event")
        con.execute("DELETE FROM work_task_session")
        con.execute("DELETE FROM work_dependency")
        con.execute("DELETE FROM work_task")
        con.execute("DELETE FROM work_session")
        con.execute("DELETE FROM work_project")
        con.execute("DELETE FROM timeline_fact")
        con.execute("DELETE FROM timeline_event")
        con.execute("DELETE FROM profile_slot")
        con.execute("DELETE FROM memfs_block")
        con.execute("DELETE FROM memfs_revision")
        con.execute("DELETE FROM memfs_commit")
        con.execute("DELETE FROM memfs_doc")
        con.execute("DELETE FROM facts")
        con.execute("DELETE FROM fact_meta")
        con.execute("DELETE FROM fact_keys")
        con.execute("DELETE FROM fact_entity")
        con.execute("DELETE FROM fact_hash")
        con.execute("DELETE FROM ingest_queue")
        # История версий живёт отдельными таблицами: без чистки тест истории
        # видит версии предыдущего теста и «путается» в id и статусах.
        con.execute("DELETE FROM source_version")
        con.execute("DELETE FROM version_chunk")
        con.execute("DELETE FROM meta WHERE key LIKE 'rollback:%'")
        # Связи и журналы этапа 4: без чистки тест видит чужие решения.
        con.execute("DELETE FROM fact_link")
        con.execute("DELETE FROM consolidation_log")
        con.execute("DELETE FROM maintenance_log")
        # Граф, конфликты и LLM-аудит: иначе id/узлы предыдущего теста
        # попадают в выборки следующего (особенно в статистику графа).
        con.execute("DELETE FROM graph_edge")
        con.execute("DELETE FROM graph_node")
        con.execute("DELETE FROM fact_conflict")
        con.execute("DELETE FROM llm_job")
        con.execute("DELETE FROM code_edge")
        con.execute("DELETE FROM code_symbol")
        con.execute("DELETE FROM code_file")
        con.execute("DELETE FROM code_repo")
        # Аутентификация этапа 3: сессии, аудит, OIDC-потоки, identity и
        # аккаунты чистятся до профилей/команд, чтобы не оставалось сирот.
        con.execute("DELETE FROM platform_auth_flow")
        con.execute("DELETE FROM platform_auth_event")
        con.execute("DELETE FROM platform_session")
        con.execute("DELETE FROM platform_identity")
        con.execute("DELETE FROM platform_account")
        con.execute("DELETE FROM platform_group_map")
        con.execute("DELETE FROM platform_policy")
        con.execute("DELETE FROM platform_member")
        con.execute("DELETE FROM platform_profile")
        con.execute("DELETE FROM platform_team")
        con.execute("DELETE FROM platform_token")
        if anamnesis.BACKEND == "postgres":
            tenant_rows = con.execute(
                "SELECT slug FROM platform_tenant WHERE slug<>'default'").fetchall()
            for tr in tenant_rows:
                schema = anamnesis._tenant_schema(tr["slug"])
                con.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        con.execute("DELETE FROM platform_tenant WHERE slug<>'default'")
        if not con.execute(
            "SELECT 1 FROM platform_tenant WHERE slug='default'").fetchone():
            anamnesis._seed_platform(con)
        con.execute("DELETE FROM meta WHERE key LIKE 'llm_dream%'")
        con.execute("DELETE FROM meta WHERE key LIKE 'memfs:%'")
        try:
            con.execute("DELETE FROM fact_vec")
        except Exception:
            pass
        if anamnesis.BACKEND == "postgres":
            try:
                con.execute("DELETE FROM fact_search")
            except Exception:
                pass
        else:
            con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
        con.commit()
    finally:
        con.close()
    anamnesis._TENANT_READY.clear()
    if anamnesis.BACKEND == "sqlite":
        shutil.rmtree(anamnesis.TENANT_DIR, ignore_errors=True)


@pytest.fixture()
def client():
    with TestClient(anamnesis.app) as c:
        _wipe()
        yield c


@pytest.fixture()
def mod():
    return anamnesis
