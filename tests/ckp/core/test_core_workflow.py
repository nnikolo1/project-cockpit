"""Tests of the gate, ckp/core/workflow.py (PC-165, ADR 0023): every write function's happy path, its refusals, and that a
refusal writes nothing; the numbering; the legal chain; release_aged; dependencies; the reads."""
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
    """Everything the gate writes, to show that a refusal wrote nothing."""
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("task", "event", "analysis", "task_dependency")}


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
    return r["error"]


def state(conn, task_id):
    return W.get_task(conn, task_id)["data"]["state"]


def chain(conn, task_id, *steps):
    for to, actor in steps:
        r = W.move(conn, task_id, to, actor)
        assert r["ok"], r


# --- file_task

def test_file_task_inserts_the_task_and_its_creation_event(db):
    t = file(db, actor="interactive", module="taskqueue", deadline="2026-12-24", title="T", description="D")
    assert t == "PC-1"
    g = W.get_task(db, t)["data"]
    assert (g["title"], g["description"], g["type"], g["class"], g["priority"], g["module"], g["deadline"], g["state"]) == \
        ("T", "D", "feature", "must", 2, "taskqueue", "2026-12-24", "embryo")
    assert g["text_hash"] == W.text_hash("T", "D")
    h = W.history(db, t)["data"]
    assert len(h) == 1 and h[0]["transition_id"] is None and h[0]["at"] == T0 and "interactive" in h[0]["detail"]


def test_file_task_time_defaults_to_now(db):
    t = file(db, at=None)
    assert W.history(db, t)["data"][0]["at"].startswith("20")


def test_numbering_next_given_and_per_project(db):
    assert file(db) == "PC-1"
    assert file(db, number=9) == "PC-9"           # the import keeps an old number
    assert file(db) == "PC-10"                    # the next is the highest plus one, numerically (not "PC-9" < "PC-10" text order)
    assert file(db, number=2) == "PC-2"
    assert file(db) == "PC-11"
    assert file(db, project="XY") == "XY-1"      # projects are independent
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, "owner", number=9, match="exists already")
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, "owner", number=0, match="positive")


@pytest.mark.parametrize("args, match", [
    (dict(project_id="ZZ"), "unknown project"),
    (dict(type="chore"), "unknown task type"),
    (dict(class_="should"), "unknown class"),
    (dict(priority=4), "priority"),
    (dict(priority="1"), "priority"),
    (dict(title="  "), "title"),
    (dict(parent="PC-99"), "unknown task"),
    (dict(deadline="soon"), "deadline"),
    (dict(at="yesterday"), "not a time"),
    (dict(actor="worker"), "worker never writes"),
    (dict(actor=None), "may not"),
    (dict(actor="someone"), "may not"),
])
def test_file_task_refusals(db, args, match):
    file(db)
    full = dict(project_id="PC", title="t", description="d", type="feature", class_="must", priority=2, actor="owner")
    full.update(args)
    refused(db, W.file_task, match=match, **full)


def test_file_task_with_a_parent(db):
    p = file(db)
    c = file(db, parent=p)
    assert W.get_task(db, c)["data"]["parent_id"] == p


# --- move and the legal chain

