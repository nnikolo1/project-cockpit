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


# --- the levels (PC-193)
LBASE = ["--project", "p", "--repo", "own/cockpit", "--short", "PC"]


def test_file_with_level_options(capsys):
    from tests.ckp.core.test_task_levels import LRun
    run = LRun()
    code, out = run_cli(["task", "file", *LBASE, "--title", "T", "--model-level", "cheap", "--effort-level", "max"], run, capsys)
    create = next(c for c in run.calls if c[:3] == ["gh", "issue", "create"])
    assert code == 0 and "model-level:cheap" in create and "effort-level:max" in create


def test_level_options_take_only_the_known_values():
    import pytest
    for opt, bad in (("--model-level", "huge"), ("--effort-level", "strong")):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["task", "set", "PC-1", *LBASE, opt, bad])
    a = cli.build_parser().parse_args(["task", "set", "PC-1", *LBASE, "--model-level", "none"])
    assert a.model_level == "none" and a.effort_level is None and not a.apply


def test_set_is_a_dry_run_without_apply_and_refused_once_wip(capsys):
    from tests.ckp.core.test_task_levels import LRun
    run = LRun([node(5, ["released", "effort-level:low"]), node(6, ["wip"])])
    code, out = run_cli(["task", "set", "PC-5", *LBASE, "--effort-level", "high"], run, capsys)
    assert code == 0 and out["data"]["applied"] is False and not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)
    code, out = run_cli(["task", "set", "PC-5", *LBASE, "--effort-level", "high", "--apply"], run, capsys)
    assert code == 0 and out["data"]["after"] == ["effort-level:high", "released"]
    assert ["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "effort-level:high", "--remove-label", "effort-level:low"] in run.calls
    code, out = run_cli(["task", "set", "PC-6", *LBASE, "--model-level", "strong", "--apply"], run, capsys)
    assert code == 1 and "PC-6 is wip" in out["error"]


def test_release_with_levels(capsys):
    from tests.ckp.core.test_core_tasks import with_analysis
    from tests.ckp.core.test_task_levels import LRun
    run = LRun([with_analysis(7, "clear")])
    code, out = run_cli(["task", "release", "PC-7", *LBASE, "--model-level", "strong", "--apply"], run, capsys)
    assert code == 0 and out["data"]["after"] == ["model-level:strong", "released"]


def test_set_goes_through_the_store_when_it_is_live(capsys, monkeypatch):
    seen = []

    def fake(proj, tid, model_level=None, effort_level=None, apply=False, **kw):
        seen.append((tid, model_level, effort_level, apply, kw.get("store")))
        return dict(ok=True, data=None, error=None)
    monkeypatch.setattr(cli, "TASK_STORE", "the store")
    monkeypatch.setattr(core_tasks, "set_levels", fake)
    code, _ = run_cli(["task", "set", "PC-5", *LBASE, "--model-level", "cheap", "--apply"], Run(), capsys)
    assert code == 0 and seen == [("PC-5", "cheap", None, True, "the store")]


def test_labels_dry_run_and_apply(capsys):
    from tests.ckp.core.test_task_levels import LRun
    run = LRun(labels=[])
    code, out = run_cli(["task", "labels", *LBASE], run, capsys)
    assert code == 0 and len(out["data"]["missing"]) == 8 and not any(c[:3] == ["gh", "label", "create"] for c in run.calls)
    code, out = run_cli(["task", "labels", *LBASE, "--apply"], run, capsys)
    assert code == 0 and len(out["data"]["created"]) == 8 and len(run.labels) == 8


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
