"""PC-211: a project's settings are held under its registered name, one key for the writer and every reader (the `ckp task` commands,
the page, the Dispatcher's source and levels, the numbering); a short is resolved to that name; `ckp settings check` reports a project
file named after a short or after no registered project, and its fix-up folds a short-named file into the name's; the task commands
resolve a registered project without --repo. A temporary home (tests/conftest.py sets CP_HOME), fake hosting calls, no network."""
import argparse
import json

import pytest

from ckp import cli, settings
from ckp.core import task_store, tasks_db as core_tasks_db
from ckp.core import workflow as W
from ckp.queue import levels, tasks_db
from ckp.settings import files, service
from ckp.store import layout, registry, taskdb
from tests.ckp.core.test_core_tasks import Run, node
from tests.ckp.test_cli_task import run_cli

PC = {"name": "project-cockpit", "repo": "own/project-cockpit", "repo_dir": "/r/pc", "short": "PC", "first": 1}
JC = {"name": "jcrawler", "repo": "own/jcrawler", "repo_dir": "/r/jc", "short": "JC", "first": 1}


@pytest.fixture
def log(tmp_path):
    registry.save([PC, JC])
    return tmp_path / "actions.jsonl"


def owner(key, value, name, log):
    r = service.set(key, value, "project", name, "owner", action_log=log)
    assert r["ok"], r
    return r


def project_args(key, repo=None, short=None):
    return argparse.Namespace(project=key, repo=repo, short=short)


# --- one key

def test_a_short_reads_and_writes_the_file_of_the_registered_name(log):
    r = owner("task_store", "database", "PC", log)
    assert r["data"]["name"] == "project-cockpit" and r["data"]["file"] == str(files.path("project", "project-cockpit"))
    assert not files.path("project", "PC").exists()
    assert json.loads(log.read_text())["name"] == "project-cockpit"
    for key in ("PC", "project-cockpit"):
        assert service.get("task_store", "project", key)["data"]["value"] == "database"
    assert service.get("task_store", "project", "JC")["data"]["value"] == "github"
    assert service.show("project", "PC")["data"]["name"] == "project-cockpit"
    assert service.get("task_store", "project", "elsewhere")["data"]["name"] == "elsewhere"   # unregistered: taken as given


def test_every_reader_reads_the_setting_under_the_registered_name(log):
    owner("task_store", "database", "project-cockpit", log)
    owner("first", 210, "project-cockpit", log)
    owner("effort_bug", "low", "project-cockpit", log)
    db = layout.workflow_db()
    taskdb.open_db(db).close()
    for key in ("project-cockpit", "PC"):                                           # the `ckp task` commands
        assert task_store.setting(cli._task_project(project_args(key))) == "database"
    from ckp.api import taskstore                                                     # the page
    assert taskstore.setting(dict(PC)) == "database"
    assert tasks_db.task_store("PC", str(db)) == "database"                           # the Dispatcher's source, under its key
    assert tasks_db.task_store("JC", str(db)) == "github"
    chosen = tasks_db.ChosenTasks("the GitHub source", "PC", PC["repo"], None, PC["repo_dir"], str(db))
    assert chosen.source() is chosen.database

    class Task:
        type, project, model, effort_level = "bug", "PC", None, None
    assert levels.resolve(Task()) == (None, "low")                                     # the Dispatcher's levels
    assert core_tasks_db._first({"name": "project-cockpit"}) == 210                   # the numbering of the database store
    assert core_tasks_db._first({"short": "PC"}) == 210


# --- the check and its fix-up

def test_check_reports_a_file_named_after_a_short_or_after_no_registered_project(log):
    files.write(files.path("project", "PC"), {"task_store": "database"})
    files.write(files.path("project", "ghost"), {"first": 3})
    files.write(files.path("project", "jcrawler"), {"first": 253})
    r = settings.check()
    text = "\n".join(r["data"]["problems"])
    assert not r["ok"] and "PC.json: named after the short PC of the project project-cockpit" in text
    assert "ghost.json: named after neither the name nor the short of a registered project" in text
    assert "jcrawler.json" not in text


