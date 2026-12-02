"""PC-198, PC-205: the task functions over the workflow database (ckp/core/tasks_db.py, the baseline ERM: no class, a blocker row only, the
request `model` and `effort_level`) and the store setting (ckp/core/task_store.py)."""
import datetime as dt

import pytest

from ckp.core import task_store, tasks as T, tasks_db as D, workflow as W
from ckp.settings import files
from ckp.store import layout, taskdb
from tests.ckp.core.test_core_tasks import PROJECT, Run, node, with_analysis

OPUS = "claude-opus-5-5"


@pytest.fixture
def conn(tmp_path):
    c = taskdb.open_db(tmp_path / "workflow.db")
    assert W.add_project(c, "PC", "cp", "own/cockpit", "owner")["ok"]
    yield c
    c.close()


def store(conn, actor="interactive", ref="F-1"):
    return D.Store(conn, actor, ref)


def task(conn, title="title 1", type="feature", module="core", analysis=None, state=None, **kw):
    r = W.file_task(conn, "PC", title, kw.pop("description", "text"), type, kw.pop("priority", 2), "owner", module=module, **kw)
    assert r["ok"], r
    tid = r["data"]["task_id"]
    if analysis:
        assert W.record_analysis(conn, tid, "owner", analysis)["ok"]
    for s in state or ():
        r = W.release(conn, tid, "owner") if s == "released" else W.move(conn, tid, s, None if s in ("wip", "unmerged", "failed") else "owner")
        assert r["ok"], r
    return tid


def state_of(conn, tid):
    return conn.execute("SELECT state FROM task_state WHERE task_id=?", (tid,)).fetchone()[0]


# --- list and show, and their parity with the hosting service

def test_list_and_show(conn):
    a = task(conn, analysis="clear")
    b = task(conn, "title 2", type="bug", module=None, state=["released"], model=OPUS)
    assert W.add_dependency(conn, a, b, "owner")["ok"]
    r = D.list_tasks(store(conn), PROJECT)
    assert r["ok"] and [t["id"] for t in r["data"]["tasks"]] == ["PC-1", "PC-2"]
    t2 = r["data"]["tasks"][1]
    assert t2["stage"] == "released" and t2["type"] == "bug" and "class" not in t2 and t2["blockers"] == ["PC-1"]
    assert (t2["model"], t2["effort"], t2["url"]) == (OPUS, None, None)
    assert t2["labels"] == sorted(["type:bug", "P2", f"model:{OPUS}", "released"])
    assert [t["id"] for t in D.list_tasks(store(conn), PROJECT, "released")["data"]["tasks"]] == ["PC-2"]
    assert "unknown state" in D.list_tasks(store(conn), PROJECT, "bogus")["error"]
    s = D.get_task(store(conn), PROJECT, "PC-1")
    assert s["ok"] and s["data"]["text"] == "text" and s["data"]["analysis"] == "clear"
    assert "no task PC-9" in D.get_task(store(conn), PROJECT, "PC-9")["error"]
    assert "not a task of PC" in D.get_task(store(conn), PROJECT, "XX-1")["error"]


def test_show_lists_blockers_and_the_request(conn):
    task(conn)
    task(conn, "two")
    task(conn, "three", model=OPUS, effort_level="max")
    for b in ("PC-2", "PC-1"):
        assert W.add_dependency(conn, b, "PC-3", "owner")["ok"]
    s = D.get_task(store(conn), PROJECT, "PC-3")["data"]
    assert (s["blockers"], s["blocked_by"], s["model"], s["effort"]) == (["PC-1", "PC-2"], ["#1", "#2"], OPUS, "max")
    assert "class" not in s


