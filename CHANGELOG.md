# Changelog

## 0.2.0 — 2026-12-29

### Added
- Fact version history: `GET /fact/{fact_id}/history` returns every version
  connected to a fact through `superseded_by` and active explicit
  `fact_link(kind='supersedes')` edges, in both directions from any version
  id. Versions are ordered oldest first and include their stored fields,
  state (`active`, `superseded`, `inactive`, `archived`) and
  `parents`/`children` ids. `changes` contains one unified diff per
  replacement with `added`/`removed` line counts; `context_lines` (0–10)
  controls diff context. Branched lineages, archived versions and inactive
  versions without an available successor are included; an unknown id
  returns `404`. The endpoint is read-only and adds no schema migration.
  Explicit supersedes links keep an older version connected to its
  replacement after the older text is remembered again and reactivated.
- Python SDK helper `fact_history(fact_id, context_lines=2)` and JavaScript
  SDK helper `factHistory(factId, contextLines = 2)` with the `fact_history`
  snake_case alias.

### Fixed
- DSH auto-ingest indexer strips NUL bytes from message text before chunking,
  so PostgreSQL does not reject a batch with "text fields cannot contain NUL
  (0x00) bytes".

This release also includes the changes listed under 0.1.0, 0.0.3 and 0.0.2
below.

## 0.1.0 — 2026-12-29

### Changed
- **Breaking:** configuration, startup commands, service units, deployment
  examples and default paths use the Anamnesis namespace. Environment
  variables use the `ANAMNESIS_*` prefix; the server module is
  `server/anamnesis.py` (started as `anamnesis:app`), the MCP server is
  `server/anamnesis_mcp.py`, the hook is `clients/anamnesis_hook.py`, the
  systemd unit is `deploy/anamnesis.service`, the PostgreSQL container example
  is `anamnesis-pg`, and default paths are `/srv/anamnesis`, `/etc/anamnesis`
  and `/opt/anamnesis`. No compatibility aliases are provided; update
  environment files, scripts and deployment units before starting this
  version.
- **Breaking (from 0.0.2):** `merged` returns the new record id when a longer
  near-duplicate wording is stored; identical or similar text in another topic
  or kind is a new record, and `POST /dedupe` groups by topic and kind.
- PostgreSQL search schema version is `4`. Startup creates
  `anamnesis_search_normalize` and `anamnesis_search_sync`, recreates
  `facts_search_*` triggers and rebuilds `fact_search` in public and tenant
  schemas. Existing data is retained.
- `docs/update.md`, deployment examples, READMEs, SDKs, hooks and guides use
  the new names and defaults.
- The HTTP headers `X-Context-Token` and `X-Context-Team` are unchanged.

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
