"""Tests of the id mapping of `ckp usage ingest` (PC-209, ckp/core/usage_ingest.py): the legacy ids of the logs (`<name>-<n>/<attempt>`)
become the database's (`<short>-<n>/<attempt>`) by the project registry; a temporary database and a fake registry."""
import json

import pytest

from ckp import cli
from ckp.core import usage_ingest as U
from ckp.core import workflow as W
from ckp.store import registry, taskdb

NAMES = {"project-cockpit": "PC", "other-project": "OP"}


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'project-cockpit', 'owner/cockpit')")
    for _ in range(3):
        assert W.file_task(conn, "PC", "a title", "a text", "feature", 2, actor="owner", at="2026-12-01T00:00:00Z")["ok"]
    yield conn
    conn.close()


def jl(*recs):
    return "\n".join(json.dumps(r) for r in recs) + "\n"


def ev(time, task, state, **kw):
    return {"time": f"2026-12-01T{time}+00:00", "task": task, "folder": "f", "state": state, **kw}


def use(time, worker="worker1", job=None, tokens=(1, 2, 3, 4)):
    i, o, cc, cr = tokens
    return {"ts": f"2026-12-01T{time}+00:00", "worker": worker, "job": job, "model": "m", "v": 1, "input_tokens": i,
            "output_tokens": o, "cache_creation_input_tokens": cc, "cache_read_input_tokens": cr}


def run(conn, plog, usage=(), apply=False, names=NAMES):
    r = U.ingest(conn, [("plog", jl(*plog))], [("usage", jl(*usage))], [("quota", "")], apply=apply, names=names)
    assert r["ok"], r
    return r["data"]


def task(t, name, worker="worker1", end="unmerged"):
    return [ev(t, name, "launched", worker=worker), ev(t.replace("10:", "11:"), name, end)]


USAGE = [use("09:00:00"), use("10:10:00"), use("12:00:00")]


@pytest.mark.parametrize("log_id,want", [
    ("project-cockpit-50", "PC-50"), ("PC-50", "PC-50"), ("unknown-project-109", "unknown-project-109"), ("project-cockpit", "project-cockpit"),
    ("project-cockpit-x", "project-cockpit-x")])
def test_task_id(log_id, want):
    assert U.task_id(log_id, NAMES) == want


def test_job_id_keeps_the_attempt():
    assert U.job_id("project-cockpit-50/3", NAMES) == "PC-50/3" and U.job_id("PC-50/1", NAMES) == "PC-50/1"
    assert U.job_id("project-cockpit-50", NAMES) == "project-cockpit-50"


def test_a_legacy_id_maps(db):
    plan = run(db, task("10:00:00", "project-cockpit-1"), USAGE, apply=True)
    assert [j["job_id"] for j in plan["jobs_to_add"]] == ["PC-1/1"] and plan["orphans"] == [] and plan["runs_mapped"] == 1
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["job_id"], j["attempt"], j["worker"], j["requests"]) == ("PC-1/1", 1, "worker1", 1)


def test_the_attempts_of_a_legacy_id_are_the_logs(db):
    plog = [ev("08:00:00", "project-cockpit-1", "launched", worker="worker1"), ev("08:30:00", "project-cockpit-1", "refused", reason="429"),
            *task("10:00:00", "project-cockpit-1")]
    run(db, plog, [use("07:00:00"), use("12:00:00")], apply=True)
    assert [j["job_id"] for j in W.jobs(db, "PC-1")["data"]] == ["PC-1/1", "PC-1/2"]


def test_the_database_form_passes_unchanged(db):
    plan = run(db, task("10:00:00", "PC-2"), USAGE, apply=True)
    assert [j["job_id"] for j in plan["jobs_to_add"]] == ["PC-2/1"] and plan["runs_mapped"] == 0
    assert len(W.jobs(db, "PC-2")["data"]) == 1


