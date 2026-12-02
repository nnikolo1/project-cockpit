import json

from ckp.core import tasks as T

PROJECT = {"name": "cp", "repo": "own/cockpit", "short": "PC", "repo_dir": "/nowhere"}


def node(number, labels=(), body="text", state="OPEN"):
    return {"number": number, "databaseId": number, "title": f"title {number}", "url": f"https://x/{number}", "body": body, "state": state,
            "stateReason": None, "createdAt": "2026-11-01T00:00:00Z", "updatedAt": None, "closedAt": None, "author": {"login": "own"},
            "labels": {"nodes": [{"name": l} for l in labels]}, "assignees": {"nodes": []}, "parent": None,
            "blockedBy": {"nodes": []}, "comments": {"nodes": []}, "timelineItems": {"nodes": []}}


class Run:
    def __init__(self, nodes=(), issue_url="https://github.com/own/cockpit/issues/42"):
        self.nodes, self.calls, self.url = list(nodes), [], issue_url

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:3] == ["gh", "api", "graphql"]:
            return json.dumps({"data": {"repository": {"issues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.nodes}}}})
        if args[:3] == ["gh", "issue", "create"]:
            return self.url + "\n"
        return ""


def test_list_all_and_by_state():
    run = Run([node(1), node(2, ["merged"]), node(3, ["wip"])])
    r = T.list_tasks(PROJECT, run=run)
    assert r["ok"] and [t["id"] for t in r["data"]["tasks"]] == ["PC-1", "PC-2", "PC-3"]
    assert {t["id"]: t["stage"] for t in r["data"]["tasks"]} == {"PC-1": "embryo", "PC-2": "merged", "PC-3": "wip"}
    r = T.list_tasks(PROJECT, "wip", run=run)
    assert [t["id"] for t in r["data"]["tasks"]] == ["PC-3"]


def test_list_unknown_state_is_refused_without_a_call():
    run = Run()
    r = T.list_tasks(PROJECT, "bogus", run=run)
    assert not r["ok"] and "unknown state" in r["error"] and run.calls == []


def test_list_failure_is_a_result():
    def boom(args):
        raise RuntimeError("no network")
    r = T.list_tasks(PROJECT, run=boom)
    assert not r["ok"] and "no network" in r["error"]


def test_show_returns_text():
    r = T.get_task(PROJECT, "PC-2", run=Run([node(1), node(2, body="the work")]))
    assert r["ok"] and r["data"]["id"] == "PC-2" and r["data"]["text"] == "the work" and r["data"]["url"] == "https://x/2"


def test_show_missing_and_foreign_id():
    run = Run([node(1)])
    assert "no task PC-9" in T.get_task(PROJECT, "PC-9", run=run)["error"]
    assert "not a task of PC" in T.get_task(PROJECT, "XX-1", run=run)["error"]


def test_short_defaults_to_repository_name():
    r = T.list_tasks({"repo": "own/cockpit"}, run=Run([node(1)]))
    assert r["data"]["tasks"][0]["id"] == "cockpit-1"


def test_file_creates_an_embryo():
    run = Run()
    r = T.file_task(PROJECT, " A title ", "body", ["bug", "module:x"], run=run)
    assert r["ok"] and r["data"] == {"id": "PC-42", "number": 42, "url": "https://github.com/own/cockpit/issues/42"}
    c = run.calls[0]
    assert c[:5] == ["gh", "issue", "create", "--repo", "own/cockpit"] and "A title" in c and c.count("--label") == 3
    assert "author:interactive" in c   # a task without an author label is the Interactive Agent's, never counted as the owner's


def test_file_keeps_an_author_label_it_is_given():
    run = Run()
    assert T.file_task(PROJECT, "t", "b", ["author:job"], run=run)["ok"]
    assert run.calls[0].count("--label") == 1 and "author:job" in run.calls[0] and "author:interactive" not in run.calls[0]


def test_file_refuses_privileged_labels_and_empty_title():
    run = Run()
    for lab in ("released", "P1", "cancelled", "due:2026-12-01", "wip", "merged"):
        r = T.file_task(PROJECT, "t", "b", [lab], run=run)
        assert not r["ok"] and lab in r["error"]
    assert not T.file_task(PROJECT, "  ", "b", run=run)["ok"]
    assert run.calls == []


def test_comment():
    run = Run()
    r = T.comment(PROJECT, "PC-7", "hello", run=run)
    assert r["ok"] and r["data"]["number"] == 7
    assert run.calls == [["gh", "issue", "comment", "7", "--repo", "own/cockpit", "--body", "hello"]]


def test_comment_refusals():
    run = Run()
    assert not T.comment(PROJECT, "PC-7", " ", run=run)["ok"]
    assert not T.comment(PROJECT, "XX-7", "hi", run=run)["ok"]
    assert run.calls == []


def test_release_cancel_and_priority_each_only_as_its_one_function():
    """Owner, 2026-11-28: the interactive agent may release (a clear embryo). Owner, 2026-12-02 (replaces "priority stays the owner's"):
    the priority is set by the owner or by the interactive agent on the owner's instruction, only through `set_priority` (PC-196)."""
    assert [n for n in dir(T) if "priority" in n.lower()] == ["PRIORITY_STAGES", "set_priority"]
    assert [n for n in dir(T) if "release" in n] == ["release_task"]
    assert [n for n in dir(T) if "cancel" in n] == ["cancel_task"]


def test_file_task_refuses_the_retired_label():
    from ckp.core import tasks
    r = tasks.file_task({"repo": "o/p", "short": "p"}, "t", "b", ["interactive-only"], run=lambda a: "")
    assert not r["ok"]


def with_analysis(n, mark, labels=()):
    d = node(n, labels)
    d["comments"] = {"nodes": [{"body": f"<!-- analysis: {mark} 2026-11-28 -->", "createdAt": "2026-11-28T10:00:00Z", "author": {"login": "own"}}]}
    return d


def test_release_dry_run_then_apply():
    run = Run([with_analysis(5, "clear", ["author:interactive"])])
    r = T.release_task(PROJECT, "PC-5", run=run)
    assert r["ok"] and r["data"] == {"id": "PC-5", "before": ["author:interactive"], "after": ["author:interactive", "released"], "applied": False}
    assert not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)
    r = T.release_task(PROJECT, "PC-5", True, run=run)
    assert r["ok"] and r["data"]["applied"] and ["gh", "issue", "edit", "5", "--repo", "own/cockpit", "--add-label", "released"] in run.calls


def test_release_refused_unless_clear_embryo():
    for n, mark, labels, why in ((1, "flagged", (), "flagged"), (2, "stale", (), "stale"), (3, None, (), "not recorded"),
                                 (4, "clear", ("wip",), "wip")):
        run = Run([with_analysis(n, mark, labels) if mark else node(n, labels)])
        r = T.release_task(PROJECT, f"PC-{n}", True, run=run)
        assert not r["ok"] and why in r["error"], r
        assert not any(c[:3] == ["gh", "issue", "edit"] for c in run.calls)


def test_release_unknown_task():
    assert "no task PC-9" in T.release_task(PROJECT, "PC-9", True, run=Run([node(1)]))["error"]


def test_cancel_dry_run_then_apply():
    run = Run([node(8, ["unmerged"])])
    r = T.cancel_task(PROJECT, "PC-8", run=run)
    assert r["ok"] and r["data"] == {"id": "PC-8", "before": ["unmerged"], "after": ["cancelled", "unmerged"], "closed_as": "not planned", "applied": False}
    assert not any(c[:3] in (["gh", "issue", "edit"], ["gh", "issue", "close"]) for c in run.calls)
    r = T.cancel_task(PROJECT, "PC-8", True, run=run)
    assert r["ok"] and r["data"]["applied"]
    assert ["gh", "issue", "edit", "8", "--repo", "own/cockpit", "--add-label", "cancelled"] in run.calls
    assert ["gh", "issue", "close", "8", "--repo", "own/cockpit", "--reason", "not planned"] in run.calls


def test_cancel_refused_for_a_task_that_is_over():
    for n, labels in ((1, ["merged"]), (2, ["failed"])):
        run = Run([node(n, labels)])
        r = T.cancel_task(PROJECT, f"PC-{n}", True, run=run)
        assert not r["ok"] and "can be cancelled" in r["error"]
        assert not any(c[:3] in (["gh", "issue", "edit"], ["gh", "issue", "close"]) for c in run.calls)
    assert "no task PC-9" in T.cancel_task(PROJECT, "PC-9", True, run=Run([node(1)]))["error"]


def test_close_only_a_merged_task():
    run = Run([node(3, ["merged"]), node(4, ["unmerged"])])
    r = T.close_task(PROJECT, "PC-3", run=run)
    assert r["ok"] and r["data"]["closed_as"] == "completed" and not r["data"]["applied"] and not any(c[:3] == ["gh", "issue", "close"] for c in run.calls)
    assert T.close_task(PROJECT, "PC-3", True, run=run)["ok"]
    assert ["gh", "issue", "close", "3", "--repo", "own/cockpit", "--reason", "completed"] in run.calls
    assert "can be closed" in T.close_task(PROJECT, "PC-4", True, run=run)["error"]


def test_close_an_answered_question_but_not_a_plain_embryo():
    run = Run([node(7, ["question", "type:decision"]), node(8, ["released"])])
    assert T.close_task(PROJECT, "PC-7", True, run=run)["ok"]
    assert ["gh", "issue", "close", "7", "--repo", "own/cockpit", "--reason", "completed"] in run.calls
    assert "can be closed" in T.close_task(PROJECT, "PC-8", True, run=run)["error"]