def test_list_and_show_have_the_fields_of_the_hosting_service(conn):
    """The same tasks in both stores give the same fields and values (url and the raw labels aside: there is no issue)."""
    n1 = with_analysis(1, "clear", ["type:feature", "module:core", f"model:{OPUS}"])
    n2 = node(2, ["type:bug", "wip", "effort:high"])
    n2["blockedBy"] = {"nodes": [{"number": 1}]}
    n2["parent"] = {"number": 1}
    gh = T.list_tasks(PROJECT, run=Run([n1, n2]))["data"]["tasks"]
    task(conn, analysis="clear", model=OPUS)
    b = task(conn, "title 2", type="bug", module=None, state=["released", "wip"], effort_level="high")
    assert W.add_dependency(conn, "PC-1", b, "owner")["ok"] and W.edit_task(conn, b, "owner", parent="PC-1")["ok"]
    db = D.list_tasks(store(conn), PROJECT)["data"]["tasks"]
    strip = lambda ts: [{k: v for k, v in t.items() if k not in ("url", "labels", "request", "ran")} for t in ts]   # noqa: E731  (request and ran: PC-208, database only)
    assert strip(gh) == strip(db)
    assert set(gh[0]) == set(db[0])
    show_gh = T.get_task(PROJECT, "PC-2", run=Run([n1, n2]))["data"]
    show_db = D.get_task(store(conn), PROJECT, "PC-2")["data"]
    assert strip([show_gh]) == strip([show_db])


# --- file

def test_file_an_embryo_with_its_fields(conn):
    blocker = task(conn)
    r = D.file_task(store(conn), PROJECT, " New ", "the brief", ["type:feature", "module:core", "author:interactive"],
                    model=OPUS, effort="max", priority=1, blocked_by=[blocker])
    assert r["ok"] and r["data"] == {"id": "PC-2", "number": 2, "url": None}
    t = W.get_task(conn, "PC-2")["data"]
    assert (t["title"], t["type"], t["module"], t["priority"], t["model"], t["effort_level"], t["state"]) == \
        ("New", "feature", "core", 1, OPUS, "max", "embryo")
    assert t["dependencies"] == [{"task1_id": "PC-1", "task2_id": "PC-2"}]
    assert "filed by interactive on instruction F-1" in W.history(conn, "PC-2")["data"][0]["detail"]
    assert {"name": OPUS, "retired": 0} in W.models(conn)["data"]   # the gate registers a model on first use


@pytest.mark.parametrize("labels, kw, error", [
    (["type:feature", "released"], {}, "not allowed on a new task"),
    (["type:feature", "P1"], {}, "not allowed on a new task"),
    (["type:feature", "model:x"], {}, "with --model and --effort"),
    (["type:feature", "must"], {}, "a task has no class: must"),
    (["type:feature", "nice"], {}, "a task has no class: nice"),
    (["type:feature", "bug"], {}, "no equivalent"),
    (["module:core"], {}, "needs its type"),
    (["type:nonsense"], {}, "unknown task type"),
    (["type:feature"], {"effort": "huge"}, "unknown effort 'huge'"),
    (["type:feature"], {"model": "two words"}, "not a model name"),
    (["type:feature"], {"blocked_by": ["PC-9"]}, "unknown blocker"),
])
def test_file_refusals_write_nothing(conn, labels, kw, error):
    r = D.file_task(store(conn), PROJECT, "t", "b", labels, **kw)
    assert not r["ok"] and error in r["error"]
    assert conn.execute("SELECT count(*) FROM task").fetchone()[0] == 0


def test_file_by_a_worker_is_refused(conn):
    r = D.file_task(store(conn, "worker"), PROJECT, "t", "b", ["type:feature"])
    assert not r["ok"] and "Worker" in r["error"]


# --- comment

