"""PC-208: the Dispatcher passes the model and the effort and records what ran (ckp/queue/levels.py, ckp/queue/core.py, ckp/queue/agent.py).
Injected probes, a temporary settings folder and a temporary workflow database; no network."""
import json
import pathlib
import sys
from dataclasses import dataclass

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_core import NOW, World  # noqa: E402

from ckp.core import queue_view, tasks_db as core_tasks_db, workflow as W  # noqa: E402
from ckp.queue import levels as lv  # noqa: E402
from ckp.queue.agent import ClaudeCode  # noqa: E402
from ckp.settings import definition as D, service  # noqa: E402
from ckp.store import taskdb  # noqa: E402

MODEL = "vendor-model-5"


@dataclass
class T:
    id: str = "PC-1"
    type: str = "feature"
    project: str = "PC"
    model: str = None
    effort_level: str = None
    store: str = "github"
    priority: int = 2
    due: str = None
    blocked: bool = False
    unblocks: int = 0
    must: bool = False
    repo: str = "/repo"
    title: str = "title"
    text: str = "text"
    number: int = 1
    filed_by: str = None


def ok(r):
    assert r["ok"], r
    return r["data"]


def put(config, key, value, project=None):
    ok(service.set(key, value, "project" if project else None, project, by="owner", config=config,
                   action_log=pathlib.Path(config) / "actions.jsonl"))


def world(tmp_path, task, **kw):
    w = World(tmp_path, [task])
    w.config, w.db, w.usage = str(tmp_path / "config"), kw.get("db"), kw.get("usage", {})
    real = w.dispatcher

    def dispatcher():
        d = real()
        d.config, d.db = w.config, w.db
        d.probes.run_usage = lambda job: dict(lv.run_usage(None, None), **w.usage.get(job, {}))
        return d
    w.dispatcher = dispatcher
    return w


# --- the settings ---
def test_every_worker_type_has_a_model_and_an_effort_setting_with_the_owners_defaults():
    for t in D.WORKER_TYPES:
        m, e = D.BY_KEY[f"model_{t}"], D.BY_KEY[f"effort_{t}"]
        assert (m["group"], m["default"], m["scope"], m["override"]) == ("levels", "", "global", ("project",))
        assert (e["group"], e["default"], e["scope"], e["override"]) == ("levels", "xhigh", "global", ("project",))
    assert "model_question" not in D.BY_KEY and "effort_deployment" not in D.BY_KEY
    assert service.problem("effort_bug", "turbo") and service.problem("model_bug", "a model") and not service.problem("model_bug", "")


# --- the resolution ---
def test_the_type_default_and_the_tasks_request_overriding_it(tmp_path):
    cfg = str(tmp_path)
    assert lv.resolve(T(), cfg) == (None, "xhigh")
    put(cfg, "model_research", MODEL)
    put(cfg, "effort_research", "high")
    assert lv.resolve(T(type="research"), cfg) == (MODEL, "high")
    assert lv.resolve(T(type="feature"), cfg) == (None, "xhigh")
    assert lv.resolve(T(type="research", model="other-model", effort_level="low"), cfg) == ("other-model", "low")
    assert lv.resolve(T(type=None), cfg) == (None, "xhigh")   # a task without a Worker type: the definition's defaults


def test_a_per_project_override(tmp_path):
    cfg = str(tmp_path)
    put(cfg, "effort_bug", "medium")
    put(cfg, "effort_bug", "max", project="XY")
    put(cfg, "model_bug", MODEL, project="XY")
    assert lv.resolve(T(type="bug", project="PC"), cfg) == (None, "medium")
    assert lv.resolve(T(type="bug", project="XY"), cfg) == (MODEL, "max")


def test_an_effort_not_in_the_lookup_is_rejected(tmp_path):
    with pytest.raises(lv.Rejected, match="turbo"):
        lv.resolve(T(effort_level="turbo"), str(tmp_path))
    with pytest.raises(lv.Rejected):
        lv.resolve(T(effort_level="max"), str(tmp_path), allowed=("low", "high"))


def test_the_lookup_is_read_from_the_database(tmp_path):
    db = tmp_path / "w.db"
    taskdb.open_db(db).close()
    assert lv.efforts(str(db)) == D.EFFORTS == lv.efforts(None)


# --- passing ---
def test_the_command_line_and_the_environment():
    a = ClaudeCode(MODEL, "high")
    assert a.command("go") == ["claude", "--model", MODEL, "-p", "go"]
    assert a.env("worker1", "http://r", "tok")["CLAUDE_CODE_EFFORT_LEVEL"] == "high"
    b = ClaudeCode(None, "xhigh")
    assert b.command("go") == ["claude", "-p", "go"]
    assert b.env("worker1", "http://r", "tok")["CLAUDE_CODE_EFFORT_LEVEL"] == "xhigh"


