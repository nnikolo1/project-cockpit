"""`ckp deploy --task` (PC-177): a deployment to production is applied only for a released task of type deployment; its end moves
the task (success to merged, failure or rollback to failed) with the deploy log's line as the detail. The real core runs with a fake
adapter, a fake release store and a fake task store; no network, no git."""
import json

import pytest

from ckp import cli
from ckp.core import deploy as core
from ckp.store import env as store_env, layout

PROJECT, TAG = "cockpit", "v2026.12.02-1"


class FakeTaskStore:
    def __init__(self, *tasks):
        self.tasks = {t["task_id"]: dict(t) for t in tasks}
        self.moves = []

    def task(self, task_id):
        t = self.tasks.get(task_id)
        return dict(t) if t else None

    def move(self, task_id, to_state, detail):
        self.moves.append((task_id, to_state, detail))
        self.tasks[task_id]["state"] = to_state


def task(task_id="PC-200", type="deployment", state="released", project_id="PC", project=PROJECT,
         text=f"Deploy {TAG} to production.\nenvironment: production"):
    return dict(task_id=task_id, project_id=project_id, project=project, type=type, state=state, title="Deploy", description=text)


class FakeAdapter:
    def __init__(self, tmp_path, healthy=True, selftest=True):
        self.healthy, self.selftest_ok, self.lock_path = healthy, selftest, tmp_path / "deploy.lock"
        self.records, self.published = [], []

    def facts(self, project, tag, env):
        return dict(clean=True, tests_green=True, ahead_of_live=True, deploy_running=False, ci_ok=None, problems_open=None,
                    rollback_target=True, installed=False)

    def changed_paths(self, project, tag):
        return []

    def running_workers(self):
        return []

    def fetch(self, tag):
        return "tree"

    def selftest(self, tree):
        return self.selftest_ok, "selftest"

    def restart(self, project, env):
        return True, "restarted"

    def health(self, env):
        return self.healthy, "health"

    def record(self, project, tag, env, state, detail):
        self.records.append((tag, state))

    def publish(self, tag):
        self.published.append(tag)
        return "url"


class FakeReleases:
    def __init__(self):
        self.current = None

    def install_release(self, project, tag, tree):
        pass

    def switch_current(self, project, tag):
        self.current = tag

    def rollback(self, project):
        self.current = "v2026.12.01-1"
        return self.current


@pytest.fixture
def env(monkeypatch):
    store_env.save(PROJECT, {"production": {"port": 8800, "data_dir": "d", "label": "l"},
                             "test": {"port": 8801, "data_dir": "t", "label": "lt"}})
    monkeypatch.setattr(core, "releases", FakeReleases())
    tags = {TAG}
    monkeypatch.setattr(cli.git_adapter, "has_tag", lambda d, t: t in tags)
    monkeypatch.setattr(cli.git_adapter, "tag", lambda d, t, sha: tags.add(t))
    monkeypatch.setattr(cli.git_adapter, "push_tag", lambda d, t: None)
    monkeypatch.setattr(cli.git_adapter, "next_tag", lambda d, today: "v2026.12.02-7")
    monkeypatch.setattr(cli.notify, "ping", lambda url, ok=True: True)
    return tags


def run(args, ad, store):
    a = cli.build_parser().parse_args(["deploy", "--project", PROJECT, "--repo", "o/c", "--repo-dir", "/nowhere", *args])
    return cli.cmd_deploy(a, adapter=ad, store=store)


def log_lines():
    p = layout.deploy_log()
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.mark.parametrize("t, needle", [
    (None, "no task PC-200"),
    (task(type="feature"), "not deployment"),
    (task(state="embryo"), "not released"),
    (task(state="merged"), "not released"),
    (task(project_id="XY", project="other"), "not cockpit"),
    (task(text=f"Deploy {TAG}.\nenvironment: staging"), "staging, not production"),
    (task(text="Deploy v2026.12.01-1 then v2026.12.02-1"), "more than one tag"),
])
def test_each_refusal_leaves_the_task_and_deploys_nothing(env, tmp_path, capsys, t, needle):
    store = FakeTaskStore(*([t] if t else []))
    ad = FakeAdapter(tmp_path)
    assert run(["--task", "PC-200", "--apply"], ad, store) == 1
    out = json.loads(capsys.readouterr().out)
    assert needle in out["error"]
    assert store.moves == [] and ad.records == [] and core.releases.current is None
    assert log_lines()[-1]["task"] == "PC-200" and log_lines()[-1]["ok"] is False


def test_an_applied_production_deploy_without_a_task_is_refused_when_the_store_is_live(env, tmp_path, capsys):
    ad = FakeAdapter(tmp_path)
    assert run(["--apply"], ad, FakeTaskStore()) == 1
    assert "needs --task" in json.loads(capsys.readouterr().out)["error"]
    assert ad.records == [] and ad.published == []


def test_a_task_without_a_live_store_is_refused(env, tmp_path, capsys):
    assert run(["--task", "PC-200", "--apply"], FakeAdapter(tmp_path), None) == 1
    assert "not live" in json.loads(capsys.readouterr().out)["error"]


def test_the_tag_in_the_task_must_be_the_tag_deployed(env, tmp_path, capsys):
    store = FakeTaskStore(task())
    ad = FakeAdapter(tmp_path)
    assert run(["--task", "PC-200", "--tag", "v2026.12.01-3", "--apply"], ad, store) == 1
    assert "names the tag v2026.12.02-1, not v2026.12.01-3" in json.loads(capsys.readouterr().out)["error"]
    assert store.moves == [] and ad.records == []


