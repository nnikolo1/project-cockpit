-- Migration 1: the workflow-state schema (the owner's ERM v8, PC-162, ADR 0023) and its seed rows.
-- A column not marked NULLABLE in the ERM is NOT NULL.

CREATE TABLE project (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    repo TEXT NOT NULL UNIQUE
);

CREATE TABLE state         (name TEXT PRIMARY KEY);
CREATE TABLE actor         (name TEXT PRIMARY KEY);
CREATE TABLE analysis_type (name TEXT PRIMARY KEY);
CREATE TABLE task_type     (name TEXT PRIMARY KEY);

-- A NULL actor is the Dispatcher.
CREATE TABLE transition (
    id         INTEGER PRIMARY KEY,
    from_state TEXT NOT NULL REFERENCES state(name),
    to_state   TEXT NOT NULL REFERENCES state(name),
    actor      TEXT REFERENCES actor(name)
);

CREATE TABLE task (
    task_id     TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL REFERENCES project(id),
    parent_id   TEXT REFERENCES task(task_id),
    title       TEXT NOT NULL,
    description TEXT NOT NULL,
    type        TEXT NOT NULL REFERENCES task_type(name),
    class       TEXT NOT NULL CHECK (class IN ('must', 'nice')),
    module      TEXT,
    priority    INTEGER NOT NULL CHECK (priority BETWEEN 1 AND 3),
    deadline    TEXT,
    text_hash   TEXT NOT NULL,
    CHECK (substr(task_id, 1, length(project_id) + 1) = project_id || '-')
);

CREATE TABLE task_dependency (
    task1_id TEXT NOT NULL REFERENCES task(task_id),
    task2_id TEXT NOT NULL REFERENCES task(task_id),
    type     TEXT NOT NULL CHECK (type IN ('blocks', 'related')),
    PRIMARY KEY (task1_id, task2_id, type),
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
    type    TEXT NOT NULL REFERENCES analysis_type(name),
    actor   TEXT NOT NULL REFERENCES actor(name),
    result  TEXT NOT NULL,
    ref     TEXT NOT NULL,
    detail  TEXT NOT NULL
);

-- A task has at most one creation event.
CREATE UNIQUE INDEX event_one_creation ON event (task_id) WHERE transition_id IS NULL;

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

-- Seed rows (data; they change by data, not by schema).
INSERT INTO state (name) VALUES ('embryo'), ('released'), ('wip'), ('unmerged'), ('merged'), ('failed'), ('cancelled');
INSERT INTO actor (name) VALUES ('owner'), ('interactive'), ('worker');
INSERT INTO analysis_type (name) VALUES
    ('brief compliance'), ('commit compliance'), ('architecture or feasibility'), ('research');
INSERT INTO task_type (name) VALUES
    ('question'), ('feature'), ('bug'), ('test'), ('research'), ('documentation'), ('devops');

WITH moves (from_state, to_state) AS (VALUES
    ('embryo', 'released'), ('embryo', 'cancelled'), ('released', 'cancelled'), ('wip', 'cancelled'),
    ('unmerged', 'cancelled'), ('unmerged', 'merged'), ('failed', 'released'))
INSERT INTO transition (from_state, to_state, actor)
SELECT from_state, to_state, a.name FROM (SELECT 'owner' AS name UNION ALL SELECT 'interactive') a, moves;

INSERT INTO transition (from_state, to_state, actor) VALUES
    ('embryo', 'released', NULL), ('released', 'wip', NULL), ('wip', 'unmerged', NULL), ('wip', 'failed', NULL);

PRAGMA user_version = 1;
