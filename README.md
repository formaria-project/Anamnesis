<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <img src="assets/anamnesis-banner.png" alt="Anamnesis — project banner" width="100%">
</p>

# Anamnesis

**Long-term memory for LLM agents: it finds the right past and fits it into the current request budget.**

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](requirements.txt)
[![Backends](https://img.shields.io/badge/storage-PostgreSQL%20%2B%20pgvector%20%7C%20SQLite-informational.svg)](docs/postgres.md)
[![CI](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml/badge.svg)](https://github.com/formaria-project/Anamnesis/actions/workflows/ci.yml)
[![DonationAlerts](https://img.shields.io/badge/Donate-DonationAlerts-FF5F5F.svg)](https://www.donationalerts.com/r/wixxct)

> Anamnesis is a self-hosted HTTP service and client toolkit for AI-agent memory.
> The project was formerly called `contextd`; technical names `contextd`/`CONTEXTD_*` are kept for compatibility
> (see [docs/NAMING.md](docs/NAMING.md)).

## Contents

- [Why it matters](#why-it-matters)
- [Features](#features)
- [Abstract example](#abstract-example)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Search quality](#search-quality)
- [Security and operations](#security-and-operations)
- [Documentation](#documentation)
- [Development and tests](#development-and-tests)
- [Support the project](#support-the-project)
  - [Crypto donations](#crypto-donations)
- [License](#license)

## Why it matters

A model's context window is finite; useful work history is not. It contains
decisions, constraints, verified facts, settings and traces of earlier sessions.
Keeping all of it in the system prompt is expensive, while plain `grep` over files
ignores meaning, priority and aging.

Anamnesis accepts short atomic notes, stores them in a database and returns a
**ready-to-use context block** within a requested token budget. An agent calls
`/remember` and `/recall` (or a hook before a model request) instead of rebuilding
memory from a long transcript every time.

The project works both as a **personal memory** and as a **small team knowledge
base**: one service, no external SaaS. Single-user mode needs only SQLite and one
token; in team mode every person has a profile with a **physically isolated
personal store**, while shared decisions and facts live in **team spaces** with
roles and access controls.

## Features

- **Hybrid search.** Lexical FTS, rare terms, vector similarity and entity signals
  are merged via RRF with configurable weights.
- **Context budget and output hygiene.** Token limits, near-duplicate removal,
  per-topic caps, priority and optional freshness.
- **Record lifecycle.** Kinds `fact`, `decision`, `constraint`, `settings`,
  `skill`, `chat`, `code`; pinning, TTL, review, and superseding by a new version.
- **History and provenance.** Source versions, rollback, `as_of` snapshots, and
  path/line/episode provenance for each record.
- **Knowledge graph.** Typed fact and entity nodes, directed typed edges with
  confidence and provenance, BFS up to 4 hops, shortest paths, manual and
  LLM-assisted enrichment, and an optional graph signal in `/recall`. Conflict
  cards (`fact_conflict`) with an open status and a `keep_a`/`keep_b`/`both`/`dismiss`
  decision.
- **LLM consolidation and Dream.** An optional OpenAI-compatible provider, safe
  `ADD`/`UPDATE`/`DELETE`/`NOOP` decisions over verified candidates only, a queue
  with retry/backoff and an audit trail, and background insight synthesis anchored
  in evidence. Disabled by default; without configuration there are no external
  calls.
- **Profile and timeline.** Profile slots `(topic, sub_topic)` with confidence,
  source, version and fact link; dated events with granularity, intervals,
  `dedupe_key` and fact links. SQL without embeddings, keyset cursors, excluded
  from recall/TTL. See [docs/profile-timeline.md](docs/profile-timeline.md).
- **MemFS: markdown as the source of truth.** Canonical markdown documents
  (`profile.md`, `profile/**`, `topics/**`, `timeline/**`) live in the database
  with revisions, diff, rollback, optimistic locking and block search; facts are
  a derived index with ownership protection. Deterministic export to
  JSON/tar/tar.gz/zip and **git-bare-tar** (stdlib), atomic import of
  markdown/archives, read-only projections. MCP `memory_fs`, SDK and CLI
  `scripts/ctx_memfs.py`. See [docs/memfs.md](docs/memfs.md).
- **Code understanding.** Source indexing, Python AST parsing and structural
  parsing of other languages, symbol search compatible with camelCase and
  snake_case, definitions, references, call graphs, impact analysis and compact
  token-budgeted context. Code is stored separately from memory facts.
- **Platform and integrations.** Multi-tenancy with physical storage isolation
  (a SQLite file or PostgreSQL schema per tenant), hashed `ana_` tokens,
  `reader`/`editor`/`admin` roles and narrowable scopes, root-only tenant
  management, and background workers across active tenants.
- **Teamwork.** A person's profile has a personal store `u_<profile>` (their facts,
  profile slots, timeline, MemFS and code are invisible to colleagues). A team has
  a shared store `t_<team>` with members and roles; the `X-Context-Team: <team>`
  header selects the shared store for one request, and without it the token works
  with the personal store. Effective rights are the intersection of token scopes
  and the member role; team admins manage members, root manages the registry.
  See [docs/teamwork.md](docs/teamwork.md).
- **Two storage backends.** The production path is **PostgreSQL 16 + pgvector**;
  SQLite (FTS5 + sqlite-vec) remains a fully capable standalone single-user mode
  and rollback path. Teams also work on SQLite (one file per store).
- **Integrations.** HTTP API, an MCP server, a prompt-injection hook, CLI, the
  `/ingest` queue with background embeddings, history and skill indexers, and
  dependency-free Python/JavaScript SDKs (memory, graph, code, platform clients
  and `CodeRepoConnector`/`MemoryDirectoryConnector` connectors).

## Abstract example

Suppose there is a fictional service called `project-meridian`, and an agent
already knows the rule “request IDs are never reused”. That constraint is worth
recording instead of repeating in every chat.

```bash
# Store a constraint and a decision
curl -s -X POST "$ANAMNESIS_URL/remember" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project-meridian/constraints","kind":"constraint",
       "text":"Meridian request IDs are never reused after cancellation.",
       "tags":"ids lifecycle"}'

curl -s -X POST "$ANAMNESIS_URL/remember" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project-meridian/queue","kind":"decision",
       "text":"The Meridian order queue uses at-least-once delivery; the sender must be idempotent.",
       "tags":"queue reliability"}'
```

A new agent asks in natural language before designing anything; it does not need
to remember record IDs:

```bash
curl -s -G "$ANAMNESIS_URL/recall" \
  -H "X-Context-Token: $ANAMNESIS_TOKEN" \
  --data-urlencode 'q=what did we decide about the order queue and request IDs' \
  --data-urlencode 'budget=500' --data-urlencode 'limit=5' \
  --data-urlencode 'track_hits=false'
```

The `context` field contains compact text suitable for insertion into a prompt:
the queue decision and the constraint on request IDs. The agent then answers with
the constraint and at-least-once delivery in mind. This is a synthetic example;
no real records are used here.

More scenarios and a machine-readable abstract dataset are in
[examples/README.md](examples/README.md).

## Architecture

```text
 Agent / IDE / CLI                                  Context budget
 ┌────────────────────┐    /remember, /recall      ┌──────────────────┐
 │ LLM agent          │ ─────────────────────────► │ Anamnesis :8090 │
 │ hook, MCP, curl    │ ◄───────────────────────── │ FastAPI          │
 └────────────────────┘  context + items + metrics └────────┬─────────┘
                                                       │
                              ┌────────────────────────┴─────────────────────┐
                              ▼                                              ▼
                 PostgreSQL 16 + pgvector                         SQLite + FTS5 + sqlite-vec
                 (production, GIN/HNSW)                           (standalone mode / rollback)
                              │
                 FTS (BM25-rerank) + rare terms
                 + vectors + entities → RRF → priority → dedupe → budget
```

The service stores facts atomically and returns not raw documents but ranked
records with scores, provenance and the final `context` block. An embedder
compatible with OpenAI `/v1/embeddings` is optional: lexical search works
without it, and the vector channel is added when vectors are available.

| Component | Purpose |
|---|---|
| `server/contextd.py` | HTTP API, recording, search, lifecycle, schema migrations |
| `server/pg_store.py` | PostgreSQL/pgvector storage and SQL search |
| `server/code_understanding.py` | AST/structural code parser: symbols, tokens, edges |
| `server/llm_consolidator.py` | OpenAI-compatible client, prompts and strict JSON parsing (no database access) |
| `server/contextd_mcp.py` | MCP memory tools for agents |
| `clients/contextd_hook.py` | Injects a memory block into an agent turn via `/recall_hook` |
| `clients/ctx.sh`, `scripts/ctx.py` | CLI, history and diagnostics |
| `ingest/` | Session, skill and DSH history indexers |
| `scripts/migrate_sqlite_to_pg.py` | Migrates an SQLite database to PostgreSQL |
| `sdk/` | Dependency-free Python/JS SDKs and code-repository/memory-directory connectors |

## Quick start

### Requirements

- Python 3.12+ (the production stand is tested on Python 3.14; CI checks 3.12 and 3.13).
- SQLite mode: standard `sqlite3` with FTS5 and the `sqlite-vec` package.
- PostgreSQL mode: PostgreSQL 16 with the `pgvector` extension.
- Embedder: optional. Defaults are reserved for `bge-m3`, dimension 1024.

### Local SQLite run (single-user mode)

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

export CONTEXTD_BACKEND=sqlite
export CONTEXTD_DB="$PWD/data/context.db"
export CONTEXTD_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
# export CONTEXTD_EMBED_URL=http://127.0.0.1:8081/v1/embeddings  # optional

uvicorn --app-dir server contextd:app --host 127.0.0.1 --port 8090
```

Check it from another terminal (use the token exported above):

```bash
curl -s http://127.0.0.1:8090/health
curl -s -X POST http://127.0.0.1:8090/remember \
  -H "X-Context-Token: $CONTEXTD_TOKEN" -H 'Content-Type: application/json' \
  -d '{"topic":"project-meridian/queue","kind":"decision","text":"Meridian order queue uses at-least-once delivery."}'
curl -s -G http://127.0.0.1:8090/recall \
  -H "X-Context-Token: $CONTEXTD_TOKEN" --data-urlencode 'q=Meridian order queue delivery'
```

The `/recall` response contains `items`, the assembled `context`, plus
`tokens_est`, `budget`, `dropped` and information about the channels that fired.

### PostgreSQL + pgvector (recommended for team mode)

The production contour uses PostgreSQL. In brief:

```bash
export CONTEXTD_BACKEND=postgres
export CONTEXTD_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd'
export CONTEXTD_TOKEN='…'
# other variables are the same as for SQLite
```

Run `pgvector/pgvector:pg16`, migrate an existing SQLite database and switch the
service: see [docs/postgres.md](docs/postgres.md) and `deploy/postgres.compose.yml`.
The migrator preserves IDs, all tables and rebuilds the search indexes.

For a systemd service there are examples in `deploy/contextd.service` and
`deploy/contextd.env.example`; adapt the paths and variables to your server.

### Single-user and team modes

**Single-user mode** is everything described in the SQLite section: one owner,
one `CONTEXTD_TOKEN`, data in `CONTEXTD_DB`. PostgreSQL and profiles are not
required. **Team mode** is enabled by creating teams and profiles through the
API; it works on both PostgreSQL and SQLite, but PostgreSQL is recommended for
several active people.

```bash
# root creates a team, Alice's profile and her token
curl -s -X POST "$ANAMNESIS_URL/platform/teams" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"acme","name":"Acme"}'
curl -s -X POST "$ANAMNESIS_URL/platform/profiles" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"slug":"alice","name":"Alice","team":"acme","role":"editor"}'
curl -s -X POST "$ANAMNESIS_URL/platform/tokens" \
  -H "X-Context-Token: $ROOT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"profile":"alice","name":"alice-laptop","role":"editor"}'

# ALICE_TOKEN: without the header — personal store u_alice,
# with X-Context-Team: acme — shared team store t_acme
curl -s "$ANAMNESIS_URL/platform/whoami" \
  -H "X-Context-Token: $ALICE_TOKEN" -H 'X-Context-Team: acme'
```

Adding colleagues, roles, restrictions, SDK/MCP usage and backups are described
in [docs/teamwork.md](docs/teamwork.md). In SDKs the team is set with the `team`
parameter; in MCP/hook/CLI it is the `CONTEXTD_TEAM` environment variable.

## Configuration

Main environment variables (the full list is in `server/contextd.py` and
[docs/ops.md](docs/ops.md)):

| Variable | Default | Purpose |
|---|---|---|
| `CONTEXTD_BACKEND` | `sqlite` | `sqlite` or `postgres` |
| `CONTEXTD_DB` | `/srv/contextd/context.db` | SQLite database file |
| `CONTEXTD_PG_DSN` | — | PostgreSQL DSN for `postgres` mode |
| `CONTEXTD_TOKEN` | — | `X-Context-Token` / `Authorization: Bearer` token; an empty token is forbidden on an external address |
| `CONTEXTD_TENANT_DIR` | directory next to `CONTEXTD_DB` | directory for SQLite files of named tenants (`<slug>.db`) |
| `CONTEXTD_CODE_MAX_FILE_BYTES` | `262144` | maximum size of one file during code indexing |
| `CONTEXTD_CODE_MAX_FILES` | `2000` | maximum files in one `/code/index` request |
| `CONTEXTD_CODE_MAX_TOTAL_BYTES` | `16777216` | total byte limit of files in one request |
| `CONTEXTD_EMBED_URL` | — | URL of an OpenAI-compatible `/v1/embeddings`; empty means lexical search only |
| `CONTEXTD_EMBED_MODEL`, `CONTEXTD_EMBED_DIM` | `bge-m3`, `1024` | embedding model and dimension |
| `CONTEXTD_BUDGET` | `800` | default token budget |
| `CONTEXTD_RRF_K` | `18` | RRF constant for all channels; was `60`, no index rebuild needed. Changes the score scale and the hook's default `min_score` (`0.0405` at 18) |
| `CONTEXTD_PG_BM25_RERANK` | `1` | BM25 reranking of FTS in PostgreSQL; `0` disables it |
| `CONTEXTD_PG_BM25_BLEND` | `0.1` | share of the legacy IDF score in lexical mode (`vec_w=0`) |
| `CONTEXTD_GRAPH_W` | `0` | graph channel weight in recall; `0` disables the channel. Can be set per request as `graph_w` |
| `CONTEXTD_GRAPH_HOPS` | `2` | BFS depth for the ranking graph signal, 1–4 |
| `CONTEXTD_GRAPH_AUTO_BACKFILL` | `1` | background graph backfill for old facts; `0` means manual only |
| `CONTEXTD_LLM_URL`, `CONTEXTD_LLM_MODEL` | — | OpenAI-compatible `/v1/chat/completions` and model; without both, LLM features are off |
| `CONTEXTD_LLM_API_KEY` | — | Optional provider Bearer key (never logged) |
| `CONTEXTD_LLM_AUTO` | `1` | Queue new facts for consolidation when an LLM is configured |
| `CONTEXTD_LLM_DREAM_EVERY` | `86400` | Background Dream interval in seconds; `0` means manual only |

The `CONTEXTD_` prefix is historical; it is kept for compatibility with deployed
clients and configs. Keep secrets in a file with `600`/`640` permissions, never in
the repository. For external access, put the service behind a TLS proxy.

## Search quality

On the internal control snapshot: **128,330 facts in SQLite / 128,350 in
PostgreSQL**, internal `gold-200` set (220 questions with a known target record),
retrieval limit 5. Values are `hits@5 / MRR` for one configuration, not a
universal guarantee.

| Mode | SQLite, `RRF_K=60` | SQLite, `RRF_K=18` | PostgreSQL, `RRF_K=60` before field boundaries | PostgreSQL, schema 3, `RRF_K=18` |
|---|---:|---:|---:|---:|
| FTS only, budget 400 | 77/220, .198 | 77/220, .198 | 117/220, .412 | **117/220, .408** |
| Full hybrid, budget 800 | 116/220, .442 | **122/220, .440** | 114/220, .402 | **115/220, .409** |

Wave 12 introduced two changes. The default `RRF_K` became 18 (`CONTEXTD_RRF_K`,
previously 60): on one snapshot this raised hits@5 in SQLite from 116 to 122 and
in PostgreSQL from 112 to 115 (after fixing field boundaries). In PostgreSQL the
`text/topic/tags` fields are now separated in `fact_search.document` by a service
sentinel token (`pg_search_schema=3`), so a phrase cannot join the end of one
field to the start of another — just as in SQLite FTS5. The boundary fix itself
cost 2 hybrid cases compared with the earlier measurement (114→112 at `RRF_K=60`);
`RRF_K=18` returns 3 (115 total).

In PostgreSQL the FTS ranker computes BM25 (k1=1.2, b=0.75) over `tsvector`
positions, with phrase tf and prefix-DF IDF and a deterministic tie-break. Query
and document normalization (`lower` + `unaccent` + punctuation), `doc_len`/triggers
and dynamic avgdl were added in wave 11. FTS+rare/entity from wave 11 measured
120/220, .434; it has not been re-measured separately after the sentinel. The
remaining gap is honest: `unaccent` in PostgreSQL is a superset of SQLite
`unicode61`, and HNSW/top-60 and channel weights are outside strict parity.
Details, methodology and limitations are in
[docs/postgres.md](docs/postgres.md) and [docs/retrieval.md](docs/retrieval.md).

Evaluation sets with real queries are intentionally not published: they can
contain users' private data. Use your own control set with `track_hits=false`.

## Security and operations

- All endpoints except `/health`, `/docs` and `/openapi.json` require a token or
  a platform `ana_` token. The service will not start on an external interface
  without a token. Tenant and foreign-token management is root-only.
- Multi-tenancy is physical storage isolation: a separate SQLite file or
  PostgreSQL schema per tenant; authorization always goes through the
  control-plane tables in the default store. Legacy `CONTEXTD_TOKEN` remains the
  default root token. Details and limitations are in [docs/platform.md](docs/platform.md).
- Teams and profiles add physically separate `t_<team>` and `u_<profile>` stores;
  membership and roles live in the control plane. A person's personal store is
  invisible to colleagues; a team store is available only to its members
  according to their role and token scopes. There are no passwords, SSO, admin UI
  or per-fact ACLs. See [docs/teamwork.md](docs/teamwork.md).
- `/health` and `/doctor` support monitoring and diagnostics; `/stats` exposes counters.
- LLM consolidation is off without `CONTEXTD_LLM_URL` and `CONTEXTD_LLM_MODEL`.
  The key goes only to the provider; `GET /llm/status` never reveals it. The model
  cannot physically delete a fact: `DELETE`/`UPDATE` are soft invalidation of
  verified candidates only, and Dream never rewrites old facts and requires at
  least two pieces of evidence for an insight.
- Backups: `pg_dump` for PostgreSQL or a consistent SQLite snapshot.
- Routine operations and upgrades: [docs/ops.md](docs/ops.md) and
  [docs/update.md](docs/update.md).
- Vulnerability reports and hygiene rules: [SECURITY.md](SECURITY.md).

## Documentation

- [examples/README.md](examples/README.md) — abstract context-memory scenarios.
- [docs/architecture.md](docs/architecture.md) — architecture and data flows.
- [docs/api.md](docs/api.md) — HTTP API and parameters (including layers and history).
- [docs/retrieval.md](docs/retrieval.md) — search channels, RRF and weights.
- [docs/storage.md](docs/storage.md) — data model, TTL, review and versions.
- [docs/writing.md](docs/writing.md) — what to write, deduplication, priorities and secrets.
- [docs/graph-llm.md](docs/graph-llm.md) — knowledge graph, traversal, conflicts,
  LLM consolidation, Dream, safety guarantees and new APIs.
- [docs/code.md](docs/code.md) — code understanding: parsers, indexing, navigation,
  MCP tools and limitations.
- [docs/platform.md](docs/platform.md) — tenants, tokens, roles/scopes and physical
  SQLite/PostgreSQL isolation.
- [docs/teamwork.md](docs/teamwork.md) — team mode: people profiles, personal and
  shared stores, member roles, `X-Context-Team`, SDK/MCP and limitations.
- [docs/profile-timeline.md](docs/profile-timeline.md) — profile (slots) and
  timeline: contract, granularity, cursors and limitations.
- [docs/memfs.md](docs/memfs.md) — MemFS: markdown format, revisions, derived facts,
  import/export, git-bare-tar, ownership and limitations.
- [sdk/README.md](sdk/README.md) — Python/JavaScript SDKs and connectors.
- [docs/ingestion.md](docs/ingestion.md) — queue and indexers.
- [docs/postgres.md](docs/postgres.md) — PostgreSQL, pgvector, migration and FTS measurements.
- [docs/ops.md](docs/ops.md) — operations, backups and diagnostics.
- [docs/update.md](docs/update.md) — safe upgrade procedure for PostgreSQL and SQLite.
- [docs/NAMING.md](docs/NAMING.md) — Anamnesis and the compatibility of `contextd` names.
- [CONTRIBUTING.md](CONTRIBUTING.md) — contribution rules and test checklist.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — community standards.
- [CHANGELOG.md](CHANGELOG.md) — changes and releases.
- [README.ru.md](README.ru.md) — русская версия этого документа.

## Development and tests

```bash
pip install -r requirements.txt -r ingest/requirements.txt
pytest -q
node sdk/javascript/test.mjs
```

PostgreSQL tests `TRUNCATE` tables, so the fixture refuses to run unless the
database name contains `test` (and is not `contextd` or `postgres`).

PostgreSQL integration tests run only with an explicit, separate test database:

```bash
CONTEXTD_BACKEND=postgres \
CONTEXTD_TEST_PG_DSN='postgresql://contextd:***@127.0.0.1:5433/contextd_test' \
pytest -q tests/test_postgres_backend.py
```

Never run the migrator or tests against a production database. Contribution rules
are in [CONTRIBUTING.md](CONTRIBUTING.md). Evaluation sets built from real
queries are kept out of the public repository; use synthetic data or your own
control set.

## Support the project

Anamnesis is developed as an open, self-hosted project. If it is useful to you,
you can support its development through **DonationAlerts** (for supporters in
Russia):

[![Donate via DonationAlerts](https://img.shields.io/badge/Donate%20via-DonationAlerts-FF5F5F?style=for-the-badge)](https://www.donationalerts.com/r/wixxct)

The repository also contains [`.github/FUNDING.yml`](.github/FUNDING.yml), which
enables GitHub's Sponsor button with the same link.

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

Anamnesis is free software distributed under the **GNU Affero General Public
License v3.0 or any later version (AGPL-3.0-or-later)**. The license text is in
[LICENSE](LICENSE).

You may use, study, modify and redistribute the project under the terms of the
AGPL. If you make a modified version available to users over a network, the AGPL
requires you to provide them with the source code of that version under the same
license. The license does not grant permission to use the project name or author
names to promote derivatives without the rightsholders' consent.

Copyright © 2026 EaSeInc and Anamnesis contributors. The project was previously
published as `contextd`. Third-party dependencies, fonts and vendored files keep
their own licenses; they are listed next to the corresponding files.
