"""Tests of the gate's model and effort levels, ckp/core/workflow.py (PC-191, migration 0004): filing and editing with levels, the
states and actors of a change, release with levels, record_job's required model and levels and `imported=True`, the reads and
levels_used; a refusal writes nothing."""
import pytest

from ckp.core import workflow as W
from ckp.store import taskdb

T0 = "2026-12-02T10:00:00Z"
S, E = "2026-12-02T10:00:00Z", "2026-12-02T10:30:00Z"


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.execute("INSERT INTO project VALUES ('XY', 'other', 'owner/other')")
    yield conn
    conn.close()


def dump(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("task", "event", "analysis", "job")}


def file(conn, project="PC", actor="owner", **kw):
    args = dict(title="a title", description="a text", type="feature", class_="must", priority=2, at=T0)
    args.update(kw)
    r = W.file_task(conn, project, actor=actor, **args)
    assert r["ok"], r
    return r["data"]["task_id"]


def refused(conn, fn, *args, match="", **kw):
    before = dump(conn)
    r = fn(conn, *args, **kw)
    assert r["ok"] is False and r["data"] is None, r
    assert match.lower() in r["error"].lower(), r["error"]
    assert dump(conn) == before


def levels(conn, task_id):
    return conn.execute("SELECT model_level, effort_level FROM task WHERE task_id=?", (task_id,)).fetchone()


def details(conn, task_id):
    return [e["detail"] for e in W.history(conn, task_id)["data"]]


def job(conn, task_id="PC-1", actor=None, **kw):
    args = dict(worker="worker1", started_at=S, ended_at=E, outcome="unmerged", requests=3, input_tokens=10, output_tokens=20,
                cache_creation_tokens=30, cache_read_tokens=40, model="claude-opus-5-5", model_level="strong", effort_level="xhigh")
    args.update(kw)
    return W.record_job(conn, task_id, actor=actor, **args)


# --- filing

def test_filing_with_levels_stores_them_and_names_them_in_the_creation_event(db):
    t = file(db, model_level="strong", effort_level="max")
    assert levels(db, t) == ("strong", "max")
    assert details(db, t) == ["filed by owner; model_level strong; effort_level max"]


def test_filing_without_levels_keeps_the_policy_default(db):
    t = file(db)
    assert levels(db, t) == (None, None)
    assert details(db, t) == ["filed by owner"]
    t = file(db, effort_level="low", detail="imported")
    assert levels(db, t) == (None, "low") and details(db, t) == ["imported; effort_level low"]


@pytest.mark.parametrize("kw, match", [(dict(model_level="opus"), "unknown model level"),
                                       (dict(effort_level="extreme"), "unknown effort level"),
                                       (dict(effort_level="XHIGH"), "unknown effort level"),
                                       (dict(model_level=3), "model level must be text")])
def test_filing_with_an_unknown_level_is_refused(db, kw, match):
    args = dict(title="a title", description="a text", type="feature", class_="must", priority=2)
    refused(db, W.file_task, "PC", actor="owner", match=match, **args, **kw)


@pytest.mark.parametrize("actor, match", [("worker", "worker never writes"), (None, "may not")])
def test_filing_with_levels_by_another_actor_is_refused(db, actor, match):
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, actor, match=match, model_level="cheap")


# --- editing

@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_editing_the_levels_of_an_embryo_and_of_a_released_task(db, actor):
    t = file(db)
    r = W.edit_task(db, t, actor, model_level="cheap", effort_level="high")
    assert r["ok"] and r["data"]["changed"] == ["model_level", "effort_level"]
    assert levels(db, t) == ("cheap", "high")
    assert W.move(db, t, "released", "owner")["ok"]
    assert W.edit_task(db, t, actor, model_level=None)["data"]["changed"] == ["model_level"]   # back to the policy default
    assert levels(db, t) == (None, "high")


def test_an_edit_with_the_same_levels_is_no_change(db):
    t = file(db, model_level="standard")
    assert W.edit_task(db, t, "owner", model_level="standard")["data"]["changed"] == []


