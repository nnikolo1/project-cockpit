"""The model and effort levels of a task (PC-193): the labels `model-level:<L>` and `effort-level:<E>` set at filing, at release and by
`set_levels` while the task is not yet WIP, the previous label replaced; a level label the repository lacks named in one error;
`level_labels` lists and creates the eight. Hosting calls are injected (no network)."""
import json

import pytest

from ckp.core import tasks as T, tasks_model as M
from tests.ckp.core.test_core_tasks import PROJECT, Run, node, with_analysis

ALL = list(M.LEVEL_LABELS)


class LRun(Run):
    """Run with the repository's labels (`gh label list`); `gh label create` adds one."""
    def __init__(self, nodes=(), labels=ALL):
        super().__init__(nodes)
        self.labels = set(labels)

    def __call__(self, args):
        out = super().__call__(args)
        if args[:3] == ["gh", "label", "list"]:
            return json.dumps([{"name": n} for n in sorted(self.labels)])
        if args[:3] == ["gh", "label", "create"]:
            self.labels.add(args[3])
        return out


def edits(run):
    return [c for c in run.calls if c[:3] == ["gh", "issue", "edit"]]


# --- the pure rule
def test_the_eight_labels():
    assert ALL == ["model-level:cheap", "model-level:standard", "model-level:strong", "effort-level:low", "effort-level:medium",
                   "effort-level:high", "effort-level:xhigh", "effort-level:max"]


@pytest.mark.parametrize("model", M.LEVELS["model"])
def test_each_model_value(model):
    assert M.level_change("PC-1", "embryo", [], model, None) == ([f"model-level:{model}"], [])


@pytest.mark.parametrize("effort", M.LEVELS["effort"])
def test_each_effort_value(effort):
    assert M.level_change("PC-1", "released", [], None, effort) == ([f"effort-level:{effort}"], [])


def test_replaced_not_duplicated_and_cleared():
    labels = ["bug", "model-level:cheap", "effort-level:low"]
    assert M.level_change("PC-1", "embryo", labels, "strong", "low") == (["model-level:strong"], ["model-level:cheap"])
    assert M.level_change("PC-1", "embryo", labels, "none", "") == ([], ["model-level:cheap", "effort-level:low"])
    assert M.level_change("PC-1", "embryo", labels, None, None) == ([], [])
    assert M.levels_of(labels) == {"model": "cheap", "effort": "low"} and M.levels_of([]) == {"model": None, "effort": None}


@pytest.mark.parametrize("stage", ["wip", "unmerged", "failed", "merged", "cancelled"])
def test_refused_once_started(stage):
    with pytest.raises(ValueError, match=f"PC-1 is {stage}; its levels can be set only while it is embryo or released"):
        M.level_change("PC-1", stage, [], "strong", None)


def test_unknown_values_refused():
    with pytest.raises(ValueError, match="unknown model level 'huge'"):
        M.level_change("PC-1", "embryo", [], "huge", None)
    with pytest.raises(ValueError, match="unknown effort level 'strong'"):
        M.level_change("PC-1", "embryo", [], None, "strong")


# --- file_task
def test_file_with_levels():
    run = LRun()
    r = T.file_task(PROJECT, "t", "b", ["bug"], model_level="strong", effort_level="xhigh", run=run)
    assert r["ok"], r
    create = next(c for c in run.calls if c[:3] == ["gh", "issue", "create"])
    assert ["--label", "model-level:strong"] == create[-6:-4] and ["--label", "effort-level:xhigh"] == create[-4:-2]


def test_file_without_levels_makes_no_label_call():
    run = LRun()
    assert T.file_task(PROJECT, "t", "b", run=run)["ok"]
    assert not any(c[:3] == ["gh", "label", "list"] for c in run.calls)


def test_file_refuses_level_labels_unknown_values_and_missing_labels():
    run = LRun(labels=[])
    r = T.file_task(PROJECT, "t", "b", ["model-level:strong"], run=run)
    assert not r["ok"] and "level options" in r["error"]
    r = T.file_task(PROJECT, "t", "b", model_level="huge", run=run)
    assert not r["ok"] and "unknown model level" in r["error"]
    r = T.file_task(PROJECT, "t", "b", model_level="cheap", effort_level="max", run=run)
    assert r["error"] == ("labels missing in own/cockpit: model-level:cheap, effort-level:max; create them with "
                          "`ckp task labels --project cp --apply`")
    assert not any(c[:3] == ["gh", "issue", "create"] for c in run.calls)


# --- set_levels
def test_set_dry_run_then_apply_replaces_the_label():
    run = LRun([node(5, ["model-level:cheap", "released"])])
    r = T.set_levels(PROJECT, "PC-5", "strong", "high", run=run)
    assert r["ok"] and r["data"]["after"] == ["effort-level:high", "model-level:strong", "released"] and not r["data"]["applied"]
    assert edits(run) == []
    r = T.set_levels(PROJECT, "PC-5", "strong", "high", True, run=run)
    assert r["data"]["levels"] == {"model": "strong", "effort": "high"}
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "model-level:strong", "--add-label",
                           "effort-level:high", "--remove-label", "model-level:cheap"]]


