"""Tests of `ckp jobs apply` (ckp/settings/jobs.py, PC-175) and of the setting `token_inputs_interval_minutes`: the token-inputs job's
StartInterval comes from the setting; the tool renders one job from the settings, a dry run by default, and with --apply keeps the old file,
installs the new one, reloads (or loads) the job, checks it is loaded and logs one line. The launchd adapter is injected: no launchctl."""
import datetime as dt
import json
import pathlib
import plistlib
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
from ckp import cli, settings  # noqa: E402
from ckp.adapters.launchctl import Launchctl  # noqa: E402
from ckp.queue import launchd as L  # noqa: E402
from ckp.settings import definition, jobs  # noqa: E402

KEY = "token_inputs_interval_minutes"
LABEL = "com.project-cockpit.token-inputs"
NOW = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)


class Launchd:
    """The injected adapter: `loaded` answers from the set `up`; `reload` records (label, file, StartInterval) and, when it succeeds,
    marks the job loaded; `results` answer the reloads in turn (default success)."""
    def __init__(self, tmp, *results, up=(), load=True):
        self.tmp, self.results, self.up, self.load, self.calls = tmp, list(results), set(up), load, []

    def agents_dir(self):
        return self.tmp / "LaunchAgents"

    def loaded(self, label):
        return label in self.up

    def reload(self, label, file):
        self.calls.append((label, str(file), plistlib.loads(pathlib.Path(file).read_bytes())["StartInterval"]))
        ok, detail = self.results.pop(0) if self.results else (True, f"{label} restarted")
        if ok and self.load:
            self.up.add(label)
        return ok, detail


@pytest.fixture
def env(tmp_path, monkeypatch):
    """CP_HOME and HOME under tmp, a code folder, and the token-inputs job installed as before this task: every 6 hours."""
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.delenv("CP_ENV", raising=False)
    cp = tmp_path / "release"
    cp.mkdir()
    job = tmp_path / "LaunchAgents" / f"{LABEL}.plist"
    job.parent.mkdir()
    old = L.token_inputs_plist(tmp_path / "projects.json", tmp_path / "token-inputs.log", cp, "/usr/bin/python3")
    job.write_bytes(plistlib.dumps({**old, "StartInterval": 6 * 3600}))
    return dict(tmp=tmp_path, cp=cp, job=job, log=tmp_path / "actions.jsonl", old=job.read_bytes())


def interval(f):
    return plistlib.loads(pathlib.Path(f).read_bytes())["StartInterval"]


def lines(e):
    return [json.loads(x) for x in e["log"].read_text().splitlines()] if e["log"].exists() else []


def run(name, e, adapter, **kw):
    return jobs.apply(name, True, adapter=adapter, action_log=e["log"], now=NOW, **kw)


# ---------- the setting ----------
def test_the_setting_has_its_default_and_bounds(env):
    s = definition.BY_KEY[KEY]
    assert (s["scope"], s["group"], s["type"], s["default"], definition.bounds(s), s["unit"]) == ("global", "jobs", "int", 60, (5, 1440), "minutes")
    assert settings.get(KEY)["data"]["value"] == 60
    for bad, word in ((4, "below the minimum 5"), (1441, "above the maximum 1440"), ("60", "not of type int")):
        r = settings.set(KEY, bad, by="owner", action_log=env["log"], adapter=Launchd(env["tmp"]))
        assert not r["ok"] and word in r["error"]
    for good in (5, 1440):
        assert settings.set(KEY, good, by="owner", action_log=env["log"], adapter=Launchd(env["tmp"]))["ok"]


def test_the_interval_is_rendered_from_the_setting(env):
    assert not hasattr(L, "TOKEN_INPUTS_INTERVAL")
    assert L.token_inputs_plist("/p.json", "/l.log", "/cp")["StartInterval"] == 3600   # default 60 minutes
    assert settings.set(KEY, 120, by="owner", action_log=env["log"], adapter=Launchd(env["tmp"]))["ok"]
    assert L.token_inputs_plist("/p.json", "/l.log", "/cp")["StartInterval"] == 7200


