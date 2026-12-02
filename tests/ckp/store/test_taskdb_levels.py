"""Tests of migration 0004 (PC-191): the lookup tables model_level and effort_level and the level columns of task and job. It
applies on top of 0003 and sets version 4; versions 1 to 3 upgrade, 4 is left alone; the lookup rows; every foreign key refuses
an unknown level and accepts null."""
import shutil
import sqlite3

import pytest

from ckp.store import taskdb

NAMES = ["0001_schema.sql", "0002_job.sql", "0003_quota_deployment.sql"]


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    task(conn)
    yield conn
    conn.close()


def task(conn, task_id="PC-1", **kw):
    row = dict(task_id=task_id, project_id="PC", title="t", description="d", type="feature", **{"class": "must"}, priority=2,
               text_hash="h")
    row.update(kw)
    conn.execute(f"INSERT INTO task ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def job(conn, attempt=1, **kw):
    row = dict(job_id=f"PC-1/{attempt}", task_id="PC-1", attempt=attempt, worker="worker1", started_at="2026-12-02T10:00:00Z",
               ended_at="2026-12-02T10:30:00Z", outcome="unmerged", requests=1, input_tokens=1, output_tokens=1,
               cache_creation_tokens=1, cache_read_tokens=1)
    row.update(kw)
    conn.execute(f"INSERT INTO job ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def folder_with(tmp_path, *names, name="m"):
    f = tmp_path / name
    f.mkdir()
    for n in names:
        shutil.copy(taskdb.MIGRATIONS / n, f)
    return f


@pytest.mark.parametrize("have", [1, 2, 3])
def test_versions_1_to_3_upgrade_to_4_and_keep_their_data(tmp_path, have):
    conn = taskdb.open_db(tmp_path / "w.db", folder_with(tmp_path, *NAMES[:have]))
    assert taskdb.version(conn) == have
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    task(conn)
    conn.close()
    conn = taskdb.open_db(tmp_path / "w.db", folder_with(tmp_path, *NAMES, "0004_levels.sql", name="up"))
    assert taskdb.version(conn) == 4
    assert conn.execute("SELECT task_id, model_level, effort_level FROM task").fetchall() == [("PC-1", None, None)]
    conn.close()


def test_version_4_is_left_alone(tmp_path):
    upto4 = folder_with(tmp_path, *NAMES, "0004_levels.sql")   # a later migration has its own tests
    taskdb.open_db(tmp_path / "w.db", upto4).close()
    conn = taskdb.open_db(tmp_path / "w.db", upto4)   # a second run would fail on CREATE TABLE and ADD COLUMN
    assert taskdb.version(conn) == 4
    assert conn.execute("SELECT count(*) FROM model_level").fetchone()[0] == 3
    conn.close()


def test_the_lookup_rows(db):
    assert [r[0] for r in db.execute("SELECT name FROM model_level ORDER BY rowid")] == ["cheap", "standard", "strong"]
    assert [r[0] for r in db.execute("SELECT name FROM effort_level ORDER BY rowid")] == ["low", "medium", "high", "xhigh", "max"]


@pytest.mark.parametrize("table", ["task", "job"])
def test_the_columns_and_their_foreign_keys(db, table):
    cols = {r[1]: r for r in db.execute(f"PRAGMA table_info({table})")}
    assert cols["model_level"][2] == "TEXT" and cols["model_level"][3] == 0 and cols["effort_level"][3] == 0   # nullable
    fks = {(r[3], r[2], r[4]) for r in db.execute(f"PRAGMA foreign_key_list({table})")}
    assert {("model_level", "model_level", "name"), ("effort_level", "effort_level", "name")} <= fks


@pytest.mark.parametrize("col, good, bad", [("model_level", "strong", "opus"), ("effort_level", "xhigh", "extreme")])
def test_task_levels_known_or_null(db, col, good, bad):
    task(db, "PC-2", **{col: good})
    task(db, "PC-3", **{col: None})
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        task(db, "PC-4", **{col: bad})
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute(f"UPDATE task SET {col}=? WHERE task_id='PC-1'", (bad,))


@pytest.mark.parametrize("col, good, bad", [("model_level", "cheap", "haiku"), ("effort_level", "low", "Low")])
def test_job_levels_known_or_null(db, col, good, bad):
    job(db, 1, **{col: good})
    job(db, 2)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        job(db, 3, **{col: bad})
