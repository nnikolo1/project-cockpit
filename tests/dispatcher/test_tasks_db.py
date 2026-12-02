"""PC-197, cut-over 1: the Dispatcher's task source over the gate (ckp/queue/tasks_db.py) and the setting task_store that chooses it per
project; PC-204: the ERM baseline (no class, dependency rows are blockers without a type, the request's model and effort on the Task).
A temporary database, fake gh and git, no network."""
import datetime as dt
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_core import World  # noqa: E402
from test_tasks import Gh, node  # noqa: E402
from test_tasks_projects import MultiGh  # noqa: E402

from ckp.core import workflow as W  # noqa: E402
from ckp.queue import core, tasks as T, tasks_db as D  # noqa: E402
from ckp.settings import files  # noqa: E402
from ckp.store import taskdb  # noqa: E402

NOW = dt.datetime(2026, 12, 2, 12, tzinfo=dt.timezone.utc)
T0 = "2026-12-01T10:00:00Z"


def ok(r):
    assert r["ok"], r
    return r["data"]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "w.db"
    conn = taskdb.open_db(path)
    ok(W.add_project(conn, "PC", "cockpit", "own/project-cockpit", "owner"))
    ok(W.add_project(conn, "XY", "other", "own/other", "owner"))
    conn.close()
    return str(path)


def gate(db, fn, *args, **kw):
    conn = taskdb.open_db(db)
    try:
        return fn(conn, *args, **kw)
    finally:
        conn.close()


def file(db, n, project="PC", type="feature", priority=2, deadline=None, state="released", parent=None, **kw):
    tid = ok(gate(db, W.file_task, project, f"title {n}", "text", type, priority, "owner", number=n, deadline=deadline, at=T0,
                  parent=parent, **kw))["task_id"]
    if state != "embryo":
        ok(gate(db, W.release, tid, "owner"))
    if state in ("wip", "unmerged", "failed"):
        ok(gate(db, W.move, tid, "wip", None))
    if state in ("unmerged", "failed"):
        ok(gate(db, W.move, tid, state, None))
    return tid


def state(db, tid):
    return ok(gate(db, W.get_task, tid))["state"]


def source(db, git=None, project="PC", repo="own/project-cockpit"):
    return D.DatabaseTasks(project, repo, git or (lambda a, c: ""), "/repo", db, now=lambda: NOW)


def use_database(config, project):
    files.write(files.path("project", project, config), {"task_store": "database"})


# --- released(): parity with GitHubTasks ---
def test_the_same_tasks_give_the_same_ranked_released_list_from_both_sources(db):
    """GitHub tasks without a `must` label: the database has no class, so the two sources rank the same tasks the same way."""
    gh = Gh([
        node(1, ["P1", "due:2026-12-10"], events=["P1", "due:2026-12-10"]),
        node(2),
        node(3, ["P1"], events=["P1"]),
        node(4, blocked=[2]),
        node(5, ["question"]),
        node(6, ["wip"]),
        node(7, ["due:2026-12-05"], events=["due:2026-12-05"]),
        node(8, ["P3"], events=["P3"]),
        node(9, ["merged"]),
    ])
    for n, kw in ((1, dict(priority=1, deadline="2026-12-10")), (2, {}), (3, dict(priority=1)), (4, {}),
                  (5, dict(type="question")), (6, dict(state="wip")), (7, dict(deadline="2026-12-05")), (8, dict(priority=3)),
                  (9, dict(state="unmerged"))):
        file(db, n, **kw)
    ok(gate(db, W.add_dependency, "PC-2", "PC-4", "owner"))
    github = T.GitHubTasks("own/project-cockpit", gh, lambda a, c: "", "/repo", short="PC", now=lambda: NOW)

    def view(ts):
        return [(t.id, t.number, t.title, t.priority, t.due, t.unblocks, t.must, t.blocked, t.project, t.repo) for t in ts]
    want = D.rank([t for t in github.released() if not t.blocked])
    got = source(db).released()
    assert view(got) == view(want)
    assert [t.id for t in got] == ["PC-1", "PC-3", "PC-7", "PC-2", "PC-8"]   # priority, deadline, unblocks, number
    assert all(t.store == "database" and t.type == "feature" and not t.must for t in got)
    projects = T.ProjectsTasks([{"short": "PC", "repo": "own/project-cockpit", "repo_dir": "/c"}], MultiGh({"project-cockpit": gh.nodes}),
                               lambda a, c: "")
    assert [t.id for t in projects.released() if not t.blocked] == [t.id for t in got]   # the multi-project order of GitHub's tasks


