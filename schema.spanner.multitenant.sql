-- SpannerCG Multi-Tenant 50,000-Repo Decoupled Cloud Spanner Schema (GoogleSQL)
--
-- Solves BOTH 50k-repo scaling cliffs:
--   1. **100-DB/instance cliff**: BLAKE3 hash-prefixed `(shard_id, repo_id)`
--      packs all 50,000+ repos into 1..8 shared databases with uniform splits.
--   2. **28-line edit -> 27,314-mutation cliff**: decouples semantic graph
--      identity from physical source coordinates:
--        - `nodes` drops absolute line/col columns AND `idx_nodes_file_line`.
--        - `edges` drops `line_key`/`col_key` from its PRIMARY KEY (`occ_ordinal`
--          instead) and stores caller-relative `rel_line = line - caller.start_line`.
--        - `file_spans` stores ALL symbol spans for a file in ONE packed row
--          (`span_blob BYTES`, ~16B/symbol), preserving exact line/col navigation
--          and `file:line` lookup in 1 point read while turning a 28-line insert
--          at line 1 into 2 row updates (`files` + `file_spans`) instead of 27k!
--   3. **Single-split writes**: all 3 local secondary indexes use `, INTERLEAVE IN repos`.

CREATE TABLE schema_versions (
  version INT64 NOT NULL,
  applied_at INT64 NOT NULL,
  description STRING(MAX),
) PRIMARY KEY (version);

-- Root multi-tenant directory: hash-prefixed `shard_id` eliminates `org/svc-*` hotspots.
CREATE TABLE repos (
  shard_id          INT64 NOT NULL,
  repo_id           STRING(128) NOT NULL,
  git_remote        STRING(MAX),
  default_branch    STRING(128),
  languages         ARRAY<STRING(32)>,
  head_sha          STRING(64),
  extractor_version STRING(64),
  artifact_policy   STRING(16) NOT NULL DEFAULT ('optional'),
  writer_epoch      INT64 NOT NULL DEFAULT (0),
  active_job_id     STRING(64),
  files_count       INT64 NOT NULL DEFAULT (0),
  nodes_count       INT64 NOT NULL DEFAULT (0),
  edges_count       INT64 NOT NULL DEFAULT (0),
  scip_covered      INT64 NOT NULL DEFAULT (0),
  updated_at        TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true),
) PRIMARY KEY (shard_id, repo_id);

CREATE TABLE files (
  shard_id          INT64 NOT NULL,
  repo_id           STRING(128) NOT NULL,
  path              STRING(MAX) NOT NULL,
  content_hash      STRING(64) NOT NULL,
  scip_doc_hash     STRING(64),
  extractor_version STRING(32),
  language          STRING(64) NOT NULL,
  size              INT64 NOT NULL,
  modified_at       INT64 NOT NULL,
  indexed_at        INT64 NOT NULL,
  node_count        INT64,
) PRIMARY KEY (shard_id, repo_id, path),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

-- Physical source coordinates decoupled from semantic graph: ONE packed row per file!
-- `span_blob` stores sorted `[(start_line, end_line, start_col, end_col, node_id)]`,
-- enabling 1-read exact symbol navigation + O(log N) `file:line` enclosing-symbol lookup.
CREATE TABLE file_spans (
  shard_id    INT64 NOT NULL,
  repo_id     STRING(128) NOT NULL,
  file_path   STRING(MAX) NOT NULL,
  span_count  INT64 NOT NULL,
  span_blob   BYTES(MAX) NOT NULL,
  updated_at  INT64 NOT NULL,
) PRIMARY KEY (shard_id, repo_id, file_path),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

-- Location-free semantic nodes: shifting lines in a file causes ZERO `nodes` mutations!
CREATE TABLE nodes (
  shard_id       INT64 NOT NULL,
  repo_id        STRING(128) NOT NULL,
  id             STRING(64) NOT NULL,
  kind           STRING(32) NOT NULL,
  name           STRING(MAX) NOT NULL,
  name_lower     STRING(MAX) AS (LOWER(name)) STORED,
  qualified_name STRING(MAX) NOT NULL,
  file_path      STRING(MAX) NOT NULL,
  language       STRING(64) NOT NULL,
  docstring      STRING(MAX),
  signature      STRING(MAX),
  visibility     STRING(32),
  is_exported    BOOL,
  is_async       BOOL,
  updated_at     INT64 NOT NULL,
) PRIMARY KEY (shard_id, repo_id, id),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

