# Changelog

## Unreleased (branch `schema-temporal`)

### Added
- Search quality (P1). Explicit usefulness feedback: `POST /feedback` with
  `{"id", "verdict": "useful"|"wrong"}` increments `facts.useful_count` /
  `facts.wrong_count` and multiplies the item's score in `/recall` by
  `1 + 0.5 * (useful - wrong) / (useful + wrong + 1)` (bounded 0.5…1.5,
  1.0 without votes); feedback is independent of hits/usage and is summed on
  exact-duplicate merge. `/recall` gains optional `min_score` (0…1) applied
  to `score_no_decay` after rerank and before layers/limit/budget; exact
  entity hits (`ent: 1`) are exempt; `dropped.score` counts filtered
  candidates and `dropped.cands` is the pre-threshold total. New response
  fields: `min_score`, `vector_reason`, `vector_error`, `vector_used`
  (`ok`, `empty_query`, `vec_w_zero`, `embed_not_configured`,
  `embed_failed`, `index_unavailable`, `search_failed`), block `feedback`
  and per-item `feedback_multiplier`, `useful_count`, `wrong_count`.
  Query-side morphology for both backends: a Python stemmer shortens query
  words to a stem and matches it as a prefix (`ANAMNESIS_FTS_PREFIX`,
  default on; `0` restores exact forms); the FTS index and
  `PG_SEARCH_SCHEMA_VERSION` stay unchanged. SQLite `_migrate()` adds the two
  counters; PostgreSQL raises `PG_SCHEMA_VERSION` to `8` with
  `_pg_migrate_schema_v8` (two `facts` columns, `facts_useful_count_chk`,
  `facts_wrong_count_chk`; existing rows get `0`/`0` without backfill).
  Python SDK `feedback(...)`, JS SDK `feedback(...)`, MCP `memory_feedback`
  plus `min_score`/`track_hits` on `memory_search`. Covered by
  `tests/test_search_p1.py`, `test_pg_schema_v8_feedback_columns_and_migration`,
  SDK/MCP tests and `docs/retrieval.md`/`docs/api.md`; upgrade guide is
  `docs/update.md` section 12.
- Extraction policies and categories (stage 7), **inactive until an
  administrator publishes a policy**. A versioned policy document sets
  `include`/`exclude` rules, per-message and per-session fact limits, language,
  preferred `kind`/`topic`, declared categories and extra instructions. New
  control-plane table `platform_policy` keeps immutable versions for `tenant`,
  `team` and `profile` scopes; `GET/PUT /platform/policy`,
  `GET /platform/policy/versions` require an admin of that scope, and
  `GET /policy/extraction` returns the effective policy to any read token
  (profile override → team; tenant policy is not inherited; a disabled policy
  does not fall back). `facts` gains `category`, `policy_version` and
  `policy_ref`; duplicates fill only empty fields, `/recall` and `/memories`
  accept exact `category`, and history exposes the fields. `/remember`,
  `/remember_bulk`, `/source/version` and `/ingest` accept
  `category`/`policy_version`/`policy_ref` as data markup and provenance;
  manual writes do not apply include/exclude or check declared categories.
  `session_ingest` optionally fetches the policy (`--policy` or
  `INGEST_POLICY`, **off by default**, plus `INGEST_TEAM`), fails closed on a
  policy fetch/apply error, supports `--decisions-out` and enforces rules
  again server-side; LLM intake and Dream apply the active policy
  automatically, validate model-proposed categories, filter candidates/facts
  and report `category`/`policy_version`/`policy_ref`/`policy_decisions` and
  `[policy <ref> v<version>]` in `consolidation_log`. SQLite `_migrate()` adds
  the columns and `ix_facts_category`; PostgreSQL raises
  `PG_SCHEMA_VERSION` to `7` with `_pg_migrate_schema_v7` (three `facts`
  columns, `facts_policy_version_chk`, partial `ix_facts_category`,
  `platform_policy` and `ix_platform_policy_scope`; existing rows get
  `''`/`0`/`''` without backfill, `PG_SEARCH_SCHEMA_VERSION` stays `"4"`).
  Python/JavaScript SDKs gain `get_extraction_policy`/`getExtractionPolicy`,
  `get_platform_policy`/`getPlatformPolicy`,
  `list_platform_policy_versions`/`listPlatformPolicyVersions` and
  `put_platform_policy`/`putPlatformPolicy` (with snake_case aliases).
  Covered by `tests/test_extraction_policy.py`, `tests/test_policy_apply.py`,
  `test_pg_schema_v7_policy_columns_and_migration`, SDK tests and
  [docs/policies.md](docs/policies.md); upgrade guide is
  [docs/update.md](docs/update.md).
