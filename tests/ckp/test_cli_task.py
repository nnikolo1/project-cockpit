import json

from ckp import cli
from ckp.core import tasks as core_tasks
from tests.ckp.core.test_core_tasks import Run, node


def run_cli(argv, run, capsys):
    a = cli.build_parser().parse_args(argv)
    code = a.func(a, run=run)
    return code, json.loads(capsys.readouterr().out)


def test_list(capsys):
    code, out = run_cli(["task", "list", "--project", "p", "--repo", "own/cockpit", "--short", "PC", "--state", "embryo"], Run([node(1), node(2, ["wip"])]), capsys)
    assert code == 0 and [t["id"] for t in out["data"]["tasks"]] == ["PC-1"]


def test_show_and_missing(capsys):
    base = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
    code, out = run_cli(["task", "show", "PC-1", *base], Run([node(1, body="b")]), capsys)
    assert code == 0 and out["data"]["text"] == "b"
    code, out = run_cli(["task", "show", "PC-5", *base], Run([node(1)]), capsys)
    assert code == 1 and not out["ok"]


def test_file_and_comment(capsys):
    base = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
    run = Run()
    code, out = run_cli(["task", "file", *base, "--title", "T", "--body", "B", "--label", "bug"], run, capsys)
    assert code == 0 and out["data"]["id"] == "PC-42"
    code, out = run_cli(["task", "file", *base, "--title", "T", "--label", "released"], run, capsys)
    assert code == 1 and not out["ok"]
    code, out = run_cli(["task", "comment", "PC-3", *base, "--text", "hi"], run, capsys)
    assert code == 0 and out["data"]["number"] == 3


def test_unknown_project_without_repo(capsys):
    code, out = run_cli(["task", "list", "--project", "nope"], Run(), capsys)
    assert code == 1 and "unknown project" in out["error"]


def test_no_release_subcommand():
    import pytest
    for sub in ("release", "cancel", "priority"):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["task", sub, "--project", "p"])


def test_main_exit_2_on_usage():
    assert cli.main(["task", "list"]) == 2
    assert core_tasks  # module imported by the CLI


def test_release_is_a_dry_run_without_apply(capsys):
    from tests.ckp.core.test_core_tasks import with_analysis
    base = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
    run = Run([with_analysis(7, "clear")])
    code, out = run_cli(["task", "release", "PC-7", *base], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)
    code, out = run_cli(["task", "release", "PC-7", *base, "--apply"], run, capsys)
    assert code == 0 and out["data"]["applied"] is True and any("--add-label" in c for c in run.calls)
    code, out = run_cli(["task", "release", "PC-8", *base], Run([node(8)]), capsys)
    assert code == 1 and not out["ok"]


def test_cancel_and_close_are_dry_runs_without_apply(capsys):
    base = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
    run = Run([node(5, ["released"]), node(6, ["merged"])])
    code, out = run_cli(["task", "cancel", "PC-5", *base], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and not any(c[:3] == ["gh", "issue", "close"] for c in run.calls)
    code, out = run_cli(["task", "cancel", "PC-5", *base, "--apply"], run, capsys)
    assert code == 0 and out["data"]["applied"] is True and any("--add-label" in c for c in run.calls)
    code, out = run_cli(["task", "close", "PC-6", *base, "--apply"], run, capsys)
    assert code == 0 and any(c[:3] == ["gh", "issue", "close"] for c in run.calls)
    code, out = run_cli(["task", "close", "PC-5", *base], run, capsys)
    assert code == 1 and not out["ok"]


# --- the request: --model and --effort (PC-205, replacing the levels of PC-193)
LBASE = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]
OPUS = "claude-opus-5-5"


def test_file_with_model_and_effort_creates_the_lacking_labels(capsys):
    from tests.ckp.core.test_task_request import LRun
    run = LRun(labels=["effort:max"])
    code, out = run_cli(["task", "file", *LBASE, "--title", "T", "--model", OPUS, "--effort", "max"], run, capsys)
    create = next(c for c in run.calls if c[:3] == ["gh", "issue", "create"])
    assert code == 0 and f"model:{OPUS}" in create and "effort:max" in create and out["data"]["labels_created"] == [f"model:{OPUS}"]


