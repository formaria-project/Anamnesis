<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <img src="assets/anamnesis-banner.png" alt="Anamnesis" width="100%">
</p>

# Anamnesis

Anamnesis is a self-hosted long-term memory service for LLM agents. It stores
facts, decisions, constraints, profiles, timelines, MemFS documents and session
history, then returns a compact context block that fits the current request's
token budget. One instance can serve a single user or a small team; an external
LLM is optional.

**License:** AGPL-3.0-or-later with the additional terms under §7 ·
**Python:** 3.12+ · **Version:** 0.2.0

## Choose your mode

| Mode | Who it is for | How it works |
|---|---|---|
| **Standalone / local** | one user or one agent | one store and one legacy token, `ANAMNESIS_TOKEN`; SQLite by default, or PostgreSQL |
| **Team** | several people and shared spaces | personal profile stores `u_<profile>` and shared team stores `t_<team>`; the `X-Context-Team` header selects a team store for one request |

| Backend | Role | What it provides |
|---|---|---|
| **SQLite** | default and rollback path | one file (`ANAMNESIS_DB`) plus per-tenant files in `ANAMNESIS_TENANT_DIR`; optional vectors via `sqlite-vec`; no separate server |
| **PostgreSQL 16 + pgvector** | production backend | `tsvector` full-text search and `pgvector` HNSW vectors; a separate schema per tenant/store; requires the `vector` and `unaccent` extensions |

One request uses exactly one store — personal or a chosen team. Results from
different stores are not merged. For the model, roles and error codes see
[teamwork.md](docs/teamwork.md) and [platform.md](docs/platform.md); for the
backend comparison see [postgres.md](docs/postgres.md).

## Why Anamnesis

- **One service, no external vector database or queue daemon.** Facts,
  full-text search, vectors, graph and MemFS data live in SQLite or PostgreSQL;
  the ingest worker runs inside the same process. No Qdrant, Redis or message
  broker is required.
- **A hard token budget.** `/recall` merges lexical, vector, entity and optional
  graph channels with Reciprocal Rank Fusion, then applies per-topic caps,
  near-duplicate removal and the `budget`. The response reports `tokens_est`,
  `budget` and `dropped`.
- **Search quality controls.** `/recall` supports an optional `min_score`, a
  query-side stemmer for inflected word forms (works on both SQLite and
  PostgreSQL without rebuilding the FTS index), a diagnostic `vector_reason`
  when the vector channel cannot contribute, and explicit usefulness feedback:
  `POST /feedback` with `useful`/`wrong` shifts a fact's rank within
  `0.5×…1.5×`. Plain `/recall` no longer updates usage unless
  `track_hits=true` is passed. See [docs/retrieval.md](docs/retrieval.md) and
  [docs/api.md](docs/api.md).
- **Event time as well as write time.** An optional `occurred_at` records when
  the event happened, separately from when the fact was stored. `/recall`
  supports `time_basis=occurred`, a `reference_date` for freshness and an
  explicit `occurred_from`/`occurred_to` range; default ranking is unchanged
  (`time_basis=created`). See [docs/api.md](docs/api.md) for the contract.
- **Memory scopes and typed metadata filters.** Facts can carry an optional
  `agent_id`, `episode_id` and flat `metadata` object. `/recall` accepts
  whitelisted filters for them, including typed `metadata.<key>` equality
  (`"true"` and `true` differ), and a read-only `GET /memories` inspector lists
  records with keyset pagination. `/forget` and `/expire` can be narrowed by
  scope. Scopes are logical labels inside one store, not an ACL; see
  [docs/api.md](docs/api.md), [docs/retrieval.md](docs/retrieval.md) and
  [docs/storage.md](docs/storage.md).
- **Extraction policies and categories.** Administrators can publish versioned
  policies for a tenant, team or profile: include/exclude rules, fact limits,
  language, preferred kind/topic, declared categories and extra instructions.
  They are enforced by `session_ingest` (opt-in) and by LLM intake/Dream;
  manual writes still work and only carry category/provenance markup. Nothing
  changes until a policy is published; see [docs/policies.md](docs/policies.md).
