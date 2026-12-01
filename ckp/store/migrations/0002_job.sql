-- Migration 2: the job, the durable record of one Worker run on a task (PC-169, ADR 0025; the owner's DDL of 2026-12-01).
-- Append-only by the gate's own discipline (ckp/core/workflow.py): no function updates or deletes a row; no trigger.

CREATE TABLE job (
    job_id                TEXT PRIMARY KEY,                    -- the task id, a slash, the attempt: PC-168/2
    task_id               TEXT NOT NULL REFERENCES task(task_id),
    attempt               INTEGER NOT NULL CHECK (attempt >= 1),
    worker                TEXT NOT NULL,                       -- the slot, e.g. worker1
    model                 TEXT,
    started_at            TEXT NOT NULL,                       -- UTC, ISO 8601
    ended_at              TEXT NOT NULL,
    outcome               TEXT NOT NULL CHECK (outcome IN ('unmerged', 'failed', 'refused', 'killed', 'gave_up')),
    requests              INTEGER NOT NULL CHECK (requests >= 0),
    input_tokens          INTEGER NOT NULL CHECK (input_tokens >= 0),
    output_tokens         INTEGER NOT NULL CHECK (output_tokens >= 0),
    cache_creation_tokens INTEGER NOT NULL CHECK (cache_creation_tokens >= 0),
    cache_read_tokens     INTEGER NOT NULL CHECK (cache_read_tokens >= 0),
    detail                TEXT,                                -- the failure reason or the vendor's refusal text
    UNIQUE (task_id, attempt),
    CHECK (job_id = task_id || '/' || attempt)
);

CREATE INDEX job_task ON job (task_id);

PRAGMA user_version = 2;
