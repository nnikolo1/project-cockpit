"""PC-198: the task functions over the workflow database (ckp/core/tasks_db.py) and the store setting (ckp/core/task_store.py)."""
import pytest

from ckp.core import task_store, tasks as T, tasks_db as D, workflow as W
from ckp.settings import files
from ckp.store import layout, taskdb
from tests.ckp.core.test_core_tasks import PROJECT, Run, node, with_analysis


@pytest.fixture
def conn(tmp_path):
    c = taskdb.open_db(tmp_path / "workflow.db")
    assert W.add_project(c, "PC", "cp", "own/cockpit", "owner")["ok"]
    yield c
    c.close()


def store(conn, actor="interactive", ref="F-1"):
    return D.Store(conn, actor, ref)


def task(conn, title="title 1", type="feature", cls="must", module="core", analysis=None, state=None, **kw):
    tid = W.file_task(conn, "PC", title, kw.pop("description", "text"), type, cls, kw.pop("priority", 2), "owner", module=module, **kw)["data"]["task_id"]
    if analysis:
        assert W.record_analysis(conn, tid, "brief compliance", "owner", analysis)["ok"]
    for s in state or ():
        r = W.release(conn, tid, "owner") if s == "released" else W.move(conn, tid, s, None if s in ("wip", "unmerged", "failed") else "owner")
        assert r["ok"], r
    return tid


def state_of(conn, tid):
    return conn.execute("SELECT state FROM task_state WHERE task_id=?", (tid,)).fetchone()[0]


# --- list and show, and their parity with the hosting service

def test_list_and_show(conn):
    a = task(conn, analysis="clear")
    b = task(conn, "title 2", type="bug", cls="nice", module=None, state=["released"], model_level="strong")
    assert W.add_dependency(conn, a, b, "blocks", "owner")["ok"]
    r = D.list_tasks(store(conn), PROJECT)
    assert r["ok"] and [t["id"] for t in r["data"]["tasks"]] == ["PC-1", "PC-2"]
    t2 = r["data"]["tasks"][1]
    assert t2["stage"] == "released" and t2["type"] == "bug" and t2["class"] == "nice" and t2["blockers"] == ["PC-1"]
    assert t2["levels"] == {"model": "strong", "effort": None} and t2["url"] is None
    assert t2["labels"] == sorted(["type:bug", "nice", "P2", "model-level:strong", "released"])
    assert [t["id"] for t in D.list_tasks(store(conn), PROJECT, "released")["data"]["tasks"]] == ["PC-2"]
    assert "unknown state" in D.list_tasks(store(conn), PROJECT, "bogus")["error"]
    s = D.get_task(store(conn), PROJECT, "PC-1")
    assert s["ok"] and s["data"]["text"] == "text" and s["data"]["analysis"] == "clear"
    assert "no task PC-9" in D.get_task(store(conn), PROJECT, "PC-9")["error"]
    assert "not a task of PC" in D.get_task(store(conn), PROJECT, "XX-1")["error"]


def test_list_and_show_have_the_fields_of_the_hosting_service(conn):
    """The same tasks in both stores give the same fields and values (url and the raw labels aside: there is no issue)."""
    n1 = with_analysis(1, "clear", ["type:feature", "must", "module:core", "model-level:strong"])
    n2 = node(2, ["type:bug", "nice", "wip", "effort-level:high"])
    n2["blockedBy"] = {"nodes": [{"number": 1}]}
    n2["parent"] = {"number": 1}
    gh = T.list_tasks(PROJECT, run=Run([n1, n2]))["data"]["tasks"]
    task(conn, analysis="clear", model_level="strong")
    b = task(conn, "title 2", type="bug", cls="nice", module=None, state=["released", "wip"], effort_level="high")
    assert W.add_dependency(conn, "PC-1", b, "blocks", "owner")["ok"] and W.edit_task(conn, b, "owner", parent="PC-1")["ok"]
    db = D.list_tasks(store(conn), PROJECT)["data"]["tasks"]
    strip = lambda ts: [{k: v for k, v in t.items() if k not in ("url", "labels")} for t in ts]   # noqa: E731
    assert strip(gh) == strip(db)
    assert set(gh[0]) == set(db[0])
    show_gh = T.get_task(PROJECT, "PC-2", run=Run([n1, n2]))["data"]
    show_db = D.get_task(store(conn), PROJECT, "PC-2")["data"]
    assert strip([show_gh]) == strip([show_db])


# --- file

def test_file_an_embryo_with_its_fields(conn):
    blocker = task(conn)
    r = D.file_task(store(conn), PROJECT, " New ", "the brief", ["type:feature", "must", "module:core", "author:interactive"],
                    model_level="cheap", effort_level="max", priority=1, blocked_by=[blocker])
    assert r["ok"] and r["data"] == {"id": "PC-2", "number": 2, "url": None}
    t = W.get_task(conn, "PC-2")["data"]
    assert (t["title"], t["type"], t["class"], t["module"], t["priority"], t["model_level"], t["effort_level"], t["state"]) == \
        ("New", "feature", "must", "core", 1, "cheap", "max", "embryo")
    assert t["dependencies"] == [{"task1_id": "PC-1", "task2_id": "PC-2", "type": "blocks"}]
    assert "filed by interactive on instruction F-1" in W.history(conn, "PC-2")["data"][0]["detail"]


