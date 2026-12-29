# Changelog

## 0.0.3 — 2026-12-29

### Added
- Reversible archive: `POST /archive` hides records without deleting them and
  `POST /restore` returns them. Both accept `id`, `ids`, `topic` and `dry_run`
  in query parameters or a JSON body. Archived records are excluded from
  normal retrieval, context, sources, graph and MemFS projections;
  `include_archived=true` on `/recall`, `/context`, `/source` and
  `/graph/facts` includes them. Restore keeps `invalid_at`, `expires_at`,
  pinned/priority state and provenance; an active duplicate is reported in
  `conflicts` instead of being overwritten.
- `DELETE /forget?dry_run=true` previews a permanent deletion (`would_delete`,
  `count`, up to 100 `ids`, `truncated`) without changing data. `/forget`
  remains a hard erase and includes archived rows; the MemFS guard applies in
  dry-run too.
- Facts expose `archived_at`; `/health` and `/stats` report total/active/
  archived counts (`topics_archived` in `/stats`); `/ingest/stats` adds
  `archived_by_kind`.
- `/doctor` adds a non-critical `embed_scope` check comparing the process
  embedding model/dimension with the current store's `meta`, and reports the
  archive count.
- Documentation for embedding scope across stores: process-wide model
  settings, per-store metadata and running a separate instance for a
  different model.

### Changed
- Schema migration for SQLite and PostgreSQL (public and tenant schemas): adds
  `facts.archived_at` and replaces the full `ux_facts` unique index with a
  partial unique index over active rows.
- `/dedupe`, maintenance, near-duplicate/semantic merging, LLM consolidation,
  graph backfill and `/reindex` ignore archived rows; `merged` counts only
  merges that actually happen.
- `/verify` and `/pin` return `409` with code `archived` for archived records;
  `/rollback` skips archived chunks. `/version` and `/diff` keep archive in
  historical reconstruction; `/graph/node/{id}` remains diagnostic.
- `facts_by_kind` in `/ingest/stats` counts active records only.

### Security
- `/archive` hides records from ordinary API responses but keeps the row in
  the database. Permanent erasure remains `DELETE /forget`, which removes
  active and archived rows and their derived data.

## 0.0.2 — 2026-12-29

### Added
- `GET /recall?as_of=T` now evaluates record TTL at the snapshot date `T`
  (not against today); `include_expired=true` bypasses only the TTL filter.

### Changed
- Deduplication and near-duplicate matching are scoped to the same store,
  `topic` and `kind`. The same or a similar text in another topic or with
  another kind is inserted as a separate fact.
- `POST /dedupe` groups by normalized key within the same topic and kind;
  records from different topics or kinds are never merged.
- A longer near-duplicate wording within the same topic is stored as a new
  record; the previous text remains in history (`invalid_at`,
  `superseded_by`). `merged` returns the new record id.
- Background dedupe does not merge records with different wording and counts
  only merges it actually performs.

### Fixed
- TTL no longer hides a record from an `as_of` snapshot on a date when it
  was still valid.

## 0.0.1 — 2026-12-28

- First public release of Anamnesis: a self-hosted memory service with
  PostgreSQL 16 + pgvector (production) and SQLite (default and rollback)
  backends, hybrid retrieval, knowledge graph, MemFS, code understanding,
  team spaces, an MCP server and Python/JavaScript SDKs.
- Public guides in `docs/`, including ingestion and client integration.
- AGPL-3.0-or-later with the additional terms under §7.
- A reproducible neutral-query example on synthetic data; see
  `examples/neutral-benchmark.md`.
