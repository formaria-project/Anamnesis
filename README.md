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

- **Hybrid retrieval** — full-text search, vector similarity, entity and
  optional graph signals are merged with Reciprocal Rank Fusion.
- **Token-budgeted context** — `/recall` returns clean, ranked context for a
  prompt, with per-topic caps, near-duplicate removal and priority.
- **Memory lifecycle** — record kinds, pinning, TTL, review, provenance,
  version history, rollback and superseding.
- **Structured memory** — a typed knowledge graph with conflict cards, profile
  slots and a dated timeline.
- **MemFS** — canonical Markdown documents stored in the database, with
  revisions, diff, search, import/export and derived facts.
- **Code understanding** — symbol indexing, references, call graphs, impact
  analysis and token-budgeted code context.
- **Teams** — personal profiles and shared team spaces, roles and scopes, with
  an isolated SQLite file or PostgreSQL schema per store.
- **Two backends** — PostgreSQL 16 with pgvector is the production backend,
  tested separately and in the `postgres` CI job; standalone SQLite remains
  the default and rollback path.
- **Ingestion** — synchronous writes, an asynchronous `/ingest` queue, document
  and code connectors, a prompt-injection hook and session transcription.
- **Integrations** — HTTP API, MCP server, Python and JavaScript SDKs, a CLI
  and examples.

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
| `CONTEXTD_BACKEND` | `sqlite` | `sqlite` or `postgres` |
| `CONTEXTD_DB` | `/srv/contextd/context.db` | SQLite database path |
| `CONTEXTD_PG_DSN` | — | PostgreSQL connection string |
| `CONTEXTD_TOKEN` | — | `X-Context-Token` / `Authorization: Bearer` token |
| `CONTEXTD_TENANT_DIR` | next to `CONTEXTD_DB` | SQLite files for named tenants |
| `CONTEXTD_EMBED_URL` | — | OpenAI-compatible `/v1/embeddings` endpoint |
| `CONTEXTD_EMBED_MODEL`, `CONTEXTD_EMBED_DIM` | `bge-m3`, `1024` | Embedding model and dimension |
| `CONTEXTD_BUDGET` | `800` | Default token budget |
| `CONTEXTD_GRAPH_W` | `0` | Weight of the graph signal in recall; `0` disables it |
| `CONTEXTD_LLM_URL`, `CONTEXTD_LLM_MODEL` | — | OpenAI-compatible chat endpoint and model |
| `CONTEXTD_LLM_API_KEY` | — | Optional provider API key |
| `CONTEXTD_CODE_MAX_FILE_BYTES` | `262144` | Per-file limit for code indexing |

The full list is in [`server/contextd.py`](server/contextd.py). Keep secrets in
an environment file outside the repository and set restrictive permissions.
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

Anamnesis is empty until a client writes to it. `/remember` and `/remember_bulk`
store facts synchronously; `/ingest` accepts batches and lets a background worker
compute embeddings; document and code connectors send files over HTTP. An agent
can pull memory with the `pre_llm_call` hook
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

The 15 guides in `docs/`:

**Architecture and API**

- [Architecture](docs/architecture.md) — components and data flows.
- [HTTP API](docs/api.md) — every endpoint, parameter and response shape.
- [Retrieval](docs/retrieval.md) — channels, RRF, budget filters and the hook.
- [Storage](docs/storage.md) — SQLite schema, migrations and invariants.
- [Graph and LLM consolidation](docs/graph-llm.md) — knowledge graph, conflicts and optional LLM jobs.
- [Code understanding](docs/code.md) — code index, navigation and context.
- [Profile and timeline](docs/profile-timeline.md) — profile slots and dated events.
- [MemFS](docs/memfs.md) — Markdown documents stored in the database.
- [Teams](docs/teamwork.md) and [platform](docs/platform.md) — profiles, shared spaces, tokens and tenants.

**Using and operating**

- [Writing memory](docs/writing.md) — what to store and how to avoid secrets.
- [Ingestion and client integration](docs/ingestion.md) — the queue, connectors, hook and MCP.
- [PostgreSQL + pgvector](docs/postgres.md) — enabling PostgreSQL, search settings and tenants.
- [Operations](docs/ops.md) — install, diagnostics, backups and tuning.
- [Updating](docs/update.md) — safe upgrade and rollback.

**More**

- [`sdk/README.md`](sdk/README.md) — Python/JavaScript SDK reference.
- [`examples/README.md`](examples/README.md) — example workflows and the neutral benchmark.
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — development and review rules.
- [`SECURITY.md`](SECURITY.md) — vulnerability reporting and security model.
- [`CHANGELOG.md`](CHANGELOG.md) — release notes.
- [`RELEASE_NOTES.md`](RELEASE_NOTES.md) — notes for version 0.0.1.
- `/docs` and `/openapi.json` — the running service's OpenAPI documentation.

## Development

```bash
pip install -r requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

The default `pytest -q` run covers SQLite; the PostgreSQL module is skipped
unless a separate test DSN is supplied. PostgreSQL is the production backend
and is tested separately on a disposable database and in the `postgres` CI
job. A skipped PostgreSQL module in that local run is not a statement that
PostgreSQL is untested.

PostgreSQL integration tests require a separate database whose name contains
`test`:

```bash
CONTEXTD_BACKEND=postgres \
CONTEXTD_TEST_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd_test' \
pytest -q tests/test_postgres_backend.py
```

Never run the migrator or tests against a production database.

## License

AGPL-3.0-or-later — see [LICENSE](LICENSE).
