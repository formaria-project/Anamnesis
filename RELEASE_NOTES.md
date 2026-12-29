# Anamnesis 0.0.2

**Release date:** 2026-12-29

Anamnesis 0.0.2 is a memory-integrity release. It makes record ownership by
topic explicit, makes historical snapshots respect record TTL, and keeps the
previous wording when a longer near-duplicate wording replaces a record.
There are no schema migrations or new dependencies.

## What's new

- **Topic-scoped memory.** Duplicate and near-duplicate detection now works
  only inside the same store, topic and kind. The same wording in another
  topic or with another kind is a separate fact; the manual `/dedupe` cleanup
  follows the same rule.
- **Correct historical TTL.** `GET /recall?as_of=T` evaluates `expires_at` at
  the snapshot date `T`, not against today. A decision that was valid on `T`
  remains visible in that snapshot after it has expired in ordinary queries.
- **Versioned merges.** When a longer near-duplicate wording is stored, a new
  record is created and the previous record is invalidated with
  `superseded_by`; the old text remains available in history.

## Changes

### Breaking changes

- `merged` now returns the id of the **new** record when the incoming wording
  is longer. Clients that reuse the returned id for later operations should
  take the id from the response. When the incoming wording is a shorter or
  equal subset, it confirms the existing record and returns its id unchanged.
- Remembering the same or a near-duplicate text under a different topic or
  kind no longer returns the record from another topic or kind; it inserts a
  new fact.

### Fixed

- TTL no longer removes a record from an `as_of` snapshot on a date when the
  record was still valid. `include_expired=true` bypasses only the TTL check.
- Background dedupe no longer merges records with different wording, and
  reports only merges it actually performs.

## Verification

- Python SQLite: **576 tests collected, 574 passed, 2 skipped** on Windows
  with Python 3.12.14. The skips are the PostgreSQL module (not enabled in the
  SQLite run) and a symlink test unavailable on Windows.
- PostgreSQL 16 + pgvector: **33 passed** on a separate temporary test
  database.
- JavaScript SDK: **47/47** tests passed (Node.js 24).
- DSH auto-ingest plugin: **7/7** tests passed.
- Python compilation: no errors.
- Markdown link check: passed; details are in `TEST_RESULTS.txt`.

## Upgrade

- Replace the server files and restart the Anamnesis process. No database
  migration is required; the existing data and configuration remain valid.
- Update clients that cache the id returned by `merged` to use the new id from
  the response when a longer wording is stored.
- Review `docs/api.md` and `docs/storage.md` for the topic and snapshot
  semantics.

## License

Anamnesis is distributed under **AGPL-3.0-or-later with the additional terms
under §7**. The attribution, the standard AGPL v3 text, and the additional
terms in §7(b), §7(c) are in [`LICENSE`](LICENSE).
