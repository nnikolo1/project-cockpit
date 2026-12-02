"""Tests of migration 0005 (PC-195): the table `model`, task.model and job.model as foreign keys to it. It applies on top of 0004
(empty and with job rows, an old model value registered first) and sets version 5; versions 1 to 4 upgrade, 5 is left alone; the
foreign keys refuse an unknown model and level; the family derivation agrees with the gate's."""
import shutil
import sqlite3

import pytest

from ckp.core import workflow as W
from ckp.store import taskdb

NAMES = ["0001_schema.sql", "0002_job.sql", "0003_quota_deployment.sql", "0004_levels.sql"]
JOB_COLUMNS = ["job_id", "task_id", "attempt", "worker", "model", "started_at", "ended_at", "outcome", "requests", "input_tokens",
               "output_tokens", "cache_creation_tokens", "cache_read_tokens", "detail", "model_level", "effort_level"]


def folder_with(tmp_path, *names):
    f = tmp_path / "m"
    f.mkdir()
    for n in names:
        shutil.copy(taskdb.MIGRATIONS / n, f)
    return f


def task(conn, task_id="PC-1", **kw):
    row = dict(task_id=task_id, project_id="PC", title="t", description="d", type="feature", **{"class": "must"}, priority=2,
               text_hash="h")
    row.update(kw)
    conn.execute(f"INSERT INTO task ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def job(conn, attempt=1, **kw):
    row = dict(job_id=f"PC-1/{attempt}", task_id="PC-1", attempt=attempt, worker="worker1", started_at="2026-12-02T10:00:00Z",
               ended_at="2026-12-02T10:30:00Z", outcome="unmerged", requests=1, input_tokens=2, output_tokens=3,
               cache_creation_tokens=4, cache_read_tokens=5)
    row.update(kw)
    conn.execute(f"INSERT INTO job ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    task(conn)
    yield conn
    conn.close()


def at4(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db", folder_with(tmp_path, *NAMES))
    assert taskdb.version(conn) == 4
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    task(conn)
    return conn


def test_on_an_empty_version_4(tmp_path):
    at4(tmp_path).close()
    conn = taskdb.open_db(tmp_path / "w.db")
    assert taskdb.version(conn) == 5
    assert conn.execute("SELECT count(*) FROM model").fetchone()[0] == 0   # no seed rows
    assert conn.execute("SELECT task_id, model FROM task").fetchall() == [("PC-1", None)]
    assert conn.execute("SELECT count(*) FROM job").fetchone()[0] == 0
    conn.close()


def test_job_rows_are_copied_and_old_model_values_registered(tmp_path):
    conn = at4(tmp_path)
    job(conn, 1, model="claude-sonnet-4-5", model_level="standard", effort_level="high", detail="why")
    job(conn, 2, model="claude-sonnet-4-5")
    job(conn, 3, model="gpt-4o")
    job(conn, 4)
    before = conn.execute("SELECT * FROM job ORDER BY job_id").fetchall()
    conn.close()
    conn = taskdb.open_db(tmp_path / "w.db")
    assert taskdb.version(conn) == 5
    assert [r[1] for r in conn.execute("PRAGMA table_info(job)")] == JOB_COLUMNS
    assert conn.execute("SELECT * FROM job ORDER BY job_id").fetchall() == before
    assert conn.execute("SELECT * FROM model ORDER BY id").fetchall() == [("claude-sonnet-4-5", None, "sonnet", 0),
                                                                           ("gpt-4o", None, "unknown", 0)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='job' AND sql IS NOT NULL").fetchall() \
        == [("job_task",)]
    conn.close()


@pytest.mark.parametrize("have", [1, 2, 3, 4])
def test_versions_1_to_4_upgrade_to_5_and_keep_their_data(tmp_path, have):
    conn = taskdb.open_db(tmp_path / "w.db", folder_with(tmp_path, *NAMES[:have]))
    assert taskdb.version(conn) == have
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    task(conn)
    conn.close()
    conn = taskdb.open_db(tmp_path / "w.db")
    assert taskdb.version(conn) == 5
    assert conn.execute("SELECT task_id, model_level, model FROM task").fetchall() == [("PC-1", None, None)]
    conn.close()


def test_version_5_is_left_alone(tmp_path):
    taskdb.open_db(tmp_path / "w.db").close()
    conn = taskdb.open_db(tmp_path / "w.db")   # a second run would fail on CREATE TABLE model
    assert taskdb.version(conn) == 5
    conn.close()


def test_the_model_columns(db):
    cols = {r[1]: r for r in db.execute("PRAGMA table_info(model)")}
    assert list(cols) == ["id", "level", "family", "retired"]
    assert cols["level"][3] == 0 and cols["family"][3] == 1 and cols["retired"][4] == "0"
    for table in ("task", "job"):
        fks = {(r[3], r[2], r[4]) for r in db.execute(f"PRAGMA foreign_key_list({table})")}
        assert ("model", "model", "id") in fks, table


def test_the_foreign_keys_refuse_an_unknown_model_and_level(db):
    db.execute("INSERT INTO model (id, level, family) VALUES ('claude-opus-5-5', 'strong', 'opus')")
    db.execute("INSERT INTO model (id, family) VALUES ('claude-haiku-5-5', 'haiku')")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("INSERT INTO model (id, level, family) VALUES ('x', 'huge', 'x')")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("INSERT INTO model (id, family, retired) VALUES ('y', 'y', 2)")
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        db.execute("INSERT INTO model (id) VALUES ('z')")
    task(db, "PC-2", model="claude-opus-5-5")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        task(db, "PC-3", model="claude-nobody-1")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.execute("UPDATE task SET model='claude-nobody-1' WHERE task_id='PC-1'")
    job(db, 1, model="claude-haiku-5-5")
    job(db, 2)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        job(db, 3, model="claude-nobody-1")


@pytest.mark.parametrize("model_id", ["claude-opus-4-5", "claude-fable-5-2", "claude-haiku-5-5-20261001", "Claude-Sonnet-4",
                                      "claude-3-5-sonnet-20241022", "claude-", "claude", "gpt-4o", "<synthetic>", "x-claude-opus"])
def test_the_family_rule_of_the_migration_matches_the_gate(tmp_path, model_id):
    conn = at4(tmp_path)
    job(conn, model=model_id)
    conn.close()
    conn = taskdb.open_db(tmp_path / "w.db")
    assert conn.execute("SELECT family FROM model WHERE id=?", (model_id,)).fetchone()[0] == W.model_family(model_id)
    conn.close()