def test_the_ranking_is_priority_deadline_unblocks_then_number_and_never_reads_a_class(db):
    file(db, 5)
    file(db, 3)
    file(db, 4)                                  # unblocks PC-9, an open embryo
    file(db, 9, state="embryo")
    ok(gate(db, W.add_dependency, "PC-4", "PC-9", "owner"))
    file(db, 6, priority=1)
    file(db, 7, deadline="2026-12-20")
    got = source(db).released()
    assert [(t.id, t.unblocks) for t in got] == [("PC-6", 0), ("PC-7", 0), ("PC-4", 1), ("PC-3", 0), ("PC-5", 0)]
    assert [t.id for t in D.rank(reversed(got))] == [t.id for t in got]
    conn = taskdb.open_db(db)
    task_cols = {r[1] for r in conn.execute("PRAGMA table_info(task)")}
    dep_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_dependency)")}
    conn.close()
    assert "class" not in task_cols and dep_cols == {"task1_id", "task2_id"}   # the baseline the ranking runs on


def test_released_carries_type_and_the_requested_model_and_effort_and_the_parents_deadline(db):
    file(db, 1, deadline="2026-12-24", state="embryo")
    file(db, 2, parent="PC-1", type="research", model="claude-opus-5-5", effort_level="high")
    file(db, 3, type="deployment", state="embryo")
    t, = source(db).released()
    assert (t.id, t.type, t.model, t.effort_level, t.due, t.text) == ("PC-2", "research", "claude-opus-5-5", "high", "2026-12-24", "text")


def test_each_level_of_the_request_is_nullable_on_its_own_and_a_release_sets_them(db):
    file(db, 1, model="claude-sonnet-5-5")
    file(db, 2, effort_level="xhigh")
    file(db, 3)
    tid = file(db, 4, state="embryo")
    ok(gate(db, W.release, tid, "owner", model="claude-haiku-5-5", effort_level="low"))
    got = {t.id: (t.model, t.effort_level) for t in source(db).released()}
    assert got == {"PC-1": ("claude-sonnet-5-5", None), "PC-2": (None, "xhigh"), "PC-3": (None, None), "PC-4": ("claude-haiku-5-5", "low")}


def test_released_lists_one_project_only_and_releases_aged_embryos(db):
    file(db, 1, project="XY")
    file(db, 2, state="embryo")   # filed at T0, a day before NOW: stays an embryo
    assert source(db).released() == []
    assert [t.id for t in D.DatabaseTasks("PC", "r", None, "/r", db, now=lambda: NOW + dt.timedelta(days=10)).released()] == ["PC-2"]
    assert state(db, "PC-2") == "released"


def test_an_unknown_project_is_refused(db):
    with pytest.raises(T.Refused, match="unknown project"):
        source(db, project="ZZ").released()


# --- set_state, requeue ---
@pytest.mark.parametrize("start, to", [("released", "wip"), ("wip", "unmerged"), ("wip", "failed")])
def test_every_set_state_move_of_the_dispatcher(db, start, to):
    tid = file(db, 1, state=start)
    source(db).set_state(tid, to)
    assert state(db, tid) == to
    source(db).set_state(tid, to)   # the same state again is no change
    assert [e["detail"] for e in ok(gate(db, W.history, tid))][-1] == f"by the Dispatcher: {to}"


@pytest.mark.parametrize("start, to", [("released", "unmerged"), ("released", "failed"), ("failed", "wip"), ("unmerged", "failed")])
def test_set_state_refuses_what_the_gate_refuses(db, start, to):
    tid = file(db, 1, state=start)
    with pytest.raises(T.Refused, match="may not move"):
        source(db).set_state(tid, to)
    assert state(db, tid) == start


def test_set_state_rejects_states_that_are_not_the_dispatchers_and_other_projects_tasks(db):
    tid = file(db, 1)
    for bad in ("merged", "released", "cancelled", "x"):
        with pytest.raises(ValueError, match="unknown state"):
            source(db).set_state(tid, bad)
    with pytest.raises(ValueError, match="not a task of PC"):
        source(db).set_state("XY-1", "wip")


