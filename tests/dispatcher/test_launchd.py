import os
import plistlib
import tempfile

import pytest

from dispatcher import launchd as L

ARGS = dict(project="demo", repo="o/n", repo_dir="/r", token_file="/t", data_dir="/data", cockpit_dir="/cp")


def rel(tmp_path):
    """--cockpit-dir of a release folder: the production guard refuses a working clone."""
    return ["--cockpit-dir", str(tmp_path / "releases" / "cockpit" / "current")]


def _roundtrip(d):
    return plistlib.loads(plistlib.dumps(d))


def test_dispatcher_plist():
    d = _roundtrip(L.dispatcher_plist(**ARGS))
    assert d["Label"] == "com.project-cockpit.dispatcher.demo"
    assert d["StartInterval"] == 120 and d["AbandonProcessGroup"] is True   # Workers outlive the firing
    assert d["WorkingDirectory"] == "/cp" and d["EnvironmentVariables"]["PYTHONPATH"] == "/cp"
    assert "/opt/homebrew/bin" in d["EnvironmentVariables"]["PATH"] and "/usr/local/bin" in d["EnvironmentVariables"]["PATH"]
    a = d["ProgramArguments"]
    assert a[:3] == ["python3", "-m", "dispatcher.core"]
    for flag, val in (("--settings", "/data/demo/dispatcher-settings.json"), ("--socket", "/data/demo/proxy.sock"), ("--repo", "o/n"),
                      ("--repo-dir", "/r"), ("--token-file", "/t"), ("--data-dir", "/data/demo/processing"),
                      ("--usage-file", "/data/demo/proxy-usage.jsonl"), ("--area", "/data/demo/area")):
        assert a[a.index(flag) + 1] == val
    assert "--state" in a and "--image" not in a
    assert d["StandardOutPath"] == d["StandardErrorPath"]


def test_dispatcher_image_optional():
    a = L.dispatcher_plist(image="img:1", **ARGS)["ProgramArguments"]
    assert a[a.index("--image") + 1] == "img:1"


def test_quota_plist():
    d = _roundtrip(L.quota_plist("demo", data_dir="/data", cockpit_dir="/cp"))
    assert d["Label"] == "com.project-cockpit.quota.demo"
    assert d["StartInterval"] == 180
    a = d["ProgramArguments"]
    assert a[:3] == ["python3", "-m", "dispatcher.quota"]
    assert a[a.index("--history") + 1] == "/data/demo/quota-history.jsonl"


def test_socket_limit():
    with pytest.raises(ValueError):
        L.dispatcher_plist(**{**ARGS, "data_dir": "/d" * 60})


def test_render_writes_files_and_installs_nothing(tmp_path, capsys):
    L.render(["--project", "demo", "--repo", "o/n", "--repo-dir", str(tmp_path), "--token-file", str(tmp_path / "tok"), *rel(tmp_path), "--out", str(tmp_path / "o")])
    out = capsys.readouterr().out
    files = sorted((tmp_path / "o").glob("*.plist"))
    assert [f.name for f in files] == ["com.project-cockpit.dispatcher.demo.plist", "com.project-cockpit.quota.demo.plist"]
    assert "proxy" not in out.replace("proxy.sock", "")
    assert out.count("launchctl bootstrap") == 2 and all(str(f) in out for f in files)
    for f in files:
        assert plistlib.loads(f.read_bytes())["WorkingDirectory"].startswith("/")


def test_main_requires_render():
    with pytest.raises(SystemExit):
        L.main([])


def test_render_writes_an_absolute_python(tmp_path):
    out = tmp_path / "o"
    L.render(["--project", "demo", "--repo", "o/n", "--repo-dir", str(tmp_path), "--token-file", str(tmp_path / "tok"), *rel(tmp_path),
              "--out", str(out), "--python", "/opt/x/bin/python3"])
    for f in out.glob("*.plist"):
        assert plistlib.loads(f.read_bytes())["ProgramArguments"][0] == "/opt/x/bin/python3"
    L.render(["--project", "demo", "--repo", "o/n", "--repo-dir", str(tmp_path), "--token-file", str(tmp_path / "tok"), *rel(tmp_path), "--out", str(out)])
    assert all(plistlib.loads(f.read_bytes())["ProgramArguments"][0].startswith("/") for f in out.glob("*.plist"))
    with pytest.raises(SystemExit):
        L.render(["--project", "demo", "--repo", "o/n", "--repo-dir", str(tmp_path), "--token-file", str(tmp_path / "tok"), *rel(tmp_path), "--python", "python3"])