-- Coordinate-free semantic edges: PK uses `occ_ordinal` (NEVER `line_key`/`col_key`!).
-- `rel_line = callsite_line - caller.start_line` is invariant to edits above the caller;
-- even intra-function line shifts update `rel_line` in place with ZERO secondary-index churn.
CREATE TABLE edges (
  shard_id         INT64 NOT NULL,
  repo_id          STRING(128) NOT NULL,
  id               STRING(64) NOT NULL,
  target           STRING(64) NOT NULL,
  kind             STRING(32) NOT NULL,
  occ_ordinal      INT64 NOT NULL,
  rel_line         INT64 NOT NULL,
  col              INT64 NOT NULL,
  provenance       STRING(32),
  source_file_path STRING(MAX) NOT NULL,
  CONSTRAINT FK_MT_NODES FOREIGN KEY (shard_id, repo_id, target)
    REFERENCES nodes (shard_id, repo_id, id) NOT ENFORCED,
) PRIMARY KEY (shard_id, repo_id, id, target, kind, occ_ordinal),
  INTERLEAVE IN PARENT nodes ON DELETE CASCADE;

-- Local-tenant secondary indexes (INTERLEAVE IN repos -> single-split writes, zero 2PC!).
-- Note: `idx_mt_nodes_file_line` is REMOVED — `file_spans` serves file+line in 1 point read!
CREATE INDEX idx_mt_nodes_name ON nodes(shard_id, repo_id, name), INTERLEAVE IN repos;
CREATE INDEX idx_mt_nodes_lower ON nodes(shard_id, repo_id, name_lower), INTERLEAVE IN repos;
CREATE INDEX idx_mt_edges_target_kind ON edges(shard_id, repo_id, target, kind), INTERLEAVE IN repos;

-- Per-repo receipt wall for independent registry convergence.
CREATE TABLE registry_files (
  shard_id    INT64 NOT NULL,
  repo_id     STRING(128) NOT NULL,
  file_path   STRING(MAX) NOT NULL,
  fingerprint STRING(64) NOT NULL,
) PRIMARY KEY (shard_id, repo_id, file_path),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

-- Cross-repo SCIP symbol definitions (32-byte version-stripped `symbol_hash`).
CREATE TABLE symbol_defs (
  shard_id     INT64 NOT NULL,
  repo_id      STRING(128) NOT NULL,
  file_path    STRING(MAX) NOT NULL,
  symbol_hash  BYTES(32) NOT NULL,
  symbol_norm  STRING(MAX) NOT NULL,
  symbol_full  STRING(MAX) NOT NULL,
  node_id      STRING(64) NOT NULL,
  kind         STRING(32),
) PRIMARY KEY (shard_id, repo_id, file_path, symbol_hash),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

CREATE INDEX defs_by_symbol ON symbol_defs(symbol_hash)
  STORING (symbol_norm, node_id, kind);

-- Cross-repo SCIP external symbol references.
CREATE TABLE symbol_refs (
  shard_id     INT64 NOT NULL,
  repo_id      STRING(128) NOT NULL,
  file_path    STRING(MAX) NOT NULL,
  symbol_hash  BYTES(32) NOT NULL,
  edge_kind    STRING(32) NOT NULL,
  symbol_norm  STRING(MAX) NOT NULL,
  version_ref  STRING(128),
  node_id      STRING(64) NOT NULL,
  occ_count    INT64 NOT NULL,
  first_line   INT64,
) PRIMARY KEY (shard_id, repo_id, file_path, symbol_hash, edge_kind),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

CREATE INDEX refs_by_symbol ON symbol_refs(symbol_hash)
  STORING (symbol_norm, node_id, occ_count, first_line);

