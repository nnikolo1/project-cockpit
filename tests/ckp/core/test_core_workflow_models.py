"""Tests of the gate's model table, ckp/core/workflow.py (PC-195, migration 0005): record_job registers an unknown model id and
reuses a known one, in its own transaction; the exact model pin of a task (file_task, edit_task, release), its states and actors;
get_task returns the pin; models(); the family derivation; levels_used unchanged; a refusal writes nothing."""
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
    yield conn
    conn.close()


def dump(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("task", "event", "job", "model")}


def ok(r):
    assert r["ok"], r
    return r["data"]


def file(conn, actor="owner", **kw):
    args = dict(title="a title", description="a text", type="feature", class_="must", priority=2, at=T0)
    args.update(kw)
    return ok(W.file_task(conn, "PC", actor=actor, **args))["task_id"]


def refused(conn, fn, *args, match="", **kw):
    before = dump(conn)
    r = fn(conn, *args, **kw)
    assert r["ok"] is False and r["data"] is None, r
    assert match.lower() in r["error"].lower(), r["error"]
    assert dump(conn) == before


def job(conn, task_id="PC-1", actor=None, **kw):
    args = dict(worker="worker1", started_at=S, ended_at=E, outcome="unmerged", requests=3, input_tokens=10, output_tokens=20,
                cache_creation_tokens=30, cache_read_tokens=40, model=OPUS, model_level="strong", effort_level="xhigh")
    args.update(kw)
    return W.record_job(conn, task_id, actor=actor, **args)


def models(conn):
    return ok(W.models(conn))


def to_wip(conn, task_id="PC-1"):
    ok(W.release(conn, task_id, "owner"))
    ok(W.move(conn, task_id, "wip", None))


# --- the family

@pytest.mark.parametrize("model_id, family", [("claude-opus-4-5", "opus"), ("claude-fable-5-2", "fable"), ("claude-haiku-5-5", "haiku"),
                                              ("claude-sonnet", "sonnet"), ("Claude-Sonnet-4", "sonnet"), ("gpt-4o", "unknown"),
                                              ("claude-3-5-sonnet", "unknown"), ("claude-", "unknown"), ("<synthetic>", "unknown")])
def test_the_family_is_the_word_after_claude(model_id, family):
    assert W.model_family(model_id) == family


# --- record_job

def test_record_job_registers_a_new_id_and_reuses_a_known_one(db):
    file(db)
    assert models(db) == []
    ok(job(db))
    assert models(db) == [{"id": OPUS, "level": None, "family": "opus", "retired": 0}]
    db.execute("UPDATE model SET level='strong' WHERE id=?", (OPUS,))   # a refresh's work; the gate keeps it
    ok(job(db))
    ok(job(db, model="gpt-4o"))
    assert models(db) == [{"id": OPUS, "level": "strong", "family": "opus", "retired": 0},
                          {"id": "gpt-4o", "level": None, "family": "unknown", "retired": 0}]
    assert [j["model"] for j in ok(W.jobs(db, "PC-1"))] == [OPUS, OPUS, "gpt-4o"]


def test_an_import_without_a_model_registers_none(db):
    file(db)
    ok(job(db, actor="owner", model=None, model_level=None, effort_level=None, imported=True))
    assert models(db) == []


def test_a_refused_job_registers_nothing(db):
    file(db)
    ok(job(db))
    refused(db, job, model="claude-new-1", attempt=1, match="exists already")       # inside the transaction
    refused(db, job, task_id="PC-9", model="claude-new-1", match="unknown task")
    refused(db, job, model="claude-new-1", model_level="huge", match="unknown model level")
    refused(db, job, model=" claude-new-1", match="model id")
    refused(db, job, model=7, match="model id")
    refused(db, job, model="claude-new-1", actor="worker", match="never writes")
    assert [m["id"] for m in models(db)] == [OPUS]


# --- the pin on a task

def test_file_with_a_pin_registers_it_and_get_task_returns_it(db):
    t = file(db, model="claude-sonnet-5-5", model_level="standard")
    task = ok(W.get_task(db, t))
    assert task["model"] == "claude-sonnet-5-5" and task["model_level"] == "standard"
    assert models(db) == [{"id": "claude-sonnet-5-5", "level": None, "family": "sonnet", "retired": 0}]
    assert "model claude-sonnet-5-5" in ok(W.history(db, t))[0]["detail"]
    assert ok(W.get_task(db, file(db)))["model"] is None


