"""The model and effort a task requests on the GitHub store (PC-205, replacing the levels of PC-193): the labels `model:<name>` and
`effort:<level>` set at filing, at release and by `set_levels` while the task is not yet WIP, the previous label replaced; the labels the
repository lacks for the values in use created by the write that needs them (a dry run lists them); no class at filing. Hosting calls
are injected (no network)."""
import json

import pytest

from ckp.core import tasks as T, tasks_model as M
from tests.ckp.core.test_core_tasks import PROJECT, Run, node, with_analysis

OPUS = "claude-opus-5-5"


class LRun(Run):
    """Run with the repository's labels (`gh label list`); `gh label create` adds one."""
    def __init__(self, nodes=(), labels=()):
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


def created(run):
    return [c[3] for c in run.calls if c[:3] == ["gh", "label", "create"]]


# --- the pure rule
def test_the_efforts_are_the_lookups():
    import re
    from ckp.store import taskdb
    sql = (taskdb.MIGRATIONS / "0001_schema.sql").read_text()
    rows = re.search(r"INSERT INTO effort_level \(name\) VALUES ([^;]*);", sql).group(1)
    assert tuple(re.findall(r"'([^']+)'", rows)) == M.EFFORTS == ("low", "medium", "high", "xhigh", "max")


@pytest.mark.parametrize("effort", M.EFFORTS)
def test_each_effort_is_a_label(effort):
    assert M.level_change("PC-1", "released", [], None, effort) == ([f"effort:{effort}"], [])


@pytest.mark.parametrize("model", [OPUS, "opus_5", "claude-sonnet-5-5[1m]", "gpt-9.1"])
def test_a_model_name_is_a_label(model):
    assert M.level_change("PC-1", "embryo", [], model, None) == ([f"model:{model}"], [])


def test_replace_and_clear():
    labels = ["bug", "model:opus_4", "effort:low", "module:core"]
    assert M.level_change("PC-1", "embryo", labels, OPUS, "low") == ([f"model:{OPUS}"], ["model:opus_4"])
    assert M.level_change("PC-1", "embryo", labels, "none", "") == ([], ["model:opus_4", "effort:low"])
    assert M.level_change("PC-1", "embryo", labels, None, None) == ([], [])
    assert M.levels_of(labels) == {"model": "opus_4", "effort": "low"} and M.levels_of(["module:x"]) == {"model": None, "effort": None}
    assert M.is_level_label("effort:max") and not M.is_level_label("module:core") and not M.is_level_label("model-level:cheap")


@pytest.mark.parametrize("stage", ["wip", "unmerged", "failed", "merged", "cancelled"])
def test_refused_once_started(stage):
    with pytest.raises(ValueError, match=f"PC-1 is {stage}; its model and effort can be set only while it is embryo or released"):
        M.level_change("PC-1", stage, [], OPUS, None)


def test_unknown_effort_and_bad_model_refused():
    with pytest.raises(ValueError, match="unknown effort 'strong'"):
        M.level_change("PC-1", "embryo", [], None, "strong")
    for bad in ("two words", "model:x", "-x", 5):
        with pytest.raises(ValueError, match="not a model name"):
            M.level_change("PC-1", "embryo", [], bad, None)


# --- file_task
def test_file_with_a_request_creates_the_lacking_labels_first():
    run = LRun(labels=["effort:xhigh"])
    r = T.file_task(PROJECT, "t", "b", ["bug"], model=OPUS, effort="xhigh", run=run)
    assert r["ok"] and r["data"]["labels_created"] == [f"model:{OPUS}"], r
    assert created(run) == [f"model:{OPUS}"]
    create = next(c for c in run.calls if c[:3] == ["gh", "issue", "create"])
    assert ["--label", f"model:{OPUS}"] == create[-6:-4] and ["--label", "effort:xhigh"] == create[-4:-2]
    assert run.calls.index(next(c for c in run.calls if c[:3] == ["gh", "label", "create"])) < run.calls.index(create)


def test_file_without_a_request_makes_no_label_call():
    run = LRun()
    r = T.file_task(PROJECT, "t", "b", run=run)
    assert r["ok"] and "labels_created" not in r["data"]
    assert not any(c[:2] == ["gh", "label"] for c in run.calls)


@pytest.mark.parametrize("labels, kw, error", [
    (["effort:max"], {}, "with --model and --effort"),
    (["must"], {}, "a task has no class: must"),
    (["bug", "nice"], {}, "a task has no class: nice"),
    ([], {"effort": "huge"}, "unknown effort 'huge'"),
    ([], {"model": "two words"}, "not a model name"),
])
def test_file_refusals_call_nothing(labels, kw, error):
    run = LRun()
    r = T.file_task(PROJECT, "t", "b", labels, run=run, **kw)
    assert not r["ok"] and error in r["error"] and run.calls == []


def test_file_refused_when_a_label_cannot_be_created():
    class Deaf(LRun):
        def __call__(self, args):
            return "" if args[:3] == ["gh", "label", "create"] else super().__call__(args)
    run = Deaf()
    r = T.file_task(PROJECT, "t", "b", effort="max", run=run)
    assert not r["ok"] and "still missing" in r["error"] and not any(c[:3] == ["gh", "issue", "create"] for c in run.calls)