@pytest.mark.parametrize("labels, kw, error", [
    (["type:feature", "must", "released"], {}, "not allowed on a new task"),
    (["type:feature", "must", "P1"], {}, "not allowed on a new task"),
    (["type:feature", "must", "model-level:cheap"], {}, "level options"),
    (["type:feature", "must", "bug"], {}, "no equivalent"),
    (["must"], {}, "needs its type"),
    (["type:feature"], {}, "needs its class"),
    (["type:nonsense", "must"], {}, "unknown task type"),
    (["type:feature", "must"], {"model_level": "huge"}, "huge"),
    (["type:feature", "must"], {"blocked_by": ["PC-9"]}, "unknown blocker"),
])
def test_file_refusals_write_nothing(conn, labels, kw, error):
    r = D.file_task(store(conn), PROJECT, "t", "b", labels, **kw)
    assert not r["ok"] and error in r["error"]
    assert conn.execute("SELECT count(*) FROM task").fetchone()[0] == 0


def test_file_by_a_worker_is_refused(conn):
    r = D.file_task(store(conn, "worker"), PROJECT, "t", "b", ["type:feature", "must"])
    assert not r["ok"] and "Worker" in r["error"]


# --- comment

def test_comment_records_an_analysis(conn):
    tid = task(conn)
    r = D.comment(store(conn), PROJECT, tid, "<!-- analysis: clear 2026-12-02 -->\nchecked against the ADRs")
    assert r["ok"] and r["data"]["analysis"]["type"] == "brief compliance" and r["data"]["analysis"]["result"] == "clear"
    assert D.get_task(store(conn), PROJECT, tid)["data"]["analysis"] == "clear"
    r = D.comment(store(conn), PROJECT, tid, "a note on the approach")
    assert r["ok"] and r["data"]["analysis"] == {"id": r["data"]["analysis"]["id"], "type": "research", "result": "comment"}
    row = W.get_task(conn, tid)["data"]["analyses"]["research"]
    assert row["detail"] == "a note on the approach" and row["actor"] == "interactive" and row["ref"] == "F-1"
    assert not D.comment(store(conn), PROJECT, tid, "  ")["ok"]


# --- release

def test_release_dry_run_then_apply(conn):
    tid = task(conn, analysis="clear", effort_level="low")
    r = D.release_task(store(conn), PROJECT, tid, model_level="strong", effort_level="none")
    assert r["ok"] and r["data"]["applied"] is False and state_of(conn, tid) == "embryo"
    assert "released" in r["data"]["after"] and "model-level:strong" in r["data"]["after"] and "effort-level:low" not in r["data"]["after"]
    r = D.release_task(store(conn), PROJECT, tid, True, model_level="strong", effort_level="none")
    assert r["ok"] and state_of(conn, tid) == "released"
    t = W.get_task(conn, tid)["data"]
    assert (t["model_level"], t["effort_level"]) == ("strong", None)


@pytest.mark.parametrize("analysis, state, error", [
    (None, None, "not recorded"), ("flagged", None, "is flagged"), ("stale", None, "is stale"),
    ("clear", ["released"], "only embryos"),
])
def test_release_refusals_as_today(conn, analysis, state, error):
    tid = task(conn, analysis=analysis, state=state)
    before = state_of(conn, tid)
    r = D.release_task(store(conn), PROJECT, tid, True)
    assert not r["ok"] and error in r["error"] and state_of(conn, tid) == before


def test_release_by_a_worker_is_refused_even_as_a_dry_run(conn):
    tid = task(conn, analysis="clear")
    r = D.release_task(store(conn, "worker"), PROJECT, tid)
    assert not r["ok"] and "may not move" in r["error"]


# --- set, cancel, close, labels

def test_set_levels_through_the_gate(conn):
    tid = task(conn, model_level="cheap")
    r = D.set_levels(store(conn), PROJECT, tid, "none", "high", True)
    assert r["ok"] and r["data"]["after"] == {"model": None, "effort": "high"}
    task(conn, "t2", state=["released", "wip"])
    assert "wip" in D.set_levels(store(conn), PROJECT, "PC-2", "strong", None, True)["error"]
    assert "not a task of PC" in D.set_levels(store(conn), PROJECT, "XX-2", "strong")["error"]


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


def test_labels_has_nothing_to_create(conn):
    r = D.level_labels(store(conn), PROJECT, True)
    assert r["ok"] and r["data"]["missing"] == [] and r["data"]["created"] == []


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
