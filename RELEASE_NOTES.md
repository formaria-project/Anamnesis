# Anamnesis 0.2.0

**Release date:** 2026-12-29

Anamnesis 0.2.0 adds a read-only fact version history API with unified diffs,
plus Python and JavaScript SDK helpers. It is the first public release since
0.0.1 and also includes archive/restore, permanent-deletion preview,
embedding-scope diagnostics, memory-integrity fixes and the Anamnesis
namespace.

## What's new

### Fact version history

`GET /fact/{fact_id}/history` returns the connected chain of versions for any
fact id, including versions before and after the requested one. When a fact is
replaced, the old row keeps its original text and gains `invalid_at` and
`superseded_by`; a new row stores the replacement. The endpoint walks those
links in both directions, so the full lineage is available from any version
id, not only from the latest one.

Lineage follows both `facts.superseded_by` pointers and active explicit
`fact_link(kind='supersedes')` links. This keeps the chain intact when an older
text is remembered again: the record becomes active and its `superseded_by`
pointer is cleared, but the explicit supersede link remains. A manual
`POST /link` with `kind=supersedes` is also an edge; `DELETE /link` removes it.

```
GET /fact/42/history?context_lines=2
```

- `versions` are ordered oldest first. Each entry contains the stored `facts`
  fields and adds `state`, `parents` and `children`.
- `state` is `active`, `superseded`, `inactive` or `archived`. Archived and
  inactive versions remain visible. After an older text is remembered again,
  a lineage can contain more than one active version; `head_id` is the last
  version in topological order.
- `changes` has one entry per replacement edge: `from_id`, `to_id`, `at`,
  `added` and `removed` line counts, and `lines` with the unified diff.
  `context_lines` (0–10, default 2) controls the diff context.
- If one new record replaced several older records, the lineage branches:
  `parents`/`children` and separate `changes` entries show every branch, and
  requesting any version returns the whole connected lineage.
- The endpoint requires the usual token, is scoped to the current store, only
  reads data, and returns `404` for an unknown id. See
  [`docs/api.md`](docs/api.md) for the response shape and an example.

History is built from replacement links: a versioned merge, an explicit
supersede, an LLM update, conflict resolution or manual invalidation. A newly
written fact stored as a separate active fact has no link to another record and
no shared history. Metadata-only changes are not recorded as new versions, and
no author or reason is stored for an edit. `DELETE /forget` erases rows
physically, so erased versions do not appear in history.

### SDK helpers

- Python: `AnamnesisClient.fact_history(fact_id, context_lines=2)`.
- JavaScript: `factHistory(factId, contextLines = 2)`, with the
  `fact_history` snake_case helper alongside it.

## Breaking changes from 0.0.1

- **Server configuration:** server-side environment keys use the `ANAMNESIS_*`
  prefix. The previous `CONTEXTD_*` server names are no longer read. The
  affected groups include the backend and storage
  (`ANAMNESIS_BACKEND`, `ANAMNESIS_DB`, `ANAMNESIS_TENANT_DIR`,
  `ANAMNESIS_PG_DSN`), authentication (`ANAMNESIS_TOKEN`), embeddings
  (`ANAMNESIS_EMBED_*`), retrieval weights and optional integrations. The full
  list is in [`deploy/anamnesis.env.example`](deploy/anamnesis.env.example)
  and [`README.md`](README.md).
- **Module, service and default paths:** the server module is
  `server/anamnesis.py` (`anamnesis:app`), the MCP server is
  `server/anamnesis_mcp.py`, the hook is `clients/anamnesis_hook.py`, and the
  systemd unit is `deploy/anamnesis.service`. Default paths are
  `/srv/anamnesis`, `/etc/anamnesis` and `/opt/anamnesis`; the PostgreSQL
  container example is `anamnesis-pg`. Existing database and role names may
  stay unchanged.
- **PostgreSQL search schema 4:** the first start rebuilds the search
  functions, triggers and `fact_search` in the public schema and in tenant
  schemas. Existing rows are retained. On a large database, allow time for
  the rebuild and do not write concurrently while it runs.
- **Deduplication semantics:** exact and near-duplicate matching, and
  `POST /dedupe`, are scoped to the same store, topic and kind. The same or a
  similar text in another topic or kind is stored separately. A longer
  near-duplicate wording in the same topic creates a new version and `merged`
  returns the new record id. Near-duplicate merging applies to `fact`,
  `decision`, `constraint` and `settings` texts with at least five non-numeric
  word stems and requires Jaccard similarity ≥ 0.9. The separate recall-time
  `dedup` filter drops near-identical candidates in one response at Jaccard
  ≥ 0.72 regardless of topic and kind; it does not change stored facts.

## Changes since 0.0.1

### API

- `POST /archive` hides records without deleting them; `POST /restore` returns
  them. Both accept `id`, `ids`, `topic` and `dry_run`. Archived records are
  excluded from ordinary retrieval, context, sources, graph and MemFS
  projections; `include_archived=true` includes them where documented.
  Restore keeps existing metadata and reports an active duplicate in
  `conflicts` instead of overwriting it.
- `DELETE /forget?dry_run=true` previews a permanent deletion. `/forget`
  remains a hard erase, includes archived rows and removes them from history;
  `/restore` cannot bring back records removed by `/forget`.
- Facts expose `archived_at`; `/health` and `/stats` report total, active and
  archived counts, and `/ingest/stats` adds `archived_by_kind`. The
  non-critical `embed_scope` check in `/doctor` compares the process embedding
  model and dimension with the current store's recorded values.
