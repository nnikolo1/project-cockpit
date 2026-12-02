"""Tests of the deployment gate in ckp/core/workflow.py (PC-176): while a task of type deployment is released (not yet merged
or cancelled), the Dispatcher starts no Worker in any project; the reads show it; nothing is stored for it."""
import pytest

from ckp.core import workflow as W
from ckp.store import taskdb

T0 = "2026-12-01T10:00:00Z"


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.execute("INSERT INTO project VALUES ('XY', 'other', 'owner/other')")
    yield conn
    conn.close()


def dump(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("task", "event", "analysis", "task_dependency")}


def file(conn, project="PC", type="feature", at=T0):
    r = W.file_task(conn, project, "a title", "a text", type, "must", 2, "owner", at=at)
    assert r["ok"], r
    return r["data"]["task_id"]


def move(conn, task_id, to, actor="owner", at=None):
    r = W.move(conn, task_id, to, actor, at=at)
    assert r["ok"], r


def released(conn, project="PC", type="feature", at=T0):
    t = file(conn, project, type, at=at)
    move(conn, t, "released", at=at)
    return t


def deployment(conn, project="PC", at=T0):
    return released(conn, project, "deployment", at=at)


def merge_deployment(conn, task_id):
    """The linkage of `ckp deploy` to its task is not in the gate yet (PC-176, not in this task): the test adds the move
    released -> merged for the owner to stand in for it."""
    conn.execute("INSERT OR IGNORE INTO transition (from_state, to_state, actor) VALUES ('released', 'merged', 'owner')")
    move(conn, task_id, "merged")


def start(conn, task_id):
    return W.move(conn, task_id, "wip", None)


def test_without_a_pending_deployment_a_start_works(db):
    t = released(db)
    assert W.pending_deployments(db) == {"ok": True, "error": None, "data": []}
    assert start(db, t)["ok"]
    assert W.get_task(db, t)["data"]["state"] == "wip"


@pytest.mark.parametrize("where", ["PC", "XY"])
def test_a_released_deployment_blocks_starts_in_every_project(db, where):
    d = deployment(db, "PC")
    t = released(db, where)
    before = dump(db)
    r = start(db, t)
    assert r["ok"] is False and r["data"] is None
    assert d in r["error"] and t in r["error"]
    assert dump(db) == before   # nothing written on a refusal
    assert W.get_task(db, t)["data"]["state"] == "released"


def test_other_actors_and_other_moves_are_unaffected(db):
    deployment(db)
    t = released(db)
    move(db, t, "cancelled", "interactive")   # another transition, another actor
    e = file(db)
    move(db, e, "released", None)             # the Dispatcher's own release still works
    assert W.release_aged(db, "2026-12-30T00:00:00Z")["ok"]


@pytest.mark.parametrize("end", ["merged", "cancelled"])
def test_the_effect_ends_when_the_deployment_is_merged_or_cancelled(db, end):
    d = deployment(db)
    t = released(db, "XY")
    assert not start(db, t)["ok"]
    if end == "merged":
        merge_deployment(db, d)
    else:
        move(db, d, "cancelled")
    assert W.pending_deployments(db)["data"] == []
    assert W.get_task(db, t)["data"]["blocked_by_deployment"] is None
    assert start(db, t)["ok"]


def test_a_running_task_is_unaffected(db):
    t = released(db)
    assert start(db, t)["ok"]
    d = deployment(db)
    assert W.get_task(db, t)["data"]["blocked_by_deployment"] is None
    r = W.move(db, t, "unmerged", None)
    assert r["ok"], r
    assert W.pending_deployments(db)["data"] == [d]


def test_an_embryo_deployment_does_not_block(db):
    file(db, type="deployment")
    t = released(db)
    assert W.pending_deployments(db)["data"] == []
    assert W.get_task(db, t)["data"]["blocked_by_deployment"] is None
    assert start(db, t)["ok"]


def test_a_deployment_itself_is_never_started(db):
    d = deployment(db)
    r = start(db, d)
    assert r["ok"] is False and "never assigned" in r["error"]


def test_two_pending_deployments_are_listed_oldest_first(db):
    later = file(db, "PC", "deployment", at="2026-12-01T09:00:00Z")
    older = file(db, "XY", "deployment", at="2026-12-01T09:30:00Z")
    move(db, older, "released", at="2026-12-01T11:00:00Z")
    move(db, later, "released", at="2026-12-01T12:00:00Z")
    assert W.pending_deployments(db)["data"] == [older, later]
    t = released(db)
    r = start(db, t)
    assert older in r["error"] and later in r["error"]
    assert W.get_task(db, t)["data"]["blocked_by_deployment"] == older


def test_the_read_fields(db):
    t = released(db, "XY")
    e = file(db)   # an embryo is not started anyway
    assert W.get_task(db, t)["data"]["blocked_by_deployment"] is None
    d = deployment(db)
    g = W.get_task(db, t)["data"]
    assert g["blocked_by_deployment"] == d and g["blocked"] is False
    rows = {r["task_id"]: r for r in W.list_tasks(db)["data"]}
    assert rows[t]["blocked_by_deployment"] == d
    assert rows[e]["blocked_by_deployment"] is None
    assert rows[d]["blocked_by_deployment"] is None   # the deployment does not hold back itself
    assert W.list_tasks(db, project_id="XY")["data"][0]["blocked_by_deployment"] == d


def test_no_dependency_row_is_written(db):
    d = deployment(db)
    t = released(db, "XY")
    start(db, t)
    W.get_task(db, t)
    W.list_tasks(db)
    assert db.execute("SELECT count(*) FROM task_dependency").fetchone()[0] == 0
    assert W.get_task(db, t)["data"]["dependencies"] == []
    move(db, d, "cancelled")
    assert db.execute("SELECT count(*) FROM task_dependency").fetchone()[0] == 0