def test_unknown_task(db):
    with pytest.raises(T.Refused, match="unknown task 'PC-99'"):
        source(db).set_state("PC-99", "wip")
    with pytest.raises(T.Refused, match="unknown task"):
        source(db).requeue("PC-99")


def test_a_pending_deployment_refuses_every_start(db):
    tid = file(db, 1)
    file(db, 2, project="XY", type="deployment")   # in any project
    with pytest.raises(T.Refused, match="deployment is pending"):
        source(db).set_state(tid, "wip")
    assert state(db, tid) == "released"


def test_requeue_of_a_released_task_changes_nothing(db):
    tid = file(db, 1)
    source(db).requeue(tid)
    assert state(db, tid) == "released"


def test_requeue_of_a_wip_task_takes_the_gates_failed_to_released_move(db):
    """The transition table (migration 0001) has no failed -> released move for the Dispatcher: the gate refuses the second step and the
    task stays failed until a transition row for it exists (an open question to the owner, PC-197)."""
    tid = file(db, 1, state="wip")
    conn = taskdb.open_db(db)
    allowed = conn.execute("SELECT 1 FROM transition WHERE from_state='failed' AND to_state='released' AND actor IS NULL").fetchone()
    conn.close()
    if allowed:
        source(db).requeue(tid)
        assert state(db, tid) == "released"
    else:
        with pytest.raises(T.Refused, match="may not move a task from failed to released"):
            source(db).requeue(tid)
        assert state(db, tid) == "failed"


# --- reconcile_wip, fetch_branch: the shared branch logic ---
def test_reconcile_wip_as_github_tasks(db):
    for n in (1, 2, 3):
        file(db, n, state="wip")
    file(db, 4, project="XY", state="wip")
    git = lambda args, cwd: "abc\n" if args[-1] == "refs/heads/worker/PC-2" else ""   # noqa: E731
    done = source(db, git).reconcile_wip({"PC-1"})
    assert done == [("PC-2", "wip with no Worker -> unmerged"), ("PC-3", "wip with no Worker -> failed")]
    assert [state(db, t) for t in ("PC-1", "PC-2", "PC-3", "XY-4")] == ["wip", "unmerged", "failed", "wip"]
    assert "reconciliation, PC-98" in ok(gate(db, W.history, "PC-3"))[-1]["detail"]


def test_fetch_branch_is_the_shared_code(db):
    calls = []
    src = source(db, lambda a, c: calls.append((a, c)) or "")
    src.fetch_branch("PC-5", "/b/result.bundle", "worker/PC-5")
    assert calls == [(["fetch", "/b/result.bundle", "+refs/heads/worker/PC-5:refs/heads/worker/PC-5"], "/repo")]
    assert D.DatabaseTasks.fetch_branch is T.GitHubTasks.fetch_branch is T.Branches.fetch_branch
    with pytest.raises(ValueError):
        src.fetch_branch("XY-5", "/b", "worker/XY-5")


# --- the setting, the factory, the fallback ---
def test_task_store_reads_the_project_then_the_global_file_and_falls_back_without_a_database(db, tmp_path):
    cfg = tmp_path / "config"
    assert D.task_store("PC", db, cfg) == "github"                      # the default
    files.write(files.path("global", None, cfg), {"task_store": "database"})
    assert D.task_store("PC", db, cfg) == "database"                    # the global value
    files.write(files.path("project", "PC", cfg), {"task_store": "github"})
    assert D.task_store("PC", db, cfg) == "github"                      # the project's override
    assert D.task_store("XY", str(tmp_path / "none.db"), cfg) == "github"   # no database file
    assert D.task_store("XY", None, cfg) == "github"


def test_an_unreadable_setting_raises_rather_than_guess(tmp_path):
    cfg = tmp_path / "config"
    (cfg / "projects").mkdir(parents=True)
    (cfg / "projects" / "PC.json").write_text("not json")
    with pytest.raises(ValueError, match="task_store cannot be read"):
        D.task_store("PC", "/x.db", cfg)