- `clients/anamnesis_hook.py`, `clients/ctx.sh` and `scripts/ctx.py` keep
  their existing `CTXD_TOKEN` variable in this release; the DSH auto-ingest
  plugin and `scripts/ctx_memfs.py` accept `ANAMNESIS_TOKEN` (the DSH plugin
  also accepts `CTXD_TOKEN`). See [`docs/ingestion.md`](docs/ingestion.md)
  for the exact variable of each client.

### Storage and migrations

- SQLite and PostgreSQL schemas add `facts.archived_at` and replace the full
  `ux_facts` unique index with a partial unique index over active rows, in the
  public schema and in tenant schemas.
- PostgreSQL search schema `4` creates the `anamnesis_search_*` functions and
  triggers and rebuilds `fact_search`. Existing data is preserved.
- Archived rows are excluded from dedupe, maintenance, LLM consolidation,
  graph backfill and incremental `POST /reindex`. Restored rows are picked up
  by an incremental `POST /reindex`.

### SDK and documentation

- The Python and JavaScript SDKs are at version `0.2.0` and include the
  history helpers.
- [`docs/api.md`](docs/api.md), [`docs/storage.md`](docs/storage.md),
  [`docs/retrieval.md`](docs/retrieval.md),
  [`docs/postgres.md`](docs/postgres.md), [`docs/ingestion.md`](docs/ingestion.md)
  and [`docs/update.md`](docs/update.md) document the new API, archive
  behavior, embedding scope, search schema and upgrade procedure.

## Fixes

- DSH auto-ingest indexer: NUL bytes in captured message text are stripped
  before chunking, so PostgreSQL no longer rejects an ingest batch with
  "text fields cannot contain NUL (0x00) bytes".
- `GET /recall?as_of=T` evaluates record TTL at the snapshot date `T`;
  `include_expired=true` bypasses only the TTL filter.
- Background dedupe counts only merges it actually performs. The same or a
  similar text in another topic or kind is no longer merged.

## Verification

- Python SQLite: **613 tests collected, 611 passed, 2 skipped** on Windows with
  Python 3.12.14. The skips are the PostgreSQL module (not enabled in the
  SQLite run) and a symlink test unavailable on Windows.
- PostgreSQL 16 + pgvector: **68 tests collected, 67 passed, 1 skipped** on a
  separate temporary test database. The skip is the SQLite-only schema
  migration test. The run covers fact history, archive/restore, migration from
  a pre-archive schema, and the search schema and triggers in a tenant schema.
- JavaScript SDK: **48/48** tests passed.
- DSH auto-ingest plugin: **7/7** Node tests passed; a synthetic message with
  NUL bytes was sanitized by the indexer before chunking.
- Python compilation: no errors.
- Markdown link check: 28 files, 208 relative links, 0 broken.
- External scanners (`gitleaks`, `trufflehog`, `pip-audit`, `npm audit`,
  `bandit`) were not available in the release environment and were not run; a
  regex and manual review of the public tree was performed instead.

## Upgrade

1. Back up the database and your deployment files first. See
   [`docs/update.md`](docs/update.md) for the full procedure, including the
   rollback steps.
2. Rename the server environment keys from `CONTEXTD_*` to `ANAMNESIS_*` and
   keep the existing token and other values. Use
   [`deploy/anamnesis.env.example`](deploy/anamnesis.env.example) as the
   reference. Point `ANAMNESIS_BACKEND`, `ANAMNESIS_DB` (and
   `ANAMNESIS_TENANT_DIR` if used) or `ANAMNESIS_PG_DSN` at your existing data.
   Existing SQLite files and PostgreSQL databases remain intact, and existing
   database and role names are allowed. Do not let the service start with
   default paths while existing data is elsewhere; otherwise it creates a new
   empty store.
3. Install the application files under `/opt/anamnesis`, update the systemd
   unit to use `/opt/anamnesis`, `/etc/anamnesis/anamnesis.env` and
   `WorkingDirectory=/opt/anamnesis`, then start the `anamnesis` service.
4. Update MCP configuration and SDK clients to `ANAMNESIS_URL`,
   `ANAMNESIS_TOKEN` and the optional `ANAMNESIS_TEAM`. HTTP header names
   (`X-Context-Token`, `X-Context-Team`) are unchanged. Check the variable
   table in [`docs/ingestion.md`](docs/ingestion.md) for the bundled helper
   scripts, because some still use `CTXD_TOKEN`.
5. On first start, the schema migrations run automatically: the `facts`
   archive column and partial `ux_facts` index (SQLite and PostgreSQL, public
   and tenant schemas), and the PostgreSQL search schema `4` rebuild. Allow
   time for the rebuild on a large database and wait for `/health`; then check
   `/doctor`.
6. After restoring archived records, run an incremental `POST /reindex` if
   you need vectors for them. After changing the embedding model, run
   `POST /reindex?force=true` in each store. For a different model, run a
   separate Anamnesis instance with its own configuration and database.
7. To roll back after the migrations have run, stop the service, restore the
   pre-upgrade database backup and the previous application files, and start
   the old service. Do not point 0.0.1 at a database already migrated to
   search schema `4`.

## License

Anamnesis is distributed under **AGPL-3.0-or-later with the additional terms
under §7**. The attribution, the standard AGPL v3 text, and the additional
terms in §7(b), §7(c) are in [`LICENSE`](LICENSE).
