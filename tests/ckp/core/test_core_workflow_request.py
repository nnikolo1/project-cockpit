"""Tests of the gate's model and effort (the ERM baseline, docs/erm-baseline.md): what a task requests (file_task, edit_task,
release; each nullable on its own; an unknown effort is refused, an unknown model is registered with retired 0), the states and
actors of a change, what a job ran (record_job requires both unless imported, registering an unknown model first), the reads
(get_task, list_tasks, jobs, usage, models, usage_by_model); a refusal writes nothing, not even a model row."""
import pytest

from ckp.core import workflow as W
from ckp.store import taskdb

T0 = "2026-12-02T10:00:00Z"
S, E = "2026-12-02T10:00:00Z", "2026-12-02T10:30:00Z"
OPUS = "claude-opus-5-5"


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    conn.execute("INSERT INTO project VALUES ('XY', 'other', 'owner/other')")
    yield conn
    conn.close()


def dump(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("task", "event", "analysis", "job", "model")}


def ok(r):
    assert r["ok"], r
    return r["data"]


def file(conn, project="PC", actor="owner", **kw):
    args = dict(title="a title", description="a text", type="feature", priority=2, at=T0)
    args.update(kw)
    return ok(W.file_task(conn, project, actor=actor, **args))["task_id"]


def refused(conn, fn, *args, match="", **kw):
    before = dump(conn)
    r = fn(conn, *args, **kw)
    assert r["ok"] is False and r["data"] is None, r
    assert match.lower() in r["error"].lower(), r["error"]
    assert dump(conn) == before


def request(conn, task_id):
    return conn.execute("SELECT model, effort_level FROM task WHERE task_id=?", (task_id,)).fetchone()


def details(conn, task_id):
    return [e["detail"] for e in ok(W.history(conn, task_id))]


def models(conn):
    return ok(W.models(conn))


def job(conn, task_id="PC-1", actor=None, **kw):
    args = dict(worker="worker1", started_at=S, ended_at=E, outcome="unmerged", requests=3, input_tokens=10, output_tokens=20,
                cache_creation_tokens=30, cache_read_tokens=40, model=OPUS, effort_level="xhigh")
    args.update(kw)
    return W.record_job(conn, task_id, actor=actor, **args)


# --- filing

def test_filing_with_model_and_effort_stores_registers_and_names_them(db):
    t = file(db, model=OPUS, effort_level="max")
    assert request(db, t) == (OPUS, "max")
    assert details(db, t) == [f"filed by owner; model {OPUS}; effort_level max"]
    assert models(db) == [{"name": OPUS, "retired": 0}]


@pytest.mark.parametrize("kw, want", [({}, (None, None)), (dict(model=OPUS), (OPUS, None)), (dict(effort_level="low"), (None, "low"))])
def test_each_is_nullable_on_its_own(db, kw, want):
    assert request(db, file(db, **kw)) == want


def test_the_import_detail_comes_first(db):
    t = file(db, effort_level="low", detail="imported")
    assert details(db, t) == ["imported; effort_level low"]


@pytest.mark.parametrize("kw, match", [(dict(effort_level="extreme"), "unknown effort level"),
                                       (dict(effort_level="XHIGH"), "unknown effort level"),
                                       (dict(effort_level=3), "effort level must be text"),
                                       (dict(model=""), "model name"), (dict(model=" x"), "model name"), (dict(model=7), "model name"),
                                       (dict(model=OPUS, effort_level="huge"), "unknown effort level"),
                                       (dict(model=OPUS, title=""), "title"),
                                       (dict(model=OPUS, model_level="strong"), "unexpected keyword")])
def test_filing_refusals_write_nothing(db, kw, match):
    args = dict(title="a title", description="a text", type="feature", priority=2)
    args.update(kw)
    refused(db, W.file_task, "PC", actor="owner", match=match, **args)


@pytest.mark.parametrize("actor, match", [("worker", "worker never writes"), (None, "may not")])
def test_filing_by_another_actor_is_refused(db, actor, match):
    refused(db, W.file_task, "PC", "t", "d", "feature", 2, actor, match=match, model=OPUS)


# --- editing

@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_editing_model_and_effort_of_an_embryo_and_of_a_released_task(db, actor):
    t = file(db)
    assert ok(W.edit_task(db, t, actor, model=OPUS, effort_level="high"))["changed"] == ["model", "effort_level"]
    assert request(db, t) == (OPUS, "high")
    ok(W.release(db, t, actor))
    assert ok(W.edit_task(db, t, actor, model=None))["changed"] == ["model"]   # back to the policy default
    assert request(db, t) == (None, "high")
    assert models(db) == [{"name": OPUS, "retired": 0}]   # the table keeps the row


def test_an_edit_with_the_same_request_is_no_change_and_a_known_model_is_reused(db):
    t = file(db, model=OPUS, effort_level="medium")
    assert ok(W.edit_task(db, t, "owner", model=OPUS, effort_level="medium"))["changed"] == []
    ok(W.edit_task(db, file(db), "owner", model=OPUS))
    assert models(db) == [{"name": OPUS, "retired": 0}]


