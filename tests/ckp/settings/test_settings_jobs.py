"""Tests of the jobs rendered from settings (ckp/settings/jobs.py, ADR 0024): the quota collector's StartInterval comes from the setting
`quota_interval_minutes`; a change, from `ckp settings set` or the page, re-renders the job's file and reloads it (the reload is injected:
no launchd here); a failed reload leaves the setting and the job's old interval, and `ckp settings check` reports the difference."""
import json
import pathlib
import plistlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
import cockpit as C  # noqa: E402
from ckp import cli, settings  # noqa: E402
from ckp.api import context as api_context, settings as api_settings  # noqa: E402
from ckp.queue import launchd as L  # noqa: E402
from ckp.settings import jobs  # noqa: E402

KEY = "quota_interval_minutes"
P = dict(name="proj", repo="o/r")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """A settings folder under CP_HOME, an action log, and an installed quota job of the one queue rendered at the default (180 s)."""
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.delenv("CP_ENV", raising=False)
    job = jobs.quota_job_file()
    job.parent.mkdir(parents=True)
    job.write_bytes(plistlib.dumps(L.quota_plist(None, queue_root=tmp_path / "home" / "task-queue", cockpit_dir="/cp")))
    return dict(log=tmp_path / "actions.jsonl", job=job)


class Reload:
    """An injected launchd adapter: records its reloads; answers from `results` in turn (default: success); every job counts as loaded."""
    def __init__(self, *results, agents=None):
        self.calls, self.results, self.agents = [], list(results), agents

    def agents_dir(self):
        return self.agents or pathlib.Path.home() / "Library" / "LaunchAgents"

    def loaded(self, label):
        return True

    def reload(self, label, file):
        self.calls.append((label, str(file), plistlib.loads(pathlib.Path(file).read_bytes())["StartInterval"]))
        return self.results.pop(0) if self.results else (True, f"{label} restarted")


def interval(cfg):
    return plistlib.loads(cfg["job"].read_bytes())["StartInterval"]


def log_lines(cfg):
    return [json.loads(x) for x in cfg["log"].read_text().splitlines()] if cfg["log"].exists() else []


def test_the_interval_is_rendered_from_the_setting(cfg):
    assert not hasattr(L, "QUOTA_INTERVAL")   # the default lives only in the definition
    assert L.quota_interval() == 180 and interval(cfg) == 180
    assert settings.set(KEY, 7, by="owner", action_log=cfg["log"], adapter=Reload())["ok"]
    assert L.quota_interval() == 420
    assert L.quota_plist("demo", data_dir="/data", cockpit_dir="/cp")["StartInterval"] == 420
    assert jobs.quota_job_file().name == "com.project-cockpit.quota.queue.plist"


def test_an_unreadable_setting_renders_nothing(cfg, tmp_path):
    (tmp_path / "home" / "config").mkdir(parents=True)
    (tmp_path / "home" / "config" / "settings.json").write_text(json.dumps({"version": 1, KEY: 0}))
    with pytest.raises(ValueError, match="below the minimum 1"):
        L.quota_plist("demo", data_dir="/data", cockpit_dir="/cp")


def test_a_change_re_renders_the_job_and_reloads_it_in_the_same_call(cfg):
    reload = Reload()
    r = settings.set(KEY, 5, by="owner", action_log=cfg["log"], adapter=reload)
    assert r["ok"] and r["data"]["before"] == 3 and r["data"]["after"] == 5
    assert reload.calls == [("com.project-cockpit.quota.queue", str(cfg["job"]), 300)] and interval(cfg) == 300
    assert r["data"]["job"]["reloaded"] and r["data"]["job"]["before"]["StartInterval"] == 180
    assert r["data"]["job"]["after"]["StartInterval"] == 300
    s, j = log_lines(cfg)
    assert (s["action"], s["before"], s["after"], s["by"]) == ("settings.set", 3, 5, "owner")
    assert (j["action"], j["job"], j["before"], j["after"], j["outcome"]) == ("jobs.apply", "quota", {"StartInterval": 180},
                                                                           {"StartInterval": 300}, "ok")
    assert settings.check()["ok"]


def test_another_setting_touches_no_job(cfg):
    reload = Reload()
    assert settings.set("workers", 3, by="owner", action_log=cfg["log"], adapter=reload)["ok"]
    assert reload.calls == [] and interval(cfg) == 180


def test_no_installed_job_is_nothing_to_reload(cfg):
    cfg["job"].unlink()
    reload = Reload()
    r = settings.set(KEY, 5, by="owner", action_log=cfg["log"], adapter=reload)
    assert r["ok"] and r["data"]["job"]["installed"] is False and reload.calls == []
    assert settings.check()["ok"]


def test_a_failing_reload_returns_the_error_and_leaves_the_setting(cfg):
    reload = Reload((False, "bootstrap of com.project-cockpit.quota.queue failed: denied"))
    r = settings.set(KEY, 10, by="owner", action_log=cfg["log"], adapter=reload)
    assert not r["ok"] and "denied" in r["error"] and "its old file is back in place" in r["error"]
    assert settings.get(KEY)["data"]["value"] == 10                        # the setting stays changed
    assert interval(cfg) == 180 and [c[2] for c in reload.calls] == [600, 180]   # the old file is back and loaded again
    assert r["data"]["after"] == 10 and r["data"]["job"]["reloaded"] is False and r["data"]["job"]["restored"]
    assert [x["outcome"] for x in log_lines(cfg)] == ["ok", "failed"]
    c = settings.check()
    assert not c["ok"] and any("runs every 180 s" in p and "600 s" in p for p in c["data"]["problems"])