# --- set_levels
def test_set_dry_run_lists_the_lacking_labels_then_apply_creates_them_and_replaces():
    run = LRun([node(5, ["model:opus_4", "released"])], labels=["model:opus_4"])
    r = T.set_levels(PROJECT, "PC-5", OPUS, "high", run=run)
    assert r["ok"] and r["data"]["after"] == ["effort:high", f"model:{OPUS}", "released"] and not r["data"]["applied"]
    assert r["data"]["labels_missing"] == [f"model:{OPUS}", "effort:high"] and edits(run) == [] and created(run) == []
    r = T.set_levels(PROJECT, "PC-5", OPUS, "high", True, run=run)
    assert r["data"]["request"] == {"model": OPUS, "effort": "high"}
    assert created(run) == [f"model:{OPUS}", "effort:high"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", f"model:{OPUS}", "--add-label",
                           "effort:high", "--remove-label", "model:opus_4"]]
    r = T.set_levels(PROJECT, "PC-5", OPUS, "high", True, run=LRun([node(5, ["released"])], labels=run.labels))
    assert r["data"]["labels_missing"] == []   # exactly the lacking ones: none the second time


def test_set_clears():
    run = LRun([node(5, ["model:opus_4", "effort:low"])])
    r = T.set_levels(PROJECT, "PC-5", "none", None, True, run=run)
    assert r["data"]["after"] == ["effort:low"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--remove-label", "model:opus_4"]]
    assert not any(c[:3] == ["gh", "label", "list"] for c in run.calls)   # nothing added: no label to check


def test_set_refusals():
    run = LRun([node(3, ["wip"])])
    r = T.set_levels(PROJECT, "PC-3", OPUS, None, True, run=run)
    assert r["error"] == "PC-3 is wip; its model and effort can be set only while it is embryo or released (not yet WIP)"
    assert edits(run) == [] and created(run) == []
    assert "nothing to set" in T.set_levels(PROJECT, "PC-3", run=run)["error"]
    assert "no task PC-9" in T.set_levels(PROJECT, "PC-9", OPUS, run=run)["error"]
    assert "unknown effort" in T.set_levels(PROJECT, "PC-3", None, "huge", run=run)["error"]


def test_set_with_the_callers_copy_reads_no_issues():
    run = LRun()
    r = T.set_levels(PROJECT, "PC-5", OPUS, None, True, current={"stage": "embryo", "labels": []}, run=run)
    assert r["ok"] and not any(c[:3] == ["gh", "api", "graphql"] for c in run.calls)


# --- release_task
def test_release_with_a_request():
    run = LRun([with_analysis(5, "clear", ["model:opus_4"])], labels=["model:opus_4", "effort:medium"])
    r = T.release_task(PROJECT, "PC-5", model=OPUS, effort="medium", run=run)
    assert r["ok"] and r["data"]["after"] == ["effort:medium", f"model:{OPUS}", "released"] and edits(run) == []
    assert r["data"]["labels_missing"] == [f"model:{OPUS}"] and created(run) == []
    r = T.release_task(PROJECT, "PC-5", True, model=OPUS, effort="medium", run=run)
    assert created(run) == [f"model:{OPUS}"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", f"model:{OPUS}", "--add-label",
                           "effort:medium", "--remove-label", "model:opus_4"],
                          ["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "released"]]


def test_release_refused_for_an_unknown_effort_releases_nothing():
    run = LRun([with_analysis(5, "clear")])
    r = T.release_task(PROJECT, "PC-5", True, effort="huge", run=run)
    assert not r["ok"] and "unknown effort" in r["error"] and edits(run) == []


def test_no_labels_function_and_no_class_in_list():
    assert not hasattr(T, "level_labels") and not hasattr(M, "LEVEL_LABELS")
    t = T.list_tasks(PROJECT, run=Run([node(1, ["must", "effort:max"])]))["data"]["tasks"][0]
    assert "class" not in t and (t["model"], t["effort"]) == (None, "max")


# --- the database path (the gate, behind the store switch)
class Store:
    actor = "interactive"
    conn = object()


def test_database_path_calls_the_gate(monkeypatch):
    from ckp.core import workflow as W
    calls = []
    monkeypatch.setattr(W, "get_task", lambda conn, tid: {"ok": True, "data": {"state": "released", "model": "opus_4", "effort_level": None}})
    monkeypatch.setattr(W, "edit_task", lambda conn, tid, actor, **f: calls.append((tid, actor, f)) or {"ok": True, "data": {}})
    r = T.set_levels(PROJECT, "PC-5", OPUS, "none", True, store=Store(), run=LRun())
    assert r["ok"] and r["data"]["before"] == {"model": "opus_4", "effort": None} and r["data"]["after"] == {"model": OPUS, "effort": None}
    assert calls == [("PC-5", "interactive", {"model": OPUS, "effort_level": None})]
    monkeypatch.setattr(W, "get_task", lambda conn, tid: {"ok": True, "data": {"state": "wip"}})
    r = T.set_levels(PROJECT, "PC-5", OPUS, None, True, store=Store(), run=LRun())
    assert not r["ok"] and "PC-5 is wip" in r["error"] and len(calls) == 1