# ---------- the dry run ----------
def test_a_dry_run_changes_nothing(env):
    a = Launchd(env["tmp"], up={LABEL})
    r = jobs.apply("token-inputs", adapter=a, action_log=env["log"], now=NOW)
    assert r["ok"] and r["data"]["applied"] is False and r["data"]["file"] == str(env["job"])
    assert "-\t<integer>21600</integer>" in r["data"]["diff"] and "+\t<integer>3600</integer>" in r["data"]["diff"]
    assert r["data"]["before"]["StartInterval"] == 21600 and r["data"]["after"]["StartInterval"] == 3600
    assert env["job"].read_bytes() == env["old"] and a.calls == [] and not env["log"].exists()
    assert sorted(p.name for p in env["job"].parent.iterdir()) == [env["job"].name]


def test_a_dry_run_of_a_job_rendered_as_installed_has_no_difference(env):
    assert run("token-inputs", env, Launchd(env["tmp"], up={LABEL}))["ok"]
    assert jobs.apply("token-inputs", adapter=Launchd(env["tmp"]))["data"]["diff"] == ""


# ---------- apply ----------
def test_apply_writes_keeps_the_backup_reloads_and_logs(env):
    a = Launchd(env["tmp"], up={LABEL})
    r = run("token-inputs", env, a)
    assert r["ok"] and r["data"]["action"] == "reloaded" and r["data"]["loaded"]
    assert interval(env["job"]) == 3600 and a.calls == [(LABEL, str(env["job"]), 3600)]
    backup = env["job"].with_name(f"{env['job'].name}.bak-2026-12-02")
    assert r["data"]["backup"] == str(backup) and backup.read_bytes() == env["old"]
    assert r["data"]["before"]["StartInterval"] == 21600 and r["data"]["after"]["StartInterval"] == 3600
    old = plistlib.loads(env["old"])   # the other arguments are taken from the installed job
    assert r["data"]["after"]["ProgramArguments"] == old["ProgramArguments"] and r["data"]["after"]["StandardOutPath"] == old["StandardOutPath"]
    [rec] = lines(env)
    assert (rec["action"], rec["job"], rec["label"], rec["before"], rec["after"], rec["outcome"]) == (
        "jobs.apply", "token-inputs", LABEL, {"StartInterval": 21600}, {"StartInterval": 3600}, "ok")
    assert rec["backup"] == str(backup) and rec["t"] == "2026-12-02T09:00:00+00:00"


def test_a_second_apply_on_the_same_day_keeps_both_backups(env):
    assert run("token-inputs", env, Launchd(env["tmp"]))["ok"]
    r = run("token-inputs", env, Launchd(env["tmp"]))
    assert r["data"]["backup"].endswith(".bak-2026-12-02-2")


def test_apply_loads_a_job_that_was_not_loaded(env):
    a = Launchd(env["tmp"])
    r = run("token-inputs", env, a)
    assert r["ok"] and r["data"]["was_loaded"] is False and r["data"]["action"] == "loaded" and LABEL in a.up


def test_apply_installs_a_job_that_was_not_installed(env):
    env["job"].unlink()
    refused = run("token-inputs", env, Launchd(env["tmp"]))
    assert not refused["ok"] and "--cockpit-dir" in refused["error"] and not env["job"].exists() and not env["log"].exists()
    a = Launchd(env["tmp"])
    r = run("token-inputs", env, a, cockpit_dir=str(env["cp"]), python="/usr/bin/python3", projects_file=str(env["tmp"] / "p.json"))
    assert r["ok"] and r["data"]["backup"] is None and r["data"]["before"] is None and interval(env["job"]) == 3600 and LABEL in a.up
    assert r["data"]["after"]["ProgramArguments"] == ["/usr/bin/python3", str(env["cp"] / "tools" / "token_inputs_refresh.py"),
                                                      "--projects-file", str(env["tmp"] / "p.json")]