def test_an_empty_model_starts_the_worker_without_model_and_the_effort_always(tmp_path):
    w = world(tmp_path, T())
    assert w.fire().startswith("started")
    agent, = w.runtime.agents
    assert "--model" not in agent.command("p") and agent.env("worker1", "u", "t")["CLAUDE_CODE_EFFORT_LEVEL"] == "xhigh"


def test_the_setting_reaches_the_command_line(tmp_path):
    w = world(tmp_path, T(type="research"))
    put(w.config, "model_research", MODEL)
    w.fire()
    assert w.runtime.agents[0].command("p")[:3] == ["claude", "--model", MODEL]


def test_a_rejected_effort_fails_the_run_before_it_starts(tmp_path):
    w = world(tmp_path, T(effort_level="turbo"))
    assert w.fire().startswith("failed PC-1")
    assert w.tasks.states == [("PC-1", "failed")] and w.plog.failures == [("PC-1", "effort rejected")]
    assert w.runtime.launched == [] and core_state(w)["workers"] == {}


def core_state(w):
    return json.loads(pathlib.Path(w.state).read_text())


# --- recording ---
def test_the_model_is_taken_from_the_usage_lines(tmp_path):
    p = tmp_path / "usage.jsonl"
    lines = [{"job": "PC-1/1", "model": "a", "input_tokens": 5, "output_tokens": 1}, {"job": "PC-1/1", "model": "b", "input_tokens": 2},
             {"job": "PC-1/1", "model": "b"}, {"job": "PC-1/2", "model": "c", "input_tokens": 100}, {"job": "PC-1/1", "refused": {"status": 429}}]
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
    got = lv.run_usage(str(p), "PC-1/1")
    assert (got["model"], got["requests"], got["input_tokens"], got["output_tokens"]) == ("b", 3, 7, 1)
    assert lv.run_usage(str(tmp_path / "none"), "PC-1/1")["model"] is None


def test_the_log_events_and_the_state_entry(tmp_path):
    w = world(tmp_path, T(model="asked-model", effort_level="high"))
    w.fire()
    s = w.worker()
    assert (s["model"], s["effort"], s["job"]) == ("asked-model", "high", "PC-1/1")
    w.usage = {"PC-1/1": {"model": MODEL}}
    w.tasks.tasks, w.alive_pids = [], set()
    w.runtime.outbox["PC-1"] = (True, {"outcome": "done", "summary": "s"}, None)
    w.fire()
    assert w.plog.levels == [("PC-1", "launched", {"model": "asked-model", "effort": "high"}),
                             ("PC-1", "unmerged", {"model": MODEL, "effort": "high"})]


def test_a_run_with_no_request_records_the_requested_model_else_none(tmp_path):
    w = world(tmp_path, T())
    w.fire()
    w.tasks.tasks = []
    w.fire()   # still running; then it ends with no note and the proxy saw nothing
    w.now += 60
    w.alive_pids = set()
    w.fire()
    assert w.plog.levels[-1] == ("PC-1", "failed", {"model": None, "effort": "xhigh"})


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "w.db"
    conn = taskdb.open_db(path)
    ok(W.add_project(conn, "PC", "cockpit", "own/project-cockpit", "owner"))
    ok(W.file_task(conn, "PC", "title", "text", "feature", 2, "owner", number=1))
    ok(W.release(conn, "PC-1", "owner"))
    ok(W.move(conn, "PC-1", "wip", None))   # what the database store's start does
    conn.close()
    return str(path)


def gate(db, fn, *a, **kw):
    conn = taskdb.open_db(db)
    try:
        return ok(fn(conn, *a, **kw))
    finally:
        conn.close()


def run_to_end(w, note):
    w.fire()
    w.tasks.tasks, w.alive_pids = [], set()
    w.runtime.outbox["PC-1"] = (True, note, None if note else "no note")
    w.now = NOW + 600
    w.fire()


def test_a_finished_run_records_the_job_and_registers_a_new_model(tmp_path, db):
    w = world(tmp_path, T(store="database", effort_level="max"), db=db,
              usage={"PC-1/1": {"model": MODEL, "requests": 4, "input_tokens": 10, "output_tokens": 3}})
    assert MODEL not in [m["name"] for m in gate(db, W.models)]
    run_to_end(w, {"outcome": "done", "summary": "s"})
    job, = gate(db, W.jobs, "PC-1")
    assert (job["job_id"], job["worker"], job["model"], job["effort_level"], job["outcome"], job["requests"], job["input_tokens"]) == \
        ("PC-1/1", "worker1", MODEL, "max", "unmerged", 4, 10)
    assert {"name": MODEL, "retired": 0} in gate(db, W.models)