- **Memory without prompt-cache invalidation.** The `pre_llm_call` hook inserts
  retrieved memory into the user message, not into the system prompt.
- **Works without an LLM.** `ANAMNESIS_LLM_URL` and `ANAMNESIS_LLM_MODEL` are
  unset by default, so no external LLM requests are made. Embeddings are
  optional too: without `ANAMNESIS_EMBED_URL`, lexical and entity channels keep
  working.
- **Physical isolation for profiles and teams.** Each profile and team has its
  own SQLite file or PostgreSQL schema. Token scopes and the role of a team
  member are checked on every request; there is no per-record ACL inside one
  shared store.

## Quick start (SQLite)

Python 3.12+ is required.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

export ANAMNESIS_BACKEND=sqlite
export ANAMNESIS_DB="$PWD/data/context.db"
export ANAMNESIS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

uvicorn --app-dir server anamnesis:app --host 127.0.0.1 --port 8090
```

In another terminal, with the same `ANAMNESIS_TOKEN` exported:

```bash
curl -s http://127.0.0.1:8090/health

curl -s -X POST http://127.0.0.1:8090/remember \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project/queue","kind":"decision","text":"The order queue uses at-least-once delivery."}'

curl -s -G http://127.0.0.1:8090/recall \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'q=order queue delivery' --data-urlencode 'budget=500'
```

`/recall` returns `items`, the assembled `context`, and metrics such as
`tokens_est`, `budget` and `dropped`. OpenAPI documentation is served at
`http://127.0.0.1:8090/docs` and `/openapi.json`. `ANAMNESIS_TOKEN` is the root
(legacy) token: set it on any public address. An empty token is not accepted
implicitly: the service refuses to start without it unless
`ANAMNESIS_ALLOW_INSECURE=1` is set explicitly. That flag disables token checks
and is intended only for local tests or debugging.

## PostgreSQL 16 + pgvector

PostgreSQL is the production backend. An example with `pgvector/pgvector:pg16`
is in [`deploy/postgres.compose.yml`](deploy/postgres.compose.yml); it publishes
the port only on `127.0.0.1:5433`.

```bash
export ANAMNESIS_BACKEND=postgres
export ANAMNESIS_PG_DSN='postgresql://anamnesis:CHANGE_ME@127.0.0.1:5433/anamnesis'
export ANAMNESIS_TOKEN='CHANGE_ME'
# Run the same uvicorn command as above.
```

To move an existing SQLite database, take a consistent snapshot first and run
the migrator against an **empty target database only**:

```bash
ANAMNESIS_PG_DSN="$ANAMNESIS_PG_DSN" python scripts/migrate_sqlite_to_pg.py \
  --sqlite data/context.db
```

Never point the migrator or tests at a production database. Systemd examples
are in [`deploy/anamnesis.service`](deploy/anamnesis.service) and
[`deploy/anamnesis.env.example`](deploy/anamnesis.env.example); the schema, search
settings and tenant details are in [docs/postgres.md](docs/postgres.md).

## Example: write, update, recall within budget

The repository includes a synthetic example on the fictional Meridian project:
11 records in [`examples/abstract-dataset.json`](examples/abstract-dataset.json),
a question set and reproduction steps in
[`examples/neutral-benchmark.md`](examples/neutral-benchmark.md). One `settings`
record says the request cache TTL is 5 minutes; a later record updates it to
15 minutes. The first `POST /remember` returns `inserted`, the second returns
`superseded`, the old value is retired, and `/recall` returns only the current
one.

On this dataset, with SQLite and no embedder:

| What the agent receives | Records | Estimated tokens |
|---|---:|---:|
| `GET /context` — all active memory | 10 | 456 |
| `GET /recall?q=какой TTL кеша заявок сейчас&budget=120&limit=1` | 1 | 33 |

