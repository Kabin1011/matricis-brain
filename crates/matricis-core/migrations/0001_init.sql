-- Matricis data model v0 (spec, section 5). SQLite, WAL mode.
CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL);

CREATE TABLE repo (
  repo_id      TEXT PRIMARY KEY,       -- sha256 of the normalized absolute path of the main worktree, first 16 hex
  root_path    TEXT NOT NULL UNIQUE,   -- normalized: lower-case drive, forward slashes, no trailing slash
  partition    TEXT NOT NULL DEFAULT 'default',  -- repos in different partitions never share results
  created_at   TEXT NOT NULL
);

CREATE TABLE unit (                    -- routing unit (subfolder)
  unit_id      TEXT PRIMARY KEY,       -- repo_id + ':' + relative path
  repo_id      TEXT NOT NULL REFERENCES repo(repo_id),
  rel_path     TEXT NOT NULL,
  summary      TEXT NOT NULL,          -- deterministic, generated
  source_hash  TEXT NOT NULL,          -- Merkle hash of tracked file blob hashes
  commit_sha   TEXT NOT NULL,
  stale        INTEGER NOT NULL DEFAULT 0,
  updated_at   TEXT NOT NULL
);
CREATE VIRTUAL TABLE unit_fts USING fts5(unit_id UNINDEXED, rel_path, summary);

CREATE TABLE edge (                    -- import edges between units
  src_unit     TEXT NOT NULL REFERENCES unit(unit_id),
  dst_unit     TEXT NOT NULL REFERENCES unit(unit_id),
  kind         TEXT NOT NULL CHECK (kind IN ('IMPORTS','TESTS')),
  PRIMARY KEY (src_unit, dst_unit, kind)
);

CREATE TABLE session (
  session_id   TEXT PRIMARY KEY,       -- tool + ':' + the session id from the hook payload
  tool         TEXT NOT NULL CHECK (tool IN ('claude_code','codex','other')),
  repo_id      TEXT NOT NULL REFERENCES repo(repo_id),
  worktree     TEXT NOT NULL,
  branch       TEXT,
  state        TEXT NOT NULL CHECK (state IN ('ACTIVE','IDLE','ENDED','EXPIRED')),
  started_at   TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);

CREATE TABLE intent (
  intent_id    TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL REFERENCES session(session_id),
  task_text    TEXT NOT NULL CHECK (length(task_text) <= 200),
  created_at   TEXT NOT NULL,
  closed_at    TEXT
);
CREATE VIRTUAL TABLE intent_fts USING fts5(intent_id UNINDEXED, task_text);

CREATE TABLE claim (
  claim_id     TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL REFERENCES session(session_id),
  repo_id      TEXT NOT NULL REFERENCES repo(repo_id),
  rel_path     TEXT NOT NULL,
  symbol       TEXT,                   -- NULL = whole file
  source       TEXT NOT NULL CHECK (source IN ('DECLARED','AUTO_EDIT')),
  expires_at   TEXT NOT NULL,
  released_at  TEXT
);
CREATE UNIQUE INDEX claim_live ON claim(repo_id, rel_path, IFNULL(symbol,'')) WHERE released_at IS NULL;

CREATE TABLE event (                   -- episodic log, metadata only, append-only
  event_id     INTEGER PRIMARY KEY,
  at           TEXT NOT NULL,
  session_id   TEXT,
  kind         TEXT NOT NULL,          -- HOOK_PRE_TOOL, HOOK_POST_TOOL, FS_WRITE, OVERLAP, BLOCK, ROUTE, ...
  rel_path     TEXT,
  tool_name    TEXT,
  detail       TEXT                    -- JSON, schema-checked, never content
);

CREATE TABLE message (                 -- Handoff and Report v0
  message_id   TEXT PRIMARY KEY,
  kind         TEXT NOT NULL CHECK (kind IN ('HANDOFF','REPORT')),
  task_id      TEXT NOT NULL,
  protocol_version INTEGER NOT NULL,
  body         TEXT NOT NULL,          -- JSON, validated against the JSON Schema of that version
  created_at   TEXT NOT NULL
);
