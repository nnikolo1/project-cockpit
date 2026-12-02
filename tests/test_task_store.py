"""PC-199, cut-over 3: the page's task views and actions for a project whose setting `task_store` is `database` come from the workflow
database through the gate; a project on `github` is unchanged; the fallback to GitHub while the database file (or the project in it)
is missing. A temporary database and settings folder (CP_HOME, tests/conftest.py); no network: every gh call is a fake."""
import json

import pytest

import cockpit as C  # noqa: F401  (loads the viewer's modules as the server does)
from ckp.api import actions as A, context as X, fetch as F, gh as G, queue as Q, state as S, taskstore as TS
from ckp.core import tasks_model as M, workflow as W
from ckp.settings import files
from ckp.store import taskdb

DB_P = dict(name="dbproj", repo="own/dbproj", manager="own", project=None, git=None, modules=None, phases=None, code=None)
GH_P = dict(name="ghproj", repo="own/ghproj", manager="own", project=None, git=None, modules=None, phases=None, code=None)
MODELS = ["vendor-a-1", "vendor-b-2"]   # the lookup `model` of the test database, and one retired model
RETIRED = "vendor-old-0"
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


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
    conn.executemany("INSERT INTO model (name, retired) VALUES (?, ?)", [(m, 0) for m in MODELS] + [(RETIRED, 1)])
    for title, typ in (("one", "feature"), ("two", "feature"), ("ask", "question"), ("three", "bug")):
        assert W.file_task(conn, "DB", title, "text\n\n**Recommendation.** yes", typ, 2, "owner")["ok"]
    W.release(conn, "DB-2", "owner")
    assert W.add_dependency(conn, "DB-1", "DB-4", "owner")["ok"]
    assert W.record_job(conn, "DB-2", "w1", "2026-12-01T10:00:00Z", "2026-12-01T10:05:00Z", "failed", 1, 10, 5, 0, 0, actor="owner",
                        imported=True, model=MODELS[1], effort_level="high")["ok"]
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
    assert [(j["model"], j["effort_level"]) for j in t["jobs"]] == [(MODELS[1], "high")]   # what ran
    assert t["github"] == dict(branch="worker/DB-2", pulls=[dict(number=7, url="https://x/pull/7", state="MERGED", merge_commit="abc")], error=None)
    assert env.calls == [["pr", "list", "-R", "own/dbproj", "--head", "worker/DB-2", "--state", "all", "--json", "number,url,state,mergeCommit"]]
    with pytest.raises(ValueError):
        S.get_task(p_("dbproj"), "99", run=env)


def test_a_github_project_is_unchanged(env):
    st = S.get_state_served(p_("ghproj"))
    assert list(by_key(st)) == ["GH-1"] and "store" not in st["source"]


def test_the_controls_values_are_the_lookups_for_a_database_project_and_the_labels_for_a_github_one(env):
    """The mixed case: one page, a project on each store; each state carries the values its model and effort controls offer."""
    db, gh = S.get_state_served(p_("dbproj")), S.get_state_served(p_("ghproj"))
    assert db["levels"] == {"model": MODELS, "effort": EFFORTS}   # the retired model is not offered
    assert gh["levels"] == {"model": [], "effort": list(M.EFFORTS)}   # a GitHub project has no model lookup: the page offers the efforts only


def test_the_task_records_carry_the_request_and_no_class(env):
    assert act(action="levels", n=1, model=MODELS[0], effort="max")[0] == 200
    t = by_key(S.get_state_served(p_("dbproj")))
    assert t["DB-1"]["levels"] == {"model": MODELS[0], "effort": "max"} and t["DB-2"]["levels"] == {"model": None, "effort": None}
    assert not any(l in ("must", "nice") for x in t.values() for l in x["labels"])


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
    code, body = act(action="new", title="filed on the page", type="decision", parent=2, model=MODELS[1], effort="")
    assert code == 200 and body["msg"].startswith("task filed as an embryo: DB-5")
    t = gate_task("DB-5")
    assert (t["type"], t["parent_id"], t["model"], t["effort_level"], t["state"]) == ("question", "DB-2", MODELS[1], None, "embryo")
    assert "class" not in t
    assert act(action="new", title="no request", type="bug", cls="must")[0] == 200   # a class from an old page is ignored
    assert (gate_task("DB-6")["model"], gate_task("DB-6")["effort_level"]) == (None, None)


@pytest.mark.parametrize("form, error", [
    (dict(title="", type="bug"), "a title and a known type"),
    (dict(title="x", type="nope"), "a title and a known type"),
    (dict(title="x", type="bug", model="vendor-new-9"), "unknown model 'vendor-new-9'"),   # the gate would register it; the page offers the lookup only
    (dict(title="x", type="bug", model=RETIRED), "unknown model"),
    (dict(title="x", type="bug", effort="huge"), "unknown effort 'huge'"),
])
def test_new_task_refusals_write_nothing(env, form, error):
    code, body = act(action="new", **form)
    assert code == 400 and error in body["error"]
    conn = taskdb.open_db(TS.db_path())
    try:
        assert conn.execute("SELECT count(*) FROM task").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM model").fetchone()[0] == 3
    finally:
        conn.close()


@pytest.mark.ui_action("server:levels", "server:levels/refused")
def test_model_and_effort_through_the_gate(env):
    code, body = act(action="levels", n=1, model=MODELS[0], effort="max")
    assert code == 200 and body["msg"] == "DB-1: model vendor-a-1, effort max"
    assert (gate_task("DB-1")["model"], gate_task("DB-1")["effort_level"]) == (MODELS[0], "max")
    assert act(action="levels", n=1, effort="low")[1]["msg"] == "DB-1: model vendor-a-1, effort low"   # a level left out is kept
    assert act(action="levels", n=1, model="none", effort="")[1]["msg"] == "DB-1: model default, effort default"   # none clears
    assert act(action="levels", n=2, model=MODELS[1])[0] == 200   # released: still before WIP


def test_a_retired_model_stays_on_its_task_but_is_not_offered(env):
    conn = taskdb.open_db(TS.db_path())
    try:
        assert W.edit_task(conn, "DB-1", "owner", model=RETIRED)["ok"]
    finally:
        conn.close()
    assert act(action="levels", n=1, model=RETIRED, effort="high")[0] == 200 and gate_task("DB-1")["model"] == RETIRED
    assert act(action="levels", n=4, model=RETIRED)[0] == 400


@pytest.mark.parametrize("n, form, error", [
    (1, dict(model="huge"), "unknown model 'huge'"),
    (1, dict(effort="extreme"), "unknown effort 'extreme'"),
    (1, dict(), "nothing to set"),
    (3, dict(model=MODELS[0]), None),   # a question: its request may be set as well (the gate never starts it)
])
def test_model_and_effort_refusals(env, n, form, error):
    code, body = act(action="levels", n=n, **form)
    if error is None:
        assert code == 200
        return
    assert code == 400 and error in body["error"] and (gate_task("DB-1")["model"], gate_task("DB-1")["effort_level"]) == (None, None)


def test_model_and_effort_are_refused_once_the_task_has_started(env, monkeypatch):
    conn = taskdb.open_db(TS.db_path())
    try:
        monkeypatch.setattr(W, "_pending_deployments", lambda conn: [])
        assert W.move(conn, "DB-2", "wip", None)["ok"]
    finally:
        conn.close()
    code, body = act(action="levels", n=2, model=MODELS[0])
    assert code == 400 and "DB-2 is wip" in body["error"] and gate_task("DB-2")["model"] is None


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
