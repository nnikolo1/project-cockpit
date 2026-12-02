-- Migration 1: the baseline of the workflow-state schema, the whole ERM (docs/erm-baseline.md, ADR 0023) and its seed rows.
-- One baseline migration holds the whole ERM until the first live database exists (owner, 2026-12-02, F-1558).
-- A column not marked NULLABLE in the ERM is NOT NULL.

CREATE TABLE state         (name TEXT PRIMARY KEY);
CREATE TABLE actor         (name TEXT PRIMARY KEY);
CREATE TABLE task_type     (name TEXT PRIMARY KEY);
CREATE TABLE effort_level  (name TEXT PRIMARY KEY);   -- Claude's API effort levels

-- The vendor's model name with its version, exactly the string the Worker's --model takes; no seed rows: the gate registers a
-- model on first use. `retired` hides it from the dropdown.
CREATE TABLE model (
    name    TEXT PRIMARY KEY,
    retired INTEGER NOT NULL DEFAULT 0 CHECK (retired IN (0, 1))
);

CREATE TABLE project (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    repo TEXT NOT NULL UNIQUE
);

-- A NULL actor is the Dispatcher.
CREATE TABLE transition (
    id         INTEGER PRIMARY KEY,
    from_state TEXT NOT NULL REFERENCES state(name),
    to_state   TEXT NOT NULL REFERENCES state(name),
    actor      TEXT REFERENCES actor(name)
);

-- model and effort_level are the request (each nullable on its own; null: the policy default).
CREATE TABLE task (
    task_id      TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL REFERENCES project(id),
    parent_id    TEXT REFERENCES task(task_id),
    title        TEXT NOT NULL,
    description  TEXT NOT NULL,
    type         TEXT NOT NULL REFERENCES task_type(name),
    module       TEXT,
    priority     INTEGER NOT NULL CHECK (priority BETWEEN 1 AND 3),
    deadline     TEXT,
    text_hash    TEXT NOT NULL,
    model        TEXT REFERENCES model(name),
    effort_level TEXT REFERENCES effort_level(name),
    CHECK (substr(task_id, 1, length(project_id) + 1) = project_id || '-')
);

-- task1 blocks task2.
CREATE TABLE task_dependency (
    task1_id TEXT NOT NULL REFERENCES task(task_id),
    task2_id TEXT NOT NULL REFERENCES task(task_id),
    PRIMARY KEY (task1_id, task2_id),
    CHECK (task1_id <> task2_id)
);

-- A NULL transition_id is the creation of the task.
CREATE TABLE event (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    at            TEXT NOT NULL,
    task_id       TEXT NOT NULL REFERENCES task(task_id),
    transition_id INTEGER REFERENCES transition(id),
    detail        TEXT NOT NULL
);

CREATE TABLE analysis (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES task(task_id),
    actor   TEXT NOT NULL REFERENCES actor(name),
    result  TEXT NOT NULL,
    ref     TEXT NOT NULL,
    detail  TEXT NOT NULL
);

-- One Worker run on a task (ADR 0025). Append-only by the gate's own discipline (ckp/core/workflow.py): no function updates or
-- deletes a row; no trigger. model and effort_level are what ran.
CREATE TABLE job (
    job_id                TEXT PRIMARY KEY,                    -- the task id, a slash, the attempt: PC-168/2
    task_id               TEXT NOT NULL REFERENCES task(task_id),
    attempt               INTEGER NOT NULL CHECK (attempt >= 1),
    worker                TEXT NOT NULL,                       -- the slot, e.g. worker1
    model                 TEXT REFERENCES model(name),
    started_at            TEXT NOT NULL,                       -- UTC, ISO 8601
    ended_at              TEXT NOT NULL,
    outcome               TEXT NOT NULL CHECK (outcome IN ('unmerged', 'failed', 'refused', 'killed', 'gave_up')),
    requests              INTEGER NOT NULL CHECK (requests >= 0),
    input_tokens          INTEGER NOT NULL CHECK (input_tokens >= 0),
    output_tokens         INTEGER NOT NULL CHECK (output_tokens >= 0),
    cache_creation_tokens INTEGER NOT NULL CHECK (cache_creation_tokens >= 0),
    cache_read_tokens     INTEGER NOT NULL CHECK (cache_read_tokens >= 0),
    detail                TEXT,                                -- the failure reason or the vendor's refusal text
    effort_level          TEXT REFERENCES effort_level(name),
    UNIQUE (task_id, attempt),
    CHECK (job_id = task_id || '/' || attempt)
);

