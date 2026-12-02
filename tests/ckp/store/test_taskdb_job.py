"""Tests of the job table of the baseline migration (PC-169): every CHECK, the unique pair, the job_id check, the lookups model
and effort_level."""
import sqlite3

import pytest

from ckp.store import taskdb


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.execute("INSERT INTO task (task_id, project_id, title, description, type, priority, text_hash)"
                 " VALUES ('PC-1', 'PC', 't', 'd', 'feature', 2, 'h')")
    yield conn
    conn.close()


def job(conn, **kw):
    row = dict(job_id="PC-1/1", task_id="PC-1", attempt=1, worker="worker1", model=None, started_at="2026-12-01T10:00:00Z",
               ended_at="2026-12-01T10:30:00Z", outcome="unmerged", requests=3, input_tokens=10, output_tokens=20,
               cache_creation_tokens=30, cache_read_tokens=40, detail=None, effort_level=None)
    row.update(kw)
    conn.execute(f"INSERT INTO job ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def test_the_columns_are_those_of_the_erm(db):
    cols = [r[1] for r in db.execute("PRAGMA table_info(job)")]
    assert cols == ["job_id", "task_id", "attempt", "worker", "model", "started_at", "ended_at", "outcome", "requests",
                    "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens", "detail", "effort_level"]


def test_a_good_row_and_the_nullable_columns(db):
    db.execute("INSERT INTO model (name) VALUES ('claude-opus-5-5')")
    job(db)
    job(db, job_id="PC-1/2", attempt=2, model="claude-opus-5-5", effort_level="xhigh", detail="the reason", requests=0,
        input_tokens=0, output_tokens=0, cache_creation_tokens=0, cache_read_tokens=0)
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 2


@pytest.mark.parametrize("kw", [dict(model="claude-unknown-1"), dict(effort_level="huge")])
def test_model_and_effort_are_lookups(db, kw):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        job(db, **kw)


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
    db.execute(sql.replace("CREATE TABLE job (", "CREATE TABLE job2 (").replace("CHECK (job_id = task_id || '/' || attempt)", "CHECK (1)"))
    db.execute("INSERT INTO job2 SELECT * FROM job")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute("INSERT INTO job2 SELECT 'other', task_id, attempt, worker, model, started_at, ended_at, outcome, requests,"
                   " input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, detail, effort_level FROM job")
