"""PC-182: `ckp task import`, the legacy tasks into the workflow database through the gate (a temporary database, a fake legacy
source: the hosting-service payload of tests/ckp/core/test_legacy_tasks.py through the injected `run`; no network)."""
import datetime as dt
import json
import sqlite3

import pytest

from ckp import cli
from ckp.core import legacy_import as LI
from ckp.core import workflow as W
from ckp.store import taskdb
from tests.ckp.core.test_legacy_tasks import NODES, T1, T2, T3, Run, ev, node

PROJECT = {"name": "cp", "repo": "own/cockpit", "short": "PC"}
NOW = "2026-12-02T12:00:00Z"
DEFAULTS = {"type": "feature", "class": "must", "priority": 2}


def young(number, labels=(), days=3, **kw):
    n = node(number, labels, **kw)
    n["createdAt"] = (dt.datetime(2026, 12, 2, 12, tzinfo=dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return n


ALL = NODES + [young(13, ["type:bug", "must", "P1"], events=[ev("P1", T1)]), young(14, ["type:decision"], days=20), node(15, ["type:doc", "must", "P3"])]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "workflow.db"
    taskdb.open_db(path).close()
    return path


def conn_of(path):
    return taskdb.open_db(path)


def dump(path):
    with sqlite3.connect(path) as c:
        return {t: c.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in ("project", "task", "event", "task_dependency")}


def imp(path, nodes=ALL, apply=False, defaults=DEFAULTS, now=NOW, **kw):
    return LI.run_import(PROJECT, path, apply=apply, defaults=defaults, now=now, run=Run(nodes), **kw)


def history(path, task_id):
    c = conn_of(path)
    try:
        return W.history(c, task_id)["data"]
    finally:
        c.close()


def task(path, task_id, now=NOW):
    c = conn_of(path)
    try:
        return W.get_task(c, task_id, now)["data"]
    finally:
        c.close()


# --- the plan

def test_dry_run_changes_nothing_and_shows_the_plan(db, tmp_path):
    before, files = db.read_bytes(), sorted(p.name for p in tmp_path.iterdir())
    r = imp(db, defaults={})
    assert r["ok"] and r["data"]["applied"] is False
    assert db.read_bytes() == before and sorted(p.name for p in tmp_path.iterdir()) == files
    c = r["data"]["counts"]
    assert c["tasks"] == 15 and c["blocked_by"] == 2 and c["parents"] == 1 and c["to_write"] == 15
    assert c["by_state"] == {"embryo": 8, "released": 1, "wip": 1, "unmerged": 1, "failed": 1, "merged": 2, "cancelled": 1}
    assert r["data"]["project"] == "PC" and r["data"]["add_project"] is True
    assert "not analysed" in r["data"]["analysis"]
    assert r["data"]["defaults_needed"] == ["type", "class", "priority"]


def test_dry_run_on_a_missing_database_creates_nothing(tmp_path):
    r = imp(tmp_path / "none.db")
    assert r["ok"] and r["data"]["counts"]["to_write"] == 15 and list(tmp_path.iterdir()) == []


def test_every_guessed_mapping_is_one_line(db):
    nodes = [node(2, ["released"], [ev("released", T1, actor="mallory")]), node(3, ["type:decision"]), node(4, ["type:doc"]),
             node(5, ["type:epic"]), node(6, parent=99, blockers=(98,)), node(7, ["released", "merged"], [ev("released", T1), ev("merged", T3)]),
             node(8, ["released", "wip"], [ev("released", T1), ev("released", T2), ev("wip", T3)])]
    g = imp(db, nodes)["data"]["guesses"]
    expected = ["PC-2: label event 'released' at 2026-11-21T10:00:00Z ignored: it does not lead to the derived stage embryo",
                "PC-3: label type:decision -> type question", "PC-4: label type:doc -> type documentation",
                "PC-5: label type:epic has no task type; treated as lacking a type",
                "PC-6: parent #99 is not a task of PC; the link is dropped", "PC-6: blocked_by #98 is not a task of PC; the link is dropped",
                "PC-7: released -> wip reconstructed at 2026-11-23T10:00:00Z (no legacy event holds it)",
                "PC-7: wip -> unmerged reconstructed at 2026-11-23T10:00:00Z (no legacy event holds it)",
                "PC-8: label event 'released' at 2026-11-22T10:00:00Z ignored: the task is in released already"]
    for line in expected:
        assert line in g
    assert any(line.startswith("actor of the imported moves: interactive") for line in g)
    assert len(g) == len(expected) + 1
    lacking = {x["task_id"]: x["lacks"] for x in imp(db, nodes)["data"]["lacking"]}
    assert lacking["PC-5"] == ["type", "class", "priority"] and lacking["PC-3"] == ["class", "priority"]


def test_a_task_lacking_type_class_or_priority_blocks_apply_until_the_defaults_are_named(db, tmp_path):
    before = dump(db)
    r = imp(db, apply=True, defaults={"type": "feature"})
    assert not r["ok"] and "--default-class --default-priority" in r["error"]
    assert dump(db) == before and not [p for p in tmp_path.iterdir() if ".backup-" in p.name]
    r = imp(db, apply=True, defaults={"type": "nope", "class": "must", "priority": 2})
    assert not r["ok"] and "not a valid default" in r["error"] and dump(db) == before
    r = imp(db, apply=True)
    assert r["ok"], r["error"]
    t1, t13 = task(db, "PC-1"), task(db, "PC-13")
    assert (t1["type"], t1["class"], t1["priority"]) == ("feature", "must", 2)       # the defaults
    assert (t13["type"], t13["class"], t13["priority"]) == ("bug", "must", 1)        # its own
    assert task(db, "PC-8")["type"] == "question" and task(db, "PC-15")["type"] == "documentation"


# --- apply

def test_old_and_young_embryos_and_questions_get_the_right_creation(db):
    r = imp(db, apply=True)
    assert r["ok"], r["error"]
    shifted = {x["task_id"] for x in r["data"]["embryos_shifted"]}
    assert shifted == {"PC-1", "PC-9", "PC-10", "PC-11", "PC-15"}                  # not the young PC-13, not the questions PC-8, PC-14
    first = history(db, "PC-1")[0]
    assert first["at"] == "2026-11-24T12:00:00Z" and "real creation 2026-11-01T08:00:00Z" in first["detail"]
    assert history(db, "PC-13")[0]["at"] == "2026-11-29T12:00:00Z" and "real creation" not in history(db, "PC-13")[0]["detail"]
    assert history(db, "PC-14")[0]["at"] == "2026-11-12T12:00:00Z"        # a question keeps its real age
    assert history(db, "PC-2")[0]["at"] == "2026-11-02T08:00:00Z"         # not an embryo: its real time


def test_release_aged_after_the_import_two_days_later_never_a_question(db):
    assert imp(db, apply=True)["ok"]
    c = conn_of(db)
    try:
        assert W.release_aged(c, "2026-12-03T12:00:00Z")["data"]["released"] == []
        got = W.release_aged(c, "2026-12-04T12:00:01Z")["data"]["released"]
        assert got == ["PC-1", "PC-10", "PC-11", "PC-15", "PC-9"]
        assert W.release_aged(c, "2027-03-01T00:00:00Z")["data"]["released"] == ["PC-13"]   # the young one, in its own time
        assert {t["task_id"] for t in W.list_tasks(c, "PC", state="embryo")["data"]} == {"PC-8", "PC-14"}
    finally:
        c.close()


def test_history_records_and_reconstructions(db):
    assert imp(db, apply=True)["ok"]
    h = [(e["from_state"], e["to_state"], e["actor"], e["at"], "reconstructed" in e["detail"]) for e in history(db, "PC-5")]
    assert h == [(None, None, None, "2026-11-05T08:00:00Z", False),
                 ("embryo", "released", "interactive", T1, False),
                 ("released", "wip", None, T3, True),
                 ("wip", "unmerged", None, T3, True),
                 ("unmerged", "merged", "interactive", T3, False)]
    h = [(e["to_state"], "reconstructed" in e["detail"]) for e in history(db, "PC-12")]
    assert h == [(None, False), ("released", True), ("wip", True), ("unmerged", True), ("merged", True)]
    h = [(e["to_state"], e["at"], "reconstructed" in e["detail"]) for e in history(db, "PC-7")]
    assert h == [(None, "2026-11-07T08:00:00Z", False), ("released", T1, False), ("wip", T2, True), ("failed", T2, False)]
    assert [e["to_state"] for e in history(db, "PC-6")] == [None, "cancelled"]


def test_numbers_fields_dependencies_and_parents(db):
    r = imp(db, apply=True)
    assert r["ok"] and r["data"]["differences"] == [] and r["data"]["refused"] == []
    t2 = task(db, "PC-2")
    assert (t2["module"], t2["state"], t2["title"]) == ("taskqueue", "released", "[PC-2] title 2")
    assert task(db, "PC-11")["deadline"] == "2026-12-24" and task(db, "PC-9")["parent_id"] == "PC-2"
    deps = task(db, "PC-10")["dependencies"]
    assert {(d["task1_id"], d["task2_id"], d["type"]) for d in deps} == {("PC-2", "PC-10", "blocks"), ("PC-3", "PC-10", "blocks")}
    assert task(db, "PC-10")["blocked"] is True
    c = conn_of(db)
    try:
        assert W.file_task(c, "PC", "new", "", "bug", "must", 2, "owner")["data"]["task_id"] == "PC-16"   # highest plus one
        assert c.execute("SELECT * FROM project").fetchall() == [("PC", "cp", "own/cockpit")]
        assert c.execute("SELECT count(*) FROM analysis").fetchone()[0] == 0      # the old markers are not imported
    finally:
        c.close()


def test_a_second_run_changes_nothing(db):
    assert imp(db, apply=True)["ok"]
    before = dump(db)
    r = imp(db, apply=True)
    assert r["ok"] and r["data"]["counts"]["to_write"] == 0 and len(r["data"]["present"]) == 15 and r["data"]["clashes"] == []
    assert dump(db) == before


def test_a_different_task_with_the_same_id_aborts_before_writing(db, tmp_path):
    c = conn_of(db)
    c.execute("INSERT INTO project VALUES ('PC', 'cp', 'own/cockpit')")
    assert W.file_task(c, "PC", "other", "", "bug", "must", 2, "owner", number=3)["ok"]
    c.close()
    before = dump(db)
    r = imp(db, apply=True)
    assert not r["ok"] and "PC-3" in r["error"] and r["data"]["clashes"] == ["PC-3"]
    assert dump(db) == before and not [p for p in tmp_path.iterdir() if ".backup-" in p.name]


def test_the_backup_is_dated_next_to_the_database(db, tmp_path):
    before = db.read_bytes()
    r = imp(db, apply=True)
    assert r["ok"]
    backup = tmp_path / "workflow.db.backup-20261202T120000Z"
    assert r["data"]["backup"] == str(backup) and backup.exists()
    with sqlite3.connect(backup) as c:
        assert c.execute("SELECT count(*) FROM task").fetchone()[0] == 0     # the state before the import
    assert db.read_bytes() != before


def test_the_count_comparison_catches_a_missing_task(db, monkeypatch):
    real = W.file_task

    def refuse_4(conn, project_id, *args, number=None, **kw):
        if number == 4:
            return {"ok": False, "error": "refused for the test", "data": None}
        return real(conn, project_id, *args, number=number, **kw)
    monkeypatch.setattr(LI.W, "file_task", refuse_4)
    r = imp(db, apply=True)
    assert not r["ok"] and r["data"]["differences"] == ["unmerged: legacy 1, database 0"]
    assert r["data"]["refused"] == ["PC-4: refused for the test"] and "counts per state differ" in r["error"]


def test_a_failing_legacy_read_is_a_clear_error(db):
    def boom(args):
        raise RuntimeError("no network")
    r = LI.run_import(PROJECT, db, run=boom)
    assert not r["ok"] and "no network" in r["error"]


# --- the command

def cli_run(argv, nodes, capsys):
    a = cli.build_parser().parse_args(["task", "import", "--project", "p", "--repo", "own/cockpit", "--short", "PC", *argv])
    code = a.func(a, run=Run(nodes), now=NOW)
    return code, json.loads(capsys.readouterr().out)


def test_command_plan_then_apply(db, capsys):
    code, out = cli_run(["--db", str(db)], ALL, capsys)
    assert code == 0 and out["data"]["applied"] is False
    code, out = cli_run(["--db", str(db), "--apply"], ALL, capsys)
    assert code == 1 and "--default-type" in out["error"]
    code, out = cli_run(["--db", str(db), "--apply", "--by", "owner", "--default-type", "feature", "--default-class", "nice",
                         "--default-priority", "3"], ALL, capsys)
    assert code == 0 and out["data"]["applied"] is True and out["data"]["differences"] == []
    assert task(db, "PC-1")["class"] == "nice" and history(db, "PC-2")[1]["actor"] == "owner"