-- The vendor's quota readings. Append-only by the gate's own discipline: no function updates or deletes a reading; no trigger.
CREATE TABLE quota_reading (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,                                          -- UTC, ISO 8601
    source    TEXT NOT NULL CHECK (source IN ('statusline', 'proxy')),
    window    TEXT NOT NULL CHECK (window IN ('five_hour', 'seven_day')),
    percent   INTEGER NOT NULL CHECK (percent BETWEEN 0 AND 100),
    resets_at INTEGER NOT NULL                                        -- epoch seconds
);

-- A task has at most one creation event.
CREATE UNIQUE INDEX event_one_creation ON event (task_id) WHERE transition_id IS NULL;
CREATE INDEX job_task ON job (task_id);
CREATE INDEX quota_reading_source_window_at ON quota_reading (source, window, at);

-- The derived state (the to_state of the latest event with a transition, embryo when there is none)
-- and the age (the time of the first event, the creation).
CREATE VIEW task_state AS
SELECT t.task_id,
       COALESCE((SELECT tr.to_state FROM event e JOIN transition tr ON tr.id = e.transition_id
                 WHERE e.task_id = t.task_id ORDER BY e.id DESC LIMIT 1), 'embryo') AS state,
       (SELECT e.at FROM event e WHERE e.task_id = t.task_id ORDER BY e.id LIMIT 1) AS first_event_at
FROM task t;

-- (a) a creation event only for a task with no event yet; (b) a move only after the creation and from the task's current state.
CREATE TRIGGER event_guard BEFORE INSERT ON event
BEGIN
    SELECT RAISE(ABORT, 'event refused: a creation event (NULL transition_id) is allowed only for a task with no event yet')
    WHERE NEW.transition_id IS NULL
      AND EXISTS (SELECT 1 FROM event WHERE task_id = NEW.task_id);
    SELECT RAISE(ABORT, 'event refused: the task has no creation event yet')
    WHERE NEW.transition_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM event WHERE task_id = NEW.task_id AND transition_id IS NULL);
    SELECT RAISE(ABORT, 'event refused: the transition does not start from the task''s current state')
    WHERE NEW.transition_id IS NOT NULL
      AND (SELECT from_state FROM transition WHERE id = NEW.transition_id)
          IS NOT (SELECT state FROM task_state WHERE task_id = NEW.task_id);
END;

-- Seed rows (data; they change by data, not by schema). No model rows: the gate registers a model on first use.
INSERT INTO state (name) VALUES ('embryo'), ('released'), ('wip'), ('unmerged'), ('merged'), ('failed'), ('cancelled');
INSERT INTO actor (name) VALUES ('owner'), ('interactive'), ('worker');
INSERT INTO task_type (name) VALUES
    ('feature'), ('bug'), ('test'), ('research'), ('documentation'), ('devops'), ('question'), ('deployment');
INSERT INTO effort_level (name) VALUES ('low'), ('medium'), ('high'), ('xhigh'), ('max');

WITH moves (from_state, to_state) AS (VALUES
    ('embryo', 'released'), ('embryo', 'cancelled'), ('released', 'cancelled'), ('wip', 'cancelled'),
    ('unmerged', 'cancelled'), ('unmerged', 'merged'), ('failed', 'released'))
INSERT INTO transition (from_state, to_state, actor)
SELECT from_state, to_state, a.name FROM (SELECT 'owner' AS name UNION ALL SELECT 'interactive') a, moves;

INSERT INTO transition (from_state, to_state, actor) VALUES
    ('embryo', 'released', NULL), ('released', 'wip', NULL), ('wip', 'unmerged', NULL), ('wip', 'failed', NULL);

PRAGMA user_version = 1;