That is 9 fewer records (−90.0 %) and 423 fewer estimated tokens (−92.8 %);
the stale 5-minute value is absent from both responses. The focused answer is:

```text
- [project-meridian/cache/settings] TTL кеша заявок Meridian составляет 15 минут.  #cache #ttl #load-test
```

This is an illustration of context economy and version retirement on synthetic
data, not an industry benchmark. Tokens are the server's approximate estimate
(`ceil(text length / 3.2)`); results depend on the dataset, `budget`/`limit`
and the absence of an embedder. Details and caveats:
[examples/neutral-benchmark.md](examples/neutral-benchmark.md).

## Team mode in one screen

Team mode is the same server with profiles, teams and platform tokens. The
legacy `ANAMNESIS_TOKEN` acts as root for administration; the full model,
membership rules and error codes are in [docs/teamwork.md](docs/teamwork.md) and
[docs/platform.md](docs/platform.md). Tokens are shown once — save the value.

```bash
export ANAMNESIS_URL=http://127.0.0.1:8090
ROOT_TOKEN="$ANAMNESIS_TOKEN"   # the instance's legacy root token

# 1. Team acme and its shared store t_acme.
curl -s -X POST "$ANAMNESIS_URL/platform/teams" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"acme","name":"Acme"}'

# 2. Alice's profile, her personal store u_alice, and editor membership in acme.
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"alice","name":"Alice","team":"acme","role":"editor"}'

# 3. Alice's token: shown once, save it.
ALICE_TOKEN=$(curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"alice","name":"alice-laptop","role":"editor"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')

# Personal space: no X-Context-Team header.
curl -s "$ANAMNESIS_URL/platform/whoami" -H "X-Context-Token: $ALICE_TOKEN"
# -> profile "alice", space "personal", store "u_alice", tenant "u_alice"

# Shared team space: X-Context-Team selects it for one request.
curl -s "$ANAMNESIS_URL/platform/whoami" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'X-Context-Team: acme'
# -> profile "alice", team "acme", space "team", store "t_acme", role "editor"
```

The same token alternates between stores: `/remember` without the header writes
to `u_alice`; with `X-Context-Team: acme` it writes to `t_acme`. Without a
header the request stays personal. A team store is shared by all its members;
to separate audiences, create another team. API tables, roles and limits are in
[docs/teamwork.md](docs/teamwork.md) and [docs/platform.md](docs/platform.md).

## Accounts and sign-in (stage 3)

The public API stays token-only: a browser session cookie is never accepted by
`/remember`, `/recall` and the other data endpoints, and the account/auth admin
endpoints (`/platform/accounts*`, `/platform/auth/events`, `/platform/group-map*`)
require a root token, not a session. Sign-in for the
future web console is optional and off by default: set `ANAMNESIS_UI=1` to
enable the `/ui/auth/*` login API and server-side sessions. Only this API is
included in stage 3; the `/ui` pages themselves are planned for stage 5.

Local accounts use Argon2id password hashes (`argon2-cffi` in
`requirements.txt`; `requirements-auth.txt` pins the checked versions),
256-bit session tokens stored only as SHA-256 hashes, CSRF checks and
per-account/IP login throttling. [`scripts/auth_admin.py`](scripts/auth_admin.py)
bootstraps the first local root and manages accounts, identities and sessions;
for example:

```bash
export ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env
python3 scripts/auth_admin.py bootstrap --username admin
```

OIDC Authorization Code + PKCE for Authentik is configured with
`ANAMNESIS_OIDC_*` (issuer, client credentials, redirect URI, optional
auto-provisioning and group-to-team/root mapping). Startup with
`ANAMNESIS_UI=1` requires at least one sign-in method: a local account, valid
OIDC, or `ANAMNESIS_TOKEN` as break-glass. See [docs/auth.md](docs/auth.md) for
the sign-in model, [docs/ops.md](docs/ops.md) for operating it, and
[docs/update.md](docs/update.md) for the current upgrade steps and rollback notes.

