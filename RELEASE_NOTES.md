# Anamnesis 0.1.0

**Release date:** 2026-12-29

Anamnesis 0.1.0 introduces a consistent Anamnesis namespace for configuration,
modules, services and default paths. It is a breaking configuration release:
update environment files, startup commands and deployment units before starting
this version. It also includes all changes from 0.0.2 and 0.0.3: reversible
archive and restore, deletion preview, embedding-scope diagnostics,
topic-and-kind-scoped dedupe, TTL-aware historical snapshots and versioned
merges.

## What's new

- **Consistent configuration namespace.** Environment variables use the
  `ANAMNESIS_*` prefix, for example `ANAMNESIS_TOKEN`, `ANAMNESIS_BACKEND`,
  `ANAMNESIS_DB`, `ANAMNESIS_PG_DSN`, `ANAMNESIS_EMBED_URL` and
  `ANAMNESIS_LLM_URL`. The server module is `server/anamnesis.py`, started with
  `uvicorn --app-dir server anamnesis:app`; the stdio MCP server is
  `server/anamnesis_mcp.py`; the pre-LLM hook client is
  `clients/anamnesis_hook.py`.
- **Deployment defaults.** `deploy/anamnesis.env.example`,
  `deploy/anamnesis.service` and `deploy/postgres.compose.yml` use service and
  container names `anamnesis` and `anamnesis-pg`, and default paths
  `/srv/anamnesis` (data, including `/srv/anamnesis/context.db`),
  `/etc/anamnesis` (configuration) and `/opt/anamnesis` (installation). The
  PostgreSQL example uses role and database `anamnesis`.
- **Reversible archive and restore.** `POST /archive` hides records without
  deleting them; `POST /restore` returns them. Both accept `id`, `ids`,
  `topic` and `dry_run`. Archived records are excluded from ordinary
  retrieval, context, sources, graph and MemFS projections;
  `include_archived=true` on `/recall`, `/context`, `/source` and
  `/graph/facts` includes them. Restore preserves `invalid_at`, `expires_at`,
  pinned/priority state and provenance; an active duplicate is reported in
  `conflicts` instead of being overwritten.
- **Preview of permanent deletion.** `DELETE /forget?dry_run=true` reports what
  would be erased (`would_delete`, `count`, up to 100 `ids`, `truncated`)
  without changing data. The real `/forget` remains a hard erase and includes
  archived rows; the MemFS guard applies in dry-run too.
- **Embedding scope diagnostics.** `/doctor` adds a non-critical `embed_scope`
  check comparing the process embedding model and dimension with the current
  store's recorded `meta`. Documentation explains that embedding settings are
  process-wide and shared by all stores, while metadata is recorded per store,
  and how to run a separate instance for a different model.
- **Memory integrity from 0.0.2.** Duplicate and near-duplicate detection is
  scoped to the same store, topic and kind. `GET /recall?as_of=T` evaluates
  `expires_at` at the snapshot date `T`. A longer near-duplicate wording
  creates a new version while the previous text remains in history.

## Changes

### Breaking changes

- No compatibility aliases are provided for the previous environment variable
  names, module paths, service or container names, or default paths. Update
  environment files, systemd units, scripts, client configuration and
  orchestration manifests to the names in `deploy/anamnesis.*` and
  `docs/update.md` before starting 0.1.0.
- Data files and PostgreSQL databases are not moved automatically. Existing
  SQLite files and PostgreSQL databases remain intact. Point `ANAMNESIS_DB`
  (and `ANAMNESIS_TENANT_DIR` if used) or `ANAMNESIS_PG_DSN` to the existing
  data, or move the data to the new default locations before first start.
  Starting with the default paths while existing data is elsewhere creates a
  new empty store. Existing PostgreSQL databases and roles may keep their
  names; set `ANAMNESIS_PG_DSN` accordingly. The `anamnesis` role and database
  in `deploy/postgres.compose.yml` apply to new deployments.
- If upgrading from 0.0.1, also apply the 0.0.2 client changes: `merged`
  returns the id of the new record when a longer wording is stored, the same
  or a similar text in another topic or kind is a new record, and manual
  `POST /dedupe` follows the same topic-and-kind rule.
- Active-row uniqueness is a partial unique index over rows with
  `archived_at=''`. A restore that would create an active duplicate does not
  overwrite it: the archived record stays archived and appears in `conflicts`
  with the active record id.
- `/verify` and `/pin` on an archived record return `409` with
  `{"code": "archived"}`; restore the record first. `/rollback` skips archived
  chunks and reports them in `skipped_archived`.

### Changed

- PostgreSQL search schema version is `4`. On startup `init_pg` creates
  `anamnesis_search_normalize` and `anamnesis_search_sync`, recreates
  `facts_search_*` triggers on `facts` and rebuilds `fact_search.document` and
  `doc_len` in the public schema and in tenant schemas. Existing data is
  retained. Search helper functions left in an existing schema by an earlier
  installation are unused and may be removed manually after verification. On
  a large database allow time for the rebuild and do not run it concurrently
  with writes.
