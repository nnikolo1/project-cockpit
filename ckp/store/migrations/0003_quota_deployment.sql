-- Migration 3: the quota readings and the task type deployment (PC-171, ADR 0023, ADR 0025; the owner's DDL of 2026-12-01).
-- quota_reading is append-only by the gate's own discipline (ckp/core/workflow.py): no function updates or deletes a row; no trigger.

CREATE TABLE quota_reading (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,                                          -- UTC, ISO 8601
    source    TEXT NOT NULL CHECK (source IN ('statusline', 'proxy')),
    window    TEXT NOT NULL CHECK (window IN ('five_hour', 'seven_day')),
    percent   INTEGER NOT NULL CHECK (percent BETWEEN 0 AND 100),
    resets_at INTEGER NOT NULL                                        -- epoch seconds
);

CREATE INDEX quota_reading_source_window_at ON quota_reading (source, window, at);

-- A deployment is never assigned to a Worker (the owner, 2026-12-01).
INSERT INTO task_type (name) VALUES ('deployment');

PRAGMA user_version = 3;