def test_comment_records_an_analysis(conn):
    tid = task(conn)
    r = D.comment(store(conn), PROJECT, tid, "<!-- analysis: clear 2026-12-02 -->\nchecked against the ADRs")
    assert r["ok"] and r["data"]["analysis"]["result"] == "clear"
    assert D.get_task(store(conn), PROJECT, tid)["data"]["analysis"] == "clear"
    r = D.comment(store(conn), PROJECT, tid, "a note on the approach")
    assert r["ok"] and r["data"]["analysis"] == {"id": r["data"]["analysis"]["id"], "result": "comment"}
    row = W.get_task(conn, tid)["data"]["analysis"]
    assert row["detail"] == "a note on the approach" and row["actor"] == "interactive" and row["ref"] == "F-1"
    assert D.get_task(store(conn), PROJECT, tid)["data"]["analysis"] == "clear"   # a note is not an authority analysis
    assert not D.comment(store(conn), PROJECT, tid, "  ")["ok"]


# --- release

def test_release_dry_run_then_apply(conn):
    tid = task(conn, analysis="clear", effort_level="low")
    r = D.release_task(store(conn), PROJECT, tid, model=OPUS, effort="none")
    assert r["ok"] and r["data"]["applied"] is False and state_of(conn, tid) == "embryo"
    assert "released" in r["data"]["after"] and f"model:{OPUS}" in r["data"]["after"] and "effort:low" in r["data"]["before"]
    assert "effort:low" not in r["data"]["after"] and r["data"]["request"] == {"model": OPUS, "effort": None}
    r = D.release_task(store(conn), PROJECT, tid, True, model=OPUS, effort="none")
    assert r["ok"] and state_of(conn, tid) == "released"
    t = W.get_task(conn, tid)["data"]
    assert (t["model"], t["effort_level"]) == (OPUS, None)


@pytest.mark.parametrize("analysis, state, kw, error", [
    (None, None, {}, "not recorded"), ("flagged", None, {}, "is flagged"), ("stale", None, {}, "is stale"),
    ("clear", ["released"], {}, "only embryos"), ("clear", None, {"effort": "huge"}, "unknown effort"),
])
def test_release_refusals(conn, analysis, state, kw, error):
    tid = task(conn, analysis=analysis, state=state)
    before = state_of(conn, tid)
    r = D.release_task(store(conn), PROJECT, tid, True, **kw)
    assert not r["ok"] and error in r["error"] and state_of(conn, tid) == before


def test_release_by_a_worker_is_refused_even_as_a_dry_run(conn):
    tid = task(conn, analysis="clear")
    r = D.release_task(store(conn, "worker"), PROJECT, tid)
    assert not r["ok"] and "may not move" in r["error"]


# --- set, priority, cancel, close

def test_set_the_request_through_the_gate(conn):
    tid = task(conn, model="opus_4")
    r = D.set_levels(store(conn), PROJECT, tid, "none", "high")
    assert r["ok"] and not r["data"]["applied"] and W.get_task(conn, tid)["data"]["model"] == "opus_4"
    r = D.set_levels(store(conn), PROJECT, tid, "none", "high", True)
    assert r["ok"] and r["data"]["after"] == {"model": None, "effort": "high"}
    t = W.get_task(conn, tid)["data"]
    assert (t["model"], t["effort_level"]) == (None, "high")
    task(conn, "t2", state=["released", "wip"])
    assert "PC-2 is wip" in D.set_levels(store(conn), PROJECT, "PC-2", OPUS, None, True)["error"]
    assert "unknown effort" in D.set_levels(store(conn), PROJECT, tid, None, "huge", True)["error"]
    assert "not a task of PC" in D.set_levels(store(conn), PROJECT, "XX-2", OPUS)["error"]


NOW = dt.datetime(2026, 12, 2, 10, 0, tzinfo=dt.timezone.utc)


