"""PC-198, PC-205: every `ckp task` command against the store the project's setting task_store names (a temporary database, fake hosting
calls): --model and --effort, no class, blockers only, and the priority through the gate."""
import json

import pytest

from ckp import cli
from ckp.core import workflow as W
from ckp.settings import files
from ckp.store import layout, taskdb
from tests.ckp.core.test_core_tasks import Run, node, with_analysis
from tests.ckp.test_cli_task import run_cli

BASE = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
OWNER = ["--by", "owner"]
IA = ["--by", "interactive", "--ref", "F-7"]
OPUS = "claude-opus-5-5"


@pytest.fixture
def db():
    """The project's store is the database, at its default place (<home>/workflow.db), with two tasks: PC-1 a clear embryo, PC-2 merged."""
    files.write(files.path("project", "p"), {"task_store": "database"})
    conn = taskdb.open_db(layout.workflow_db())
    assert W.add_project(conn, "PC", "p", "own/cockpit", "owner")["ok"]
    for title in ("one", "two"):
        assert W.file_task(conn, "PC", title, "text", "feature", 2, "owner")["ok"]
    W.record_analysis(conn, "PC-1", "owner", "clear")
    for to, actor in (("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "owner")):
        assert W.move(conn, "PC-2", to, actor)["ok"]
    yield conn
    conn.close()


def state(conn, tid):
    return conn.execute("SELECT state FROM task_state WHERE task_id=?", (tid,)).fetchone()[0]


def no_hosting(run):
    assert run.calls == [], run.calls   # under the database store nothing reaches the hosting service


# --- each command under the database store

def test_list_and_show(db, capsys):
    run = Run()
    code, out = run_cli(["task", "list", *BASE], run, capsys)
    assert code == 0 and [t["id"] for t in out["data"]["tasks"]] == ["PC-1", "PC-2"] and "class" not in out["data"]["tasks"][0]
    code, out = run_cli(["task", "list", *BASE, "--state", "merged"], run, capsys)
    assert code == 0 and [t["id"] for t in out["data"]["tasks"]] == ["PC-2"]
    assert W.add_dependency(db, "PC-2", "PC-1", "owner")["ok"] and W.edit_task(db, "PC-1", "owner", model=OPUS, effort_level="max")["ok"]
    code, out = run_cli(["task", "show", "PC-1", *BASE], run, capsys)
    assert code == 0 and out["data"]["text"] == "text" and out["data"]["analysis"] == "clear" and "class" not in out["data"]
    assert (out["data"]["blockers"], out["data"]["model"], out["data"]["effort"]) == (["PC-2"], OPUS, "max")
    code, out = run_cli(["task", "show", "PC-9", *BASE], run, capsys)
    assert code == 1 and "no task PC-9" in out["error"]
    no_hosting(run)


def test_file(db, capsys):
    run = Run()
    code, out = run_cli(["task", "file", *BASE, *IA, "--title", "T", "--body", "B", "--label", "type:bug", "--label", "module:core",
                         "--priority", "3", "--blocked-by", "PC-1", "--model", OPUS, "--effort", "high"], run, capsys)
    assert code == 0 and out["data"]["id"] == "PC-3"
    t = W.get_task(db, "PC-3")["data"]
    assert (t["type"], t["module"], t["priority"], t["model"], t["effort_level"], t["blocked"]) == ("bug", "core", 3, OPUS, "high", True)
    assert t["dependencies"] == [{"task1_id": "PC-1", "task2_id": "PC-3"}]
    code, out = run_cli(["task", "file", *BASE, *OWNER, "--title", "T", "--label", "type:bug", "--label", "released"], run, capsys)
    assert code == 1 and "not allowed" in out["error"]
    code, out = run_cli(["task", "file", *BASE, *OWNER, "--title", "T", "--label", "type:bug", "--label", "nice"], run, capsys)
    assert code == 1 and "no class" in out["error"]
    code, out = run_cli(["task", "file", *BASE, *OWNER, "--title", "T", "--label", "type:bug", "--model", "a b"], run, capsys)
    assert code == 1 and "not a model name" in out["error"]
    assert db.execute("SELECT count(*) FROM task").fetchone()[0] == 3
    no_hosting(run)


def test_comment(db, capsys):
    run = Run()
    code, out = run_cli(["task", "comment", "PC-1", *BASE, *IA, "--text", "<!-- analysis: flagged 2026-12-02 -->"], run, capsys)
    assert code == 0 and out["data"]["analysis"]["result"] == "flagged"
    code, out = run_cli(["task", "comment", "PC-1", *BASE, *IA, "--text", "plain words"], run, capsys)
    assert code == 0 and out["data"]["analysis"]["result"] == "comment"
    no_hosting(run)


def test_release_dry_run_then_apply_and_refusals(db, capsys):
    run = Run()
    code, out = run_cli(["task", "release", "PC-1", *BASE, *OWNER, "--effort", "high", "--model", OPUS], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and state(db, "PC-1") == "embryo"
    code, out = run_cli(["task", "release", "PC-1", *BASE, *OWNER, "--effort", "high", "--model", OPUS, "--apply"], run, capsys)
    assert code == 0 and out["data"]["applied"] is True and state(db, "PC-1") == "released"
    t = W.get_task(db, "PC-1")["data"]
    assert (t["model"], t["effort_level"]) == (OPUS, "high")
    code, out = run_cli(["task", "release", "PC-1", *BASE, *OWNER, "--apply"], run, capsys)
    assert code == 1 and "only embryos" in out["error"]
    W.file_task(db, "PC", "three", "x", "feature", 2, "owner")
    code, out = run_cli(["task", "release", "PC-3", *BASE, *OWNER, "--apply"], run, capsys)
    assert code == 1 and "not recorded" in out["error"] and state(db, "PC-3") == "embryo"
    no_hosting(run)


def test_set(db, capsys):
    run = Run()
    code, out = run_cli(["task", "set", "PC-1", *BASE, *IA, "--model", OPUS], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and W.get_task(db, "PC-1")["data"]["model"] is None
    code, out = run_cli(["task", "set", "PC-1", *BASE, *IA, "--model", OPUS, "--effort", "low", "--apply"], run, capsys)
    t = W.get_task(db, "PC-1")["data"]
    assert code == 0 and (t["model"], t["effort_level"]) == (OPUS, "low")
    code, out = run_cli(["task", "set", "PC-1", *BASE, *IA, "--model", "none", "--apply"], run, capsys)
    assert code == 0 and W.get_task(db, "PC-1")["data"]["model"] is None
    code, out = run_cli(["task", "set", "PC-2", *BASE, *IA, "--model", OPUS, "--apply"], run, capsys)
    assert code == 1 and "merged" in out["error"]
    no_hosting(run)


def test_priority(db, capsys):
    run, lines = Run(), []

    def go(*extra):
        a = cli.build_parser().parse_args(["task", "priority", "PC-1", *extra, *BASE])
        code = a.func(a, run=run, log_action=lambda p, rec: lines.append(rec))
        return code, json.loads(capsys.readouterr().out)
    code, out = go("P1", "--by", "owner")
    assert code == 0 and out["data"]["applied"] is False and W.get_task(db, "PC-1")["data"]["priority"] == 2 and lines == []
    code, out = go("P1", "--by", "interactive", "--ref", "F-1500", "--apply")
    assert code == 0 and out["data"]["after"] == ["P1", "type:feature"] and W.get_task(db, "PC-1")["data"]["priority"] == 1
    assert [(r["task"], r["by"], r["ref"]) for r in lines] == [("PC-1", "interactive, on instruction", "F-1500")]
    code, out = go("P3", "--by", "interactive", "--apply")
    assert code == 1 and "--ref" in out["error"] and W.get_task(db, "PC-1")["data"]["priority"] == 1
    a = cli.build_parser().parse_args(["task", "priority", "PC-2", "P3", "--by", "owner", "--apply", *BASE])
    code = a.func(a, run=run, log_action=lambda p, rec: lines.append(rec))
    assert code == 1 and "PC-2 is merged" in json.loads(capsys.readouterr().out)["error"] and len(lines) == 1
    no_hosting(run)


def test_cancel_and_close(db, capsys):
    run = Run()
    code, out = run_cli(["task", "cancel", "PC-1", *BASE, *OWNER], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and state(db, "PC-1") == "embryo"
    code, out = run_cli(["task", "cancel", "PC-1", *BASE, *OWNER, "--apply"], run, capsys)
    assert code == 0 and state(db, "PC-1") == "cancelled"
    code, out = run_cli(["task", "cancel", "PC-2", *BASE, *OWNER, "--apply"], run, capsys)
    assert code == 1 and "is merged" in out["error"]
    code, out = run_cli(["task", "close", "PC-2", *BASE, *OWNER, "--apply"], run, capsys)
    assert code == 0 and out["data"]["closed_as"] == "completed" and state(db, "PC-2") == "merged"
    code, out = run_cli(["task", "close", "PC-1", *BASE, *OWNER, "--apply"], run, capsys)
    assert code == 1 and "only a task that is merged" in out["error"]
    no_hosting(run)


# --- the actor

@pytest.mark.parametrize("cmd", [
    ["file", "--title", "T", "--label", "type:bug"], ["comment", "PC-1", "--text", "x"], ["release", "PC-1"],
    ["set", "PC-1", "--model", OPUS], ["cancel", "PC-1"], ["close", "PC-2"],
])
def test_a_write_to_the_database_needs_by(db, capsys, cmd):
    code, out = run_cli(["task", *cmd, *BASE], Run(), capsys)
    assert code == 1 and "--by" in out["error"]


@pytest.mark.parametrize("store", ["github", "database"])
@pytest.mark.parametrize("cmd", [["release", "PC-1", "--apply"], ["priority", "PC-1", "P1", "--apply"]])
def test_by_interactive_without_ref_is_refused(db, capsys, store, cmd):
    files.write(files.path("project", "p"), {"task_store": store})
    run = Run([with_analysis(1, "clear")])
    a = cli.build_parser().parse_args(["task", *cmd, *BASE, "--by", "interactive"])
    code = a.func(a, run=run)
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and "--ref" in out["error"] and state(db, "PC-1") == "embryo" and run.calls == []
    assert W.get_task(db, "PC-1")["data"]["priority"] == 2


# --- the github store: unchanged, the default and the fallback rule

def test_github_is_the_default_and_unchanged(capsys):
    run = Run([node(1), node(2, ["wip"])])
    code, out = run_cli(["task", "list", *BASE, "--state", "embryo"], run, capsys)
    assert code == 0 and [t["id"] for t in out["data"]["tasks"]] == ["PC-1"] and run.calls
    code, out = run_cli(["task", "comment", "PC-1", *BASE, "--text", "hi"], run, capsys)
    assert code == 0 and any(c[:3] == ["gh", "issue", "comment"] for c in run.calls)


def test_github_refuses_the_database_only_options(capsys):
    run = Run()
    code, out = run_cli(["task", "file", *BASE, "--title", "T", "--priority", "1"], run, capsys)
    assert code == 1 and "--priority" in out["error"] and run.calls == []


def test_database_without_its_file_is_one_clear_error(capsys):
    files.write(files.path("project", "p"), {"task_store": "database"})
    for cmd in (["list"], ["show", "PC-1"], ["release", "PC-1", *OWNER, "--apply"]):
        run = Run([with_analysis(1, "clear")])
        code, out = run_cli(["task", *cmd, *BASE], run, capsys)
        assert code == 1 and "no database at" in out["error"] and run.calls == []
    assert not layout.workflow_db().exists()   # the command never creates it


def test_db_option_names_the_database(db, tmp_path, capsys):
    code, out = run_cli(["task", "list", *BASE, "--db", str(tmp_path / "elsewhere.db")], Run(), capsys)
    assert code == 1 and "elsewhere.db" in out["error"]
    code, out = run_cli(["task", "list", *BASE, "--db", str(layout.workflow_db())], Run(), capsys)
    assert code == 0 and len(out["data"]["tasks"]) == 2


def test_a_database_newer_than_the_code_is_a_result(db, capsys):
    db.execute("PRAGMA user_version = 999")
    code, out = run_cli(["task", "list", *BASE], Run(), capsys)
    assert code == 1 and "could not be opened" in out["error"] and "newer" in out["error"]
