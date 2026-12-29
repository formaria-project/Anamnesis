# Anamnesis 0.2.0

**Release date:** 2026-12-29

Anamnesis 0.2.0 adds a read-only fact version history API with unified diffs.
It is a cumulative feature release: it also contains reversible archive and
restore, deletion preview, embedding-scope diagnostics, memory-integrity
fixes, and the consistent Anamnesis namespace introduced in 0.1.0.

If you already run 0.1.0, this is a drop-in upgrade: no new environment
variables, no configuration changes and no schema migration are required.
Users upgrading from 0.0.1 should follow the Upgrade section below, because
0.1.0 changes the configuration namespace, module name, service unit and
default paths.

## What's new

### Fact version history

`GET /fact/{fact_id}/history` returns the connected chain of versions for any
fact id, including versions before and after the requested one. When a fact is
replaced, the old row keeps its original text and gains `invalid_at` and
`superseded_by`; a new row stores the replacement. The endpoint walks those
links in both directions, so the full lineage is available from any version
id, not only from the latest one.

Lineage follows both `facts.superseded_by` pointers and active explicit
`fact_link(kind='supersedes')` relations. This keeps the chain intact when an
older text is remembered again: the record becomes active and its
`superseded_by` pointer is cleared, but the explicit supersede link remains.
A manual `POST /link` with `kind=supersedes` is also an edge; `DELETE /link`
removes it.

```
GET /fact/42/history?context_lines=2
```

- `versions` are ordered oldest first. Each entry includes the stored `facts`
  fields (full `text`, `topic`, `kind`, dates, provenance, `revision_count`)
  and adds `state`, `parents` and `children`.
- `state` is `active` for a current version, `superseded` for a version with
  an available successor, `inactive` for a version that was closed without an
  available successor (for example by TTL, an `outdated` verification or
  forgetting its successor), and `archived` for an archived row. Archived and
  inactive versions remain visible in history. After an older text is
  remembered again, a lineage can contain more than one active version;
  `head_id` is the last version in topological order.
- `changes` has one entry per replacement edge: `from_id`, `to_id`, `at`
  (when the previous version was closed), `added`/`removed` line counts and
  `lines` with a unified diff. `context_lines` (0–10, default 2) controls the
  amount of diff context.
- If one new record replaced several older records, the lineage branches:
  `parents`/`children` and separate `changes` entries show every branch.
  Requesting any version returns the whole connected lineage.
- The endpoint requires the usual token, is scoped to the current store, only
  reads data, and returns `404` for an unknown id. See
  [`docs/api.md`](docs/api.md) for the response shape and an example.

SDK helpers are included: `AnamnesisClient.fact_history(fact_id,
context_lines=2)` in Python and `factHistory(factId, contextLines = 2)` in
JavaScript, with the `fact_history` snake_case alias in JavaScript as well.

History is built from the existing replacement links, so it covers records
whose replacement was recorded by a versioned merge, an explicit supersede,
an LLM update, conflict resolution or manual invalidation. A newly written
fact that is stored as a separate active fact has no link to another record
and therefore no shared history. The endpoint does not invent edits for
metadata-only changes, and it does not store an author or reason for each
edit; those are not part of the current data model. `DELETE /forget` erases
rows physically, so erased versions do not appear in history.

## Also included in this release

- **Archive and restore** (0.0.3): `POST /archive` hides records without
  deleting them and `POST /restore` returns them; both accept `id`, `ids`,
  `topic` and `dry_run`. `DELETE /forget?dry_run=true` previews permanent
  deletion. Archived records stay out of ordinary retrieval, context,
  sources, graph and MemFS projections; `include_archived=true` includes them
  where documented.
- **Embedding scope diagnostics** (0.0.3): `/doctor` compares the process
  embedding model and dimension with the current store's recorded values.
  Embedding settings are process-wide; use a separate Anamnesis instance for
  a different model. Archived records can be reindexed with an incremental
  `POST /reindex`.