- Usage-based memory decay (stage 6), **off by default**. `facts` now stores
  `use_count` and `last_used_at`; a real `/recall` with `track_hits=true`
  updates `hits`, `use_count` and `last_used_at` in one batch. `ANAMNESIS_DECAY=1`
  enables a `0.3…1.5` score multiplier after ranking, based on the freshness
  and frequency of the last uses; `pinned`, `constraint` and `decision` are
  protected, unused records are not dropped, and the candidate pool grows to
  `max(2×base, top_k×3, ANAMNESIS_DECAY_POOL_MIN)`. Tunables:
  `ANAMNESIS_DECAY_TAU_DAYS` (30), `ANAMNESIS_DECAY_FREQ_CAP` (10),
  `ANAMNESIS_DECAY_POOL_MIN` (50); the flag is global and read at import.
  `score_no_decay`, `decay_multiplier`, `use_count`, `last_used_at` and the
  `decay` block are returned by `/recall`; `/health` reports `decay_enabled`;
  `/memories` and fact history expose the usage fields. `/recall_hook`,
  `/context`, `/memories` and `track_hits=false` never update usage. SQLite
  migrates additively in `_migrate()`, PostgreSQL schema v6 adds both columns
  and `facts_use_count_chk CHECK (use_count >= 0)` without backfill
  (`PG_SEARCH_SCHEMA_VERSION` stays `"4"`). Enable only after measuring on
  your own data; see [docs/retrieval.md](docs/retrieval.md#затухание-по-обращениям-этап-6)
  and [docs/update.md](docs/update.md).
- Structured stderr logging for the API and background workers: UTC
  timestamp, level, logger, request id and message. `X-Request-ID` is accepted
  in a strict 1–64 character alphabet or generated, echoed in the response,
  and included in JSON `500` errors. The level is controlled by
  `ANAMNESIS_LOG_LEVEL`. Silent `except/pass` handlers in the server were
  replaced with debug/warning logs.
- Input limits: `ANAMNESIS_MAX_TEXT_CHARS` (default 20000) for text in
  `/remember`, `/remember_bulk`, `/source/version` and `/ingest` items, and
  `ANAMNESIS_MAX_BATCH_ITEMS` (default 1000) for batches. Request validation
  returns `422`; oversized queued/internal text returns `413` or a queue item
  error.
- Secret masking before fact storage and `/ingest` queueing: private keys,
  common token formats, credentials in URLs and password/token assignments are
  replaced with `[REDACTED]`. Hashes and deduplication use masked text;
  MemFS blocks are masked during reconciliation. This is not a DLP and does
  not rewrite existing records.
- Per-process token-bucket rate limiting for non-public paths, keyed by a
  SHA-256 hash of the token (or the client host in insecure mode).
  `ANAMNESIS_RATE_LIMIT` / `ANAMNESIS_RATE_WINDOW` default to 300 requests per
  60 seconds; violations return `429` with `Retry-After`. `0` disables the
  limiter.
- PostgreSQL connection pooling through `psycopg-pool` with
  `ANAMNESIS_PG_POOL_MIN`, `ANAMNESIS_PG_POOL_MAX` and
  `ANAMNESIS_PG_POOL_TIMEOUT`. Connections are returned with uncommitted work
  rolled back and the default tenant's `search_path` reset. The pool closes on
  service shutdown.
- Single-leader background workers: one process per database runs the ingest
  queue, maintenance, LLM and graph backfill workers. PostgreSQL uses a
  session advisory lock scoped to the current database; SQLite uses a
  `.anamnesis-worker.lock` file. Followers serve HTTP and take over after the
  leader exits. `ANAMNESIS_WORKER_LEADER_POLL` and
  `ANAMNESIS_WORKER_LEADER_HEARTBEAT` default to 5 seconds.
- PostgreSQL schema milestones: numbered, idempotent migrations tracked in
  `meta.pg_schema_version`. Migration 1 converts stored timestamps to
  `timestamptz` (except legacy `facts` fields where an empty string is part
  of the contract), adds CHECK constraints on facts and foreign keys from
  facts to `superseded_by` and five dependent tables. Orphan rows in those
  tables and dangling `superseded_by` are cleaned before validation.
- PostgreSQL HNSW tuning: `ANAMNESIS_PG_VEC_METRIC` (`l2` default or
  `cosine`), `ANAMNESIS_PG_HNSW_M`, `ANAMNESIS_PG_HNSW_EF_CONSTRUCTION` and
  `ANAMNESIS_PG_HNSW_EF_SEARCH`. The index is rebuilt once when the metric
  or build parameters change; L2 remains the default for ranking parity.
- Event time: optional nullable `facts.occurred_at` (SQLite `TEXT`, PostgreSQL
  `TIMESTAMPTZ`) with index `ix_facts_occurred`. `/remember`,
  `/remember_bulk`, `/source/version` and `/ingest` accept `occurred_at` as
  `YYYY-MM-DD` (UTC midnight) or a timestamp with an explicit offset; naive or
  invalid values return `422`, offsets are normalized to UTC, and an empty
  value means "unknown" rather than "now". Duplicates fill only an empty date
  event; existing rows get no backfill. The DSH auto-ingest plugin sends each
  message event's own time (not the session header), and `session_ingest`
  reads explicit top-level transcript metadata.
- Temporal recall: `time_basis=created|occurred` (default `created` preserves
  the previous `valid_from`/`created_at` ranking), `reference_date` as the
  freshness reference (not `as_of`), and an explicit
  `occurred_from`/`occurred_to` filter that matches only known `occurred_at`
  values, inclusively; a date in `occurred_to` covers the whole UTC day. The
  response echoes `reference_date`, `time_basis` and normalized bounds, and
  items include `occurred_at`.
- PostgreSQL schema migration 2 (`meta.pg_schema_version = 2`): adds nullable
  `facts.occurred_at TIMESTAMPTZ` and `ix_facts_occurred`, idempotently and
  without backfill.
- Memory scopes: optional `agent_id` (lowercase slug, 1–64 chars), `episode_id`
  and flat `metadata` (up to 32 keys, canonical JSON up to 4096 bytes, scalar
  string/number/boolean/null values) on `/remember`, `/remember_bulk`,
  `/source/version` and `/ingest`. Invalid values return `422`. Old rows keep
  `NULL` (no backfill); repeats fill only empty scope fields and never overwrite
  known ones, and deduplication rules are unchanged. Existing rows remain
  visible in unfiltered queries.
- Whitelisted `/recall` filters: exact `agent_id`, `episode_id`, `kind`,
  `source`, all-required `tags`, `created_from/to`, `occurred_from/to` and
  typed `metadata.<key>` equality (`"true"` differs from boolean `true`,
  `5` and `5.0` share one number value). Trace kinds (`reasoning`, `tool`,
  `trace`) stay hidden unless `traces=true`,
  `ANAMNESIS_TRACES_IN_RECALL=1` or an explicit `kind` is given. SQL channels
  filter in SQL (the PostgreSQL vector query joins `facts` before `LIMIT` and
  doubles its candidate pool when filters are active); graph and fallback hits
  pass a final post-filter before `max_rrf` and the result caps. `/recall_hook`
  keeps its contract and accepts no scope filters.
- Read-only `GET /memories` inspector with the same whitelisted filters,
  `limit` 1–200, `as_of`, `include_superseded`/`include_expired`/
  `include_archived`, `id DESC` ordering and an opaque keyset `cursor`/
  `next_cursor` (`400 invalid cursor`, `422` on bad filters). It returns
  `{ok, count, items, next_cursor}` with full stored text, leaves `hits`
  untouched and does not hide trace kinds. It requires read scope (`reader` is
  enough) and is an inspector, not a replacement for `/recall`.
- Scoped deletion and expiry: `DELETE /forget` now requires at least one of
  `id`, `topic`, `agent_id`, `episode_id` (`400` without a selector); the
  selectors intersect, and dry-run returns `would_delete`, `count`, up to 100
  sorted `ids` and `truncated`; apply returns `deleted` and `count`. A missing
  id or an id outside the selected scope deletes 0 rather than returning
  `404`; MemFS-owned records still return `409 memfs_owned`, even in dry-run.
  `POST /expire` accepts optional `agent_id`/`episode_id` to narrow the
  selection. Both require write scope (`reader` gets `403`), and scopes only
  narrow selection inside the store chosen by the token/profile/team.
- Storage for scopes: SQLite adds `agent_id`, `metadata`, `fact_meta`
  (`value_type`/`value_text`, `WITHOUT ROWID`), lookup indexes and triggers
  enforcing a JSON-object `metadata`; PostgreSQL adds migration 3
  (`meta.pg_schema_version = 3`, `PG_SCHEMA_VERSION = 3`) with
  `agent_id TEXT`, `metadata JSONB`, CHECK constraints, `fact_meta` with
  `ON DELETE CASCADE`, `ix_facts_agent`, `ix_facts_created` and
  `ix_fact_meta_lookup`. Migrations are additive and idempotent; SQLite
  `_migrate()` creates the pieces on start and PostgreSQL applies
  `ADD COLUMN IF NOT EXISTS`, `CREATE ... IF NOT EXISTS` and
  `NOT VALID` + `VALIDATE CONSTRAINT` checks. No backfill; `episode_id` on
  PostgreSQL is covered by the existing partial `ix_facts_episode`.
- Client surfaces for scopes: Python SDK `remember(..., agent_id, metadata)`,
  filter pass-through in `recall`, `memories`, `forget` and `expire`; JavaScript
  SDK `remember`/`recall` options, `encodeQuery` object encoding, `memories`,
  `forget` and `expire`; MCP `memory_search`/`memory_write`/`memory_forget`
  scope parameters (`memory_context` unchanged); `session_ingest` flags
  `--agent-id`, `--episode-id`, `--metadata` and env `INGEST_AGENT_ID`,
  `INGEST_EPISODE_ID`, `INGEST_METADATA` (CLI over env over transcript);
  DSH auto-ingest `ANAMNESIS_DSH_AGENT_ID`/`ANAMNESIS_DSH_METADATA`, CLI flags
  and plugin config `agentId`/`metadata`.
- Stage 3 accounts and browser sign-in API: `/ui/auth/methods`,
  `/ui/auth/local`, `/ui/auth/logout`, `/ui/auth/logout-all`,
  `/ui/auth/session`, `/ui/auth/sessions`, `DELETE /ui/auth/sessions/{id}`,
  `/ui/auth/password` and OIDC `/ui/auth/oidc/start`/`callback`. The routes
  exist only with `ANAMNESIS_UI=1`; the `/ui` pages themselves are planned for
  stage 5. The public API remains token-only, browser sessions are not accepted
  there, and account/auth admin endpoints require the root token. Startup with
  `ANAMNESIS_UI=1` requires a local account, valid OIDC, or `ANAMNESIS_TOKEN` as
  break-glass, and rejects a missing `argon2-cffi` when password accounts exist.
- Local accounts with Argon2id password hashes (`argon2-cffi` added to
  `requirements.txt`; `requirements-auth.txt` pins the checked versions),
  PHC storage with rehash on login and a 12–256 character password policy.
  Server-side sessions store only SHA-256 hashes of 256-bit session and CSRF
  tokens, use `Secure` `__Host-anamnesis_session`/`__Host-anamnesis_csrf`/
  `__Host-anamnesis_oidc` cookies when `ANAMNESIS_AUTH_COOKIE_SECURE=1`,
  enforce absolute (`ANAMNESIS_AUTH_SESSION_TTL`, 43200 s) and idle
  (`ANAMNESIS_AUTH_SESSION_IDLE`, 7200 s) lifetimes, revoke/rotate sessions on
  password and account changes, check CSRF and `Origin`/`Referer`, and throttle
  failed local logins per username+IP hash (`ANAMNESIS_AUTH_MAX_FAILS` 10 per
  `ANAMNESIS_AUTH_FAIL_WINDOW` 900 s, `429` with `Retry-After`). Security events
  go to `platform_auth_event` with IP only as a SHA-256 hash and no secrets.
- OIDC Authorization Code + PKCE S256 for Authentik (`ANAMNESIS_OIDC_*`):
  discovery with issuer verification, HTTPS-only issuer/endpoints and redirect
  URI (HTTP only on loopback), one-time state flows, userinfo-based claims,
  optional auto-provisioning gated by verified email domains and/or groups
  (`AND` when both are configured), optional email linking, and group-to-team/
  role/root mapping via `platform_group_map`. Synchronization changes only
  `source='oidc'` memberships and `root_source='oidc'` root, leaves manual
  memberships and local root untouched, and revokes OIDC root when its group is
  gone. ID-token signatures are not verified; userinfo is the source of claims.
- Account/auth administration surface: `/platform/accounts*`,
  `/platform/auth/events` and `/platform/group-map*` (root token only), plus
  `scripts/auth_admin.py` with `bootstrap`, `account create/list/passwd/
  disable/enable`, `root grant/revoke`, `identity link/unlink` and
  `sessions list/revoke`. `ANAMNESIS_ENV_FILE` loads `ANAMNESIS_*` values before
  startup, generated passwords are printed once, and disabling or revoking the
  last active root is refused unless `--force` is given.
- Stage 3 storage: SQLite adds `platform_account`, `platform_identity`,
  `platform_session`, `platform_auth_event`, `platform_auth_flow`,
  `platform_group_map` and `platform_member.source` (default `'manual'`).
  PostgreSQL raises `PG_SCHEMA_VERSION` to `4`: migration v4 adds the same six
  tables (`BIGINT GENERATED BY DEFAULT AS IDENTITY`, `TIMESTAMPTZ`), 11 indexes
  including the partial unique `ux_platform_account_email`, and
  `platform_member.source`; it is idempotent and preserves existing data with
  old memberships marked `'manual'`.
- Stage 4 work tracker: REST `/work/*` for projects, tasks (`goal`/`task`/`bug`/
  `idea`, six statuses, parent trees, priorities, progress), dependencies
  (`blocks`/`relates`/`duplicates`/`supersedes`), agent `claim`/`release`
  leases with a TTL (`ANAMNESIS_WORK_CLAIM_TTL`, default `3600`, 30…604800, read
  at claim time and lazily expired), an append-only event journal with
  `before_id` pagination and idempotent `completed`/`cancelled`/`blocked`
  events, session cards and `primary`/`supporting` task links, and links from
  tasks or events to existing facts without copying text. Tasks carry an
  optimistic `version` (`If-Match` is accepted on task mutations); archive and
  restore replace physical deletion; `owner_profile_slug` is a label, while
  ownership is the creator (`created_by`) and `admin` can force claim/release
  and archive any task. All `work_*` live in the current profile/team store and
  are isolated like other data (`X-Context-Team`).
- Stage 4 storage: SQLite adds `work_project`, `work_task`, `work_dependency`,
  `work_session`, `work_task_session`, `work_event` and `work_fact_link` plus
  20 `ix_work_*`/`ux_work_*` indexes and a `facts_work_link_ad` trigger that
  removes fact links when a fact is physically deleted; existing SQLite stores
  get them from `SCHEMA` at start. PostgreSQL raises `PG_SCHEMA_VERSION` to `5`: additive,
  idempotent migration v5 creates the same seven tables and 20 indexes in
  `public` and every `tenant_*` schema with `BIGINT IDENTITY`, `TIMESTAMPTZ`,
  `JSONB` and FK/CHECK constraints. The schema v5 migration is covered by
  `tests/test_postgres_backend.py::test_pg_schema_v5_work_tables_indexes_and_migration`;
  SQLite behaviour is covered by `tests/test_work.py` (13 tests).
- Stage 4 client surfaces: MCP tools `work_ready`, `work_create`, `work_update`,
  `work_checkpoint` and `work_link_session`; 37 work methods in the Python SDK
  (`work_stats`, `work_projects`, `work_tasks`, `work_ready`, `work_claim`,
  `work_events`, `work_link_session`, …) and JavaScript SDK (`workStats`, …,
  with snake_case aliases), all with the same auth/store rules and SDK error
  handling as memory methods. HTML/JS `/ui` pages for the tracker are planned
  for stage 5; automatic task extraction from chat and automatic summary facts
  are not included.

### Changed
- `/recall` now defaults to `track_hits=false`: plain searches no longer
  update `hits`, `use_count` and `last_used_at`; pass `track_hits=true`
  explicitly when usage statistics are wanted (`/recall_hook` already did
  not write usage). Documentation for near-duplicate handling now states
  the actual rule: Jaccard ≥ 0.9 over at least 5 stems, numeric stems
  excluded, same store/topic/kind, only
  `fact`/`decision`/`constraint`/`settings`; this differs from the
  result-time `dedup` threshold of 0.72.
- Empty `ANAMNESIS_TOKEN` now requires an explicit
  `ANAMNESIS_ALLOW_INSECURE=1`. Without the flag the service refuses to start
  (on every host, including loopback) and requests without a token get `401`.
  The flag logs a warning and is intended only for tests/local debugging.
- SQL placeholder translation in PostgreSQL moved from regular-expression
  substitution to a small SQL tokenizer: `?` placeholders, literal `%`,
  comments, quoted strings/identifiers, E-strings and dollar-quoted bodies
  are handled without rewriting quoted text.
- PostgreSQL statements now use `psycopg.ClientCursor`: string parameters
  are bound as unknown literals and get their type from SQL context, so
  existing queries continue to pass ISO date strings to `timestamptz`
  columns. Rows return timestamps as UTC ISO strings with `+00:00`, matching
  the SQLite API contract.
- `requirements.txt` now includes `psycopg-pool>=3.2`. README, API, ingestion,
  storage, PostgreSQL, architecture and operations docs plus
  `deploy/anamnesis.env.example` describe the new settings and limits.
- `/recall` temporal filters and the new scope/metadata filters share one
  SQL-plus-post-filter path, while unfiltered queries keep their previous
  behavior; `channels`/`matched` still describe channel candidates before the
  final post-filter. `DELETE /forget` responses now include `count` alongside
  `deleted`/`would_delete`.
- README, API, retrieval, storage, PostgreSQL, operations, update, ingestion,
  teamwork and SDK docs describe memory scopes, typed metadata filters, the
  `/memories` inspector, scoped deletion/expiry and schema migration 3.
- `docs/storage.md`, `docs/postgres.md`, `docs/ops.md`, `docs/update.md`,
  `deploy/anamnesis.env.example`, `README.md` and `README.ru.md` describe stage 3
  accounts, sessions/CSRF, OIDC/Authentik, the auth CLI and PostgreSQL schema
  v4. With `ANAMNESIS_UI=1`, an empty `ANAMNESIS_TOKEN` is accepted when a local
  account or OIDC is configured; the token remains the root/break-glass token
  and public data API authentication is still required.
- New `docs/work.md` (stage 4 contract) and updates to `docs/api.md`,
  `docs/storage.md`, `docs/postgres.md`, `docs/teamwork.md`, `docs/ops.md`,
  `docs/update.md`, `docs/platform.md`, `docs/ingestion.md`,
  `docs/architecture.md`, `README.md`, `README.ru.md` and `sdk/README.md`
  describe `/work/*`, `work_*` storage and schema v5, roles/isolation, MCP/SDK
  methods, operations and the stage-4 upgrade.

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
