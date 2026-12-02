"""Tests of migration 0003 (PC-171): the quota_reading table and the task type deployment. It applies on top of 0002 and sets
version 3; versions 1 and 2 upgrade, 3 is left alone; every CHECK and NOT NULL; the index."""
import shutil
import sqlite3

import pytest

from ckp.store import taskdb


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    yield conn
    conn.close()


def reading(conn, **kw):
    row = dict(at="2026-12-01T10:00:00Z", source="proxy", window="five_hour", percent=42, resets_at=1764590400)
    row.update(kw)
    conn.execute(f"INSERT INTO quota_reading ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def folder_with(tmp_path, *names):
    f = tmp_path / "m"
    f.mkdir()
    for n in names:
        shutil.copy(taskdb.MIGRATIONS / n, f)
    return f


def upto3(tmp_path):
    """The migrations 1 to 3 (a later migration has its own tests)."""
    f = tmp_path / "m3"
    if not f.exists():
        f.mkdir()
        for n in ("0001_schema.sql", "0002_job.sql", "0003_quota_deployment.sql"):
            shutil.copy(taskdb.MIGRATIONS / n, f)
    return f


@pytest.mark.parametrize("have", [1, 2])
def test_versions_1_and_2_upgrade_to_3_and_keep_their_data(tmp_path, have):
    older = folder_with(tmp_path, *["0001_schema.sql", "0002_job.sql"][:have])
    conn = taskdb.open_db(tmp_path / "w.db", older)
    assert taskdb.version(conn) == have
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.close()
    conn = taskdb.open_db(tmp_path / "w.db", upto3(tmp_path))
    assert taskdb.version(conn) == 3
    assert conn.execute("SELECT id FROM project").fetchall() == [("PC",)]
    assert conn.execute("SELECT count(*) FROM quota_reading").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM task_type WHERE name='deployment'").fetchone()[0] == 1
    conn.close()


def test_version_3_is_left_alone(tmp_path):
    taskdb.open_db(tmp_path / "w.db", upto3(tmp_path)).close()
    conn = taskdb.open_db(tmp_path / "w.db", upto3(tmp_path))   # a second run would fail on CREATE TABLE and on the task_type key
    assert taskdb.version(conn) == 3
    assert conn.execute("SELECT count(*) FROM task_type WHERE name='deployment'").fetchone()[0] == 1
    conn.close()


def test_a_deployment_task_can_be_filed(db):
    db.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    db.execute("INSERT INTO task (task_id, project_id, title, description, type, class, priority, text_hash)"
               " VALUES ('PC-1', 'PC', 't', 'd', 'deployment', 'must', 2, 'h')")
    assert db.execute("SELECT type FROM task").fetchone() == ("deployment",)


@pytest.mark.parametrize("kw", [dict(source="statusline"), dict(source="proxy"), dict(window="five_hour"),
                                dict(window="seven_day"), dict(percent=0), dict(percent=100)])
def test_good_rows(db, kw):
    reading(db, **kw)
    assert db.execute("SELECT count(*) FROM quota_reading").fetchone()[0] == 1


@pytest.mark.parametrize("kw", [dict(source="vendor"), dict(source="Proxy"), dict(window="weekly"), dict(window="five-hour"),
                                dict(percent=-1), dict(percent=101)])
def test_checks_refuse_bad_values(db, kw):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        reading(db, **kw)


@pytest.mark.parametrize("col", ["at", "source", "window", "percent", "resets_at"])
def test_not_null_columns(db, col):
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        reading(db, **{col: None})


def test_the_index_on_source_window_at(db):
    cols = [r[2] for r in db.execute("PRAGMA index_info(quota_reading_source_window_at)")]
    assert cols == ["source", "window", "at"]


def test_no_trigger_on_quota_reading(db):
    assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND tbl_name='quota_reading'").fetchone()[0] == 0