def test_a_failed_reload_is_reported_and_leaves_the_old_file_in_place(env):
    a = Launchd(env["tmp"], (False, "bootstrap failed: denied"), up={LABEL})
    r = run("token-inputs", env, a)
    assert not r["ok"] and "denied" in r["error"] and "old file is back in place" in r["error"]
    assert env["job"].read_bytes() == env["old"] and [c[2] for c in a.calls] == [3600, 21600]   # the old one is reloaded
    assert r["data"]["restored"] and r["data"]["backup"] is None
    assert sorted(p.name for p in env["job"].parent.iterdir()) == [env["job"].name]
    assert [x["outcome"] for x in lines(env)] == ["failed"]


def test_a_job_not_loaded_after_the_reload_is_a_failure(env):
    a = Launchd(env["tmp"], load=False)
    r = run("token-inputs", env, a)
    assert not r["ok"] and "is not loaded after the reload" in r["error"] and env["job"].read_bytes() == env["old"]
    assert [c[2] for c in a.calls] == [3600]   # it was not loaded before: the old file is not loaded either


def test_an_unknown_name_is_refused(env, capsys):
    a = Launchd(env["tmp"])
    for name in ("dispatcher", "viewer", ""):
        r = run(name, env, a)
        assert not r["ok"] and "unknown job" in r["error"] and "quota, token-inputs, backup" in r["error"]
    assert a.calls == [] and env["job"].read_bytes() == env["old"] and not env["log"].exists()
    a2 = cli.build_parser().parse_args(["jobs", "apply", "viewer", "--apply"])
    assert cli.cmd_jobs_apply(a2, adapter=a) == 1 and "unknown job" in json.loads(capsys.readouterr().out)["error"]


def test_it_never_touches_another_job(env):
    quota = jobs.quota_job_file()
    quota.parent.mkdir(parents=True)
    quota.write_bytes(plistlib.dumps({**L.quota_plist(None, queue_root=env["tmp"] / "home" / "task-queue", cockpit_dir=env["cp"]),
                                      "StartInterval": 30}))
    before = quota.read_bytes()
    a = Launchd(env["tmp"], up={LABEL, "com.project-cockpit.quota.queue"})
    assert run("token-inputs", env, a)["ok"]
    assert quota.read_bytes() == before and {c[0] for c in a.calls} == {LABEL}
    r = run("quota", env, a)   # and the quota job by its own name, its history path kept from the installed file
    assert r["ok"] and interval(quota) == 180 and interval(env["job"]) == 3600 and a.calls[-1][0] == "com.project-cockpit.quota.queue"
    assert r["data"]["after"]["ProgramArguments"] == plistlib.loads(before)["ProgramArguments"]


# ---------- the command line ----------
def test_the_command_line_dry_run_and_apply(env, capsys):
    a = Launchd(env["tmp"])
    args = cli.build_parser().parse_args(["jobs", "apply", "token-inputs", "--action-log", str(env["log"])])
    assert cli.cmd_jobs_apply(args, adapter=a) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["applied"] is False and out["data"]["diff"] and env["job"].read_bytes() == env["old"]
    args = cli.build_parser().parse_args(["jobs", "apply", "token-inputs", "--apply", "--action-log", str(env["log"])])
    assert cli.cmd_jobs_apply(args, adapter=a) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["applied"] and out["data"]["action"] == "loaded" and interval(env["job"]) == 3600 and len(lines(env)) == 1


