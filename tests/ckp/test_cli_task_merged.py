"""PC-212: `ckp task merged` records the merge of an unmerged task under each task store (a temporary database, fake hosting calls): the
move unmerged to merged through the gate with the merge commit in the event's detail, the label swap on GitHub, the refusals, the dry
run, the actor rules of `ckp task cancel`, `ckp task close` after it, and the parity and UI-action rules."""
import argparse
import json
import pathlib
import sys

import pytest

from ckp import cli
from ckp.core import tasks as T, tasks_db as D, tasks_model as M, workflow as W
from ckp.settings import files
from ckp.store import layout, taskdb
from tests.ckp.core.test_core_tasks import PROJECT, Run, node
from tests.ckp.test_cli_task import run_cli

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tools"))
import ckp_parity as P  # noqa: E402
import ui_actions as U  # noqa: E402

BASE = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
OWNER = ["--by", "owner"]
IA = ["--by", "interactive", "--ref", "F-1559"]
SHA = "0123abcd" * 5
PATH = {"embryo": (), "released": (("released", "owner"),), "wip": (("released", "owner"), ("wip", None)),
        "unmerged": (("released", "owner"), ("wip", None), ("unmerged", None)),
        "failed": (("released", "owner"), ("wip", None), ("failed", None)),
        "merged": (("released", "owner"), ("wip", None), ("unmerged", None), ("merged", "owner"))}


@pytest.fixture
def db():
    """The project's store is the database at its default place; PC-1 is unmerged, PC-2 to PC-6 are embryo, wip, failed, merged and
    cancelled."""
    files.write(files.path("project", "p"), {"task_store": "database"})
    conn = taskdb.open_db(layout.workflow_db())
    assert W.add_project(conn, "PC", "p", "own/cockpit", "owner")["ok"]
    for s in ("unmerged", "embryo", "wip", "failed", "merged", "cancelled"):
        tid = W.file_task(conn, "PC", s, "text", "feature", 2, "owner")["data"]["task_id"]
        for to, actor in PATH.get(s, (("cancelled", "owner"),)):
            assert W.move(conn, tid, to, actor)["ok"]
    yield conn
    conn.close()


def state(conn, tid):
    return conn.execute("SELECT state FROM task_state WHERE task_id=?", (tid,)).fetchone()[0]


def events(conn):
    return conn.execute("SELECT count(*) FROM event").fetchone()[0]


def merged(argv, run, capsys):
    return run_cli(["task", "merged", *argv, *BASE], run, capsys)


# --- the database store: the move through the gate

def test_dry_run_then_apply_with_the_merge_commit_in_the_detail(db, capsys):
    run, n = Run(), events(db)
    code, out = merged(["PC-1", *IA, "--ref-commit", SHA], run, capsys)
    assert code == 0 and out["data"] == {"id": "PC-1", "before": ["P2", "type:feature", "unmerged"], "after": ["P2", "merged", "type:feature"],
                                         "to": "merged", "ref_commit": SHA, "applied": False}
    assert state(db, "PC-1") == "unmerged" and events(db) == n
    code, out = merged(["PC-1", *IA, "--ref-commit", SHA, "--apply"], run, capsys)
    assert code == 0 and out["data"]["applied"] is True and state(db, "PC-1") == "merged"
    last = W.history(db, "PC-1")["data"][-1]
    assert (last["to_state"], last["actor"]) == ("merged", "interactive")
    assert last["detail"] == f"merged by interactive on instruction F-1559; merge commit {SHA}"
    assert run.calls == []   # under the database store nothing reaches the hosting service


def test_without_a_merge_commit_the_detail_names_the_actor(db, capsys):
    code, out = merged(["PC-1", *OWNER, "--apply"], Run(), capsys)
    assert code == 0 and out["data"]["ref_commit"] is None and W.history(db, "PC-1")["data"][-1]["detail"] == "merged by owner"


def test_close_after_merged_is_a_no_op_beyond_the_state(db, capsys):
    assert merged(["PC-1", *OWNER, "--apply"], Run(), capsys)[0] == 0
    n = events(db)
    code, out = run_cli(["task", "close", "PC-1", *BASE, *OWNER, "--apply"], Run(), capsys)
    assert code == 0 and out["data"]["to"] is None and state(db, "PC-1") == "merged" and events(db) == n


@pytest.mark.parametrize("tid, now", [("PC-2", "embryo"), ("PC-3", "wip"), ("PC-4", "failed"), ("PC-5", "merged"), ("PC-6", "cancelled")])
def test_a_task_that_is_not_unmerged_is_refused(db, capsys, tid, now):
    n = events(db)
    code, out = merged([tid, *OWNER, "--apply"], Run(), capsys)
    assert code == 1 and out["error"] == f"{tid} is {now}; only an unmerged task can be marked merged"
    assert state(db, tid) == now and events(db) == n


