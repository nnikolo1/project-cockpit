"""Tests of migration 0002, the job table (PC-169): it applies on top of 0001, every CHECK, the unique pair, the job_id check."""
import shutil
import sqlite3

import pytest

from ckp.store import taskdb


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.execute("INSERT INTO task (task_id, project_id, title, description, type, class, priority, text_hash)"
                 " VALUES ('PC-1', 'PC', 't', 'd', 'feature', 'must', 2, 'h')")
    yield conn
    conn.close()


def job(conn, **kw):
    row = dict(job_id="PC-1/1", task_id="PC-1", attempt=1, worker="worker1", model=None, started_at="2026-12-01T10:00:00Z",
               ended_at="2026-12-01T10:30:00Z", outcome="unmerged", requests=3, input_tokens=10, output_tokens=20,
               cache_creation_tokens=30, cache_read_tokens=40, detail=None)
    row.update(kw)
    conn.execute(f"INSERT INTO job ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def test_migration_applies_on_top_of_0001_and_sets_version_2(tmp_path):
    only1 = tmp_path / "m"
    only1.mkdir()
    shutil.copy(taskdb.MIGRATIONS / "0001_schema.sql", only1)
    conn = taskdb.open_db(tmp_path / "w.db", only1)
    assert taskdb.version(conn) == 1
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.close()
    shutil.copy(taskdb.MIGRATIONS / "0002_job.sql", only1)
    conn = taskdb.open_db(tmp_path / "w.db", only1)   # a database at version 1 is upgraded, its data kept
    assert taskdb.version(conn) == 2
    assert conn.execute("SELECT id FROM project").fetchall() == [("PC",)]
    assert conn.execute("SELECT count(*) FROM job").fetchone()[0] == 0
    conn.close()
    conn = taskdb.open_db(tmp_path / "w.db", only1)   # one at version 2 is left alone (a second CREATE TABLE job would fail)
    assert taskdb.version(conn) == 2
    conn.close()


def test_a_good_row_and_the_nullable_columns(db):
    db.execute("INSERT INTO model (id, family) VALUES ('claude-opus-5-5', 'opus')")   # job.model references model (0005)
    job(db)
    job(db, job_id="PC-1/2", attempt=2, model="claude-opus-5-5", detail="the reason", requests=0, input_tokens=0,
        output_tokens=0, cache_creation_tokens=0, cache_read_tokens=0)
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 2


@pytest.mark.parametrize("outcome", ["unmerged", "failed", "refused", "killed", "gave_up"])
def test_every_outcome_is_accepted(db, outcome):
    job(db, outcome=outcome)


@pytest.mark.parametrize("kw", [dict(outcome="merged"), dict(attempt=0, job_id="PC-1/0"), dict(requests=-1),
                                dict(input_tokens=-1), dict(output_tokens=-1), dict(cache_creation_tokens=-1),
                                dict(cache_read_tokens=-1), dict(job_id="PC-1/2"), dict(job_id="PC-1-1")])
def test_checks_refuse_bad_values(db, kw):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        job(db, **kw)


@pytest.mark.parametrize("col", ["worker", "started_at", "ended_at", "outcome", "requests", "input_tokens", "output_tokens",
                                 "cache_creation_tokens", "cache_read_tokens"])
def test_not_null_columns(db, col):
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        job(db, **{col: None})


def test_the_task_must_exist(db):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        job(db, task_id="PC-9", job_id="PC-9/1")


def test_the_job_id_and_the_task_attempt_pair_are_unique(db):
    job(db)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE|PRIMARY"):
        job(db)


def test_the_pair_is_unique_on_its_own(db):
    """With the job_id check dropped (a copy of the table without it), the pair alone still refuses a second attempt 1."""
    job(db)
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='job'").fetchone()[0]
    db.execute(sql.replace('CREATE TABLE "job"', "CREATE TABLE job2").replace("CHECK (job_id = task_id || '/' || attempt)", "CHECK (1)"))
    db.execute("INSERT INTO job2 SELECT * FROM job")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO job2 SELECT 'other', task_id, attempt, worker, model, started_at, ended_at, outcome, requests,"
                   " input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, detail, model_level, effort_level FROM job")
