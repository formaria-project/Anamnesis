# Changelog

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
