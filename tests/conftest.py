"""РћР±С‰Р°СЏ РѕР±РІСЏР·РєР° С‚РµСЃС‚РѕРІ: РёР·РѕР»РёСЂРѕРІР°РЅРЅР°СЏ Р‘Р”, РїРѕРґРЅСЏС‚РѕРµ РїСЂРёР»РѕР¶РµРЅРёРµ, С‡РёСЃС‚С‹Р№ СЃС‚Р°СЂС‚.

РњРѕРґСѓР»СЊ С‡РёС‚Р°РµС‚ РѕРєСЂСѓР¶РµРЅРёРµ РЅР° РёРјРїРѕСЂС‚Рµ, РїРѕСЌС‚РѕРјСѓ РїРµСЂРµРјРµРЅРЅС‹Рµ РІС‹СЃС‚Р°РІР»СЏСЋС‚СЃСЏ Р·РґРµСЃСЊ вЂ”
pytest РёРјРїРѕСЂС‚РёСЂСѓРµС‚ conftest СЂР°РЅСЊС€Рµ С‚РµСЃС‚РѕРІС‹С… РјРѕРґСѓР»РµР№.
"""
import os
import pathlib
import sys
import tempfile

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "server"))

_TMP = tempfile.mkdtemp(prefix="contextd-test-")
os.environ["CONTEXTD_DB"] = os.path.join(_TMP, "context.db")
os.environ["CONTEXTD_TOKEN"] = ""
os.environ.pop("CONTEXTD_EMBED_URL", None)
# PostgreSQL integration tests opt in explicitly:
#   CONTEXTD_BACKEND=postgres CONTEXTD_TEST_PG_DSN=... pytest tests/test_postgres_backend.py
if os.environ.get("CONTEXTD_BACKEND") == "postgres":
    os.environ.setdefault("CONTEXTD_PG_DSN", os.environ.get("CONTEXTD_TEST_PG_DSN", ""))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import contextd  # noqa: E402


def _wipe() -> None:
    con = contextd._conn()
    try:
        con.execute("DELETE FROM facts")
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
        con.execute("DELETE FROM meta WHERE key LIKE 'llm_dream%'")
        try:
            con.execute("DELETE FROM fact_vec")
        except Exception:
            pass
        con.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
        con.commit()
    finally:
        con.close()


@pytest.fixture()
def client():
    with TestClient(contextd.app) as c:
        _wipe()
        yield c


@pytest.fixture()
def mod():
    return contextd