- `/health` and `/stats` keep `facts` as the total and add `active` and
  `archived`; `topics` lists active records only and `topics_archived` lists
  archived ones. `/ingest/stats` `facts_by_kind` counts active records only
  and `archived_by_kind` is new. `/doctor` shows the archive count and the
  `embed_scope` check.
- Archived records are hidden from `/recall` (all channels and the empty
  query), `/recall_hook`, `/context`, `/source`, `/episode`, `/stale`,
  `/links`, `/related`, open conflicts, graph neighbors/path/pending_facts and
  MemFS read-only projections. `/version` and `/diff` keep archive in
  historical reconstruction; `/graph/node/{id}` remains diagnostic.
- Archived records do not participate in dedupe, maintenance, LLM
  consolidation, graph backfill or `/reindex`; new active records are never
  confirmed by archived ones. Restoring a record does not recalculate its
  vector: run an incremental `POST /reindex` if needed. Lexical search,
  entities and graph work immediately.
- Background dedupe no longer merges records with different wording and counts
  only merges it actually performs. Exact dedupe, manual `/dedupe` and
  maintenance never mix topics or kinds and never touch archived records.

## Included from 0.0.2 and 0.0.3

- SQLite and PostgreSQL (public and tenant schemas) migrate `facts` on
  startup: `archived_at` is added and the full `ux_facts` unique index is
  replaced with a partial unique index over active rows. PostgreSQL also
  migrates a pre-archive `ux_facts` index explicitly.
- The archive feature, delete preview, embedding-scope diagnostics and
  documentation are described in detail in the 0.0.3 section of
  `CHANGELOG.md`.
- The topic/kind dedupe, `as_of`-aware TTL and versioned `merged` behavior are
  described in the 0.0.2 section of `CHANGELOG.md`.

## Fixes

- Background dedupe reports only actual merges and never merges different
  wording.
- Exact dedupe, manual `/dedupe` and maintenance never mix topics or kinds and
  never touch archived records.
- PostgreSQL startup migrates a pre-archive `ux_facts` index to the partial
  unique index in both the public and tenant schemas, and migrates the search
  functions and triggers to schema version `4`.

## Verification

- Python SQLite: **602 tests collected, 600 passed, 2 skipped** on Windows with
  Python 3.12.14. The skips are the PostgreSQL module (not enabled in the
  SQLite run) and a symlink test unavailable on Windows.
- PostgreSQL 16 + pgvector: **58 tests collected, 57 passed, 1 skipped** on a
  separate temporary test database. The skip is the SQLite-only schema
  migration test. The run covers archive/restore workflows, migration from a
  pre-archive schema and migration of the search schema and triggers in a
  tenant schema. The production database was not modified.
- JavaScript SDK: **47/47** tests passed (Node.js 24).
- DSH auto-ingest plugin: **7/7** tests passed.
- Python compilation: no errors.
- Markdown link check: 28 files, 196 relative links, 0 broken.

## Upgrade

1. Back up the database and your deployment files first. See
   [`docs/update.md`](docs/update.md) for the full procedure.
2. Update the environment file to `ANAMNESIS_*` names; see
   `deploy/anamnesis.env.example`. Keep your existing token and other values.
3. Point `ANAMNESIS_BACKEND`, `ANAMNESIS_DB` (and `ANAMNESIS_TENANT_DIR` if
   used) or `ANAMNESIS_PG_DSN` to your existing data, or move the data to the
   new default locations before first start. Do not start with the default
   paths while existing data is elsewhere, otherwise a new empty store will be
   created.
4. Install the files under `/opt/anamnesis` (or your custom location), update
   the systemd unit to use `/opt/anamnesis`, `/etc/anamnesis/anamnesis.env` and
   `WorkingDirectory=/opt/anamnesis`, then restart the `anamnesis` service.
5. Update scripts, hooks, MCP configuration and SDK clients to the new
   environment variable names (`ANAMNESIS_URL`, `ANAMNESIS_TOKEN`,
   `ANAMNESIS_TEAM`). The HTTP headers `X-Context-Token` and
   `X-Context-Team` are unchanged.
6. The first start applies the schema migrations automatically: `facts`
   archive column and partial `ux_facts` index (SQLite and PostgreSQL, public
   and tenant schemas), and the PostgreSQL search schema version `4` rebuild
   for the public and tenant schemas. On a large database allow time for the
   rebuild. `/health` and `/doctor` show the state after startup.
7. After restoring archived records, run an incremental `POST /reindex` if you
   need vectors for them. After changing the embedding model, run
   `POST /reindex?force=true` in each store. For a different model, run a
   separate Anamnesis instance with its own configuration and database.
8. `/archive` hides records from ordinary API responses but keeps them in the
   database. For permanent erasure use `DELETE /forget`; it also erases
   archived rows. `/restore` cannot bring back records removed by `/forget`.

## License

Anamnesis is distributed under **AGPL-3.0-or-later with the additional terms
under §7**. The attribution, the standard AGPL v3 text, and the additional
terms in §7(b), §7(c) are in [`LICENSE`](LICENSE).