def test_file_refused_writes_no_model(db):
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, "owner", model="", match="model id")
    refused(db, W.file_task, "PC", "", "d", "feature", "must", 2, "owner", model="claude-x-1", match="title")
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, "worker", model="claude-x-1", match="never writes")
    refused(db, W.file_task, "PC", "t", "d", "feature", "must", 2, None, model="claude-x-1", match="may not")
    assert models(db) == []


@pytest.mark.parametrize("actor", ["owner", "interactive"])
def test_edit_sets_reuses_and_clears_the_pin(db, actor):
    t = file(db)
    assert ok(W.edit_task(db, t, actor, model=OPUS))["changed"] == ["model"]
    t2 = file(db)
    ok(W.edit_task(db, t2, actor, model=OPUS))
    assert [m["id"] for m in models(db)] == [OPUS]
    ok(W.release(db, t, actor))
    assert ok(W.edit_task(db, t, actor, model=None))["changed"] == ["model"]   # released: still changeable
    assert ok(W.get_task(db, t))["model"] is None
    assert [m["id"] for m in models(db)] == [OPUS]   # the table keeps the row


@pytest.mark.parametrize("steps", [["wip"], ["wip", "unmerged"], ["wip", "failed"], ["cancelled"]])
def test_the_pin_changes_only_while_embryo_or_released(db, steps):
    file(db)
    if steps[0] == "cancelled":
        ok(W.move(db, "PC-1", "cancelled", "owner"))
    else:
        to_wip(db)
        for s in steps[1:]:
            ok(W.move(db, "PC-1", s, None))
    refused(db, W.edit_task, "PC-1", "owner", model="claude-new-1", match="levels may change only while it is embryo or released")
    assert models(db) == []
    assert ok(W.edit_task(db, "PC-1", "owner", title="another title"))["changed"] == ["title", "text_hash"]


def test_the_pin_is_never_changed_by_the_dispatcher_or_a_worker(db):
    file(db)
    refused(db, W.edit_task, "PC-1", None, model=OPUS, match="may not")
    refused(db, W.edit_task, "PC-1", "worker", model=OPUS, match="never writes")
    refused(db, W.release, "PC-1", None, model=OPUS, match="may not")
    refused(db, W.release, "PC-1", "worker", model=OPUS, match="never writes")


def test_release_with_a_pin(db):
    file(db, model="claude-haiku-5-5")
    data = ok(W.release(db, "PC-1", "interactive", model=OPUS, effort_level="low"))
    assert data["model"] == OPUS and data["effort_level"] == "low"
    t = ok(W.get_task(db, "PC-1"))
    assert (t["state"], t["model"], t["effort_level"]) == ("released", OPUS, "low")
    assert "model " + OPUS in ok(W.history(db, "PC-1"))[-1]["detail"]
    assert [m["id"] for m in models(db)] == ["claude-haiku-5-5", OPUS]
    file(db)
    ok(W.release(db, "PC-2", "owner"))   # None keeps the task's own
    assert ok(W.get_task(db, "PC-2"))["model"] is None


def test_a_refused_release_registers_nothing(db):
    file(db)
    to_wip(db)
    refused(db, W.release, "PC-1", "owner", model="claude-new-1", match="may not move")
    refused(db, W.release, "PC-1", "owner", model=5, match="model id")
    file(db)
    refused(db, W.release, "PC-2", "owner", model="claude-new-1", model_level="huge", match="unknown model level")
    assert models(db) == []


# --- the reads

def test_models_lists_the_table_by_id(db):
    db.execute("INSERT INTO model (id, level, family, retired) VALUES ('claude-sonnet-5-5', 'standard', 'sonnet', 1)")
    db.execute("INSERT INTO model (id, family) VALUES ('claude-haiku-5-5', 'haiku')")
    assert models(db) == [{"id": "claude-haiku-5-5", "level": None, "family": "haiku", "retired": 0},
                          {"id": "claude-sonnet-5-5", "level": "standard", "family": "sonnet", "retired": 1}]


def test_levels_used_is_unchanged_by_the_model(db):
    file(db)
    ok(job(db))
    ok(job(db, model="claude-haiku-5-5"))
    rows = ok(W.levels_used(db))
    assert [(r["model_level"], r["effort_level"], r["jobs"]) for r in rows] == [("strong", "xhigh", 2)]
    assert set(rows[0]) == {"model_level", "effort_level", "jobs", *W.COUNTS}
