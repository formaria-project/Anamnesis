# Anamnesis 0.0.3

**Release date:** 2026-12-29

Anamnesis 0.0.3 is a memory-lifecycle release. It adds reversible archive and
restore, a preview mode for permanent deletion, and clearer diagnostics for
embedding configuration across stores. It also includes all 0.0.2
memory-integrity fixes.

## What's new

- **Reversible archive.** `POST /archive` hides records without deleting them;
  `POST /restore` brings them back. Both accept `id`, `ids`, `topic` and
  `dry_run` as query parameters or JSON body fields. Archived records are
  excluded from ordinary retrieval, context, sources, graph and MemFS
  projections; `include_archived=true` on `/recall`, `/context`, `/source` and
  `/graph/facts` shows them on request. Restore preserves `invalid_at`,
  `expires_at`, pinned/priority state and provenance. If an active record with
  the same `(topic, kind, text, source_path)` already exists, restore reports
  it in `conflicts` and leaves the archived row in place.
- **Preview of permanent deletion.** `DELETE /forget?dry_run=true` reports what
  would be erased (`would_delete`, `count`, up to 100 `ids`, `truncated`)
  without changing data. The real `/forget` remains a hard erase of rows and
  their derived data, including archived rows. The MemFS guard applies in
  dry-run too.
- **Embedding scope diagnostics.** `/doctor` adds a non-critical `embed_scope`
  check that compares the process embedding model and dimension with the
  current store's recorded `meta`. Documentation explains that embedding
  settings are process-wide and shared by every store, while metadata is
  recorded per store, and how to run a separate instance for a different
  model.
- **Memory integrity from 0.0.2.** Duplicate and near-duplicate detection is
  scoped to the same store, topic and kind; `GET /recall?as_of=T` evaluates
  `expires_at` at the snapshot date `T`; and a longer near-duplicate wording
  creates a new version while the previous text remains in history.

## Changes

### Breaking changes

- If you are upgrading from 0.0.1, review the 0.0.2 client changes: `merged`
  returns the id of the new record when a longer wording is stored, and the
  same or a similar text in another topic or kind is a new record. Manual
  `POST /dedupe` follows the same topic-and-kind rule.
- Active-row uniqueness is now a partial unique index. A restore that would
  create an active duplicate does not overwrite it: the archived record stays
  archived and appears in `conflicts` with the active record id.
- `/verify` and `/pin` on an archived record return `409` with
  `{"code": "archived"}`; restore the record first. `/rollback` skips archived
  chunks and reports them in `skipped_archived`.

### Changed

- `/health` and `/stats` keep `facts` as the total and add `active` and
  `archived`; `topics` lists active records only, `topics_archived` lists
  archived ones. `/ingest/stats` `facts_by_kind` counts active records only
  and `archived_by_kind` is new. `/doctor` shows the archive count.
- Archived records are hidden from `/recall` (all channels and the empty
  query), `/recall_hook`, `/context`, `/source`, `/episode`, `/stale`,
  `/links`, `/related`, open conflicts, graph neighbors/path/pending_facts and
  MemFS read-only projections. `include_archived=true` on `/recall`,
  `/context`, `/source` and `/graph/facts` includes archived records but does
  not override `invalid_at` or `expires_at`. `/version` and `/diff` keep
  archive in historical reconstruction; `/graph/node/{id}` remains diagnostic.
- Archive state does not change `invalid_at`, `expires_at`, `pinned`,
  `priority`, provenance, keys, entities or links. Archived records do not
  participate in dedupe, maintenance, LLM consolidation, graph backfill or
  `/reindex`; new active records are never confirmed by archived ones.
- Restoring a record does not recalculate its vector. Run an incremental
  `POST /reindex` if needed; lexical search, entities and graph work
  immediately. `/reindex?force=true` clears the store's vector rows (including
  those of archived records) and indexes active records only.

## Fixes

- Background dedupe no longer merges records with different wording and counts
  only merges it actually performs.
- Exact dedupe, manual `/dedupe` and maintenance never mix topics or kinds and
  never touch archived records.
- PostgreSQL startup explicitly migrates a pre-archive `ux_facts` index to the
  partial unique index in both the public and tenant schemas.

## Verification

- Python SQLite: **602 tests collected, 600 passed, 2 skipped** on Windows with
  Python 3.12.14. The skips are the PostgreSQL module (not enabled in the
  SQLite run) and a symlink test unavailable on Windows.
- PostgreSQL 16 + pgvector: **56 passed, 1 skipped** on a separate temporary
  test database, including archive/restore workflows and migration from a
  pre-archive schema. The skip is the SQLite-only schema migration test; the
  production database was not modified.
- JavaScript SDK: **47/47** tests passed (Node.js 24).
- DSH auto-ingest plugin: **7/7** tests passed.
- Python compilation: no errors.
- Markdown link check: 28 files, 195 relative links, 0 broken.

## Upgrade

- Back up the database before upgrading. Replace the server files and restart
  the Anamnesis process.
- SQLite and PostgreSQL (public and tenant schemas) apply the schema migration
  automatically on startup: `facts.archived_at` is added and `ux_facts` is
  replaced with a partial unique index over active rows. Existing data remains
  in place; no reindex is required for the archive feature.
- `/archive` hides records from ordinary API responses but keeps them in the
  database. For permanent erasure use `DELETE /forget`; it also erases archived
  rows. `/restore` cannot bring back records removed by `/forget`.
- Embedding settings are unchanged. After changing the embedding model, run
  `POST /reindex?force=true` in each store. For a different model, run a
  separate Anamnesis instance with its own configuration and database.
- If you are upgrading from 0.0.1, also apply the 0.0.2 client changes for
  `merged` and topic/kind-scoped dedupe.

## License

Anamnesis is distributed under **AGPL-3.0-or-later with the additional terms
under §7**. The attribution, the standard AGPL v3 text, and the additional
terms in §7(b), §7(c) are in [`LICENSE`](LICENSE).