-- Epoch-fenced distributed CI job ledger with 90-day TTL retention.
CREATE TABLE index_jobs (
  shard_id      INT64 NOT NULL,
  repo_id       STRING(128) NOT NULL,
  job_id        STRING(64) NOT NULL,
  epoch         INT64 NOT NULL,
  kind          STRING(16) NOT NULL,
  target_sha    STRING(64) NOT NULL,
  corpus_hash   STRING(64),
  state         STRING(24) NOT NULL,
  worker        STRING(128),
  heartbeat_at  TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true),
  created_at    TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true),
  finished_at   TIMESTAMP OPTIONS (allow_commit_timestamp = true),
) PRIMARY KEY (shard_id, repo_id, job_id),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE,
  ROW DELETION POLICY (OLDER_THAN(created_at, INTERVAL 90 DAY));

CREATE TABLE job_planned_files (
  shard_id  INT64 NOT NULL,
  repo_id   STRING(128) NOT NULL,
  job_id    STRING(64) NOT NULL,
  seq       INT64 NOT NULL,
  file_path STRING(MAX) NOT NULL,
) PRIMARY KEY (shard_id, repo_id, job_id, seq),
  INTERLEAVE IN PARENT index_jobs ON DELETE CASCADE;


-- Stored source bodies for remote code search & MCP file reads (`file_contents`).
CREATE TABLE file_contents (
  shard_id     INT64 NOT NULL,
  repo_id      STRING(128) NOT NULL,
  file_path    STRING(MAX) NOT NULL,
  content      STRING(MAX),
  content_hash STRING(64) NOT NULL,
) PRIMARY KEY (shard_id, repo_id, file_path),
  INTERLEAVE IN PARENT files ON DELETE CASCADE;

-- Persisted unresolved references for #1240 cross-sync retry queue.
CREATE TABLE unresolved_refs (
  shard_id       INT64 NOT NULL,
  repo_id        STRING(128) NOT NULL,
  ref_id         STRING(36) NOT NULL,
  seq            INT64 NOT NULL,
  from_node_id   STRING(64) NOT NULL,
  reference_name STRING(MAX) NOT NULL,
  reference_kind STRING(64) NOT NULL,
  line           INT64 NOT NULL,
  col            INT64 NOT NULL,
  file_path      STRING(MAX) NOT NULL,
  language       STRING(64) NOT NULL,
  status         STRING(16) NOT NULL,
  name_tail      STRING(MAX) NOT NULL,
  failed_tail    STRING(MAX) AS (IF(status = 'failed', name_tail, NULL)) STORED,
) PRIMARY KEY (shard_id, repo_id, ref_id),
  INTERLEAVE IN PARENT repos ON DELETE CASCADE;

CREATE INDEX idx_mt_unresolved_file ON unresolved_refs(shard_id, repo_id, file_path), INTERLEAVE IN repos;

-- Audit trail of job state transitions (90-day TTL via parent index_jobs).
CREATE TABLE job_events (
  shard_id   INT64 NOT NULL,
  repo_id    STRING(128) NOT NULL,
  job_id     STRING(64) NOT NULL,
  seq        INT64 NOT NULL,
  at_time    TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true),
  from_state STRING(24),
  to_state   STRING(24) NOT NULL,
  detail     STRING(MAX),
) PRIMARY KEY (shard_id, repo_id, job_id, seq),
  INTERLEAVE IN PARENT index_jobs ON DELETE CASCADE;

-- Server-side Spanner Graph (GQL) property graph over multi-tenant nodes/edges.
CREATE PROPERTY GRAPH cg_graph
  NODE TABLES (
    nodes KEY (shard_id, repo_id, id) LABEL Symbol
      PROPERTIES (shard_id, repo_id, id, kind, name, qualified_name, file_path)
  )
  EDGE TABLES (
    edges KEY (shard_id, repo_id, id, target, kind, occ_ordinal)
      SOURCE KEY (shard_id, repo_id, id) REFERENCES nodes (shard_id, repo_id, id)
      DESTINATION KEY (shard_id, repo_id, target) REFERENCES nodes (shard_id, repo_id, id)
      LABEL Ref
      PROPERTIES (kind, rel_line, col, provenance)
  );
