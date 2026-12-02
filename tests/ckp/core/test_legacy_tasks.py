"""PC-163: the existing tasks read into plain records for the one-time import (no network: a fake hosting-service payload)."""
import json

import pytest

from ckp import cli
from ckp.core import legacy_tasks as LT

PROJECT = {"name": "cp", "repo": "own/cockpit", "short": "PC"}
BODY = "The work.\n\n<details><summary>Origin</summary>owner</details>\n<!-- filed-by: ia-1 -->\n"


def ev(name, t, actor="own", kind="LabeledEvent"):
    return {"__typename": kind, "createdAt": t, "actor": {"login": actor}, "label": {"name": name}}


def node(number, labels=(), events=(), state="OPEN", reason=None, closed=None, parent=None, blockers=(), body=BODY):
    return {"number": number, "databaseId": 100 + number, "title": f"[PC-{number}] title {number}", "url": f"https://x/{number}", "body": body,
            "state": state, "stateReason": reason, "createdAt": f"2026-11-{number:02d}T08:00:00Z", "updatedAt": None, "closedAt": closed,
            "author": {"login": "own"}, "labels": {"nodes": [{"name": l} for l in labels]}, "assignees": {"nodes": []},
            "parent": {"number": parent} if parent else None, "blockedBy": {"nodes": [{"number": b} for b in blockers]},
            "comments": {"nodes": [{"body": "a comment", "createdAt": "2026-11-20T00:00:00Z", "author": {"login": "own"}}]},
            "timelineItems": {"nodes": list(events)}}


T1, T2, T3 = "2026-11-21T10:00:00Z", "2026-11-22T10:00:00Z", "2026-11-23T10:00:00Z"
NODES = [
    node(12, state="CLOSED", reason="COMPLETED", closed=T3, events=[{"__typename": "ClosedEvent", "createdAt": T3, "actor": {"login": "own"}}]),
    node(1, ["type:feature", "author:owner"]),
    node(2, ["released", "must", "module:taskqueue"], [ev("released", T1)]),
    node(3, ["released", "wip"], [ev("wip", T2), ev("released", T1)]),
    node(4, ["released", "unmerged"], [ev("unmerged", T3), ev("released", T1), ev("wip", T2), ev("wip", T3, kind="UnlabeledEvent"), ev("bug", T1)]),
    node(5, ["released", "merged"], [ev("released", T1), ev("merged", T3)], state="CLOSED", reason="COMPLETED", closed=T3),
    node(6, ["cancelled"], [ev("cancelled", T2)], state="CLOSED", reason="NOT_PLANNED", closed=T2),
    node(7, ["released", "failed"], [ev("released", T1), ev("failed", T2)]),
    node(8, ["question", "type:decision", "author:interactive"]),
    node(9, ["nice"], parent=2),
    node(10, blockers=(2, 3)),
    node(11, ["due:2026-12-24", "P2"], [ev("P2", T1), ev("due:2026-12-24", T2)]),
]