@pytest.mark.parametrize("argv, error", [
    (["PC-9"], "no task PC-9"), (["XX-1"], "not a task of PC"), (["PC-1", "--ref-commit", "main"], "not a commit SHA"),
    (["PC-1", "--ref-commit", "abc12"], "not a commit SHA"),
])
def test_other_refusals_write_nothing(db, capsys, argv, error):
    n = events(db)
    code, out = merged([*argv, *OWNER, "--apply"], Run(), capsys)
    assert code == 1 and error in out["error"] and state(db, "PC-1") == "unmerged" and events(db) == n


# --- the actor: the rules of `ckp task cancel`

@pytest.mark.parametrize("store", ["github", "database"])
def test_by_interactive_without_ref_is_refused(db, capsys, store):
    files.write(files.path("project", "p"), {"task_store": store})
    run = Run([node(1, ["unmerged"])])
    code, out = merged(["PC-1", "--by", "interactive", "--apply"], run, capsys)
    assert code == 1 and "--ref" in out["error"] and state(db, "PC-1") == "unmerged" and run.calls == []


@pytest.mark.parametrize("by", [None, "worker"])
def test_by_is_required_and_a_worker_is_refused_by_the_command(by):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["task", "merged", "PC-1", *BASE, *(["--by", by] if by else [])])


@pytest.mark.parametrize("store", ["github", "database"])
def test_a_worker_as_actor_is_refused_before_any_write(db, capsys, store):
    files.write(files.path("project", "p"), {"task_store": store})
    run = Run([node(1, ["unmerged"])])
    a = argparse.Namespace(project="p", repo="own/cockpit", short="PC", db=None, id="PC-1", ref_commit=None, by="worker", ref=None, apply=True)
    code = cli.cmd_task_merged(a, run=run)
    assert code == 1 and "--by owner or --by interactive" in json.loads(capsys.readouterr().out)["error"]
    assert state(db, "PC-1") == "unmerged" and run.calls == []


@pytest.mark.parametrize("actor", ["worker", None])
def test_the_gate_refuses_a_worker_and_the_dispatcher_even_as_a_dry_run(db, actor):
    r = D.mark_merged(D.Store(db, actor), PROJECT, "PC-1")
    assert not r["ok"] and "may not move a task from unmerged to merged" in r["error"] and state(db, "PC-1") == "unmerged"


# --- the github store: the label swap of the label script

def test_github_dry_run_then_apply_swaps_the_label(capsys):
    run = Run([node(5, ["unmerged", "P1"])])
    code, out = merged(["PC-5", *IA, "--ref-commit", SHA], run, capsys)
    assert code == 0 and out["data"] == {"id": "PC-5", "before": ["P1", "unmerged"], "after": ["P1", "merged"], "to": "merged",
                                         "ref_commit": SHA, "applied": False}
    assert not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)
    code, out = merged(["PC-5", *IA, "--ref-commit", SHA, "--apply"], run, capsys)
    assert code == 0 and out["data"]["applied"] is True
    edits = [c for c in run.calls if c[:3] in (["gh", "issue", "edit"], ["gh", "issue", "close"])]
    assert edits == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "merged", "--remove-label", "unmerged"]]
    after = out["data"]["after"]
    assert M.stage({"state": "OPEN", "labels": after}, set(after)) == "merged"   # the derivation reads the swap as merged


@pytest.mark.parametrize("labels, now", [((), "embryo"), (("wip",), "wip"), (("failed",), "failed"), (("merged",), "merged")])
def test_github_a_task_that_is_not_unmerged_is_refused(capsys, labels, now):
    run = Run([node(5, labels)])
    code, out = merged(["PC-5", *OWNER, "--apply"], run, capsys)
    assert code == 1 and out["error"] == f"PC-5 is {now}; only an unmerged task can be marked merged"
    assert not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)


def test_github_refusals_before_any_call():
    run = Run([node(5, ["unmerged"])])
    assert "not a commit SHA" in T.mark_merged(PROJECT, "PC-5", True, ref_commit="HEAD", run=run)["error"] and run.calls == []
    assert "no task PC-9" in T.mark_merged(PROJECT, "PC-9", True, run=run)["error"]
    assert not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)


def test_github_close_after_merged_closes_the_issue(capsys):
    run = Run([node(5, ["merged"])])
    code, _ = run_cli(["task", "close", "PC-5", *BASE, "--apply"], run, capsys)
    assert code == 0 and ["gh", "issue", "close", "5", "--repo", "own/cockpit", "--reason", "completed"] in run.calls


# --- the help, the parity and the UI-action rules

def test_the_help_says_close_is_a_no_op_beyond_the_state_under_the_database(capsys):
    assert cli.main(["task", "--help"]) == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "merged" in text and "closing is a no-op beyond the state" in text


def test_the_command_is_in_the_parity_map_and_adds_no_ui_action():
    """The new command is part of the parity inventory and has its mapping entry; it adds no UI action (the page offers it later), so
    every UI action still has its test."""
    assert "command:ckp task merged" in P.inventory(P.ROOT) and "command:ckp task merged" in P.load_map(P.ROOT)
    assert P.check(P.ROOT) == []
    assert not [a for a in U.actions() if "merged" in a] and U.gaps() == []