def test_the_fix_up_folds_a_short_named_file_into_the_name_and_removes_it(log):
    files.write(files.path("project", "PC"), {"task_store": "database", "first": 5})
    files.write(files.path("project", "project-cockpit"), {"first": 210})
    files.write(files.path("project", "ghost"), {"first": 3})
    before = {p: p.read_bytes() for p in files.config_dir().rglob("*.json")}
    assert "not by 'worker'" in service.fix(True, "worker")["error"]
    assert "--ref" in service.fix(True, "interactive")["error"]
    dry = service.fix(False, "owner", action_log=log)
    assert dry["ok"] and dry["data"]["applied"] is False and not log.exists()
    assert before == {p: p.read_bytes() for p in files.config_dir().rglob("*.json")}
    (x,) = dry["data"]["folds"]
    assert (x["project"], x["moved"], x["dropped"]) == ("project-cockpit", {"task_store": "database"}, {"first": 5})
    r = service.fix(True, "interactive", "F-1559", action_log=log)
    assert r["ok"] and r["data"]["applied"] and not files.path("project", "PC").exists() and files.path("project", "ghost").exists()
    assert files.read(files.path("project", "project-cockpit")) == {"first": 210, "task_store": "database"}
    line = json.loads(log.read_text().splitlines()[-1])
    assert (line["action"], line["by"], line["ref"]) == ("settings.fix", "interactive, on instruction", "F-1559")
    assert line["before"] == {"PC.json": {"task_store": "database", "first": 5}, "project-cockpit.json": {"first": 210}}
    assert line["after"] == {"project-cockpit.json": {"first": 210, "task_store": "database"}}
    problems = settings.check()["data"]["problems"]
    assert not any("PC.json" in p for p in problems) and any("ghost.json" in p for p in problems)
    assert service.fix(True, "owner", action_log=log)["data"]["folds"] == []


def test_the_fix_up_changes_nothing_when_the_log_cannot_be_written(log, tmp_path):
    files.write(files.path("project", "JC"), {"first": 253})
    r = service.fix(True, "owner", action_log=tmp_path)   # a folder: the line cannot be appended
    assert not r["ok"] and "nothing changed" in r["error"] and r["data"]["folds"] == []
    assert files.read(files.path("project", "JC")) == {"first": 253} and not files.path("project", "jcrawler").exists()


def test_the_command_line_fix_up_is_a_dry_run_unless_apply(log, capsys):
    files.write(files.path("project", "PC"), {"task_store": "database"})
    argv = ["settings", "check", "--fix", "--by", "owner", "--action-log", str(log)]

    def run(args):
        a = cli.build_parser().parse_args(args)
        return a.func(a), json.loads(capsys.readouterr().out)
    code, out = run(argv)
    assert code == 0 and out["data"]["applied"] is False and files.path("project", "PC").exists()
    code, out = run([*argv, "--apply"])
    assert code == 0 and out["data"]["applied"] is True and not files.path("project", "PC").exists()
    code, out = run(["settings", "check", "--fix"])
    assert code == 1 and "not by None" in out["error"]


# --- the task commands find a registered project

def test_the_task_commands_resolve_a_registered_project_by_name_or_short_without_repo(log, capsys):
    run = Run([node(1), node(2, ["wip"])])
    for key in ("project-cockpit", "PC"):
        code, out = run_cli(["task", "list", "--project", key], run, capsys)
        assert code == 0 and [t["id"] for t in out["data"]["tasks"]] == ["PC-1", "PC-2"]
    assert run.calls and all("r=project-cockpit" in c for c in run.calls)
    code, out = run_cli(["task", "list", "--project", "elsewhere"], Run(), capsys)
    assert code == 1 and "register it or give --repo" in out["error"]
    rec = cli._task_project(project_args("elsewhere", "own/x", "X"))                  # the fallback stays
    assert rec == {"name": "elsewhere", "repo": "own/x", "short": "X"}
    assert cli._task_project(project_args("PC", "own/x", "X"))["repo"] == PC["repo"]   # the registry comes first


def test_a_registered_project_on_the_database_store_needs_no_repo(log, capsys):
    owner("task_store", "database", "project-cockpit", log)
    conn = taskdb.open_db(layout.workflow_db())
    assert W.add_project(conn, "PC", "project-cockpit", PC["repo"], "owner")["ok"]
    assert W.file_task(conn, "PC", "one", "text", "feature", 2, "owner")["ok"]
    conn.close()
    run = Run()
    code, out = run_cli(["task", "list", "--project", "PC"], run, capsys)
    assert code == 0 and [t["id"] for t in out["data"]["tasks"]] == ["PC-1"] and run.calls == []