def test_success_moves_the_task_to_merged_with_the_log_line_holding_the_task_id(env, tmp_path, capsys):
    store = FakeTaskStore(task())
    ad = FakeAdapter(tmp_path)
    assert run(["--task", "PC-200", "--apply"], ad, store) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["task"] == {"task_id": "PC-200", "to": "merged"}
    assert ad.records == [(TAG, "success")] and core.releases.current == TAG
    line = log_lines()[-1]
    assert line["task"] == "PC-200" and line["tag"] == TAG and line["ok"] is True
    [(tid, to, detail)] = store.moves
    assert (tid, to) == ("PC-200", "merged") and json.loads(detail) == line


def test_a_failed_deploy_moves_the_task_to_failed(env, tmp_path):
    store = FakeTaskStore(task())
    assert run(["--task", "PC-200", "--apply"], FakeAdapter(tmp_path, selftest=False), store) == 1
    [(tid, to, detail)] = store.moves
    assert to == "failed" and json.loads(detail) == log_lines()[-1] and "selftest failed" in json.loads(detail)["error"]


def test_a_rolled_back_deploy_moves_the_task_to_failed(env, tmp_path):
    store = FakeTaskStore(task())
    assert run(["--task", "PC-200", "--apply"], FakeAdapter(tmp_path, healthy=False), store) == 1
    [(tid, to, detail)] = store.moves
    assert to == "failed" and json.loads(detail)["error"].startswith("rolled back")
    assert core.releases.current == "v2026.12.01-1"


def test_a_deploy_not_ready_leaves_the_task_as_it_is(env, tmp_path):
    store = FakeTaskStore(task())
    ad = FakeAdapter(tmp_path)
    ad.facts = lambda p, t, e: dict(FakeAdapter.facts(ad, p, t, e), tests_green=False)
    assert run(["--task", "PC-200", "--apply"], ad, store) == 1
    assert store.moves == [] and store.tasks["PC-200"]["state"] == "released"


def test_a_task_without_a_tag_gets_the_tag_created_as_today(env, tmp_path):
    store = FakeTaskStore(task(text="Deploy the latest main."))
    ad = FakeAdapter(tmp_path)
    assert run(["--task", "PC-200", "--apply"], ad, store) == 0
    assert ad.published == ["v2026.12.02-7"] and log_lines()[-1]["tag"] == "v2026.12.02-7"
    assert store.moves[0][1] == "merged"


def test_a_tag_named_in_the_task_that_does_not_exist_is_created(env, tmp_path):
    env.discard(TAG)
    store = FakeTaskStore(task())
    ad = FakeAdapter(tmp_path)
    assert run(["--task", "PC-200", "--apply"], ad, store) == 0
    assert TAG in env and ad.published == [TAG] and log_lines()[-1]["tag"] == TAG


def test_a_dry_run_needs_no_task_and_says_which_one_is_needed(env, tmp_path, capsys):
    store = FakeTaskStore()
    ad = FakeAdapter(tmp_path)
    assert run(["--tag", TAG], ad, store) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] and "needs --task" in out["data"]["task_needed"] and "cockpit" in out["data"]["task_needed"]
    assert store.moves == [] and ad.records == [] and log_lines() == []


def test_a_dry_run_with_a_task_checks_it_and_moves_nothing(env, tmp_path, capsys):
    store = FakeTaskStore(task())
    assert run(["--task", "PC-200"], FakeAdapter(tmp_path), store) == 0
    assert "task_needed" not in json.loads(capsys.readouterr().out)["data"]
    assert store.moves == []


@pytest.mark.parametrize("store", [None, FakeTaskStore()])
def test_the_test_environment_deploys_without_a_task(env, tmp_path, store):
    ad = FakeAdapter(tmp_path)
    assert run(["--env", "test", "--tag", TAG, "--apply"], ad, store) == 0
    assert ad.records == [(TAG, "success")] and log_lines()[-1]["task"] is None


def test_production_without_a_live_store_deploys_as_today(env, tmp_path):
    ad = FakeAdapter(tmp_path)
    assert run(["--tag", TAG, "--apply"], ad, None) == 0
    assert ad.records == [(TAG, "success")]


def test_a_failing_move_is_reported_and_does_not_undo_the_deploy(env, tmp_path, capsys):
    store = FakeTaskStore(task())
    store.move = lambda *a: (_ for _ in ()).throw(RuntimeError("may not move"))
    assert run(["--task", "PC-200", "--apply"], FakeAdapter(tmp_path), store) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["task"]["error"] == "RuntimeError: may not move" and core.releases.current == TAG


def test_the_workflow_store_reads_and_moves_a_task(tmp_path):
    from ckp.core import workflow as W
    from ckp.store import taskdb
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    tid = W.file_task(conn, "PC", "Deploy", f"Deploy {TAG}", "deployment", "must", 1, "owner")["data"]["task_id"]
    assert W.move(conn, tid, "released", "owner")["ok"]
    # the transitions released -> merged | failed of the IA are not in the table yet (no DDL in this task): a test stands in for them
    conn.execute("INSERT INTO transition (from_state, to_state, actor) VALUES ('released', 'merged', 'interactive')")
    s = core.WorkflowTaskStore(conn)
    t = s.task(tid)
    assert core.check_task(t, tid, "cockpit", "production", TAG) is None and s.task("PC-999") is None
    s.move(tid, "merged", "{}")
    assert s.task(tid)["state"] == "merged"
    with pytest.raises(RuntimeError):
        s.move(tid, "failed", "{}")
