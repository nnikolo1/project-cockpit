-- Migration 5: the model table, the task's exact model pin, job.model as a foreign key (PC-195, ADR 0023; the owner's DDL of 2026-12-02).
-- No seed rows. A model id already in job is registered first (level null, family the word after `claude-`, else `unknown`;
-- the same rule as ckp/core/workflow.py `model_family`).

CREATE TABLE model (
    id      TEXT PRIMARY KEY,                        -- the pinned model id, as the vendor names it
    level   TEXT REFERENCES model_level(name),       -- the level it normally serves; null if unknown
    family  TEXT NOT NULL,                           -- the vendor's tier, e.g. haiku, sonnet, opus, fable
    retired INTEGER NOT NULL DEFAULT 0 CHECK (retired IN (0, 1))
);

INSERT INTO model (id, family)
SELECT id, CASE WHEN substr(lower(id), 1, 7) = 'claude-' AND word <> '' AND word NOT GLOB '*[^a-z]*' THEN word ELSE 'unknown' END
FROM (SELECT id, substr(rest, 1, instr(rest || '-', '-') - 1) AS word
      FROM (SELECT DISTINCT model AS id, substr(lower(model), 8) AS rest FROM job WHERE model IS NOT NULL));

ALTER TABLE task ADD COLUMN model TEXT REFERENCES model(id);   -- optional exact pin; overrides the level

CREATE TABLE job_new (
    job_id                TEXT PRIMARY KEY,                    -- the task id, a slash, the attempt: PC-168/2
    task_id               TEXT NOT NULL REFERENCES task(task_id),
    attempt               INTEGER NOT NULL CHECK (attempt >= 1),
    worker                TEXT NOT NULL,                       -- the slot, e.g. worker1
    model                 TEXT REFERENCES model(id),
    started_at            TEXT NOT NULL,                       -- UTC, ISO 8601
    ended_at              TEXT NOT NULL,
    outcome               TEXT NOT NULL CHECK (outcome IN ('unmerged', 'failed', 'refused', 'killed', 'gave_up')),
    requests              INTEGER NOT NULL CHECK (requests >= 0),
    input_tokens          INTEGER NOT NULL CHECK (input_tokens >= 0),
    output_tokens         INTEGER NOT NULL CHECK (output_tokens >= 0),
    cache_creation_tokens INTEGER NOT NULL CHECK (cache_creation_tokens >= 0),
    cache_read_tokens     INTEGER NOT NULL CHECK (cache_read_tokens >= 0),
    detail                TEXT,                                -- the failure reason or the vendor's refusal text
    model_level           TEXT REFERENCES model_level(name),   -- as run
    effort_level          TEXT REFERENCES effort_level(name),  -- as run
    UNIQUE (task_id, attempt),
    CHECK (job_id = task_id || '/' || attempt)
);

INSERT INTO job_new (job_id, task_id, attempt, worker, model, started_at, ended_at, outcome, requests, input_tokens,
                     output_tokens, cache_creation_tokens, cache_read_tokens, detail, model_level, effort_level)
SELECT job_id, task_id, attempt, worker, model, started_at, ended_at, outcome, requests, input_tokens,
       output_tokens, cache_creation_tokens, cache_read_tokens, detail, model_level, effort_level FROM job;

DROP TABLE job;
ALTER TABLE job_new RENAME TO job;
CREATE INDEX job_task ON job (task_id);

PRAGMA user_version = 5;