def test_a_model_that_rejects_the_effort_fails_the_run_like_any_other_failure(tmp_path, db):
    """The vendor answered (no refusal), the Worker ended with no note: failed, not requeued, no retry; the job records what ran."""
    w = world(tmp_path, T(store="database"), db=db, usage={"PC-1/1": {"model": MODEL, "requests": 1}})
    run_to_end(w, None)
    assert ("PC-1", "failed") in w.tasks.states and w.plog.failures == [("PC-1", "no note")]
    assert not any(s == "released" for _, s in w.tasks.states)
    job, = gate(db, W.jobs, "PC-1")
    assert (job["outcome"], job["model"], job["effort_level"]) == ("failed", MODEL, "xhigh")


def test_a_github_task_and_a_run_without_a_model_write_no_job(tmp_path, db):
    run_to_end(world(tmp_path, T(store="github"), db=db, usage={"PC-1/1": {"model": MODEL}}), {"outcome": "done", "summary": "s"})
    (tmp_path / "b").mkdir()
    run_to_end(world(tmp_path / "b", T(store="database"), db=db), None)   # no usage line and no model requested: nothing to record
    assert gate(db, W.jobs, "PC-1") == []


# --- what the page and `ckp task show` show ---
def test_the_queue_view_shows_the_request_and_what_ran():
    st = {"workers": {"worker1": {"task_id": "PC-1", "launched": NOW, "started": True, "model": None, "effort": "xhigh"},
                      "worker2": {"task_id": "PC-2", "launched": NOW, "started": True}}}
    lines = [{"time": "2026-12-02T10:00:00+00:00", "task": "PC-1", "state": "launched", "worker": "worker1", "model": None, "effort": "xhigh"},
             {"time": "2026-12-02T11:00:00+00:00", "task": "PC-1", "state": "failed", "reason": "no note", "model": MODEL, "effort": "xhigh"}]
    q = queue_view.queue_local(json.dumps(st), "\n".join(json.dumps(x) for x in lines))
    assert [x["levels"] for x in q["workers"]] == ["model: tool default · effort: xhigh", None]
    rows = {r["kind"]: r["detail"] for r in q["log"]}
    assert rows == {"launched": "model: tool default · effort: xhigh", "failed": f"no note · ran: model: {MODEL} · effort: xhigh"}


def test_task_show_has_the_request_and_for_a_finished_task_what_ran(tmp_path, db):
    conn = taskdb.open_db(db)
    try:
        row = lambda: dict(W._one(conn, "SELECT t.*, s.state FROM task t JOIN task_state s USING (task_id) WHERE task_id='PC-1'"))  # noqa: E731
        assert core_tasks_db.run_levels(conn, row()) == {"request": {"model": None, "effort_level": None}, "ran": None}
        ok(W.record_job(conn, "PC-1", "worker1", "2026-12-02T10:00:00Z", "2026-12-02T10:30:00Z", "unmerged", 1, 1, 1, 0, 0, actor=None,
                        model=MODEL, effort_level="xhigh"))
        assert core_tasks_db.run_levels(conn, row())["ran"] is None   # still wip: nothing has finished for show
        ok(W.move(conn, "PC-1", "unmerged", None))
        assert core_tasks_db.run_levels(conn, row())["ran"] == {"job_id": "PC-1/1", "model": MODEL, "effort_level": "xhigh",
                                                                "outcome": "unmerged"}
    finally:
        conn.close()


def test_the_attempt_continues_after_the_jobs_the_database_already_holds(tmp_path):
    """A task imported with earlier runs: the log counts it under its old name, the next job still takes the number after the database's."""
    from ckp.core import workflow as W
    from ckp.queue import core as C
    from ckp.store import taskdb
    db = tmp_path / "w.db"
    conn = taskdb.open_db(db)
    W.add_project(conn, "PC", "cp", "own/cockpit", "owner")
    tid = W.file_task(conn, "PC", "t", "d", "feature", 2, "owner")["data"]["task_id"]
    for n in (1, 2):
        assert W.record_job(conn, tid, "w1", "2026-12-01T10:00:00Z", "2026-12-01T10:10:00Z", "failed", 1, 1, 1, 0, 0, actor=None,
                            model="m", effort_level="high", attempt=n)["ok"]
    conn.close()
    d = C.Dispatcher.__new__(C.Dispatcher)
    d.db = str(db)
    task = type("T", (), {"id": tid, "store": "database"})()
    assert d._recorded_jobs(task) == 2
    assert d._recorded_jobs(type("T", (), {"id": tid, "store": "github"})()) == 0
    d.db = None
    assert d._recorded_jobs(task) == 0
