CREATE TABLE unit_behaviour (
  repo_id       TEXT NOT NULL,
  unit          TEXT NOT NULL,
  source_hash   TEXT NOT NULL,
  prompt_version INTEGER NOT NULL,
  model         TEXT NOT NULL,
  text          TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  PRIMARY KEY (repo_id, unit)
);

ALTER TABLE unit_fts RENAME TO unit_fts_v1;
CREATE VIRTUAL TABLE unit_fts USING fts5(unit_id UNINDEXED, rel_path, summary, behaviour);
INSERT INTO unit_fts (unit_id, rel_path, summary, behaviour)
SELECT unit_id, rel_path, summary, '' FROM unit_fts_v1;
DROP TABLE unit_fts_v1;
