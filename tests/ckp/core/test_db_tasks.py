"""PC-199, ERM baseline 5 of 6: the page's records from the workflow database equal those from the GraphQL fetch for the same tasks (a
temporary database, no network): the GraphQL fixture (without class: the baseline has none) is derived as the page derives it and
written through the gate as the import writes it (the creation note `imported from <repo>#<n>`, the state's moves), then read back by
the adapter ckp/core/db_tasks.py. The request model and effort of a task and the lookups the page's controls offer."""
import datetime as dt

import pytest

import logic as L
from ckp.core import db_tasks as D, tasks_model as M, workflow as W
from ckp.store import taskdb

PROJECT = {"name": "cp", "repo": "own/cockpit", "short": "PC"}
MANAGER = "own"
T1, T2, T3 = "2026-11-21T10:00:00Z", "2026-11-22T10:00:00Z", "2026-11-23T10:00:00Z"
BODY = "The work.\n\n**Recommendation.** Take option A.\n"


def ev(name, t, kind="LabeledEvent"):
    return {"__typename": kind, "createdAt": t, "actor": {"login": MANAGER}, "label": {"name": name}}


def node(number, labels=(), events=(), state="OPEN", reason=None, closed=None, parent=None, blockers=()):
    return {"number": number, "databaseId": 100 + number, "title": f"[PC-{number}] title {number}", "url": f"https://x/{number}", "body": BODY,
            "state": state, "stateReason": reason, "createdAt": f"2026-11-{number:02d}T08:00:00Z", "updatedAt": None, "closedAt": closed,
            "author": {"login": MANAGER}, "labels": {"nodes": [{"name": x} for x in labels]}, "assignees": {"nodes": []},
            "parent": {"number": parent} if parent else None, "blockedBy": {"nodes": [{"number": b} for b in blockers]},
            "comments": {"nodes": []}, "timelineItems": {"nodes": list(events)}}


BASE = ["type:feature", "P2"]
P2 = ev("P2", T1)
NODES = [
    node(1, BASE, [P2]),
    node(2, BASE + ["released", "module:taskqueue"], [P2, ev("released", T1)]),
    node(3, BASE + ["released", "wip"], [P2, ev("released", T1), ev("wip", T2)]),
    node(4, BASE + ["released", "unmerged"], [P2, ev("released", T1), ev("wip", T2), ev("unmerged", T3)]),
    # PC-5 (merged) and PC-6 (cancelled) are closed: the import leaves closed tasks out (owner, 2026-12-02), so this parity fixture has none
    node(7, BASE + ["released", "failed"], [P2, ev("released", T1), ev("failed", T2)]),
    node(8, ["question", "type:decision", "P2"], [P2]),
    node(9, BASE, [P2], parent=2),
    node(10, BASE + ["released"], [P2, ev("released", T1)], blockers=(2,)),
    node(11, ["type:feature", "due:2026-12-24", "P1", "released"], [ev("P1", T1), ev("due:2026-12-24", T2), ev("released", T2)], parent=2),
    node(12, BASE + ["released"], [P2, ev("released", T1)]),
]
MOVES = {"embryo": [], "released": [("released", "owner")], "wip": [("released", "owner"), ("wip", None)],
         "unmerged": [("released", "owner"), ("wip", None), ("unmerged", None)], "failed": [("released", "owner"), ("wip", None), ("failed", None)]}


def github_raw():
    return [M.norm_issue(n) for n in NODES], [e for n in NODES for e in M.norm_events(n)]


def ok(r):
    assert r["ok"], r["error"]
    return r["data"]


def imported(tmp_path):
    """The fixture's tasks, derived as the page derives them, written through the gate -> the open connection."""
    conn = taskdb.open_db(tmp_path / "w.db")
    ok(W.add_project(conn, "PC", "cp", PROJECT["repo"], "owner"))
    tasks = derived(*github_raw())
    for t in sorted(tasks, key=lambda t: (t["parent"] is not None, t["number"])):   # a parent before its children
        ok(W.file_task(conn, "PC", t["title"], BODY, {"decision": "question"}.get(t["type"], t["type"]), t["prio"], "owner", module=t["module"] or None,
                       deadline=t["deadline"], parent=f"PC-{t['parent'][3:]}" if t["parent"] else None, number=t["number"], at=t["created"],
                       detail=f"imported from {PROJECT['repo']}#{t['number']} (fixture)"))
        for to, actor in MOVES[t["stage"]]:
            ok(W.move(conn, t["key"], to, actor))
    for t in tasks:
        for b in t["blockedBy"]:
            ok(W.add_dependency(conn, b, t["key"], "owner"))
    return conn


def derived(issues, events):
    return L.derive(issues, events, {}, MANAGER, [], True)[0]


@pytest.fixture
def both(tmp_path):
    gh_issues, gh_events = github_raw()
    raw = D.raw_copy(imported(tmp_path), "PC", PROJECT["repo"], MANAGER)
    return (gh_issues, derived(gh_issues, gh_events)), (raw["issues"], derived(raw["issues"], raw["events"]), raw)


def test_the_adapters_records_have_the_shape_of_the_graphql_fetch(both):
    (gh_issues, _), (db_issues, _, _) = both
    assert [i["number"] for i in db_issues] == sorted(i["number"] for i in gh_issues)
    assert all(set(i) == set(gh_issues[0]) for i in db_issues)


