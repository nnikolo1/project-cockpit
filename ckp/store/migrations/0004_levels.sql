-- Migration 4: the model and effort levels, requested for a task and as run for a job (PC-191, ADR 0023; the owner's DDL of 2026-12-02).

CREATE TABLE model_level  (name TEXT PRIMARY KEY);   -- the Workers' model levels
CREATE TABLE effort_level (name TEXT PRIMARY KEY);   -- Claude's API effort levels
INSERT INTO model_level  (name) VALUES ('cheap'), ('standard'), ('strong');
INSERT INTO effort_level (name) VALUES ('low'), ('medium'), ('high'), ('xhigh'), ('max');
ALTER TABLE task ADD COLUMN model_level  TEXT REFERENCES model_level(name);   -- the request; null: the policy default
ALTER TABLE task ADD COLUMN effort_level TEXT REFERENCES effort_level(name);  -- the request; null: the policy default
ALTER TABLE job  ADD COLUMN model_level  TEXT REFERENCES model_level(name);   -- as run
ALTER TABLE job  ADD COLUMN effort_level TEXT REFERENCES effort_level(name);  -- as run

PRAGMA user_version = 4;
