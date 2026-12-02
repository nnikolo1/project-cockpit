"""PC-199, cut-over 3: the page's task views and actions for a project whose setting `task_store` is `database` come from the workflow
database through the gate; a project on `github` is unchanged; the fallback to GitHub while the database file (or the project in it)
is missing. A temporary database and settings folder (CP_HOME, tests/conftest.py); no network: every gh call is a fake."""
import json

import pytest

import cockpit as C  # noqa: F401  (loads the viewer's modules as the server does)
from ckp.api import actions as A, context as X, fetch as F, gh as G, queue as Q, state as S, taskstore as TS
from ckp.core import workflow as W
from ckp.settings import files
from ckp.store import taskdb

DB_P = dict(name="dbproj", repo="own/dbproj", manager="own", project=None, git=None, modules=None, phases=None, code=None)
GH_P = dict(name="ghproj", repo="own/ghproj", manager="own", project=None, git=None, modules=None, phases=None, code=None)


def store(name, value):
    files.write(files.path("project", name), {"task_store": value})


class NoGitHub:
    """A gh runner that records the calls; only `pr list` (a task's GitHub data, by branch) is answered."""
    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["pr", "list"]:
            return json.dumps([{"number": 7, "url": "https://x/pull/7", "state": "MERGED", "mergeCommit": {"oid": "abc"}}])
        raise RuntimeError("no GitHub in this test")


@pytest.fixture
def env(monkeypatch):
    """Two projects: dbproj on the database (four tasks through the gate), ghproj on GitHub (a fake fetch)."""
    run = NoGitHub()
    monkeypatch.setattr(G, "run_gh", run)
    monkeypatch.setitem(X.CFG, "steer", True)
    monkeypatch.setattr(F, "fetch_module_deadlines", lambda p: {})
    monkeypatch.setattr(F, "fetch_project", lambda p: {})
    gh_issue = dict(number=1, id=1, title="[GH-1] on github", url="u", state="open", state_reason=None, created_at="2026-11-01T00:00:00Z",
                    closed_at=None, labels=["question"], assignees=[], parent=None, blocked_by=[], body="", author="own", comments=[])
    monkeypatch.setattr(F, "fetch_issues", lambda p: ([dict(gh_issue)], []) if p["name"] == "ghproj" else pytest.fail("GitHub read for " + p["name"]))
    X.register([dict(DB_P), dict(GH_P)], "dbproj")
    TS.db_path().parent.mkdir(parents=True)
    conn = taskdb.open_db(TS.db_path())
    W.add_project(conn, "DB", "dbproj", "own/dbproj", "owner")
    for title, typ in (("one", "feature"), ("two", "feature"), ("ask", "question"), ("three", "bug")):
        W.file_task(conn, "DB", title, "text\n\n**Recommendation.** yes", typ, "nice", 2, "owner")
    W.release(conn, "DB-2", "owner")
    W.add_dependency(conn, "DB-1", "DB-4", "blocks", "owner")
    W.record_job(conn, "DB-2", "w1", "2026-12-01T10:00:00Z", "2026-12-01T10:05:00Z", "failed", 1, 10, 5, 0, 0, actor="owner", imported=True)
    conn.close()
    store("dbproj", "database")
    yield run
    X.PROJECTS.clear()
    S.api_cache._cache.clear()


def p_(name):
    return X.proj(name)


def by_key(state):
    return {t["key"]: t for t in state["tasks"]}


# ---------- the setting and the fallback ----------
def test_the_default_is_github(env):
    assert TS.setting(p_("ghproj")) == "github" and TS.store_of(p_("ghproj")) is None
    assert TS.setting(p_("dbproj")) == "database" and TS.store_of(p_("dbproj")) == "DB"


def test_the_setting_is_read_at_each_use(env):
    store("dbproj", "github")
    with pytest.raises(BaseException):   # back on GitHub at once: the fake fetch refuses dbproj
        S.get_state(p=p_("dbproj"))
    store("dbproj", "database")
    assert "DB-1" in by_key(S.get_state(p=p_("dbproj")))