def test_stage_counts_tree_blocked_flags_and_priorities_equal_those_from_github(both):
    (_, gh), (_, db, _) = both
    count = lambda ts: {s: sum(t["stage"] == s for t in ts) for s in L.STAGES}
    assert count(db) == count(gh)
    by_gh, by_db = {t["key"]: t for t in gh}, {t["key"]: t for t in db}
    assert set(by_db) == set(by_gh)
    for k, t in by_gh.items():
        d = by_db[k]
        assert (d["title"], d["stage"], d["parent"], sorted(d["blockedBy"]), d["prio"], d["deadline"], d["cls"], d["module"]) == \
               (t["title"], t["stage"], t["parent"], sorted(t["blockedBy"]), t["prio"], t["deadline"], t["cls"], t["module"]), k
        assert M.is_blocked(d, by_db) == M.is_blocked(t, by_gh), k
        assert d["flags"] == [] and d["closed"] is not None if d["stage"] in ("merged", "cancelled") else d["closed"] is None
    assert M.is_blocked(by_db["PC-10"], by_db) and not M.is_blocked(by_db["PC-12"], by_db)


def test_the_question_list_equals_the_one_from_github(both):
    (gh_issues, _), (db_issues, _, _) = both
    strip = lambda qs: [(q["key"], q["title"], q["recommendation"]) for q in qs]
    assert strip(M.parse_questions(db_issues, "cp")) == strip(M.parse_questions(gh_issues, "cp")) == [("PC-8", "title 8", "Take option A.")]


def test_only_released_unblocked_database_tasks_are_picked_never_an_old_embryo_or_a_question(both):
    _, (_, db, _) = both
    now = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)   # long after the embryos' creation: no age releases one here
    picked = M.pickable([dict(t, store="database") for t in db], now)
    assert picked == {"PC-2", "PC-11", "PC-12"}   # PC-10 is blocked by PC-2; PC-1 and PC-9 are embryos; PC-8 a question


def test_the_history_is_the_gates_with_its_actors(both):
    _, (_, _, raw) = both
    evs = [e for e in D.history_events(raw["histories"], "PC") if e["key"] == "PC-3"]
    assert [e["text"] for e in evs] == ["state wip", "released", "filed"]
    assert [e["actor"] for e in evs] == ["Dispatcher", "owner", "import"]


def test_a_task_filed_on_the_database_links_its_branch_and_counts_its_jobs(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    W.add_project(conn, "PC", "cp", "own/cockpit", "owner")
    tid = ok(W.file_task(conn, "PC", "new", "text", "feature", 2, "owner"))["task_id"]
    ok(W.record_job(conn, tid, "w1", "2026-12-01T10:00:00Z", "2026-12-01T10:10:00Z", "unmerged", 3, 100, 20, 0, 0, actor=None,
                    model="vendor-model-1", effort_level="high"))
    raw = D.raw_copy(conn, "PC", "own/cockpit", MANAGER)
    assert raw["issues"][0]["url"] == f"https://github.com/own/cockpit/tree/worker/{tid}"
    assert raw["project"] == {1: {"used": 120, "jobs": 1}}
    assert [e["actor"] for e in D.history_events(raw["histories"], "PC")] == ["owner"]
    t = derived(raw["issues"], raw["events"])[0]
    assert (t["stage"], t["prio"], t["levels"]) == ("embryo", 2, {"model": None, "effort": None})


# ---------- the baseline: no class, blockers only, the request and the lookups ----------
def test_no_class_reaches_the_page_and_every_task_ranks_as_the_default(both):
    _, (db_issues, db, _) = both
    assert not any(l in ("must", "nice") for i in db_issues for l in i["labels"])
    assert {t["cls"] for t in db} == {"nice"}


def test_a_blocker_is_the_only_dependency_and_a_blocker_of_another_project_is_left_out(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    ok(W.add_project(conn, "PC", "cp", "own/cockpit", "owner"))
    ok(W.add_project(conn, "XY", "other", "own/other", "owner"))
    for pid in ("PC", "PC", "XY"):
        ok(W.file_task(conn, pid, "t", "", "bug", 2, "owner"))
    ok(W.add_dependency(conn, "PC-1", "PC-2", "owner"))
    ok(W.add_dependency(conn, "XY-1", "PC-2", "owner"))
    raw = D.raw_copy(conn, "PC", "own/cockpit", MANAGER)
    assert [i["blocked_by"] for i in raw["issues"]] == [[], [1]]


def test_the_request_model_and_effort_of_a_task_are_its_levels(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    ok(W.add_project(conn, "PC", "cp", "own/cockpit", "owner"))
    ok(W.file_task(conn, "PC", "both", "", "bug", 2, "owner", model="vendor-model-1", effort_level="xhigh"))
    ok(W.file_task(conn, "PC", "effort only", "", "bug", 2, "owner", effort_level="low"))
    raw = D.raw_copy(conn, "PC", "own/cockpit", MANAGER)
    ts = derived(raw["issues"], raw["events"])
    assert [t["levels"] for t in ts] == [{"model": "vendor-model-1", "effort": "xhigh"}, {"model": None, "effort": "low"}]


def test_the_lookups_offer_the_models_not_retired_and_the_efforts_in_their_order(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    assert D.lookups(conn) == {"model": [], "effort": ["low", "medium", "high", "xhigh", "max"]}
    conn.executemany("INSERT INTO model (name, retired) VALUES (?, ?)", [("vendor-b", 0), ("vendor-a", 0), ("vendor-old", 1)])
    assert D.lookups(conn)["model"] == ["vendor-a", "vendor-b"]