## Tasks and sessions (stage 4)

Stage 4 adds a small work tracker for agents and people, stored in the same
store as memory: your personal profile store, or the shared team store selected
with `X-Context-Team`. Projects, tasks (`goal`/`task`/`bug`/`idea`, statuses
`pending`/`active`/`blocked`/`paused`/`done`/`cancelled`, priorities, progress,
parent trees), dependencies (`blocks`/`relates`/`duplicates`/`supersedes`),
agent `claim`/`release` leases with a TTL (`ANAMNESIS_WORK_CLAIM_TTL`), an
append-only event journal, session cards with `primary`/`supporting` task links,
and links from tasks or events to existing facts live under `/work/*`. Each
store keeps its own rows and independent ids; `reader` can read, `editor` can
write, and an owner (`created_by`) or an `admin` can archive/restore a task or
change a project's status; `force` claim/release is admin-only. Tasks are never
deleted physically — they are archived.

The API is token-only (`/work/*`), with five MCP tools (`work_ready`,
`work_create`, `work_update`, `work_checkpoint`, `work_link_session`) and
`work_*` methods in both SDKs. The HTML/JS pages are planned for stage 5, and
there is no automatic task extraction from chats or automatic summary facts.
The full contract, route list, error codes and SDK/MCP mapping are in
[docs/work.md](docs/work.md).

## Entry points