def test_an_unregistered_prefix_stays_an_orphan_listed_with_its_prefix(db):
    plog = task("10:00:00", "unknown-project-109") + task("10:20:00", "unknown-project-110", worker="worker2") + task("10:40:00", "project-cockpit-1")
    plan = run(db, plog, USAGE, apply=True)
    assert plan["orphans"] == ["unknown-project-109/1", "unknown-project-110/1"] and plan["orphan_prefixes"] == {"unknown-project": 2}
    assert [j["job_id"] for j in plan["jobs_to_add"]] == ["PC-1/1"]
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 1


def test_a_task_missing_from_the_database_stays_an_orphan_under_its_mapped_id(db):
    """A closed task, never imported: its project is registered, so its prefix is not listed as unknown."""
    plan = run(db, task("10:00:00", "project-cockpit-99") + task("10:00:00", "OP-5", worker="worker2"), USAGE, apply=True)
    assert plan["orphans"] == ["PC-99/1", "OP-5/1"] and plan["orphan_prefixes"] == {}
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 0


def test_usage_lines_attributed_by_the_mapped_job_key(db):
    # outside the window and from another slot, yet keyed to the legacy id of the run; a key of another run does not count
    usage = [use("12:00:00", worker="worker3", job="project-cockpit-1/1", tokens=(100, 0, 0, 0)),
             use("10:10:00", job="project-cockpit-2/1", tokens=(7, 0, 0, 0)), use("10:11:00")]
    run(db, task("10:00:00", "project-cockpit-1"), usage, apply=True)
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["requests"], j["input_tokens"]) == (2, 101)


def test_a_task_that_ran_under_both_ids_writes_the_first_run_only(db):
    plog = task("10:00:00", "project-cockpit-1") + task("10:30:00", "PC-1", worker="worker2")
    plan = run(db, plog, USAGE, apply=True)
    assert [j["job_id"] for j in plan["jobs_to_add"]] == ["PC-1/1"]
    assert [(r["job_id"], r["why"]) for r in plan["runs_not_written"]] == [
        ("PC-1/1", "the same job id as an earlier run (the task ran under two ids)")]
    assert [j["worker"] for j in W.jobs(db, "PC-1")["data"]] == ["worker1"]


def test_idempotent(db):
    plog = task("10:00:00", "project-cockpit-1") + task("10:20:00", "project-cockpit-2", worker="worker2") + task("10:40:00", "unknown-project-1")
    usage = USAGE + [use("12:30:00", worker="worker2", job="project-cockpit-2/1")]
    first = run(db, plog, usage, apply=True)
    assert [j["job_id"] for j in first["jobs_to_add"]] == ["PC-1/1", "PC-2/1"]
    before = db.execute("SELECT * FROM job ORDER BY 1").fetchall()
    again = run(db, plog, usage, apply=True)
    assert db.execute("SELECT * FROM job ORDER BY 1").fetchall() == before
    assert again["jobs_to_add"] == [] and again["jobs_present"] == ["PC-1/1", "PC-2/1"] and again["orphans"] == ["unknown-project-1/1"]


def test_the_registry_is_read_when_no_names_are_given(db, tmp_path, capsys):
    """`ckp usage ingest` maps by the registry of the Cockpit's home (CP_HOME, a temporary one in the tests)."""
    registry.save([{"name": "project-cockpit", "repo": "owner/cockpit", "repo_dir": "/x", "short": "PC", "first": 1},
                   {"name": "broken"}])
    assert U.registered() == {"project-cockpit": "PC"}
    root = tmp_path / "q"
    (root / "processing").mkdir(parents=True)
    (root / "processing" / "processing.jsonl").write_text(jl(*task("10:00:00", "project-cockpit-1")))
    (root / "proxy-usage.jsonl").write_text(jl(*USAGE))
    assert cli.main(["usage", "ingest", "--db", str(tmp_path / "w.db"), "--data-root", str(root), "--apply"]) == 0
    assert [j["job_id"] for j in json.loads(capsys.readouterr().out)["data"]["jobs_to_add"]] == ["PC-1/1"]
    assert [j["job_id"] for j in W.jobs(db, "PC-1")["data"]] == ["PC-1/1"]
