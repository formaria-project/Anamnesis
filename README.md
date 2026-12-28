<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <img src="assets/anamnesis-banner.png" alt="Anamnesis" width="100%">
</p>

# Anamnesis

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](requirements.txt)
[![CI](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml/badge.svg)](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml)

Anamnesis is a self-hosted long-term memory service for LLM agents. It stores
facts, decisions, constraints, profiles, timelines and session history, then
returns a compact context block that fits the current request's token budget.
The same service works as personal memory or as shared memory for a small team.

## Features

- **Hybrid retrieval with a token budget.** Full-text search, vector similarity,
  entity lookup and an optional graph signal are merged with Reciprocal Rank
  Fusion. `/recall` applies per-topic caps, removes near-duplicates and ranks
  the rest for the current prompt, so the assembled context fits the budget.
- **Memory that ages well.** Facts, decisions and constraints carry kinds,
  pinning, TTL, review dates, provenance, version history, rollback and
  superseding. A typed knowledge graph adds conflict cards; profiles and a dated
  timeline record people and events.
- **MemFS and code understanding.** Markdown documents live in the database
  with revisions, diffs, search, import/export and derived facts. The code index
  provides symbols, references, call graphs, impact analysis and token-budgeted
  code context.
- **Teams and storage.** Personal profiles and shared team spaces share one
  memory model with roles and scopes; each store gets its own SQLite file or
  PostgreSQL schema. PostgreSQL 16 + pgvector is the production backend, with a
  separate test suite and a `postgres` CI job. Standalone SQLite remains the
  default and rollback path.
- **Ingestion and clients.** Write facts synchronously, send batches through the
  `/ingest` queue, or feed documents and code through connectors. The HTTP API,
  stdio MCP server, Python and JavaScript SDKs, CLI and examples cover agent and
  application integration; the `pre_llm_call` hook pulls memory into a prompt.

## Quick start

Python 3.12+ is required.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

export CONTEXTD_BACKEND=sqlite
export CONTEXTD_DB="$PWD/data/context.db"
export CONTEXTD_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

uvicorn --app-dir server contextd:app --host 127.0.0.1 --port 8090
```

In another terminal:

```bash
curl -s http://127.0.0.1:8090/health

curl -s -X POST http://127.0.0.1:8090/remember \
  -H "X-Context-Token: $CONTEXTD_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project/queue","kind":"decision","text":"The order queue uses at-least-once delivery."}'

curl -s -G http://127.0.0.1:8090/recall \
  -H "X-Context-Token: $CONTEXTD_TOKEN" \
  --data-urlencode 'q=order queue delivery' --data-urlencode 'budget=500'
```

`/recall` returns `items`, the assembled `context`, and metrics such as
`tokens_est`, `budget` and `dropped`. Interactive API documentation is available
at `http://127.0.0.1:8090/docs` while the service is running.

### PostgreSQL

```bash
export CONTEXTD_BACKEND=postgres
export CONTEXTD_PG_DSN='postgresql://contextd:CHANGE_ME@127.0.0.1:5433/contextd'
export CONTEXTD_TOKEN='CHANGE_ME'
```

An example PostgreSQL 16 + pgvector setup is in
[`deploy/postgres.compose.yml`](deploy/postgres.compose.yml). To move an
existing SQLite database, make a consistent snapshot first and run:

```bash
CONTEXTD_PG_DSN="$CONTEXTD_PG_DSN" python scripts/migrate_sqlite_to_pg.py \
  --sqlite data/context.db
```

Systemd examples are provided in [`deploy/contextd.service`](deploy/contextd.service)
and [`deploy/contextd.env.example`](deploy/contextd.env.example).

## Configuration

The main environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `CONTEXTD_BACKEND` | `sqlite` | Storage backend: `sqlite` or `postgres` |
| `CONTEXTD_DB` | `/srv/contextd/context.db` | SQLite database path |
| `CONTEXTD_PG_DSN` | — | PostgreSQL connection string |
| `CONTEXTD_TOKEN` | — | `X-Context-Token` / `Authorization: Bearer` token |
| `CONTEXTD_TENANT_DIR` | `<CONTEXTD_DB directory>/tenants` | Directory for named tenants' SQLite files |
| `CONTEXTD_EMBED_URL` | — | OpenAI-compatible `/v1/embeddings` endpoint |
| `CONTEXTD_EMBED_MODEL`, `CONTEXTD_EMBED_DIM` | `bge-m3`, `1024` | Embedding model and dimension |
| `CONTEXTD_BUDGET` | `800` | Default token budget |
| `CONTEXTD_GRAPH_W` | `0` | Weight of the graph signal in recall; `0` disables it |
| `CONTEXTD_LLM_URL`, `CONTEXTD_LLM_MODEL` | — | OpenAI-compatible chat endpoint and model |
| `CONTEXTD_LLM_API_KEY` | — | Optional provider API key |
| `CONTEXTD_CODE_MAX_FILE_BYTES` | `262144` | Per-file limit for code indexing |