def test_falls_back_to_github_while_the_database_file_does_not_exist(env):
    TS.db_path().unlink()
    assert TS.store_of(p_("dbproj")) is None and not TS.db_path().exists()


def test_falls_back_to_github_when_the_database_lacks_the_project(env, monkeypatch):
    monkeypatch.setitem(X.PROJECTS["dbproj"], "repo", "own/other")
    assert TS.store_of(p_("dbproj")) is None


# ---------- the page's views of a database project ----------
def test_the_task_state_tree_stages_blockers_and_priorities_come_from_the_database(env):
    st = S.get_state_served(p_("dbproj"))
    t = by_key(st)
    assert {k: v["stage"] for k, v in t.items()} == {"DB-1": "embryo", "DB-2": "released", "DB-3": "embryo", "DB-4": "embryo"}
    assert t["DB-4"]["blockedBy"] == ["DB-1"] and t["DB-2"]["prio"] == 2 and t["DB-2"]["used"] == 15 and t["DB-2"]["jobs"] == 1
    assert [k for k, v in t.items() if v["pick"]] == ["DB-2"]
    assert st["source"]["store"] == "database" and not st["steerBlock"] and env.calls == []
    assert [(e["key"], e["text"], e["actor"]) for e in st["events"] if e["key"] == "DB-2"] == [("DB-2", "released", "owner"), ("DB-2", "filed", "owner")]


def test_the_question_list_of_a_database_project_and_the_mixed_case(env):
    q = S.build_questions()
    assert [(x["project"], x["key"]) for x in q["questions"]] == [("ghproj", "GH-1"), ("dbproj", "DB-3")]
    assert q["questions"][1]["recommendation"] == "yes" and q["counts"] == {"ghproj": 1, "dbproj": 1}


def test_the_task_queue_poll_shows_the_database_tasks(env):
    out = Q.get_queue_poll(p_("dbproj"))
    assert out["error"] is None and sorted(by_key(out["state"])) == ["DB-1", "DB-2", "DB-3", "DB-4"]


def test_the_task_page_has_the_gates_history_jobs_and_the_branchs_pull_request(env):
    t = S.get_task(p_("dbproj"), "2", run=env)
    assert (t["n"], t["stage"], t["title"]) == (2, "released", "two")
    assert [h["to_state"] for h in t["history"]] == [None, "released"] and [j["outcome"] for j in t["jobs"]] == ["failed"]
    assert t["github"] == dict(branch="worker/DB-2", pulls=[dict(number=7, url="https://x/pull/7", state="MERGED", merge_commit="abc")], error=None)
    assert env.calls == [["pr", "list", "-R", "own/dbproj", "--head", "worker/DB-2", "--state", "all", "--json", "number,url,state,mergeCommit"]]
    with pytest.raises(ValueError):
        S.get_task(p_("dbproj"), "99", run=env)


def test_a_github_project_is_unchanged(env):
    st = S.get_state_served(p_("ghproj"))
    assert list(by_key(st)) == ["GH-1"] and "store" not in st["source"]


# ---------- the page's actions on a database project ----------
def act(**form):
    code, body = A.do_act(dict(form, project="dbproj"))
    return code, body


def gate_task(tid):
    conn = taskdb.open_db(TS.db_path())
    try:
        return W.get_task(conn, tid)["data"]
    finally:
        conn.close()


@pytest.mark.ui_action("server:release", "server:release/refused")
def test_release_through_the_gate(env):
    code, body = act(action="release", n=1, p="1", d="2026-12-24")
    assert code == 200 and body["msg"] == "DB-1 released as P1, deadline 2026-12-24"
    t = gate_task("DB-1")
    assert (t["state"], t["priority"], t["deadline"]) == ("released", 1, "2026-12-24")
    assert by_key(body["state"])["DB-1"]["stage"] == "released" and env.calls == []
    assert act(action="release", n=2, p="1")[0] == 400 and act(action="release", n=1, p="P9")[0] == 400