def test_priority_dry_run_apply_and_the_action_log(conn):
    tid = task(conn, state=["released"])
    lines = []
    log = lambda p, rec: lines.append(rec)   # noqa: E731
    r = D.set_priority(store(conn, "owner", None), PROJECT, tid, "P1", by="owner", log_action=log, now=NOW)
    assert r["ok"] and r["data"] == {"id": tid, "before": ["P2", "module:core", "released", "type:feature"],
                                     "after": ["P1", "module:core", "released", "type:feature"], "priority": "P1", "applied": False}
    assert W.get_task(conn, tid)["data"]["priority"] == 2 and lines == []
    r = D.set_priority(store(conn), PROJECT, tid, "P3", True, by="interactive", ref="F-1500", log_action=log, now=NOW)
    assert r["ok"] and W.get_task(conn, tid)["data"]["priority"] == 3
    assert [(x["task"], x["by"], x["ref"], x["action"]) for x in lines] == [(tid, "interactive, on instruction", "F-1500", "task.priority")]


@pytest.mark.parametrize("state, p, by, ref, error", [
    (["released", "wip", "unmerged"], "P1", "owner", None, "PC-1 is unmerged"),
    (None, "P5", "owner", None, "bad priority"),
    (None, "P1", "worker", None, "not by 'worker'"),
    (None, "P1", "interactive", None, "needs --ref"),
])
def test_priority_refusals_change_nothing(conn, state, p, by, ref, error):
    tid = task(conn, state=state)
    lines = []
    r = D.set_priority(store(conn, by, ref), PROJECT, tid, p, True, by=by, ref=ref, log_action=lambda *x: lines.append(x), now=NOW)
    assert not r["ok"] and error in r["error"] and W.get_task(conn, tid)["data"]["priority"] == 2 and lines == []


@pytest.mark.parametrize("state", [None, ["released"], ["released", "wip"]])
def test_priority_up_to_wip(conn, state):
    tid = task(conn, state=state)
    r = D.set_priority(store(conn, "owner", None), PROJECT, tid, "P1", True, by="owner", log_action=lambda *x: None, now=NOW)
    assert r["ok"] and W.get_task(conn, tid)["data"]["priority"] == 1


def test_cancel_dry_run_then_apply_and_wrong_stage(conn):
    tid = task(conn, state=["released"])
    r = D.cancel_task(store(conn), PROJECT, tid)
    assert r["ok"] and r["data"]["to"] == "cancelled" and not r["data"]["applied"] and state_of(conn, tid) == "released"
    assert D.cancel_task(store(conn), PROJECT, tid, True)["ok"] and state_of(conn, tid) == "cancelled"
    assert "cancelled by interactive on instruction F-1" in W.history(conn, tid)["data"][-1]["detail"]
    r = D.cancel_task(store(conn), PROJECT, tid, True)
    assert not r["ok"] and "is cancelled" in r["error"]


def test_close_a_question_and_a_merged_task(conn):
    q = task(conn, "a question", type="question")
    r = D.close_task(store(conn), PROJECT, q, True)
    assert r["ok"] and r["data"]["closed_as"] == "completed" and state_of(conn, q) == "cancelled"
    m = task(conn, "done", state=["released", "wip", "unmerged", "merged"])
    r = D.close_task(store(conn), PROJECT, m, True)
    assert r["ok"] and r["data"]["to"] is None and state_of(conn, m) == "merged"
    e = task(conn, "open")
    r = D.close_task(store(conn), PROJECT, e, True)
    assert not r["ok"] and "only a task that is merged" in r["error"] and state_of(conn, e) == "embryo"


def test_no_labels_function(conn):
    assert not hasattr(D, "level_labels")


# --- the model lookup

def test_models_list_and_set(conn):
    assert D.models(conn)["data"] == {"models": []}
    r = D.set_model(conn, OPUS, by="owner")
    assert r["ok"] and r["data"] == {"name": OPUS, "before": None, "after": {"name": OPUS, "retired": 0}, "applied": False}
    assert D.models(conn)["data"]["models"] == []
    assert D.set_model(conn, OPUS, apply=True, by="owner")["ok"]
    r = D.set_model(conn, OPUS, 1, True, by="interactive", ref="F-9")
    assert r["ok"] and r["data"]["before"] == {"name": OPUS, "retired": 0} and r["data"]["after"] == {"name": OPUS, "retired": 1}
    assert D.models(conn)["data"]["models"] == [{"name": OPUS, "retired": 1}]
    r = D.set_model(conn, OPUS, None, True, by="owner")   # no --retired: the flag stays
    assert r["data"]["after"] == {"name": OPUS, "retired": 1}