class Run:
    def __init__(self, nodes=NODES, timeline=None):
        self.nodes, self.timeline, self.calls = list(nodes), timeline or {}, []

    def __call__(self, args):
        self.calls.append(list(args))
        assert args[:3] == ["gh", "api", "graphql"] and "mutation" not in " ".join(args)   # read-only
        query = next(a for a in args if a.startswith("query="))
        if "issues(first" in query:
            return json.dumps({"data": {"repository": {"issues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.nodes}}}})
        return json.dumps({"data": {"repository": {f"i{n}": {"number": n, "stateReason": None, "timelineItems": {"nodes": evs}}
                                                   for n, evs in self.timeline.items()}}})


def base(number, **kw):
    return {**dict(number=number, title=f"[PC-{number}] title {number}", description=BODY, state="open", stage="embryo", type=None, module=None,
                   priority=None, deadline=None, parent=None, blocked_by=[], related=[], author=None, created_at=f"2026-11-{number:02d}T08:00:00Z",
                   closed_at=None, state_reason=None, events=[]), "class": None, **kw}


EXPECTED = {
    1: base(1, type="feature", author="owner"),
    2: base(2, stage="released", module="taskqueue", events=[dict(at=T1, name="released")], **{"class": "must"}),
    3: base(3, stage="wip", events=[dict(at=T1, name="released"), dict(at=T2, name="wip")]),
    4: base(4, stage="unmerged", events=[dict(at=T1, name="released"), dict(at=T2, name="wip"), dict(at=T3, name="unmerged")]),
    5: base(5, state="closed", stage="merged", closed_at=T3, state_reason="completed", events=[dict(at=T1, name="released"), dict(at=T3, name="merged")]),
    6: base(6, state="closed", stage="cancelled", closed_at=T2, state_reason="not_planned", events=[dict(at=T2, name="cancelled")]),
    7: base(7, stage="failed", events=[dict(at=T1, name="released"), dict(at=T2, name="failed")]),
    8: base(8, type="decision", author="interactive"),
    9: base(9, parent=2, **{"class": "nice"}),
    10: base(10, blocked_by=[2, 3]),
    11: base(11, priority=2, deadline="2026-12-24"),
    12: base(12, state="closed", stage="merged", closed_at=T3, state_reason="completed"),
}


def test_every_record_is_exactly_as_described_and_sorted_by_number():
    run = Run()
    got = LT.read_legacy(PROJECT, run=run, open_only=False)
    assert [r["number"] for r in got] == list(range(1, 13))
    for r in got:
        assert r == EXPECTED[r["number"]], r["number"]
    assert len(run.calls) == 1   # one page; no timeline re-read needed, no comments in a record


def test_open_only_is_the_default_and_leaves_the_closed_issues_out():
    got = LT.read_legacy(PROJECT, run=Run())
    assert [r["number"] for r in got] == [1, 2, 3, 4, 7, 8, 9, 10, 11]      # not the closed 5 (merged), 6 (cancelled), 12
    assert all(r == EXPECTED[r["number"]] and r["state"] == "open" for r in got)
    assert LT.read_legacy(PROJECT, run=Run(), open_only=True) == got
    every = LT.read_legacy(PROJECT, run=Run(), open_only=False)
    assert LT.split_open(every) == (got, [EXPECTED[5], EXPECTED[6], EXPECTED[12]])


def test_thinned_label_events_are_reread_per_issue():
    nodes = [node(2, ["released"])]   # the page lost the event of the protected label
    run = Run(nodes, timeline={2: [ev("released", T1)]})
    [r] = LT.read_legacy(PROJECT, run=run)
    assert r["stage"] == "released" and r["events"] == [dict(at=T1, name="released")] and len(run.calls) == 2


def test_a_released_label_by_someone_else_does_not_release():
    [r] = LT.read_legacy(PROJECT, run=Run([node(2, ["released"], [ev("released", T1, actor="mallory")])]))
    assert r["stage"] == "embryo" and r["events"] == [dict(at=T1, name="released")]


def test_a_failing_call_is_a_clear_error():
    def boom(args):
        raise RuntimeError("no network")
    with pytest.raises(LT.LegacyReadError, match="own/cockpit.*no network"):
        LT.read_legacy(PROJECT, run=boom)


def test_a_failing_timeline_reread_is_an_error_not_a_silent_embryo():
    calls = []

    def run(args):
        calls.append(args)
        if len(calls) > 1:
            raise RuntimeError("rate limited")
        return Run([node(2, ["released"])])(args)
    with pytest.raises(LT.LegacyReadError, match="rate limited"):
        LT.read_legacy(PROJECT, run=run)


def cli_args(*extra):
    return cli.build_parser().parse_args(["task", "export-legacy", "--project", "p", "--repo", "own/cockpit", "--short", "PC", *extra])


def test_command_writes_the_records_and_prints_the_counts(capsys):
    a = cli_args()
    assert a.func(a, run=Run()) == 0
    out, err = capsys.readouterr()
    assert [r["number"] for r in json.loads(out)] == list(range(1, 13))
    assert err.strip() == "12 task(s): embryo 5, released 1, wip 1, unmerged 1, failed 1, merged 2, cancelled 1"


def test_command_writes_only_the_out_file(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = cli_args("--out", "tasks.json")
    assert a.func(a, run=Run()) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["tasks.json"]
    assert json.loads((tmp_path / "tasks.json").read_text())[10] == EXPECTED[11]
    out, err = capsys.readouterr()
    assert out == "" and "12 task(s)" in err


def test_command_failure_is_a_clear_error_and_writes_nothing(tmp_path, capsys):
    def boom(args):
        raise RuntimeError("no network")
    a = cli_args("--out", str(tmp_path / "tasks.json"))
    assert a.func(a, run=boom) == 1
    res = json.loads(capsys.readouterr().out)
    assert not res["ok"] and "no network" in res["error"] and not (tmp_path / "tasks.json").exists()