The full list is in [`server/contextd.py`](server/contextd.py). Keep secrets in
an environment file outside the repository and set restrictive permissions.
An empty `CONTEXTD_TOKEN` disables token checks; the service then refuses to
start with a non-loopback `--host` and is intended only for tests or local use.
For remote access, use a TLS-terminating reverse proxy or a private network.

## SDK

Python and JavaScript clients are dependency-free and use only the HTTP API:

```python
import os
import sys

sys.path.insert(0, "sdk/python")

from anamnesis import AnamnesisClient

client = AnamnesisClient("http://127.0.0.1:8090", token=os.environ["CONTEXTD_TOKEN"])
client.remember("The order queue uses at-least-once delivery.", topic="project/queue", kind="decision")
result = client.recall("order queue delivery", budget=500)
print(result["context"])
```

See [`sdk/README.md`](sdk/README.md) for the API reference, connectors, team
spaces and platform operations. Runnable examples are in
[`examples/README.md`](examples/README.md); a small synthetic comparison of a
neutral memory query is in
[`examples/neutral-benchmark.md`](examples/neutral-benchmark.md).

## Ingestion and client integration

`/remember` and `/remember_bulk` store facts synchronously; `/ingest` accepts
batches and lets a background worker compute embeddings; document and code
connectors send files over HTTP. An agent can pull memory with the
`pre_llm_call` hook
([`clients/contextd_hook.py`](clients/contextd_hook.py)) or use the stdio MCP
server ([`server/contextd_mcp.py`](server/contextd_mcp.py)). Request shapes,
SDK examples and the integration contract are in
[docs/ingestion.md](docs/ingestion.md).

## Project layout

| Path | Contents |
|---|---|
| `server/` | HTTP API, MCP server, PostgreSQL storage, MemFS, graph and LLM helpers |
| `docs/` | Architecture, API, retrieval, storage and operating guides |
| `sdk/python/`, `sdk/javascript/` | Dependency-free Python and JavaScript clients |
| `scripts/` | CLI helpers and the SQLite → PostgreSQL migrator |
| `clients/` | Minimal recall hook and shell client |
| `deploy/` | systemd, environment and PostgreSQL compose examples |
| `examples/` | Synthetic memory examples |
| `tests/` | SQLite, SDK, API and PostgreSQL integration tests |

## Documentation

Start with [architecture](docs/architecture.md) for components and data flows,
[HTTP API](docs/api.md) for endpoints and response shapes,
[retrieval](docs/retrieval.md) for channels and RRF, [storage](docs/storage.md)
for the SQLite schema and migrations, and
[PostgreSQL + pgvector](docs/postgres.md) for the other backend, search settings
and tenants.

The rest of the guides cover [graph and LLM consolidation](docs/graph-llm.md),
[code understanding](docs/code.md), [profiles and timeline](docs/profile-timeline.md),
[MemFS](docs/memfs.md), [teams](docs/teamwork.md) and
[platform](docs/platform.md). For day-to-day work, see
[writing memory](docs/writing.md), [ingestion and client integration](docs/ingestion.md),
[operations](docs/ops.md) and [updating](docs/update.md).

SDK reference, examples and project policies live in
[`sdk/README.md`](sdk/README.md), [`examples/README.md`](examples/README.md),
[`CONTRIBUTING.md`](CONTRIBUTING.md), [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md),
[`SECURITY.md`](SECURITY.md), [`CHANGELOG.md`](CHANGELOG.md) and
[`RELEASE_NOTES.md`](RELEASE_NOTES.md); the running service exposes OpenAPI at
`/docs` and `/openapi.json`.

## Development

```bash
pip install -r requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

`pytest -q` covers SQLite. `tests/test_postgres_backend.py` needs a separate test
database whose name contains `test`, plus `CONTEXTD_BACKEND=postgres` and
`CONTEXTD_TEST_PG_DSN`:

```bash
CONTEXTD_BACKEND=postgres \
CONTEXTD_TEST_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd_test' \
pytest -q tests/test_postgres_backend.py
```

Never run the migrator or tests against a production database.

## License

AGPL-3.0-or-later with the additional terms under §7 — see [LICENSE](LICENSE).