def test_the_legal_chain_by_the_right_actors(db):
    t = file(db)
    chain(db, t, ("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "interactive"))
    h = W.history(db, t)["data"]
    assert [(e["from_state"], e["to_state"], e["actor"]) for e in h] == [
        (None, None, None), ("embryo", "released", "owner"), ("released", "wip", None), ("wip", "unmerged", None),
        ("unmerged", "merged", "interactive")]
    assert state(db, t) == "merged"


@pytest.mark.parametrize("before, to, actor", [
    ([], "wip", "owner"),                                   # no skipping
    ([], "released", "worker"),
    ([("released", "owner")], "wip", "owner"),              # wip is the Dispatcher's
    ([("released", "owner")], "wip", "interactive"),
    ([("released", "owner")], "wip", "worker"),
    ([("released", "owner"), ("wip", None)], "unmerged", "owner"),
    ([("released", "owner"), ("wip", None)], "unmerged", "worker"),
    ([("released", "owner"), ("wip", None), ("unmerged", None)], "merged", None),   # merging is the owner's or the IA's
    ([("released", "owner"), ("wip", None), ("unmerged", None)], "merged", "worker"),
    ([("cancelled", "owner")], "released", "owner"),        # forward only
])
def test_moves_by_the_wrong_actor_are_refused(db, before, to, actor):
    t = file(db)
    chain(db, t, *before)
    err = refused(db, W.move, t, to, actor)
    assert ("worker never writes" in err.lower()) if actor == "worker" else (f"to {to}" in err)


def test_move_refusals(db):
    t = file(db)
    refused(db, W.move, "PC-99", "released", "owner", match="unknown task")
    refused(db, W.move, t, "done", "owner", match="unknown state")
    refused(db, W.move, t, "released", "owner", at="never", match="not a time")
    assert W.move(db, t, "released", "owner", detail="go", at="2026-12-02T09:00:00Z")["data"] == {"task_id": t, "from": "embryo", "to": "released"}
    assert W.history(db, t)["data"][-1]["detail"] == "go"


def test_failed_and_released_again(db):
    t = file(db)
    chain(db, t, ("released", None), ("wip", None), ("failed", None), ("released", "owner"))
    assert state(db, t) == "released"


# --- edit_task

def test_edit_task_changes_fields_and_the_hash(db):
    p, t = file(db), file(db)
    h0 = W.get_task(db, t)["data"]["text_hash"]
    r = W.edit_task(db, t, "interactive", title="new", type="bug", class_="nice", module="m", priority=1, deadline="2027-01-01", parent=p)
    assert r["ok"], r
    g = W.get_task(db, t)["data"]
    assert (g["title"], g["type"], g["class"], g["module"], g["priority"], g["deadline"], g["parent_id"]) == \
        ("new", "bug", "nice", "m", 1, "2027-01-01", p)
    assert g["text_hash"] == W.text_hash("new", "a text") != h0
    W.edit_task(db, t, "owner", description="other")
    assert W.get_task(db, t)["data"]["text_hash"] == W.text_hash("new", "other")
    assert W.edit_task(db, t, "owner", module=None, parent=None)["ok"]
    assert W.edit_task(db, t, "owner", title="new")["data"]["changed"] == []


def test_text_hash_changes_with_the_text():
    assert W.text_hash("a", "b") != W.text_hash("a", "c") != W.text_hash("b", "b")
    assert W.text_hash("ab", "") != W.text_hash("a", "b")   # the join is unambiguous


@pytest.mark.parametrize("actor, fields, match", [
    ("worker", dict(title="x"), "worker never writes"),
    (None, dict(title="x"), "may not"),
    ("owner", dict(state="merged"), "cannot edit"),
    ("owner", dict(text_hash="x"), "cannot edit"),
    ("owner", {}, "nothing to edit"),
    ("owner", dict(type="chore"), "unknown task type"),
    ("owner", dict(priority=0), "priority"),
    ("owner", dict(class_="x"), "unknown class"),
    ("owner", dict(title=""), "title"),
    ("owner", dict(parent="PC-99"), "unknown task"),
    ("owner", dict(parent="PC-2"), "cycle"),   # PC-2 is the child of PC-1
    ("owner", dict(parent="PC-1"), "cycle"),   # itself
])
def test_edit_task_refusals(db, actor, fields, match):
    file(db)
    file(db, parent="PC-1")
    refused(db, W.edit_task, "PC-1", actor, match=match, **fields)


def test_edit_unknown_task(db):
    refused(db, W.edit_task, "PC-7", "owner", title="x", match="unknown task")


# --- record_analysis

def test_record_analysis_and_the_latest_per_type(db):
    t = file(db)
    assert W.record_analysis(db, t, "brief compliance", "interactive", "clear", at="2026-12-01T11:00:00Z")["ok"]
    assert W.record_analysis(db, t, "brief compliance", "owner", "flagged", ref="#3", detail="why")["ok"]
    assert W.record_analysis(db, t, "research", "owner", "done")["ok"]
    a = W.get_task(db, t)["data"]["analyses"]
    assert set(a) == {"brief compliance", "research"}
    assert (a["brief compliance"]["result"], a["brief compliance"]["ref"], a["brief compliance"]["actor"]) == ("flagged", "#3", "owner")


def test_no_analysis_is_no_guard(db):
    t = file(db)
    chain(db, t, ("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "owner"))


@pytest.mark.parametrize("task, type, actor, result, match", [
    ("PC-9", "research", "owner", "x", "unknown task"),
    ("PC-1", "vibes", "owner", "x", "unknown analysis type"),
    ("PC-1", "research", "worker", "x", "worker never writes"),
    ("PC-1", "research", None, "x", "may not"),
    ("PC-1", "research", "owner", " ", "needs a result"),
])
def test_record_analysis_refusals(db, task, type, actor, result, match):
    file(db)
    refused(db, W.record_analysis, task, type, actor, result, match=match)


# --- dependencies

def test_blocks_and_the_derived_blocked_flag(db):
    a, b = file(db), file(db)
    assert W.add_dependency(db, a, b, "blocks", "owner")["data"]["added"]
    assert W.get_task(db, b)["data"]["blocked"] is True
    assert W.get_task(db, a)["data"]["blocked"] is False
    assert W.get_task(db, b)["data"]["dependencies"] == [{"task1_id": a, "task2_id": b, "type": "blocks"}]
    chain(db, a, ("released", "owner"), ("wip", None), ("failed", None))
    assert W.get_task(db, b)["data"]["blocked"] is True          # failed is not merged
    chain(db, a, ("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "owner"))
    assert W.get_task(db, b)["data"]["blocked"] is False
    assert [t["blocked"] for t in W.list_tasks(db)["data"]] == [False, False]


def test_blocks_refuses_a_duplicate_and_cycles(db):
    a, b, c = file(db), file(db), file(db)
    assert W.add_dependency(db, a, b, "blocks", "owner")["ok"]
    assert W.add_dependency(db, b, c, "blocks", "interactive")["ok"]
    refused(db, W.add_dependency, a, b, "blocks", "owner", match="already")
    refused(db, W.add_dependency, b, a, "blocks", "owner", match="cycle")        # direct
    refused(db, W.add_dependency, c, a, "blocks", "owner", match="cycle")        # longer
    refused(db, W.add_dependency, a, a, "blocks", "owner", match="itself")
    assert W.add_dependency(db, a, c, "blocks", "owner")["ok"]                  # a shortcut is no cycle


def test_related_is_stored_once_in_normal_order(db):
    for _ in range(10):
        file(db)
    x = file(db, project="XY")
    r = W.add_dependency(db, "PC-10", "PC-9", "related", "owner")["data"]      # numeric, not text order
    assert (r["task1_id"], r["task2_id"], r["added"]) == ("PC-9", "PC-10", True)
    r = W.add_dependency(db, "PC-9", "PC-10", "related", "owner")["data"]
    assert r["added"] is False
    assert W.add_dependency(db, x, "PC-2", "related", "owner")["data"]["task1_id"] == "PC-2"   # by project first
    assert db.execute("SELECT COUNT(*) FROM task_dependency").fetchone()[0] == 2
    assert W.get_task(db, "PC-10")["data"]["blocked"] is False                  # related is informational
    assert W.remove_dependency(db, "PC-10", "PC-9", "related", "owner")["ok"]   # found in either order
    assert db.execute("SELECT COUNT(*) FROM task_dependency").fetchone()[0] == 1


def test_related_and_blocks_may_coexist(db):
    a, b = file(db), file(db)
    assert W.add_dependency(db, b, a, "blocks", "owner")["ok"]
    assert W.add_dependency(db, b, a, "related", "owner")["ok"]


@pytest.mark.parametrize("fn", [W.add_dependency, W.remove_dependency])
@pytest.mark.parametrize("t1, t2, type, actor, match", [
    ("PC-1", "PC-9", "blocks", "owner", "unknown task"),
    ("PC-9", "PC-1", "related", "owner", "unknown task"),
    ("PC-1", "PC-2", "needs", "owner", "unknown dependency type"),
    ("PC-1", "PC-2", "blocks", "worker", "worker never writes"),
    ("PC-1", "PC-2", "blocks", None, "may not"),
])
def test_dependency_refusals(db, fn, t1, t2, type, actor, match):
    file(db), file(db)
    refused(db, fn, t1, t2, type, actor, match=match)


def test_remove_dependency(db):
    a, b = file(db), file(db)
    W.add_dependency(db, a, b, "blocks", "owner")
    refused(db, W.remove_dependency, b, a, "blocks", "owner", match="no dependency")
    assert W.remove_dependency(db, a, b, "blocks", "interactive")["ok"]
    assert W.get_task(db, b)["data"]["blocked"] is False


# --- release_aged

def test_release_aged_only_old_non_question_embryos(db):
    old = file(db, at="2026-11-01T00:00:00Z")
    question = file(db, at="2026-11-01T00:00:00Z", type="question")
    young = file(db, at="2026-11-25T00:00:00Z")
    gone = file(db, at="2026-11-01T00:00:00Z")
    chain(db, gone, ("cancelled", "owner"))
    released = file(db, at="2026-11-01T00:00:00Z")
    chain(db, released, ("released", "owner"))
    r = W.release_aged(db, "2026-12-01T00:00:00Z")
    assert r["data"] == {"released": [old]}
    assert [state(db, t) for t in (old, question, young, gone, released)] == ["released", "embryo", "embryo", "cancelled", "released"]
    e = W.history(db, old)["data"][-1]
    assert (e["actor"], e["to_state"], e["at"]) == (None, "released", "2026-12-01T00:00:00Z")
    assert W.release_aged(db, "2026-12-01T00:00:00Z")["data"] == {"released": []}


def test_release_aged_counts_from_the_first_event(db):
    t = file(db, at="2026-11-20T00:00:00Z")
    db.execute("UPDATE task SET title='edited later' WHERE task_id=?", (t,))   # an edit is no event: the age stays
    assert W.release_aged(db, "2026-11-30T00:00:01Z", days=10)["data"]["released"] == [t]
    t2 = file(db, at="2026-11-20T00:00:00Z")
    assert W.release_aged(db, "2026-11-29T23:59:59Z", days=10)["data"]["released"] == []
    assert W.release_aged(db, "2026-11-23T00:00:00Z", days=2)["data"]["released"] == [t2]


def test_release_aged_refusals(db):
    file(db, at="2026-01-01T00:00:00Z")
    refused(db, W.release_aged, "not a time", match="not a time")
    refused(db, W.release_aged, "2026-12-01T00:00:00Z", days=-1, match="days")


# --- reads

def test_get_task_age_and_unknown(db):
    t = file(db, at="2026-11-29T10:00:00Z")
    g = W.get_task(db, t, now="2026-12-01T10:00:00Z")["data"]
    assert g["first_event_at"] == "2026-11-29T10:00:00Z" and g["age_days"] == 2
    refused(db, W.get_task, "PC-9", match="unknown task")


def test_list_tasks_filters(db):
    a, b = file(db), file(db, type="question")
    x = file(db, project="XY")
    chain(db, a, ("released", "owner"))
    ids = lambda **kw: [t["task_id"] for t in W.list_tasks(db, **kw)["data"]]   # noqa: E731
    assert ids() == [a, b, x]
    assert ids(project_id="XY") == [x]
    assert ids(state="released") == [a]
    assert ids(type="question") == [b]
    assert ids(project_id="PC", state="embryo", type="feature") == []
    refused(db, W.list_tasks, project_id="ZZ", match="unknown project")
    refused(db, W.list_tasks, state="done", match="unknown state")
    refused(db, W.list_tasks, type="chore", match="unknown task type")


def test_history_unknown_task(db):
    refused(db, W.history, "PC-1", match="unknown task")


def test_a_database_error_is_a_result_not_a_traceback(db, monkeypatch):
    t = file(db)
    monkeypatch.setattr(W, "_move", lambda *a: db.execute("INSERT INTO event (at, task_id, transition_id, detail) VALUES ('x', ?, 999, '')", (t,)))
    r = W.move(db, t, "released", "owner")
    assert r["ok"] is False and "database" in r["error"]
    assert len(W.history(db, t)["data"]) == 1 and not db.in_transaction


# --- add_project and the creation detail (PC-182, the import)

def test_add_project_same_row_is_no_change_a_different_one_is_refused(db):
    r = W.add_project(db, "AB", "abc", "owner/abc", "interactive")
    assert r["ok"] and r["data"]["added"] is True
    assert W.add_project(db, "AB", "abc", "owner/abc", "owner")["data"]["added"] is False
    refused(db, W.add_project, "AB", "abd", "owner/abc", "owner", match="exists already")
    refused(db, W.add_project, "CD", "cd", "owner/cd", None, match="may not")
    refused(db, W.add_project, "CD", "", "owner/cd", "owner", match="needs its name")


def test_file_task_takes_the_detail_of_its_creation(db):
    t = file(db, detail="imported from owner/cockpit#4 (legacy created 2026-11-04T08:00:00Z)")
    assert W.history(db, t)["data"][0]["detail"].startswith("imported from")
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, "owner", detail=3, match="detail must be text")