@pytest.mark.ui_action("server:change", "server:change/refused")
def test_change_priority_and_deadline(env):
    assert act(action="change", n=2, p="3", d="2026-12-30")[0] == 200
    assert (gate_task("DB-2")["priority"], gate_task("DB-2")["deadline"]) == (3, "2026-12-30")
    assert act(action="change", n=2, d="")[0] == 200 and gate_task("DB-2")["deadline"] is None
    assert act(action="change", n=1, p="1")[0] == 400


@pytest.mark.ui_action("server:cancel", "server:cancel/refused")
def test_cancel(env):
    assert act(action="cancel", n=4)[0] == 200 and gate_task("DB-4")["state"] == "cancelled"
    assert act(action="cancel", n=4)[0] == 400


@pytest.mark.ui_action("server:block", "server:block/refused", "server:unblock", "server:unblock/refused")
def test_block_and_unblock(env):
    assert act(action="block", n=2, b=3)[0] == 200 and gate_task("DB-2")["blocked"]
    assert act(action="block", n=2, b=3)[0] == 400   # the gate refuses a duplicate
    assert act(action="unblock", n=2, b=3)[0] == 200 and not gate_task("DB-2")["blocked"]
    assert act(action="unblock", n=2, b=3)[0] == 400 and act(action="block", n=2, b=2)[0] == 400


@pytest.mark.ui_action("server:edit", "server:edit/refused")
def test_edit_text(env):
    assert act(action="edit", n=1, title="one, better", body="new text")[0] == 200
    assert (gate_task("DB-1")["title"], gate_task("DB-1")["description"]) == ("one, better", "new text\n")
    assert act(action="edit", n=1, title="", body="x")[0] == 400
    act(action="cancel", n=1)
    assert act(action="edit", n=1, title="t", body="x")[0] == 400


@pytest.mark.ui_action("server:new", "server:new/refused")
def test_new_task_is_filed_through_the_gate(env):
    code, body = act(action="new", title="filed on the page", type="decision", cls="must", parent=2, model="strong")
    assert code == 200 and body["msg"].startswith("task filed as an embryo: DB-5")
    t = gate_task("DB-5")
    assert (t["type"], t["class"], t["parent_id"], t["model_level"], t["state"]) == ("question", "must", "DB-2", "strong", "embryo")
    assert act(action="new", title="", type="bug")[0] == 400 and act(action="new", title="x", type="nope")[0] == 400


@pytest.mark.ui_action("server:levels", "server:levels/refused")
def test_levels_through_the_function_of_ckp_task_set(env):
    code, body = act(action="levels", n=1, model="cheap", effort="max")
    assert code == 200 and body["msg"] == "DB-1 levels: model cheap, effort max"
    assert (gate_task("DB-1")["model_level"], gate_task("DB-1")["effort_level"]) == ("cheap", "max")
    assert act(action="levels", n=1, model="huge")[0] == 400


@pytest.mark.ui_action("server:accept/refused", "server:take/refused")
def test_the_github_only_task_actions_are_refused_for_a_database_project(env):
    for form in (dict(action="accept", n=1, id="p1"), dict(action="take", n=2)):
        code, body = act(**form)
        assert code == 400 and "not offered" in body["error"]


def test_the_module_deadline_stays_on_github(env, monkeypatch):
    monkeypatch.setattr(A, "execute", lambda ops, run=None: [{} for _ in ops])
    code, body = act(action="moddl", module="nope", d="2026-12-24")
    assert code == 400 and "unknown module" in body["error"]


def test_a_database_action_is_not_blocked_by_a_github_pause(env, monkeypatch):
    monkeypatch.setitem(G._gh_pause, "until", 4e9)
    assert S.steer_block(p_("dbproj")) is None and S.steer_block(p_("ghproj"))
    assert act(action="cancel", n=4)[0] == 200


def test_an_interrupted_action_is_read_back_from_the_database(env):
    assert A.applied_now(dict(action="release", n=1, project="dbproj"), env) is False
    act(action="release", n=1, p="2")
    assert A.applied_now(dict(action="release", n=1, project="dbproj"), env) is True
    assert A.applied_now(dict(action="cancel", n=1, project="dbproj"), env) is False and env.calls == []