# ---------- the setting change path ----------
def test_a_setting_change_calls_the_tool_for_its_job(env, monkeypatch):
    calls, real = [], jobs.apply
    monkeypatch.setattr(jobs, "apply", lambda *a, **kw: (calls.append((a, kw["only_installed"])), real(*a, **kw))[1])
    a = Launchd(env["tmp"], up={LABEL})
    r = settings.set(KEY, 30, by="owner", action_log=env["log"], adapter=a)
    assert r["ok"] and calls == [(("token-inputs", True), True)] and interval(env["job"]) == 1800 and r["data"]["job"]["reloaded"]
    assert [x["action"] for x in lines(env)] == ["settings.set", "jobs.apply"]
    assert settings.check(adapter=a)["ok"]


def test_a_setting_change_does_not_start_a_job_that_is_not_installed(env):
    env["job"].unlink()
    a = Launchd(env["tmp"])
    r = settings.set(KEY, 30, by="owner", action_log=env["log"], adapter=a)
    assert r["ok"] and r["data"]["job"]["installed"] is False and a.calls == [] and not env["job"].exists()


def test_check_reports_the_token_inputs_job_whose_interval_differs(env):
    problems = settings.check(adapter=Launchd(env["tmp"]))["data"]["problems"]
    assert problems == [f"{env['job']}: the token-inputs job runs every 21600 s, the setting {KEY} asks for 3600 s (60 min); "
                        "`ckp jobs apply token-inputs --apply` re-renders and reloads it"]


# ---------- the adapter ----------
def test_the_launchctl_adapter():
    seen = []

    def fake(args):
        seen.append(args)
        if args[1] == "print" and args[2].endswith("/absent"):
            raise subprocess.CalledProcessError(113, args)
        return ""
    a = Launchctl(run=fake, uid=501, sleep=lambda s: None)
    assert a.loaded("present") and not a.loaded("absent")
    assert a.reload("x", "/f.plist") == (True, "x restarted")
    assert seen[2:] == [["launchctl", "bootout", "gui/501/x"], ["launchctl", "bootstrap", "gui/501", "/f.plist"]]
    assert a.agents_dir().name == "LaunchAgents"


class Backups(Launchd):
    """The adapter for the backup job: its file has a calendar interval, not a StartInterval."""
    def reload(self, label, file):
        self.calls.append((label, str(file)))
        self.up.add(label)
        return True, f"{label} loaded"


def test_the_backup_job_is_rendered_and_installed_with_the_drive_given_once(env):
    """The daily backup job is a job of this tool (it was only ever rendered by a render run with --drive, which was never made)."""
    label = "com.project-cockpit.backup"
    f = env["tmp"] / "LaunchAgents" / f"{label}.plist"
    kw = dict(cockpit_dir=str(env["cp"]), python="/usr/bin/python3")
    refused = jobs.apply("backup", True, adapter=Backups(env["tmp"]), action_log=env["log"], now=NOW, **kw)
    assert not refused["ok"] and "--drive" in refused["error"] and not f.exists()
    a = Backups(env["tmp"])
    dry = jobs.apply("backup", adapter=a, drive="/d/My Drive", **kw)
    assert dry["ok"] and not dry["data"]["applied"] and not f.exists() and a.calls == []
    r = jobs.apply("backup", True, adapter=a, action_log=env["log"], now=NOW, drive="/d/My Drive", **kw)
    assert r["ok"] and r["data"]["loaded"] and label in a.up and f.exists()
    job = plistlib.loads(f.read_bytes())
    assert job["Label"] == label and job["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    args = job["ProgramArguments"]
    assert args[:8] == ["/usr/bin/python3", "-m", "ckp", "heartbeat", "run", "--job", "backup", "--"]
    assert args[args.index("--drive") + 1] == "/d/My Drive" and args[args.index("--projects-file") + 1] == str(env["tmp"] / "home" / "projects.json")
    assert args[args.index("--queue-settings") + 1] == str(env["tmp"] / "home" / "task-queue" / "dispatcher-settings.json")
    again = jobs.apply("backup", adapter=a)   # the Drive folder and the time come from the installed file
    assert again["ok"] and again["data"]["diff"] == ""