| Entry point | How to use it |
|---|---|
| **HTTP API** | `curl` or any HTTP client; OpenAPI at `/docs` and `/openapi.json`; endpoint reference in [docs/api.md](docs/api.md) |
| **Python / JavaScript SDK** | dependency-free clients in [`sdk/python/`](sdk/python) and [`sdk/javascript/`](sdk/javascript); reference and connector API in [sdk/README.md](sdk/README.md) |
| **`pre_llm_call` hook** | [`clients/anamnesis_hook.py`](clients/anamnesis_hook.py) reads a hook event from stdin, calls `POST /recall_hook` and returns a `context` block for the user message; see [docs/ingestion.md](docs/ingestion.md) |
| **stdio MCP server** | `python server/anamnesis_mcp.py`; set `ANAMNESIS_URL`, `ANAMNESIS_TOKEN` and optionally `ANAMNESIS_TEAM`; see [docs/ingestion.md](docs/ingestion.md) |
| **CLI helpers** | [`clients/ctx.sh`](clients/ctx.sh), [`scripts/ctx.py`](scripts/ctx.py) and [`scripts/ctx_memfs.py`](scripts/ctx_memfs.py); read `~/.anamnesis.env` or environment variables |
| **Batch and connectors** | `POST /ingest` queues batches for the in-process worker; `POST /source/version` publishes versioned chunks; document and code connectors live in the SDKs; see [docs/ingestion.md](docs/ingestion.md) |
| **Extraction policies** | `GET/PUT /platform/policy` and `/platform/policy/versions` manage versioned policies; `GET /policy/extraction` returns the effective policy; see [docs/policies.md](docs/policies.md) |
| **DSH auto-ingest plugin** | [`clients/dsh/ctxagent-auto-ingest/`](clients/dsh/ctxagent-auto-ingest/README.md): a DSH Host plugin that waits for a completed `turn/end` and sends the new session messages to `POST /ingest`; the generic client-plugin contract is in [docs/api.md](docs/api.md#клиентский-плагин-запись-после-завершения-ответа) |

Client-side plugins are being expanded gradually: the DeepSeek Harness auto-ingest
plugin is already implemented, while plugins for other clients will appear in
future releases.

A minimal Python client:

```python
import os
import sys

sys.path.insert(0, "sdk/python")

from anamnesis import AnamnesisClient

client = AnamnesisClient("http://127.0.0.1:8090", token=os.environ["ANAMNESIS_TOKEN"])
client.remember("The order queue uses at-least-once delivery.", topic="project/queue", kind="decision")
print(client.recall("order queue delivery", budget=500)["context"])
```

Runnable samples are in [`examples/README.md`](examples/README.md).

## Configuration

The main environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `ANAMNESIS_BACKEND` | `sqlite` | Storage backend: `sqlite` or `postgres` |
| `ANAMNESIS_DB` | `/srv/anamnesis/context.db` | SQLite database path (ignored in PostgreSQL mode) |
| `ANAMNESIS_PG_DSN` | — | PostgreSQL connection string |
| `ANAMNESIS_TOKEN` | — | Root/legacy token for `X-Context-Token` or `Authorization: Bearer`; an empty value requires `ANAMNESIS_ALLOW_INSECURE=1` |
| `ANAMNESIS_ALLOW_INSECURE` | — | `1` explicitly allows an empty `ANAMNESIS_TOKEN` and disables authentication (local tests/debugging only). Without it the service refuses to start with an empty token |
| `ANAMNESIS_UI` | `0` | `1` enables the `/ui/auth/*` sign-in API, sessions and CSRF; `/ui` pages are planned for stage 5. The public API remains token-only |
| `ANAMNESIS_AUTH_COOKIE_SECURE`, `ANAMNESIS_AUTH_SESSION_TTL`, `ANAMNESIS_AUTH_SESSION_IDLE`, `ANAMNESIS_AUTH_MAX_FAILS`, `ANAMNESIS_AUTH_FAIL_WINDOW`, `ANAMNESIS_AUTH_ARGON2_*` | secure cookies; `43200`/`7200` s; `10`/`900` s; Argon2id `3`/`65536`/`2` | Browser sign-in settings: cookie security, absolute/idle session lifetime, failed-login limit and window, Argon2id cost; see [docs/auth.md](docs/auth.md) and [docs/ops.md](docs/ops.md) |
| `ANAMNESIS_OIDC_*` | OIDC off | Authentik/OIDC issuer, client id/secret, redirect URI, provider, scopes, timeout, auto-provisioning allow-lists, email linking and flow TTL; see [docs/auth.md](docs/auth.md) and [docs/ops.md](docs/ops.md) |
| `ANAMNESIS_TRUSTED_PROXY` | `0` | `1` trusts the leftmost `X-Forwarded-For` for the audit/session IP hash; enable only behind a trusted reverse proxy that overwrites the header |
| `ANAMNESIS_WORK_CLAIM_TTL` | `3600` | Default task-claim lease in seconds, read at claim time; allowed range `30`–`604800` (a non-numeric value falls back to `3600`). Per-task `ttl_seconds` overrides it; see [docs/work.md](docs/work.md) |
| `ANAMNESIS_LOG_LEVEL` | `INFO` | stderr log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`, or `10`–`50`) |
| `ANAMNESIS_MAX_TEXT_CHARS` | `20000` | Maximum length of one `text` value in `/remember`, bulk/version input and `/ingest` items |
| `ANAMNESIS_MAX_BATCH_ITEMS` | `1000` | Maximum number of items per `/remember_bulk`, `/source/version` or `/ingest` request |
| `ANAMNESIS_RATE_LIMIT`, `ANAMNESIS_RATE_WINDOW` | `300`, `60` | Per-process requests per token (or per client host without a token) per window in seconds; `0` disables the limit |
| `ANAMNESIS_PG_POOL_MIN`, `ANAMNESIS_PG_POOL_MAX`, `ANAMNESIS_PG_POOL_TIMEOUT` | `1`, `10`, `10` | PostgreSQL connection-pool bounds and checkout timeout (seconds) |
| `ANAMNESIS_PG_VEC_METRIC`, `ANAMNESIS_PG_HNSW_M`, `ANAMNESIS_PG_HNSW_EF_CONSTRUCTION`, `ANAMNESIS_PG_HNSW_EF_SEARCH` | `l2`, `16`, `64`, `40` | PostgreSQL HNSW metric (`l2` or `cosine`), build parameters and search width. Changing the metric/build parameters rebuilds the index at startup; see [docs/postgres.md](docs/postgres.md) |
| `ANAMNESIS_TENANT_DIR` | `<directory of ANAMNESIS_DB>/tenants` | SQLite directory for named tenants and profile/team stores (`u_*.db`, `t_*.db`); in PostgreSQL stores use schemas `tenant_<store>` (`tenant_u_alice`, `tenant_t_acme`) and this variable is not used |
| `ANAMNESIS_EMBED_URL` | — | OpenAI-compatible `/v1/embeddings` endpoint; without it no embeddings are computed. Process-wide: shared by all stores (default, named tenants, profile/team stores) |
| `ANAMNESIS_EMBED_MODEL`, `ANAMNESIS_EMBED_DIM` | `bge-m3`, `1024` | Embedding model and dimension. Process-wide and shared by all stores; for a different model run a separate Anamnesis instance with its own env and database. Changing the model in an existing store requires `POST /reindex?force=true` |
| `ANAMNESIS_BUDGET` | `800` | Default token budget |
| `ANAMNESIS_GRAPH_W` | `0` | Weight of the graph signal in recall; `0` disables it |
| `ANAMNESIS_LLM_URL`, `ANAMNESIS_LLM_MODEL` | — | OpenAI-compatible chat endpoint and model; both unset means LLM is off |
| `ANAMNESIS_LLM_API_KEY` | — | Optional provider API key |
| `ANAMNESIS_CODE_MAX_FILE_BYTES` | `262144` | Per-file limit for code indexing |

The full list is in [`server/anamnesis.py`](server/anamnesis.py). Keep secrets in
an environment file outside the repository and set restrictive permissions.
An empty `ANAMNESIS_TOKEN` is refused at startup on every address unless
`ANAMNESIS_ALLOW_INSECURE=1` is set; that flag disables token checks, logs a
warning, and is intended only for tests or local debugging. For remote access,
use a TLS-terminating reverse proxy or a private network.

Operational hardening:

- **Logging.** The server writes structured stderr lines with UTC time, level,
  logger, request id and message. A client may send `X-Request-ID` (safe
  1–64 characters); the response echoes it. Unhandled errors return JSON with
  the same `request_id`. Request and background-worker errors are logged; see
  [docs/ops.md](docs/ops.md).
- **Input limits and rate limiting.** Oversized text or batches are rejected by
  request validation (`422`); queued/internal oversized text is rejected with
  `413`/queue error. Non-public paths are limited per token (or per client host
  when no token is used); exceeding the limit returns `429` with
  `Retry-After`. Limits are per process, so separate workers have separate
  buckets.
- **Secret masking.** Before storing a fact or queueing `/ingest` text, the
  server masks high-confidence secrets (private keys, common token formats,
  credentials in URLs, password/token assignments) as `[REDACTED]`; hashes and
  deduplication use the masked text. This is a safety net, not a DLP system;
  existing records are not rewritten. See [docs/api.md](docs/api.md).
- **PostgreSQL pool and one worker leader.** PostgreSQL connections come from
  `psycopg-pool` (`psycopg-pool>=3.2` in `requirements.txt`). Only one process
  per database runs the background queue, maintenance, LLM and graph workers
  (a session advisory lock in PostgreSQL, a lock file next to the SQLite
  database); other processes serve HTTP and take over when the leader exits.
  Details are in [docs/postgres.md](docs/postgres.md) and
  [docs/ops.md](docs/ops.md).

LLM consolidation and dream are disabled until both `ANAMNESIS_LLM_URL` and
`ANAMNESIS_LLM_MODEL` are set.

**Usage-based decay (stage 6, opt-in).** Facts now carry `use_count` and
`last_used_at`; a `/recall` with explicit `track_hits=true` (the default is
`false`) updates them in one batch. `ANAMNESIS_DECAY=1` enables an experimental `0.3…1.5` score multiplier
by freshness and frequency of use, protects `pinned`/`constraint`/`decision`,
and expands the candidate pool. The flag is off by default, is global to the
process and is read at import. Hook, `/context` and `/memories` never update
usage. Measure on your own data before enabling; the formula, limits and
rollback are in [docs/retrieval.md](docs/retrieval.md#затухание-по-обращениям-этап-6),
[docs/api.md](docs/api.md#get-recall) and [docs/ops.md](docs/ops.md).

## Project layout

| Path | Contents |
|---|---|
| `server/` | HTTP API, MCP server, PostgreSQL storage, MemFS, graph and LLM helpers |
| `docs/` | Architecture, API, retrieval, storage and operating guides |
| `sdk/python/`, `sdk/javascript/` | Dependency-free Python and JavaScript clients |
| `scripts/` | CLI helpers and the SQLite → PostgreSQL migrator |
| `clients/` | Minimal recall hook, shell client and DSH auto-ingest plugin |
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
[platform](docs/platform.md), plus [accounts and sign-in](docs/auth.md) for
local accounts, sessions and OIDC/Authentik, and [tasks and sessions](docs/work.md)
for stage 4. Extraction policies and categories are covered in
[docs/policies.md](docs/policies.md). For day-to-day work, see
[writing memory](docs/writing.md), [ingestion and client integration](docs/ingestion.md),
[operations](docs/ops.md) and [updating](docs/update.md).

SDK reference, examples and project policies live in
[`sdk/README.md`](sdk/README.md), [`examples/README.md`](examples/README.md),
[`CONTRIBUTING.md`](CONTRIBUTING.md), [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md),
[`SECURITY.md`](SECURITY.md), [`CHANGELOG.md`](CHANGELOG.md) and
[`RELEASE_NOTES.md`](RELEASE_NOTES.md).

## Development

```bash
pip install -r requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

`pytest -q` covers SQLite; `tests/test_postgres_backend.py` is skipped without
`ANAMNESIS_BACKEND=postgres` and `ANAMNESIS_TEST_PG_DSN`. The CI workflow
[`.github/workflows/ci.yml`](.github/workflows/ci.yml) defines two jobs: `test`
(compile check, SQLite pytest, JavaScript SDK tests) and `postgres` (five
PostgreSQL modules on a disposable `pgvector/pgvector:pg16` database). A local
equivalent of the PostgreSQL job needs a **fresh disposable** database whose
name contains `test`:

```bash
export ANAMNESIS_BACKEND=postgres
export ANAMNESIS_PG_DSN='postgresql://anamnesis:***@127.0.0.1:5433/anamnesis_test'
export ANAMNESIS_TEST_PG_DSN="$ANAMNESIS_PG_DSN"

pytest -q tests/test_postgres_backend.py tests/test_profile_timeline.py \
  tests/test_memfs.py tests/test_platform.py tests/test_teams.py
```

Never run the migrator or tests against a production database; recreate the
test database for every PostgreSQL run.

## Support the project

Anamnesis is developed as an open, self-hosted project. If it is useful to you,
you can support its development through **DonationAlerts**:

[![Donate via DonationAlerts](https://img.shields.io/badge/Donate%20via-DonationAlerts-FF5F5F?style=for-the-badge)](https://www.donationalerts.com/r/formaria)

### Crypto donations

You can also support the project with cryptocurrency:

| Network | Assets | Address |
|---|---|---|
| Bitcoin mainnet | BTC | `bc1qu56n5uy5zkp7vehn7jhfvx75krq8857352w6dz` |
| Ethereum mainnet | ETH, ERC-20 | `0x29db02501FbED2FBc424E4145aD7935b98DEEd02` |
| Tron mainnet | TRX, TRC-20 | `TCygtA2c4v1fVbGaesFPX3LrAtYmyzLPBh` |

Please send only the specified asset on the matching network: transfers in
another network or an incompatible token standard may be lost. Check the address
before sending. Thank you for your support.

## License

Anamnesis is released under **AGPL-3.0-or-later with the additional terms under
§7**. The full license, including the §7(b) and §7(c) terms, is in
[LICENSE](LICENSE).
