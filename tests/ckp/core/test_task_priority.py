"""PC-196: `set_priority`, the priority label of a task set by the owner or by the interactive agent on the owner's instruction."""
import datetime as dt

from ckp.core import tasks as T
from tests.ckp.core.test_core_tasks import PROJECT, Run, node

NOW = dt.datetime(2026, 12, 2, 10, 0, tzinfo=dt.timezone.utc)


class Log:
    def __init__(self):
        self.lines = []

    def __call__(self, project, rec):
        self.lines.append((project, rec))


def edits(run):
    return [c for c in run.calls if c[:3] == ["gh", "issue", "edit"]]


def setp(run, log, task="PC-5", p="P1", apply=False, by="owner", ref=None):
    return T.set_priority(PROJECT, task, p, apply, by=by, ref=ref, run=run, log_action=log, now=NOW)


def test_dry_run_changes_nothing_and_logs_nothing():
    run, log = Run([node(5, ["released", "P3"])]), Log()
    r = setp(run, log)
    assert r["ok"] and r["data"] == {"id": "PC-5", "before": ["P3", "released"], "after": ["P1", "released"], "priority": "P1", "applied": False}
    assert edits(run) == [] and log.lines == []


def test_set_on_a_task_without_a_priority():
    run, log = Run([node(5, ["author:interactive"])]), Log()
    r = setp(run, log, apply=True)
    assert r["ok"] and r["data"]["after"] == ["P1", "author:interactive"] and r["data"]["applied"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "P1"]]


def test_change_replaces_the_other_priority_and_keeps_every_other_label():
    run, log = Run([node(5, ["released", "P2", "bug", "model-level:cheap"])]), Log()
    r = setp(run, log, p="P3", apply=True)
    assert r["ok"] and r["data"]["after"] == ["P3", "bug", "model-level:cheap", "released"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "P3", "--remove-label", "P2"]]


def test_two_priority_labels_become_one():
    run, log = Run([node(5, ["P1", "P3"])]), Log()
    r = setp(run, log, p="P2", apply=True)
    assert r["data"]["after"] == ["P2"]
    assert edits(run) == [["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "P2", "--remove-label", "P1", "--remove-label", "P3"]]


def test_the_same_priority_makes_no_edit():
    run, log = Run([node(5, ["P1"])]), Log()
    r = setp(run, log, apply=True)
    assert r["ok"] and r["data"]["before"] == r["data"]["after"] == ["P1"] and edits(run) == []


def test_allowed_up_to_wip_and_for_a_running_task():
    for labels in ((), ("released",), ("wip",)):
        run = Run([node(5, labels)])
        assert setp(run, Log(), apply=True)["ok"], labels
        assert edits(run)


def test_refused_past_wip():
    for labels in (("unmerged",), ("merged",), ("failed",)):
        run, log = Run([node(5, labels)]), Log()
        r = setp(run, log, apply=True)
        assert not r["ok"] and "a priority is set only on a task that is" in r["error"], labels
        assert edits(run) == [] and log.lines == []


def test_refusals_change_nothing():
    for kw, why in ((dict(p="P4"), "bad priority"), (dict(p="1"), "bad priority"), (dict(p="p1"), "bad priority"), (dict(p=None), "bad priority"),
                    (dict(by="dispatcher"), "not by 'dispatcher'"), (dict(by=None), "not by None"),
                    (dict(by="interactive"), "needs --ref"), (dict(by="interactive", ref="1262"), "needs --ref")):
        run, log = Run([node(5)]), Log()
        r = setp(run, log, apply=True, **kw)
        assert not r["ok"] and why in r["error"], (kw, r)
        assert run.calls == [] and log.lines == []


def test_unknown_task_and_foreign_id():
    run, log = Run([node(1)]), Log()
    assert "no task PC-9" in setp(run, log, task="PC-9", apply=True)["error"]
    assert "not a task of PC" in setp(run, log, task="XX-1", apply=True)["error"]
    assert edits(run) == [] and log.lines == []


def test_log_line_by_owner():
    run, log = Run([node(5, ["released", "P2"])]), Log()
    setp(run, log, apply=True, ref="F-9")
    assert log.lines == [(PROJECT, dict(t="2026-12-02T10:00:00+00:00", source="cli", action="task.priority", task="PC-5",
                                        before=["P2", "released"], after=["P1", "released"], by="owner", ref=None, outcome="ok"))]


def test_log_line_by_interactive_names_the_instruction():
    run, log = Run([node(5)]), Log()
    r = setp(run, log, apply=True, by="interactive", ref="F-1500")
    assert r["ok"] and len(log.lines) == 1
    rec = log.lines[0][1]
    assert (rec["task"], rec["before"], rec["after"], rec["by"], rec["ref"]) == ("PC-5", [], ["P1"], "interactive, on instruction", "F-1500")


def test_a_failed_edit_is_not_logged():
    def run(args):
        if args[:3] == ["gh", "issue", "edit"]:
            raise RuntimeError("gh failed")
        return Run([node(5)])(args)
    log = Log()
    r = setp(run, log, apply=True)
    assert not r["ok"] and "gh failed" in r["error"] and log.lines == []
