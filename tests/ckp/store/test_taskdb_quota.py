"""Tests of the quota_reading table of the baseline migration (PC-171) and the task type deployment: every CHECK and NOT NULL;
the index."""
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


def test_a_deployment_task_can_be_filed(db):
    db.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    db.execute("INSERT INTO task (task_id, project_id, title, description, type, priority, text_hash)"
               " VALUES ('PC-1', 'PC', 't', 'd', 'deployment', 2, 'h')")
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