@pytest.mark.parametrize("steps", [[("released", "owner"), ("wip", None)],
                                   [("released", "owner"), ("wip", None), ("unmerged", None)],
                                   [("released", "owner"), ("wip", None), ("failed", None)],
                                   [("cancelled", "owner")],
                                   [("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "interactive")]])
@pytest.mark.parametrize("kw", [dict(effort_level="low"), dict(model="claude-new-1")])
def test_the_request_changes_only_while_embryo_or_released(db, steps, kw):
    t = file(db)
    for to, actor in steps:
        ok(W.move(db, t, to, actor))
    refused(db, W.edit_task, t, "owner", match="may change only while it is embryo or released", **kw)
    assert ok(W.edit_task(db, t, "owner", title="other"))["changed"] == ["title", "text_hash"]   # the other fields are free


def test_editing_to_an_unknown_effort_is_refused(db):
    t = file(db)
    refused(db, W.edit_task, t, "owner", match="unknown effort level", effort_level="none")
    refused(db, W.edit_task, t, "owner", match="model name", model=5)


@pytest.mark.parametrize("actor, match", [("worker", "worker never writes"), (None, "may not"), ("stranger", "may not")])
def test_editing_the_request_by_another_actor_is_refused(db, actor, match):
    t = file(db)
    refused(db, W.edit_task, t, actor, match=match, model=OPUS)


# --- release

@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_release_sets_the_request_with_the_move(db, actor):
    t = file(db, model="claude-haiku-5-5")
    r = ok(W.release(db, t, actor, effort_level="xhigh", at="2026-12-02T11:00:00Z"))
    assert r == {"task_id": t, "from": "embryo", "to": "released", "effort_level": "xhigh"}
    assert request(db, t) == ("claude-haiku-5-5", "xhigh")   # None keeps the task's own
    assert details(db, t)[-1] == f"released by {actor}; effort_level xhigh"
    t2 = file(db)
    assert ok(W.release(db, t2, actor, model=OPUS, effort_level="low"))["model"] == OPUS
    assert request(db, t2) == (OPUS, "low") and details(db, t2)[-1] == f"released by {actor}; model {OPUS}; effort_level low"
    assert [m["name"] for m in models(db)] == ["claude-haiku-5-5", OPUS]


def test_release_without_a_request_and_from_failed(db):
    t = file(db)
    for to, actor in (("released", "owner"), ("wip", None), ("failed", None)):
        ok(W.move(db, t, to, actor))
    r = ok(W.release(db, t, "owner", model=OPUS, effort_level="max"))
    assert r["from"] == "failed" and request(db, t) == (OPUS, "max")
    t2 = file(db)
    assert ok(W.release(db, t2, "interactive")) == {"task_id": t2, "from": "embryo", "to": "released"}
    assert details(db, t2)[-1] == "released by interactive"


def test_release_refusals_write_nothing(db):
    t = file(db)
    refused(db, W.release, t, "owner", match="unknown effort level", effort_level="extreme", model="claude-new-1")
    refused(db, W.release, t, "owner", match="model name", model=5)
    refused(db, W.release, t, None, match="may not", model="claude-new-1")
    refused(db, W.release, t, "worker", match="worker never writes")
    refused(db, W.release, "PC-9", "owner", match="unknown task", model="claude-new-1")
    refused(db, W.release, t, "owner", match="unexpected keyword", model_level="cheap")
    ok(W.release(db, t, "owner"))
    refused(db, W.release, t, "owner", match="may not move a task from released to released", model="claude-new-1")


# --- record_job

@pytest.mark.parametrize("missing", ["model", "effort_level"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_new_job_needs_its_model_and_effort(db, missing, value):
    file(db)
    refused(db, job, match=f"needs its {missing}", **{missing: value})


@pytest.mark.parametrize("kw, match", [(dict(effort_level="extreme"), "unknown effort level"),
                                       (dict(effort_level=2), "effort level must be text"),
                                       (dict(model=" claude-new-1"), "model name"), (dict(model=7), "model name"),
                                       (dict(model="claude-new-1", task_id="PC-9"), "unknown task"),
                                       (dict(model="claude-new-1", effort_level="huge"), "unknown effort level"),
                                       (dict(model="claude-new-1", actor="worker"), "never writes"),
                                       (dict(model_level="strong"), "unexpected keyword")])
def test_a_refused_job_writes_nothing_and_registers_no_model(db, kw, match):
    file(db)
    refused(db, job, match=match, **kw)
    assert models(db) == []


def test_record_job_registers_an_unknown_model_and_reuses_a_known_one(db):
    file(db)
    ok(job(db))
    assert models(db) == [{"name": OPUS, "retired": 0}]
    db.execute("UPDATE model SET retired=1 WHERE name=?", (OPUS,))   # a refresh's work; the gate keeps it
    ok(job(db))
    ok(job(db, model="claude-haiku-5-5"))
    assert models(db) == [{"name": "claude-haiku-5-5", "retired": 0}, {"name": OPUS, "retired": 1}]
    refused(db, job, model="claude-new-1", attempt=1, match="exists already")   # refused inside the transaction
    assert len(models(db)) == 2


@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_imported_allows_nulls_for_the_owner_and_the_interactive_actor(db, actor):
    file(db)
    ok(job(db, actor=actor, model=None, effort_level=None, imported=True))
    j = ok(W.jobs(db, "PC-1"))[0]
    assert (j["model"], j["effort_level"]) == (None, None)
    assert models(db) == []
    ok(job(db, actor=actor, imported=True))   # an import may carry them too
    refused(db, job, actor=actor, imported=True, effort_level="opus", match="unknown effort level")


@pytest.mark.parametrize("actor, match", [(None, "may not"), ("worker", "worker never writes")])
def test_imported_is_refused_for_the_dispatcher_and_a_worker(db, actor, match):
    file(db)
    refused(db, job, actor=actor, imported=True, model=None, match=match)


# --- reads

def test_get_task_and_list_tasks_return_the_request(db):
    t1 = file(db, model=OPUS, effort_level="max")
    t2 = file(db)
    g = ok(W.get_task(db, t1))
    assert (g["model"], g["effort_level"]) == (OPUS, "max")
    rows = {r["task_id"]: r for r in ok(W.list_tasks(db))}
    assert (rows[t1]["model"], rows[t1]["effort_level"], rows[t2]["model"], rows[t2]["effort_level"]) == (OPUS, "max", None, None)
    assert not {"class", "model_level"} & set(rows[t1])


def test_jobs_and_usage_return_what_each_run_ran(db):
    file(db)
    ok(job(db, model="claude-haiku-5-5", effort_level="low"))
    ok(job(db, actor="owner", imported=True, model=None, effort_level=None))
    js = ok(W.jobs(db, "PC-1"))
    assert [(j["model"], j["effort_level"]) for j in js] == [("claude-haiku-5-5", "low"), (None, None)]
    assert "model_level" not in js[0]
    u = ok(W.usage(db, "PC-1"))["attempts"]
    assert [(a["model"], a["effort_level"]) for a in u] == [("claude-haiku-5-5", "low"), (None, None)]
    assert "model_level" not in u[0]


def test_models_lists_the_table_by_name(db):
    db.execute("INSERT INTO model (name, retired) VALUES ('claude-sonnet-5-5', 1)")
    db.execute("INSERT INTO model (name) VALUES ('claude-haiku-5-5')")
    assert models(db) == [{"name": "claude-haiku-5-5", "retired": 0}, {"name": "claude-sonnet-5-5", "retired": 1}]


def test_usage_by_model(db):
    file(db)                              # PC-1 feature
    file(db, type="bug")                  # PC-2 bug
    file(db, project="XY")                # XY-1 feature
    ok(job(db, "PC-1"))
    ok(job(db, "PC-1", requests=1, input_tokens=1, output_tokens=1, cache_creation_tokens=1, cache_read_tokens=1,
           started_at="2026-12-03T10:00:00Z", ended_at="2026-12-03T10:00:00Z"))
    ok(job(db, "PC-1", effort_level="low"))
    ok(job(db, "PC-2", model="claude-haiku-5-5", effort_level="low"))
    ok(job(db, "XY-1"))
    ok(job(db, "PC-2", actor="owner", imported=True, model=None, effort_level=None))
    sums = lambda n, r, t: dict(jobs=n, requests=r, input_tokens=t, output_tokens=2 * t, cache_creation_tokens=3 * t,
                                cache_read_tokens=4 * t)
    assert ok(W.usage_by_model(db)) == [
        dict(model=None, effort_level=None, **sums(1, 3, 10)),
        dict(model="claude-haiku-5-5", effort_level="low", **sums(1, 3, 10)),
        dict(model=OPUS, effort_level="low", **sums(1, 3, 10)),       # the effort in its own order: low before xhigh
        dict(model=OPUS, effort_level="xhigh", jobs=3, requests=7, input_tokens=21, output_tokens=41,
             cache_creation_tokens=61, cache_read_tokens=81)]
    pc = ok(W.usage_by_model(db, "PC", per_type=True, per_day=True))
    assert [(r["model"], r["effort_level"], r["type"], r["day"], r["jobs"], r["requests"]) for r in pc] == [
        (None, None, "bug", "2026-12-02", 1, 3), ("claude-haiku-5-5", "low", "bug", "2026-12-02", 1, 3),
        (OPUS, "low", "feature", "2026-12-02", 1, 3),
        (OPUS, "xhigh", "feature", "2026-12-02", 1, 3), (OPUS, "xhigh", "feature", "2026-12-03", 1, 1)]
    assert "day" not in ok(W.usage_by_model(db, per_type=True))[0]
    assert set(ok(W.usage_by_model(db))[0]) == {"model", "effort_level", "jobs", *W.COUNTS}
    assert W.usage_by_model(db, "QQ")["ok"] is False


def test_usage_by_model_of_an_empty_store(db):
    assert ok(W.usage_by_model(db)) == []


def test_the_old_names_are_gone():
    assert not any(hasattr(W, n) for n in ("levels_used", "model_family", "LEVELS", "LEVELS_CHANGE"))
    assert not {"class", "class_", "model_level"} & set(W.EDITABLE)