def test_file_has_no_class(capsys):
    from tests.ckp.core.test_task_request import LRun
    run = LRun()
    code, out = run_cli(["task", "file", *LBASE, "--title", "T", "--label", "must"], run, capsys)
    assert code == 1 and "no class" in out["error"] and run.calls == []


def test_the_options_and_their_values():
    import pytest
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["task", "set", "PC-1", *LBASE, "--effort", "strong"])
    for old in ("--model-level", "--effort-level"):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["task", "set", "PC-1", *LBASE, old, "high"])
    a = cli.build_parser().parse_args(["task", "set", "PC-1", *LBASE, "--model", "none"])
    assert a.model == "none" and a.effort is None and not a.apply
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["task", "labels", *LBASE])   # replaced by the writes that create what they need


def test_set_is_a_dry_run_without_apply_and_refused_once_wip(capsys):
    from tests.ckp.core.test_task_request import LRun
    run = LRun([node(5, ["released", "effort:low"]), node(6, ["wip"])])
    code, out = run_cli(["task", "set", "PC-5", *LBASE, "--effort", "high"], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and out["data"]["labels_missing"] == ["effort:high"]
    assert not any(c[:3] in (["gh", "issue", "edit"], ["gh", "label", "create"]) for c in run.calls)
    code, out = run_cli(["task", "set", "PC-5", *LBASE, "--effort", "high", "--apply"], run, capsys)
    assert code == 0 and out["data"]["after"] == ["effort:high", "released"] and "effort:high" in run.labels
    assert ["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "effort:high", "--remove-label", "effort:low"] in run.calls
    code, out = run_cli(["task", "set", "PC-6", *LBASE, "--model", OPUS, "--apply"], run, capsys)
    assert code == 1 and "PC-6 is wip" in out["error"]
    code, out = run_cli(["task", "set", "PC-5", *LBASE, "--model", "two words"], run, capsys)
    assert code == 1 and "not a model name" in out["error"]


def test_release_with_model(capsys):
    from tests.ckp.core.test_core_tasks import with_analysis
    from tests.ckp.core.test_task_request import LRun
    run = LRun([with_analysis(7, "clear")])
    code, out = run_cli(["task", "release", "PC-7", *LBASE, "--model", OPUS, "--apply"], run, capsys)
    assert code == 0 and out["data"]["after"] == [f"model:{OPUS}", "released"] and f"model:{OPUS}" in run.labels


def test_set_calls_the_core_function_of_the_github_store(capsys, monkeypatch):
    seen = []

    def fake(proj, tid, model=None, effort=None, apply=False, **kw):
        seen.append((tid, model, effort, apply, kw.get("store")))
        return dict(ok=True, data=None, error=None)
    monkeypatch.setattr(core_tasks, "set_levels", fake)
    code, _ = run_cli(["task", "set", "PC-5", *LBASE, "--model", OPUS, "--apply"], Run(), capsys)
    assert code == 0 and seen == [("PC-5", OPUS, None, True, None)]   # the database store: tests/ckp/test_cli_task_store.py


# --- the priority (PC-196)
def test_priority_dry_run_apply_and_refusals(capsys):
    lines = []
    run = Run([node(5, ["released", "P3"])])

    def go(*extra):
        a = cli.build_parser().parse_args(["task", "priority", "PC-5", *extra, *LBASE])
        code = a.func(a, run=run, log_action=lambda p, rec: lines.append(rec))
        return code, json.loads(capsys.readouterr().out)
    code, out = go("P1", "--by", "owner")
    assert code == 0 and out["data"]["applied"] is False and not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls) and lines == []
    code, out = go("P1", "--by", "interactive", "--ref", "F-1500", "--apply")
    assert code == 0 and out["data"]["after"] == ["P1", "released"]
    assert ["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "P1", "--remove-label", "P3"] in run.calls
    assert [(r["task"], r["by"], r["ref"]) for r in lines] == [("PC-5", "interactive, on instruction", "F-1500")]
    code, out = go("P1", "--by", "interactive", "--apply")
    assert code == 1 and "needs --ref" in out["error"]
    code, out = go("P5", "--by", "owner", "--apply")
    assert code == 1 and "bad priority" in out["error"] and len(lines) == 1


def test_priority_needs_by():
    import pytest
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["task", "priority", "PC-5", "P1", *LBASE])
