"""Tests of the gate's quota functions and the deployment type, ckp/core/workflow.py (PC-171): record_quota's actors and refusals
(a refusal writes nothing), quota_readings' order and filters; a deployment is neither auto-released nor started by the Dispatcher."""
import pytest

from ckp.core import workflow as W
from ckp.store import taskdb

T0 = "2026-12-01T10:00:00Z"


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    yield conn
    conn.close()


def rec(conn, actor=None, **kw):
    args = dict(at=T0, source="proxy", window="five_hour", percent=42, resets_at=1764590400)
    args.update(kw)
    return W.record_quota(conn, actor, **args)


def rows(conn):
    return conn.execute("SELECT * FROM quota_reading ORDER BY id").fetchall()


def refused(conn, match, **kw):
    before = rows(conn)
    r = rec(conn, **kw)
    assert r["ok"] is False and r["data"] is None, r
    assert match.lower() in r["error"].lower(), r["error"]
    assert rows(conn) == before


# --- record_quota

@pytest.mark.parametrize("actor", [None, "owner", "interactive"])
def test_the_dispatcher_the_owner_and_the_interactive_actor_record(db, actor):
    r = rec(db, actor=actor)
    assert r["ok"], r
    assert rows(db) == [(r["data"]["id"], T0, "proxy", "five_hour", 42, 1764590400)]


def test_a_worker_is_refused(db):
    rec(db)
    refused(db, "a Worker never writes", actor="worker")


def test_an_unknown_actor_is_refused(db):
    refused(db, "may not", actor="someone")


@pytest.mark.parametrize("kw,match", [
    (dict(source="vendor"), "unknown quota source"), (dict(source=None), "unknown quota source"),
    (dict(window="weekly"), "unknown quota window"), (dict(window=None), "unknown quota window"),
    (dict(percent=-1), "percent"), (dict(percent=101), "percent"), (dict(percent=42.5), "percent"),
    (dict(percent="42"), "percent"), (dict(percent=True), "percent"), (dict(percent=None), "percent"),
    (dict(resets_at=-1), "resets_at"), (dict(resets_at=1.5), "resets_at"), (dict(resets_at=None), "resets_at"),
    (dict(at="yesterday"), "not a time"), (dict(at=None), "needs its time")])
def test_refusals_write_nothing(db, kw, match):
    rec(db)
    refused(db, match, **kw)


def test_the_time_is_stored_as_utc(db):
    assert rec(db, at="2026-12-01T11:00:00+01:00")["ok"]
    assert rows(db)[0][1] == T0


def test_the_bounds_of_percent_are_accepted(db):
    assert rec(db, percent=0)["ok"] and rec(db, percent=100)["ok"]


# --- quota_readings

def test_readings_oldest_first_and_filtered(db):
    rec(db, at="2026-12-01T12:00:00Z", source="statusline", window="seven_day", percent=3)
    rec(db, at="2026-12-01T10:00:00Z", source="proxy", window="five_hour", percent=1)
    rec(db, at="2026-12-01T11:00:00Z", source="proxy", window="seven_day", percent=2)
    rec(db, at="2026-12-01T11:00:00Z", source="statusline", window="five_hour", percent=4)   # a tie on the time: by id
    pct = lambda **kw: [r["percent"] for r in W.quota_readings(db, **kw)["data"]]
    assert pct() == [1, 2, 4, 3]
    assert pct(source="proxy") == [1, 2]
    assert pct(window="seven_day") == [2, 3]
    assert pct(source="statusline", window="five_hour") == [4]
    assert pct(since="2026-12-01T11:00:00Z") == [2, 4, 3]
    assert pct(since="2026-12-01T12:00:00+01:00") == [2, 4, 3]   # the same instant, another zone
    assert set(W.quota_readings(db)["data"][0]) == {"id", "at", "source", "window", "percent", "resets_at"}


def test_readings_refuse_an_unknown_filter(db):
    assert "unknown quota source" in W.quota_readings(db, source="vendor")["error"]
    assert "unknown quota window" in W.quota_readings(db, window="weekly")["error"]
    assert "not a time" in W.quota_readings(db, since="later")["error"]


def test_readings_of_an_empty_table(db):
    assert W.quota_readings(db) == {"ok": True, "error": None, "data": []}


# --- the task type deployment

def file(conn, type, at="2026-11-01T00:00:00Z"):
    r = W.file_task(conn, "PC", "a title", "a text", type, "must", 2, actor="owner", at=at)
    assert r["ok"], r
    return r["data"]["task_id"]


def state(conn, t):
    return W.get_task(conn, t)["data"]["state"]


def test_a_deployment_can_be_filed_and_listed(db):
    t = file(db, "deployment")
    assert [r["task_id"] for r in W.list_tasks(db, type="deployment")["data"]] == [t]


def test_a_deployment_embryo_is_not_auto_released(db):
    dep, q, feat = file(db, "deployment"), file(db, "question"), file(db, "feature")
    assert W.release_aged(db, "2026-12-01T00:00:00Z")["data"] == {"released": [feat]}
    assert [state(db, t) for t in (dep, q, feat)] == ["embryo", "embryo", "released"]


@pytest.mark.parametrize("type", ["deployment", "question"])
def test_the_dispatcher_never_starts_a_deployment_or_a_question(db, type):
    t = file(db, type)
    assert W.move(db, t, "released", "owner")["ok"]
    events = W.history(db, t)["data"]
    r = W.move(db, t, "wip", None)
    assert r["ok"] is False and "never assigned to a Worker" in r["error"], r
    assert state(db, t) == "released" and W.history(db, t)["data"] == events


def test_the_dispatcher_still_starts_a_feature(db):
    t = file(db, "feature")
    assert W.move(db, t, "released", "owner")["ok"]
    assert W.move(db, t, "wip", None)["ok"] and state(db, t) == "wip"