@pytest.mark.parametrize("name, retired, by, ref, error", [
    (OPUS, None, "interactive", None, "--ref"), (OPUS, None, "worker", None, "--by"), (OPUS, None, None, None, "--by"),
    ("two words", None, "owner", None, "not a model name"), ("none", None, "owner", None, "needs its name"),
    (OPUS, 2, "owner", None, "0 or 1"),
])
def test_models_set_refusals_write_nothing(conn, name, retired, by, ref, error):
    r = D.set_model(conn, name, retired, True, by=by, ref=ref)
    assert not r["ok"] and error in r["error"] and W.models(conn)["data"] == []


def test_the_gates_set_model(conn):
    assert W.set_model(conn, OPUS, "owner")["data"] == {"before": None, "after": {"name": OPUS, "retired": 0}}
    assert W.set_model(conn, OPUS, "owner", 1)["data"]["after"]["retired"] == 1
    assert "Worker" in W.set_model(conn, OPUS, "worker", 0)["error"]
    assert "may not" in W.set_model(conn, OPUS, None, 0)["error"]
    assert "0 or 1" in W.set_model(conn, OPUS, "owner", 3)["error"]
    assert "model name" in W.set_model(conn, " x", "owner")["error"]


# --- the store setting (PC-197)

def test_the_setting_and_its_fallback(tmp_path):
    proj = {"name": "p", "repo": "own/cockpit", "short": "PC"}
    assert task_store.setting(proj) == "github"                      # the default
    assert task_store.effective(proj) == "github" and task_store.for_command(proj)["data"]["store"] == "github"
    files.write(files.path("project", "p"), {"task_store": "database"})
    assert task_store.setting(proj) == "database"                    # read at each use
    assert task_store.effective(proj) == "github"                    # no database file: the fallback
    r = task_store.for_command(proj)
    assert not r["ok"] and "no database at" in r["error"] and str(layout.workflow_db()) in r["error"]
    taskdb.open_db(layout.workflow_db()).close()
    assert task_store.effective(proj) == "database" and task_store.for_command(proj)["data"]["store"] == "database"
    assert task_store.effective({"repo": "own/x"}) == "github"       # no usable name: github


def test_actor_problem():
    assert task_store.actor_problem("owner", None) is None
    assert task_store.actor_problem("interactive", "F-12") is None
    assert "--ref" in task_store.actor_problem("interactive", None)
    assert "--ref" in task_store.actor_problem("interactive", "12")
    assert "--by" in task_store.actor_problem(None, None)
    assert "--by" in task_store.actor_problem("worker", None)


def test_a_new_task_never_takes_a_number_below_the_first_setting(conn, monkeypatch):
    """The closed legacy tasks are not imported but keep their numbers: the `first` setting is the floor of new numbers (cut-over, 2026-12-03)."""
    monkeypatch.setattr(D, "_first", lambda project: 210)
    r = D.file_task(store(conn), PROJECT, "after the legacy ones", "text", ["type:feature"])
    assert r["ok"] and r["data"]["number"] == 210
    r2 = D.file_task(store(conn), PROJECT, "and the next", "text", ["type:feature"])
    assert r2["ok"] and r2["data"]["number"] == 211
    monkeypatch.setattr(D, "_first", lambda project: 1)
    assert D.file_task(store(conn), PROJECT, "a floor below the highest changes nothing", "text", ["type:feature"])["data"]["number"] == 212