def test_a_raising_reload_is_a_failed_reload(cfg):
    class Boom(Reload):
        def reload(self, label, file):
            raise OSError("no launchctl")
    r = settings.set(KEY, 4, by="owner", action_log=cfg["log"], adapter=Boom())
    assert not r["ok"] and "no launchctl" in r["error"] and settings.get(KEY)["data"]["value"] == 4


@pytest.mark.parametrize("value,word", [(0, "below the minimum 1"), (61, "above the maximum 60"), (2.5, "not of type int"),
                                        ("5", "not of type int"), (True, "not of type int")])
def test_refused_values_change_nothing(cfg, value, word):
    reload = Reload()
    r = settings.set(KEY, value, by="owner", action_log=cfg["log"], adapter=reload)
    assert not r["ok"] and word in r["error"] and r["data"] is None
    assert reload.calls == [] and interval(cfg) == 180 and settings.get(KEY)["data"]["value"] == 3 and not cfg["log"].exists()


def run_cli(argv, capsys):
    a = cli.build_parser().parse_args(argv)
    return a.func(a), json.loads(capsys.readouterr().out)


def test_the_command_line_re_renders_reloads_and_refuses(cfg, capsys, monkeypatch):
    reload = Reload()
    monkeypatch.setattr(jobs, "default_adapter", lambda: reload)
    code, out = run_cli(["settings", "set", KEY, "4", "--by", "owner", "--action-log", str(cfg["log"])], capsys)
    assert code == 0 and out["data"]["job"]["after"]["StartInterval"] == 240 and interval(cfg) == 240 and len(reload.calls) == 1
    for bad, word in (("0", "below the minimum"), ("61", "above the maximum"), ("2.5", "not a whole number"), ("x", "not a whole number")):
        code, out = run_cli(["settings", "set", KEY, bad, "--by", "owner", "--action-log", str(cfg["log"])], capsys)
        assert code == 1 and word in out["error"]
    assert len(reload.calls) == 1 and interval(cfg) == 240


def test_check_reports_a_job_whose_interval_differs(cfg, capsys):
    job = plistlib.loads(cfg["job"].read_bytes())
    cfg["job"].write_bytes(plistlib.dumps({**job, "StartInterval": 30}))
    code, out = run_cli(["settings", "check"], capsys)
    assert code == 1 and out["data"]["problems"] == [
        f"{cfg['job']}: the quota job runs every 30 s, the setting {KEY} asks for 180 s (3 min); "
        "`ckp jobs apply quota --apply` re-renders and reloads it"]


# ---------- the page ----------
def test_the_page_field_is_built_from_the_definition(cfg, monkeypatch):
    monkeypatch.setitem(C.CFG, "steer", True)
    fields = api_settings.get_settings(P)["fields"]
    assert [f["key"] for f in fields] == [KEY, "token_inputs_interval_minutes", "package_hosts", "fetch_policy"]
    assert fields[0] == dict(key=KEY, label="quota reading interval", description=fields[0]["description"], type="int", unit="minutes",
                             minimum=1, maximum=60, choices=None, default=3, scope="global", name=None, value=3, error=None)
    assert (fields[1]["minimum"], fields[1]["maximum"], fields[1]["value"]) == (5, 1440, 60)
    assert (fields[2]["type"], fields[2]["default"], fields[2]["value"]) == ("list:str", [], [])   # PC-160: empty by default
    assert (fields[3]["choices"], fields[3]["default"], fields[3]["value"]) == (["allowlist", "open_for_research"], "allowlist", "allowlist")


@pytest.mark.ui_action("server:setting", "server:setting/refused")
def test_the_page_saves_through_the_same_function_and_refuses_what_the_command_line_refuses(cfg, monkeypatch):
    monkeypatch.setitem(C.CFG, "steer", True)
    calls = []
    real = settings.set
    monkeypatch.setattr(settings, "set", lambda *a, **kw: (calls.append((a, kw)), real(*a, **kw, adapter=Reload()))[1])
    code, body = C.do_act(dict(action="setting", key=KEY, value="6"), p=P)
    assert (code, body) == (200, dict(ok=True, msg=f"{KEY} set to 6"))
    assert calls == [((KEY, 6), dict(by="owner", action_log=api_context.DATA_DIR / "proj" / "actions.jsonl"))]
    assert interval(cfg) == 360 and settings.get(KEY)["data"]["value"] == 6
    for bad, word in (("0", "below the minimum 1"), ("61", "above the maximum 60"), ("2.5", "not a whole number"), ("x", "not a whole number")):
        code, body = C.do_act(dict(action="setting", key=KEY, value=bad), p=P)
        assert code == 400 and word in body["error"]
    assert C.do_act(dict(action="setting", key="workers", value="3"), p=P) == (400, dict(error="the page does not edit the setting 'workers'"))
    # the text is parsed by service.parse, as on the command line; the bounds are refused by the same set
    assert settings.get(KEY)["data"]["value"] == 6 and len(calls) == 3
    monkeypatch.setitem(C.CFG, "steer", False)
    assert C.do_act(dict(action="setting", key=KEY, value="3"), p=P)[0] == 403


def test_the_page_reports_a_failed_reload_as_a_failure(cfg, monkeypatch):
    monkeypatch.setitem(C.CFG, "steer", True)
    monkeypatch.setattr(jobs, "default_adapter", lambda: Reload((False, "denied"), (True, "back")))
    code, body = C.do_act(dict(action="setting", key=KEY, value="8"), p=P)
    assert code == 500 and "denied" in body["error"] and settings.get(KEY)["data"]["value"] == 8 and interval(cfg) == 180