def test_the_factory_chooses_per_project_and_falls_back_when_no_database_exists(db, tmp_path):
    cfg = tmp_path / "config"
    use_database(cfg, "PC")
    two = {"projects": [{"short": "PC", "repo": "own/project-cockpit", "repo_dir": "/c"}, {"short": "XY", "repo": "own/other", "repo_dir": "/x"}]}
    tasks, _, _ = core.build_tasks(two, None, None, None, None, db=db, config=cfg)
    assert isinstance(tasks.sources["PC"].source(), D.DatabaseTasks) and isinstance(tasks.sources["XY"].source(), T.GitHubTasks)
    tasks, _, _ = core.build_tasks(two, None, None, None, None, db=str(tmp_path / "none.db"), config=cfg)
    assert isinstance(tasks.sources["PC"].source(), T.GitHubTasks)
    assert not (tmp_path / "none.db").exists()                          # the fallback never creates a database
    one, _, _ = core.build_tasks({}, "own/PC", "/c", None, None, db=db, config=cfg)
    assert isinstance(one.source(), D.DatabaseTasks)
    plain, _, _ = core.build_tasks({}, "own/PC", "/c", None, None)
    assert isinstance(plain, T.GitHubTasks)                             # no database given: today's source


def test_the_setting_is_read_at_each_call(db, tmp_path):
    cfg = tmp_path / "config"
    file(db, 1)
    gh = MultiGh({"project-cockpit": [node(7)]})
    tasks = T.ProjectsTasks([{"short": "PC", "repo": "own/project-cockpit", "repo_dir": "/c"}], gh, lambda a, c: "", db=db, config=cfg)
    assert [t.id for t in tasks.released()] == ["PC-7"]
    use_database(cfg, "PC")
    assert [t.id for t in tasks.released()] == ["PC-1"]


def test_a_mixed_run_one_project_on_each_store(db, tmp_path):
    cfg = tmp_path / "config"
    use_database(cfg, "PC")
    file(db, 1, priority=1)
    gh = MultiGh({"project-cockpit": [node(50, ["P1"], events=["P1"])], "other": [node(3)]})
    projects = [{"short": "PC", "repo": "own/project-cockpit", "repo_dir": "/c"}, {"short": "XY", "repo": "own/other", "repo_dir": "/x"}]
    tasks = T.ProjectsTasks(projects, gh, lambda a, c: "", first=("PC",), db=db, config=cfg)
    got = tasks.released()
    assert [(t.id, t.store) for t in got] == [("PC-1", "database"), ("XY-3", "github")]
    tasks.set_state("PC-1", "wip")
    tasks.set_state("XY-3", "wip")
    assert state(db, "PC-1") == "wip"
    assert gh.repos_queried() == {"other"}                              # the database project is never read from GitHub
    assert not any("project-cockpit" in " ".join(c) for c in gh.calls)
    assert ["issue", "edit", "3", "-R", "own/other", "--add-label", "wip"] in gh.calls


# --- the Dispatcher over the database ---
class Firing(World):
    """The Dispatcher's firing with a DatabaseTasks over a temporary database."""

    def __init__(self, tmp_path, db):
        super().__init__(tmp_path)
        self.tasks = source(db)


def test_the_dispatcher_starts_a_database_task_by_moving_it_to_wip(tmp_path, db):
    tid = file(db, 1)
    w = Firing(tmp_path, db)
    assert w.fire().startswith(f"started worker1 on {tid}")
    assert state(db, tid) == "wip"


def test_a_pending_deployment_skips_the_firings_start_and_does_not_fail_the_task(tmp_path, db):
    tid = file(db, 1)
    file(db, 2, type="deployment")
    w = Firing(tmp_path, db)
    did = w.fire()
    assert did.startswith(f"skipped: start of {tid} refused") and "deployment is pending" in did
    assert state(db, tid) == "released" and w.plog.failures == [] and w.runtime.launched == []


def test_a_refused_requeue_does_not_abort_the_firing(tmp_path):
    w = World(tmp_path)

    class Final(type(w.tasks)):
        def requeue(self, tid):
            raise T.Refused("may not move")
    w.tasks = Final()
    d = w.dispatcher()
    st = {"workers": {"worker1": {"task_id": "x-1", "folder": "f", "pid": 1}}}
    d._requeue(st, "worker1", st["workers"]["worker1"], "refused")
    assert st["workers"] == {}