- **Memory integrity** (0.0.2): exact and near-duplicate detection is scoped
  to the same store, `topic` and `kind`; `GET /recall?as_of=T` evaluates
  `expires_at` at the snapshot date; a longer near-duplicate wording creates
  a new version while the previous text remains in history.
- **Consistent namespace** (0.1.0): `ANAMNESIS_*` environment variables, the
  `anamnesis:app` server module, `deploy/anamnesis.service` and default paths
  `/srv/anamnesis`, `/etc/anamnesis` and `/opt/anamnesis`. Existing data stays
  in place; point `ANAMNESIS_DB` or `ANAMNESIS_PG_DSN` to it. No aliases are
  provided for the previous configuration names.
- **PostgreSQL search schema 4** (0.1.0): startup creates the named search
  functions and triggers and rebuilds `fact_search` in the public schema and
  tenant schemas. Existing data is retained. On a large database allow time
  for the rebuild and avoid concurrent writes during it.

## Verification

- Python SQLite: **613 tests collected, 611 passed, 2 skipped** on Windows with
  Python 3.12.14. The skips are the PostgreSQL module (not enabled in the
  SQLite run) and a symlink test unavailable on Windows.
- PostgreSQL 16 + pgvector: **68 tests collected, 67 passed, 1 skipped** on a
  separate temporary test database. The skip is the SQLite-only schema
  migration test. The run covers fact history, archive/restore, migration
  from a pre-archive schema, and the search schema and triggers in a tenant
  schema. The production database was not modified.
- JavaScript SDK: **48/48** tests passed (Node.js 24).
- DSH auto-ingest plugin: **7/7** tests passed.
- Python compilation: no errors.
- Markdown link check: 28 files, 197 relative links, 0 broken.

## Upgrade

1. Back up the database and your deployment files first. See
   [`docs/update.md`](docs/update.md) for the full procedure.
2. **From 0.1.0:** replace the application files under `/opt/anamnesis` with
   the 0.2.0 build and restart the `anamnesis` service. No environment,
   database or unit changes are required. The history endpoint adds no
   schema migration; startup checks remain idempotent.
3. **From 0.0.1:** update the environment file to `ANAMNESIS_*` names (see
   `deploy/anamnesis.env.example`) and keep your existing token and other
   values. Point `ANAMNESIS_BACKEND`, `ANAMNESIS_DB` (and
   `ANAMNESIS_TENANT_DIR` if used) or `ANAMNESIS_PG_DSN` to your existing
   data. Existing SQLite files and PostgreSQL databases remain intact;
   existing database and role names are allowed. Do not start with the
   default paths while existing data is elsewhere, otherwise a new empty
   store will be created. Install the files under `/opt/anamnesis`, update
   the systemd unit to use `/opt/anamnesis`, `/etc/anamnesis/anamnesis.env`
   and `WorkingDirectory=/opt/anamnesis`, then start the service.
4. Update scripts, hooks, MCP configuration and SDK clients to the new
   environment variable names (`ANAMNESIS_URL`, `ANAMNESIS_TOKEN`,
   `ANAMNESIS_TEAM`). The HTTP headers `X-Context-Token` and
   `X-Context-Team` are unchanged.
5. On first start the schema migrations run automatically: the `facts`
   archive column and partial `ux_facts` unique index (SQLite and PostgreSQL,
   public and tenant schemas), and the PostgreSQL search schema version `4`
   rebuild for public and tenant schemas. On a large database allow time for
   the rebuild. `/health` and `/doctor` show the state after startup.
6. After restoring archived records, run an incremental `POST /reindex` if
   you need vectors for them. After changing the embedding model, run
   `POST /reindex?force=true` in each store. For a different model, run a
   separate Anamnesis instance with its own configuration and database.
7. `/archive` hides records from ordinary API responses but keeps them in the
   database. For permanent erasure use `DELETE /forget`; it also erases
   archived rows and removes them from fact history. `/restore` cannot bring
   back records removed by `/forget`.

## License

Anamnesis is distributed under **AGPL-3.0-or-later with the additional terms
under §7**. The attribution, the standard AGPL v3 text, and the additional
terms in §7(b), §7(c) are in [`LICENSE`](LICENSE).