def test_set_clears():
    run = LRun([node(5, ["model-level:cheap", "effort-level:low"])])
    r = T.set_levels(PROJECT, "PC-5", "none", None, True, run=run)
    assert r["data"]["after"] == ["effort-level:low"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--remove-label", "model-level:cheap"]]
    assert not any(c[:3] == ["gh", "label", "list"] for c in run.calls)   # nothing added: no label to check


def test_set_refusals():
    run = LRun([node(3, ["wip"])])
    r = T.set_levels(PROJECT, "PC-3", "strong", None, True, run=run)
    assert r["error"] == "PC-3 is wip; its levels can be set only while it is embryo or released (not yet WIP)" and edits(run) == []
    assert "nothing to set" in T.set_levels(PROJECT, "PC-3", run=run)["error"]
    assert "no task PC-9" in T.set_levels(PROJECT, "PC-9", "cheap", run=run)["error"]
    run = LRun([node(4)], labels=["model-level:cheap"])
    r = T.set_levels(PROJECT, "PC-4", "cheap", "low", True, run=run)
    assert "labels missing in own/cockpit: effort-level:low" in r["error"] and edits(run) == []


def test_set_with_the_callers_copy_reads_no_issues():
    run = LRun()
    r = T.set_levels(PROJECT, "PC-5", "cheap", None, True, current={"stage": "embryo", "labels": []}, run=run)
    assert r["ok"] and not any(c[:3] == ["gh", "api", "graphql"] for c in run.calls)


# --- release_task
def test_release_with_levels():
    run = LRun([with_analysis(5, "clear", ["model-level:cheap"])])
    r = T.release_task(PROJECT, "PC-5", model_level="standard", effort_level="medium", run=run)
    assert r["ok"] and r["data"]["after"] == ["effort-level:medium", "model-level:standard", "released"] and edits(run) == []
    r = T.release_task(PROJECT, "PC-5", True, model_level="standard", effort_level="medium", run=run)
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "model-level:standard", "--add-label",
                           "effort-level:medium", "--remove-label", "model-level:cheap"],
                          ["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "released"]]


def test_release_refused_for_a_missing_level_label_releases_nothing():
    run = LRun([with_analysis(5, "clear")], labels=[])
    r = T.release_task(PROJECT, "PC-5", True, effort_level="max", run=run)
    assert not r["ok"] and "effort-level:max" in r["error"] and edits(run) == []


# --- level_labels (`ckp task labels`)
def test_labels_dry_run_lists_the_missing_ones():
    run = LRun(labels=["model-level:cheap", "bug"])
    r = T.level_labels(PROJECT, run=run)
    assert r["ok"] and r["data"]["missing"] == ALL[1:] and r["data"]["created"] == [] and not r["data"]["applied"]
    assert not any(c[:3] == ["gh", "label", "create"] for c in run.calls)


def test_labels_apply_creates_exactly_the_missing_ones():
    run = LRun(labels=["model-level:cheap", "bug"])
    r = T.level_labels(PROJECT, True, run=run)
    assert r["ok"] and r["data"]["created"] == ALL[1:]
    assert [c[3] for c in run.calls if c[:3] == ["gh", "label", "create"]] == ALL[1:]
    assert run.labels == {*ALL, "bug"}
    run = LRun()
    assert T.level_labels(PROJECT, True, run=run)["data"]["created"] == []


def test_labels_apply_reports_labels_still_missing():
    class Deaf(LRun):
        def __call__(self, args):
            return "" if args[:3] == ["gh", "label", "create"] else super().__call__(args)
    r = T.level_labels(PROJECT, True, run=Deaf(labels=[]))
    assert not r["ok"] and "still missing" in r["error"]


# --- the database path (PC-191's gate, behind the store switch)
class Store:
    actor = "interactive"
    conn = object()


def test_database_path_calls_the_gate(monkeypatch):
    from ckp.core import workflow as W
    calls = []
    monkeypatch.setattr(W, "get_task", lambda conn, tid: {"ok": True, "data": {"state": "released", "model_level": "cheap", "effort_level": None}})
    monkeypatch.setattr(W, "edit_task", lambda conn, tid, actor, **f: calls.append((tid, actor, f)) or {"ok": True, "data": {}})
    r = T.set_levels(PROJECT, "PC-5", "strong", "none", True, store=Store(), run=LRun())
    assert r["ok"] and r["data"]["after"] == {"model": "strong", "effort": None}
    assert calls == [("PC-5", "interactive", {"model_level": "strong", "effort_level": None})]
    monkeypatch.setattr(W, "get_task", lambda conn, tid: {"ok": True, "data": {"state": "wip"}})
    r = T.set_levels(PROJECT, "PC-5", "strong", None, True, store=Store(), run=LRun())
    assert not r["ok"] and "PC-5 is wip" in r["error"] and len(calls) == 1
