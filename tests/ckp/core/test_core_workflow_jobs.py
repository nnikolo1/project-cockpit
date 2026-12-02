"""Tests of the gate's job functions, ckp/core/workflow.py (PC-169): record_job's numbering, actors and refusals (a refusal
writes nothing), jobs, usage and the job fields of get_task."""
import pytest

from ckp.core import workflow as W
from ckp.store import taskdb

S, E = "2026-12-01T10:00:00Z", "2026-12-01T10:30:00Z"


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    for _ in range(2):
        assert W.file_task(conn, "PC", "a title", "a text", "feature", "must", 2, actor="owner", at=S)["ok"]
    yield conn
    conn.close()


def dump(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("task", "event", "analysis", "job")}


def rec(conn, task_id="PC-1", actor=None, **kw):
    args = dict(worker="worker1", started_at=S, ended_at=E, outcome="unmerged", requests=3, input_tokens=10, output_tokens=20,
                cache_creation_tokens=30, cache_read_tokens=40, model="claude-opus-5-5", model_level="strong", effort_level="xhigh")
    args.update(kw)
    return W.record_job(conn, task_id, actor=actor, **args)


def ok(conn, **kw):
    r = rec(conn, **kw)
    assert r["ok"], r
    return r["data"]


def refused(conn, match, **kw):
    before = dump(conn)
    r = rec(conn, **kw)
    assert r["ok"] is False and r["data"] is None, r
    assert match.lower() in r["error"].lower(), r["error"]
    assert dump(conn) == before


# --- numbering

def test_attempts_count_up_per_task(db):
    assert [ok(db)["job_id"] for _ in range(3)] == ["PC-1/1", "PC-1/2", "PC-1/3"]
    assert ok(db, task_id="PC-2") == {"job_id": "PC-2/1", "task_id": "PC-2", "attempt": 1}   # two tasks are independent


def test_a_given_attempt_is_used_and_numbering_counts_on(db):
    assert ok(db, attempt=5)["job_id"] == "PC-1/5"
    assert ok(db)["job_id"] == "PC-1/2"   # earlier jobs plus one
    refused(db, "exists already", attempt=5)
    refused(db, "exists already", attempt=2)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "2"])
def test_a_bad_given_attempt_is_refused(db, bad):
    refused(db, "attempt", attempt=bad)


# --- actors

@pytest.mark.parametrize("actor", [None, "owner", "interactive"])
def test_the_dispatcher_owner_and_interactive_record(db, actor):
    ok(db, actor=actor)


def test_a_worker_is_refused(db):
    refused(db, "worker never writes", actor="worker")
    refused(db, "may not", actor="stranger")


# --- refusals

def test_an_unknown_task_is_refused(db):
    refused(db, "unknown task", task_id="PC-9")


def test_an_unknown_outcome_is_refused(db):
    refused(db, "unknown outcome", outcome="merged")


@pytest.mark.parametrize("name", W.COUNTS)
@pytest.mark.parametrize("bad", [-1, 1.0, None, True])
def test_a_negative_or_non_whole_count_is_refused(db, name, bad):
    refused(db, name, **{name: bad})


@pytest.mark.parametrize("kw, match", [(dict(worker=""), "slot"), (dict(model=3), "model"), (dict(detail=3), "detail"),
                                       (dict(started_at=None), "start and end"), (dict(ended_at="soon"), "not a time"),
                                       (dict(ended_at="2026-12-01T09:00:00Z"), "before it starts")])
def test_bad_fields_are_refused(db, kw, match):
    refused(db, match, **kw)


def test_the_fields_are_stored(db):
    ok(db, model="claude-opus-5-5", detail="the reason", outcome="refused", started_at="2026-12-01T11:00:00+01:00")
    j = W.jobs(db, "PC-1")["data"][0]
    assert j == dict(job_id="PC-1/1", task_id="PC-1", attempt=1, worker="worker1", model="claude-opus-5-5", started_at=S,
                     ended_at=E, outcome="refused", requests=3, input_tokens=10, output_tokens=20, cache_creation_tokens=30,
                     cache_read_tokens=40, detail="the reason", model_level="strong", effort_level="xhigh")


# --- reads

def test_jobs_oldest_first_and_unknown_task(db):
    ok(db, attempt=3)
    ok(db)
    ok(db, task_id="PC-2")
    assert [j["job_id"] for j in W.jobs(db, "PC-1")["data"]] == ["PC-1/2", "PC-1/3"]
    assert W.jobs(db, "PC-2")["data"][0]["job_id"] == "PC-2/1"
    assert W.jobs(db, "PC-9")["ok"] is False


def test_usage_per_attempt_and_total(db):
    ok(db)
    ok(db, requests=1, input_tokens=1, output_tokens=2, cache_creation_tokens=3, cache_read_tokens=4, ended_at="2026-12-01T10:00:10Z")
    ok(db, task_id="PC-2", requests=100)
    u = W.usage(db, "PC-1")["data"]
    assert [a["job_id"] for a in u["attempts"]] == ["PC-1/1", "PC-1/2"]
    assert u["attempts"][1] == dict(job_id="PC-1/2", attempt=2, requests=1, input_tokens=1, output_tokens=2,
                                    cache_creation_tokens=3, cache_read_tokens=4, duration_s=10.0, model="claude-opus-5-5",
                                    model_level="strong", effort_level="xhigh")
    assert u["total"] == dict(requests=4, input_tokens=11, output_tokens=22, cache_creation_tokens=33, cache_read_tokens=44,
                              duration_s=1810.0)
    assert W.usage(db, "PC-9")["ok"] is False


def test_usage_of_a_task_without_jobs_is_zero(db):
    assert W.usage(db, "PC-2")["data"] == {"attempts": [], "total": dict(requests=0, input_tokens=0, output_tokens=0,
                                                                         cache_creation_tokens=0, cache_read_tokens=0, duration_s=0)}


def test_get_task_carries_the_job_count_and_the_usage_total(db):
    assert (W.get_task(db, "PC-1")["data"]["jobs"], W.get_task(db, "PC-1")["data"]["usage"]["requests"]) == (0, 0)
    ok(db)
    ok(db)
    g = W.get_task(db, "PC-1")["data"]
    assert g["jobs"] == 2 and g["usage"] == W.usage(db, "PC-1")["data"]["total"]


def test_no_function_updates_or_deletes_a_job():
    import inspect
    src = inspect.getsource(W).upper()
    assert "UPDATE JOB" not in src and "DELETE FROM JOB" not in src
