"""PC-190: the default action log of `ckp settings set`, `ckp jobs apply`, `ckp queue proxy restart` and `ckp queue image rebuild` comes
from where the viewer takes its projects: the `--projects` file of the viewer's job, else the registry; with neither, they refuse."""
import json
import plistlib

import pytest

from ckp import cli
from ckp.adapters.launchctl import Launchctl
from ckp.api import context
from ckp.queue import launchd, proxy_restart as pr
from ckp.settings import jobs, service
from ckp.store import registry


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A private home, data folder and LaunchAgents folder (the latter is private for every test, tests/conftest.py)."""
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CP_ENV", raising=False)
    monkeypatch.setattr(context, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(context, "PROJECTS", {})
    return tmp_path


def viewer_job(tmp_path, default="beta", env=launchd.PRODUCTION):
    """The viewer's installed job, as launchd.viewer_plist renders it, with its projects file."""
    pf = tmp_path / "projects.json"
    pf.write_text(json.dumps({"default": default, "projects": [{"name": "alpha", "repo": "o/alpha"}, {"name": "beta", "repo": "o/beta"}]}))
    agents = Launchctl().agents_dir()
    agents.mkdir(parents=True, exist_ok=True)
    job = launchd.viewer_plist(pf, tmp_path / "token", tmp_path / "cockpit.log", cockpit_dir=tmp_path / "release", env=env)
    (agents / f"{job['Label']}.plist").write_bytes(plistlib.dumps(job))
    return pf


def test_from_the_projects_file_of_the_viewers_job(world):
    pf = viewer_job(world)
    assert service.viewer_projects_file() == str(pf)
    assert service.default_action_log("global", None) == world / "data" / "beta" / "actions.jsonl"


def test_the_projects_file_wins_over_the_registry(world):
    viewer_job(world)
    registry.save([{"name": "gamma", "repo": "o/gamma"}])
    assert service.default_action_log("global", None) == world / "data" / "beta" / "actions.jsonl"


def test_the_job_of_the_environment(world, monkeypatch):
    viewer_job(world, default="alpha", env="test")
    assert service.default_action_log("global", None) is None              # production's job is not installed
    monkeypatch.setenv("CP_ENV", "test")
    assert service.default_action_log("global", None) == world / "data" / "alpha" / "actions.jsonl"


def test_from_the_registry_without_a_viewer_job(world):
    registry.save([{"name": "gamma", "repo": "o/gamma"}])
    assert service.viewer_projects_file() is None
    assert service.default_action_log("global", None) == world / "data" / "gamma" / "actions.jsonl"


def test_a_broken_projects_file_falls_back_to_the_registry(world):
    viewer_job(world).write_text("{not json")
    assert service.default_action_log("global", None) is None
    registry.save([{"name": "gamma", "repo": "o/gamma"}])
    assert service.default_action_log("global", None) == world / "data" / "gamma" / "actions.jsonl"


def test_none_with_neither(world):
    assert service.default_action_log("global", None) is None


# --- the four commands ---------------------------------------------------------------------------------------------
def run(argv, capsys, **kw):
    a = cli.build_parser().parse_args(argv)
    code = a.func(a, **kw)
    return code, json.loads(capsys.readouterr().out)


def restart_probes():
    return pr.Probes(read_state=lambda: {"workers": {}}, holders=lambda: {4321: 1}, listening=lambda: True, group=lambda pid: 4320,
                     started_at=lambda pid: None, stop=lambda pgid: True, start=lambda: 6000, record=lambda pid: None,
                     health=lambda: None, relay_restart="R")


def test_settings_set_logs_to_the_viewers_default_project(world, capsys):
    code, out = run(["settings", "set", "workers", "3", "--by", "owner"], capsys)
    assert code == 1 and "register a project or pass the log's path" in out["error"]
    viewer_job(world)
    code, out = run(["settings", "set", "workers", "3", "--by", "owner"], capsys)
    log = world / "data" / "beta" / "actions.jsonl"
    assert code == 0 and out["data"]["action_log"] == str(log) and json.loads(log.read_text())["after"] == 3


def test_proxy_restart_logs_to_the_viewers_default_project(world, capsys):
    argv = ["queue", "proxy", "restart", "--token-file", "t", "--data-root", str(world / "q"), "--apply", "--by", "owner"]
    code, out = run(argv, capsys, probes=restart_probes())
    assert code == 1 and "register a project or pass the log's path" in out["error"]
    viewer_job(world)
    code, out = run(argv, capsys, probes=restart_probes())
    log = world / "data" / "beta" / "actions.jsonl"
    assert code == 0 and out["data"]["action_log"] == str(log) and json.loads(log.read_text())["action"] == "queue.proxy.restart"


def test_image_rebuild_takes_the_same_default(world, capsys):
    (world / "q").mkdir()
    (world / "q" / "dispatcher-state.json").write_text('{"workers": {}}')
    argv = ["queue", "image", "rebuild", "--rollback", "--data-root", str(world / "q"), "--apply", "--by", "owner"]

    class NoContainer:
        cfg = type("C", (), {"image": "cockpit-worker:latest", "recipes_dir": str(world / "none")})()

        def image_id(self, ref):
            return None

        def state(self):
            return None
    code, out = run(argv, capsys, rt=NoContainer())
    assert code == 1 and "register a project or pass the log's path" in out["error"]
    viewer_job(world)
    code, out = run(argv, capsys, rt=NoContainer())
    assert code == 1 and "no cockpit-worker:previous image" in out["error"]   # past the log check: the default was found


def test_jobs_apply_takes_the_same_default(world, monkeypatch):
    monkeypatch.setattr(jobs, "_loaded", lambda adapter, label: (_ for _ in ()).throw(AssertionError("stop here")))
    res = jobs.apply("quota", True, adapter=Launchctl(), cockpit_dir=str(world / "release"), python="/usr/bin/python3",
                     job_file=world / "q.plist")
    assert not res["ok"] and "register a project or pass --action-log" in res["error"]
    viewer_job(world)
    with pytest.raises(AssertionError, match="stop here"):   # past the log check: the default was found
        jobs.apply("quota", True, adapter=Launchctl(), cockpit_dir=str(world / "release"), python="/usr/bin/python3",
                   job_file=world / "q.plist")