def test_label_names_the_environment_except_production():
    assert L.label("dispatcher", "demo") == "com.project-cockpit.dispatcher.demo"
    assert L.label("quota", "demo", "test") == "com.project-cockpit.test.quota.demo"


def test_a_test_environment_gets_its_own_labels_container_and_cp_env():
    d = L.dispatcher_plist(env="test", **ARGS)
    a = d["ProgramArguments"]
    assert d["Label"] == "com.project-cockpit.test.dispatcher.demo" and a[a.index("--container-name") + 1] == "cockpit-workers-test"
    assert d["EnvironmentVariables"]["CP_ENV"] == "test"
    assert L.quota_plist("demo", data_dir="/data", cockpit_dir="/cp", env="test")["Label"] == "com.project-cockpit.test.quota.demo"
    prod = L.dispatcher_plist(**ARGS)
    assert "--container-name" not in prod["ProgramArguments"] and prod["EnvironmentVariables"]["CP_ENV"] == "production"


def test_production_refuses_a_working_clone_and_keeps_the_current_link(tmp_path, capsys):
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    base = ["--project", "demo", "--repo", "o/n", "--repo-dir", str(tmp_path), "--token-file", str(tmp_path / "tok"), "--out", str(tmp_path / "o")]
    with pytest.raises(SystemExit) as e:
        L.render(base + ["--cockpit-dir", str(clone / "sub")])
    assert "release folder" in str(e.value)
    L.render(base + ["--cockpit-dir", str(clone), "--env", "test"])   # development and test may run from a clone
    assert (tmp_path / "o" / "com.project-cockpit.test.dispatcher.demo.plist").exists()
    rel_dir = tmp_path / "releases" / "cockpit"
    (rel_dir / "v2026.11.25-1").mkdir(parents=True)
    (rel_dir / "current").symlink_to("v2026.11.25-1")
    L.render(base + ["--cockpit-dir", str(rel_dir / "current")])
    d = plistlib.loads((tmp_path / "o" / "com.project-cockpit.dispatcher.demo.plist").read_bytes())
    assert d["WorkingDirectory"] == str(rel_dir / "current")   # the link, not the tag it points to: a deploy switches it
    with pytest.raises(SystemExit):
        L.render(base + ["--cockpit-dir", str(rel_dir / "current"), "--env", "../x"])


def test_render_with_a_projects_file_writes_the_viewer_and_the_watch_from_the_release_link(tmp_path, monkeypatch, capsys):
    """PC-142: every service definition of production, the viewer included, comes from the renderer and starts from `current`."""
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    out = tmp_path / "o"
    q = tempfile.mkdtemp(prefix="ckp-", dir="/tmp")   # short: the proxy socket path below it must stay under 104 bytes, which pytest's macOS temp folder exceeds
    L.render(["--queue", "--data-root", q, "--token-file", str(tmp_path / "tok"), "--release", "cockpit", "--out", str(out),
              "--projects-file", str(tmp_path / "projects.json"), "--viewer-token-file", str(tmp_path / "vt"), "--viewer-port", "8800"])
    link = str(tmp_path / "home" / "releases" / "cockpit" / "current")
    got = {f.name: plistlib.loads(f.read_bytes()) for f in out.glob("*.plist")}
    assert set(got) == {"com.project-cockpit.dispatcher.queue.plist", "com.project-cockpit.quota.queue.plist", "com.project-cockpit.viewer.plist",
                        "com.project-cockpit.watch.plist", "com.project-cockpit.token-inputs.plist"}
    assert all(p["WorkingDirectory"] == link and p["EnvironmentVariables"]["PYTHONPATH"] == link for p in got.values())
    v = got["com.project-cockpit.viewer.plist"]
    assert v["ProgramArguments"][1:] == [link + "/cockpit.py", "--projects", str(tmp_path / "projects.json"), "--token-file", str(tmp_path / "vt"),
                                         "--port", "8800"] and v["KeepAlive"] and v["RunAtLoad"]
    w = got["com.project-cockpit.watch.plist"]
    assert w["ProgramArguments"][1:] == ["-m", "ckp", "watch"] and w["StartInterval"] == 3600
    t = got["com.project-cockpit.token-inputs.plist"]   # PC-156: the inputs nothing else refreshes, well inside 24 hours
    assert t["ProgramArguments"][1:] == [link + "/tools/token_inputs_refresh.py", "--projects-file", str(tmp_path / "projects.json")]
    assert t["StartInterval"] <= 24 * 3600 and t["RunAtLoad"]
    from ckp.store import usage_inputs as UI
    assert {lbl + ".plist" for lbl in UI.PRODUCERS.values()} <= set(got)   # F-1576: every token input has its producer scheduled
    assert capsys.readouterr().out.count("launchctl bootstrap") == 5