@pytest.mark.parametrize("steps", [[("released", "owner"), ("wip", None)],
                                   [("released", "owner"), ("wip", None), ("unmerged", None)],
                                   [("released", "owner"), ("wip", None), ("failed", None)],
                                   [("cancelled", "owner")],
                                   [("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "interactive")]])
def test_the_levels_change_only_while_embryo_or_released(db, steps):
    t = file(db)
    for to, actor in steps:
        assert W.move(db, t, to, actor)["ok"]
    refused(db, W.edit_task, t, "owner", match="levels may change only while it is embryo or released", effort_level="low")
    assert W.edit_task(db, t, "owner", title="other")["ok"]   # the other fields are not limited


def test_editing_to_an_unknown_level_is_refused(db):
    t = file(db)
    refused(db, W.edit_task, t, "owner", match="unknown model level", model_level="huge")
    refused(db, W.edit_task, t, "owner", match="unknown effort level", effort_level="none")


@pytest.mark.parametrize("actor, match", [("worker", "worker never writes"), (None, "may not"), ("stranger", "may not")])
def test_editing_the_levels_by_another_actor_is_refused(db, actor, match):
    t = file(db)
    refused(db, W.edit_task, t, actor, match=match, model_level="cheap")


# --- release

@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_release_with_levels_sets_them_with_the_move(db, actor):
    t = file(db, model_level="cheap")
    r = W.release(db, t, actor, effort_level="xhigh", at="2026-12-02T11:00:00Z")
    assert r["ok"] and r["data"] == {"task_id": t, "from": "embryo", "to": "released", "effort_level": "xhigh"}
    assert levels(db, t) == ("cheap", "xhigh")   # None keeps the task's own
    assert W.get_task(db, t)["data"]["state"] == "released"
    assert details(db, t)[-1] == f"released by {actor}; effort_level xhigh"


def test_release_without_levels_and_from_failed(db):
    t = file(db)
    for to, actor in (("released", "owner"), ("wip", None), ("failed", None)):
        assert W.move(db, t, to, actor)["ok"]
    r = W.release(db, t, "owner", model_level="strong", effort_level="max")
    assert r["ok"] and r["data"]["from"] == "failed" and levels(db, t) == ("strong", "max")
    t2 = file(db)
    assert W.release(db, t2, "interactive")["data"] == {"task_id": t2, "from": "embryo", "to": "released"}
    assert details(db, t2)[-1] == "released by interactive"


def test_release_refusals_write_nothing(db):
    t = file(db)
    refused(db, W.release, t, "owner", match="unknown model level", model_level="opus")
    refused(db, W.release, t, "owner", match="unknown effort level", effort_level="extreme")
    refused(db, W.release, t, None, match="may not", effort_level="low")
    refused(db, W.release, t, "worker", match="worker never writes")
    refused(db, W.release, "PC-9", "owner", match="unknown task", effort_level="low")
    assert W.release(db, t, "owner")["ok"]
    refused(db, W.release, t, "owner", match="may not move a task from released to released", model_level="cheap")


# --- record_job

@pytest.mark.parametrize("missing", ["model", "model_level", "effort_level"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_new_job_needs_its_model_and_levels(db, missing, value):
    file(db)
    refused(db, job, match=f"needs its {missing}", **{missing: value})


@pytest.mark.parametrize("kw, match", [(dict(model_level="opus"), "unknown model level"),
                                       (dict(effort_level="extreme"), "unknown effort level"),
                                       (dict(effort_level=2), "effort level must be text")])
def test_a_job_with_an_unknown_level_is_refused(db, kw, match):
    file(db)
    refused(db, job, match=match, **kw)


@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_imported_allows_nulls_for_the_owner_and_the_interactive_actor(db, actor):
    file(db)
    r = job(db, actor=actor, model=None, model_level=None, effort_level=None, imported=True)
    assert r["ok"], r
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["model"], j["model_level"], j["effort_level"]) == (None, None, None)
    assert job(db, actor=actor, imported=True)["ok"]   # an import may carry them too
    refused(db, job, actor=actor, imported=True, model_level="opus", match="unknown model level")


@pytest.mark.parametrize("actor, match", [(None, "may not"), ("worker", "worker never writes")])
def test_imported_is_refused_for_the_dispatcher_and_a_worker(db, actor, match):
    file(db)
    refused(db, job, actor=actor, imported=True, model=None, match=match)


# --- reads

def test_get_task_and_list_tasks_return_the_requested_levels(db):
    t1 = file(db, model_level="strong", effort_level="max")
    t2 = file(db)
    g = W.get_task(db, t1)["data"]
    assert (g["model_level"], g["effort_level"]) == ("strong", "max")
    rows = {r["task_id"]: r for r in W.list_tasks(db)["data"]}
    assert (rows[t1]["model_level"], rows[t1]["effort_level"], rows[t2]["model_level"], rows[t2]["effort_level"]) == \
        ("strong", "max", None, None)


def test_jobs_and_usage_return_each_runs_levels(db):
    file(db)
    assert job(db, model_level="cheap", effort_level="low")["ok"]
    assert job(db, actor="owner", imported=True, model=None, model_level=None, effort_level=None)["ok"]
    js = W.jobs(db, "PC-1")["data"]
    assert [(j["model"], j["model_level"], j["effort_level"]) for j in js] == [("claude-opus-5-5", "cheap", "low"), (None, None, None)]
    u = W.usage(db, "PC-1")["data"]["attempts"]
    assert [(a["model"], a["model_level"], a["effort_level"]) for a in u] == [("claude-opus-5-5", "cheap", "low"), (None, None, None)]


def test_levels_used(db):
    file(db)                              # PC-1 feature
    file(db, type="bug")                  # PC-2 bug
    file(db, project="XY")                # XY-1 feature
    assert job(db, "PC-1", model_level="strong", effort_level="xhigh")["ok"]
    assert job(db, "PC-1", model_level="strong", effort_level="xhigh", requests=1, input_tokens=1, output_tokens=1,
               cache_creation_tokens=1, cache_read_tokens=1, started_at="2026-12-03T10:00:00Z", ended_at="2026-12-03T10:00:00Z")["ok"]
    assert job(db, "PC-2", model_level="cheap", effort_level="low")["ok"]
    assert job(db, "XY-1", model_level="strong", effort_level="xhigh")["ok"]
    assert job(db, "PC-2", actor="owner", imported=True, model=None, model_level=None, effort_level=None)["ok"]
    sums = lambda n, r, t: dict(jobs=n, requests=r, input_tokens=t, output_tokens=2 * t, cache_creation_tokens=3 * t,
                                cache_read_tokens=4 * t)
    assert W.levels_used(db)["data"] == [
        dict(model_level=None, effort_level=None, **sums(1, 3, 10)),
        dict(model_level="cheap", effort_level="low", **sums(1, 3, 10)),
        dict(model_level="strong", effort_level="xhigh", jobs=3, requests=7, input_tokens=21, output_tokens=41,
             cache_creation_tokens=61, cache_read_tokens=81)]
    pc = W.levels_used(db, "PC", per_type=True, per_day=True)["data"]
    assert [(r["model_level"], r["effort_level"], r["type"], r["day"], r["jobs"], r["requests"]) for r in pc] == [
        (None, None, "bug", "2026-12-02", 1, 3), ("cheap", "low", "bug", "2026-12-02", 1, 3),
        ("strong", "xhigh", "feature", "2026-12-02", 1, 3), ("strong", "xhigh", "feature", "2026-12-03", 1, 1)]
    assert [r["type"] for r in W.levels_used(db, per_type=True)["data"]] == ["bug", "bug", "feature"]
    assert "day" not in W.levels_used(db, per_type=True)["data"][0]
    assert W.levels_used(db, "QQ")["ok"] is False


def test_levels_used_of_an_empty_store(db):
    assert W.levels_used(db)["data"] == []