def test_viewer_and_watch_labels_name_another_environment():
    assert L.viewer_label() == "com.project-cockpit.viewer" and L.viewer_label("staging") == "com.project-cockpit.staging.viewer"
    assert L.watch_plist("/l", env="staging")["Label"] == "com.project-cockpit.staging.watch"
    assert "--port" not in L.viewer_plist("/p", "/t", "/l")["ProgramArguments"]


def test_backup_plist_runs_daily_under_the_heartbeat_with_the_drive_only_as_given():
    """The daily backup job (owner, 2026-12-01): every project the queue's settings list, once a day at a quiet local time."""
    d = _roundtrip(L.backup_plist("/Users/x/My Drive", "/q/dispatcher-settings.json", "/p.json", "/l/backup.log", cockpit_dir="/cp", python="/py"))
    assert d["Label"] == "com.project-cockpit.backup" and d["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    assert "StartInterval" not in d and "KeepAlive" not in d and "RunAtLoad" not in d
    a = d["ProgramArguments"]
    assert a[:8] == ["/py", "-m", "ckp", "heartbeat", "run", "--job", "backup", "--"] and a[8:10] == ["/py", "/cp/tools/project_backup.py"]
    for flag, val in (("--drive", "/Users/x/My Drive"), ("--queue-settings", "/q/dispatcher-settings.json"), ("--projects-file", "/p.json")):
        assert a[a.index(flag) + 1] == val
    assert "--transcripts-dir" in a and not a[a.index("--transcripts-dir") + 1].startswith("~")   # launchd expands nothing
    assert L.backup_plist("/d", "/s", "/p", "/l", env="staging", hour=22, minute=5)["Label"] == "com.project-cockpit.staging.backup"
    assert L.backup_plist("/d", "/s", "/p", "/l", hour=22, minute=5)["StartCalendarInterval"] == {"Hour": 22, "Minute": 5}
    with pytest.raises(ValueError):
        L.backup_plist("/d", "/s", "/p", "/l", hour=24)


def test_render_writes_the_backup_job_only_with_a_drive_and_no_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    q = tempfile.mkdtemp(prefix="ckp-", dir="/tmp")
    drive = tmp_path / "Google Drive" / "My Drive"
    base = ["--queue", "--data-root", q, "--token-file", str(tmp_path / "tok"), "--release", "cockpit", "--projects-file", str(tmp_path / "pf.json")]
    L.render(base + ["--out", str(tmp_path / "none")])
    assert not any("backup" in f.name for f in (tmp_path / "none").glob("*.plist"))
    L.render(base + ["--out", str(tmp_path / "o"), "--drive", str(drive), "--backup-time", "04:15"])
    f = tmp_path / "o" / "com.project-cockpit.backup.plist"
    b = plistlib.loads(f.read_bytes())
    a = b["ProgramArguments"]
    assert b["StartCalendarInterval"] == {"Hour": 4, "Minute": 15} and a.count(str(drive)) == 1 and a[a.index("--drive") + 1] == str(drive)
    assert os.path.realpath(a[a.index("--queue-settings") + 1]) == os.path.realpath(q + "/dispatcher-settings.json")   # /tmp is a link to /private/tmp on macOS
    assert "tok" not in " ".join(a[a.index("--"):]).replace("project_backup", "")   # no token is the backup's business
    assert sum(str(drive) in p.read_text() for p in (tmp_path / "o").glob("*.plist")) == 1   # the Drive folder is in that one job file only
    assert capsys.readouterr().out.count("launchctl bootstrap") == 5 + 6


@pytest.mark.parametrize("extra", [["--backup-time", "25:00"], ["--backup-time", "noon"]])
def test_render_refuses_a_bad_backup_time(tmp_path, monkeypatch, extra):
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    q = tempfile.mkdtemp(prefix="ckp-", dir="/tmp")
    with pytest.raises(SystemExit):
        L.render(["--queue", "--data-root", q, "--token-file", str(tmp_path / "t"), "--release", "cockpit", "--projects-file", str(tmp_path / "p"),
                  "--drive", str(tmp_path), "--out", str(tmp_path / "o"), *extra])


def test_render_refuses_a_drive_without_the_queue_and_the_projects_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    with pytest.raises(SystemExit):
        L.render(["--project", "demo", "--repo", "o/n", "--repo-dir", str(tmp_path), "--token-file", str(tmp_path / "t"), *rel(tmp_path),
                  "--drive", str(tmp_path)])
