"""Tests of the settings module, ckp/settings (ADR 0024, step 1): the definition, the per-scope files, the service and `ckp settings`."""
import builtins
import io as _io
import json
import os
import pathlib
import stat
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
from ckp import cli, settings  # noqa: E402
from ckp.queue import core as queue_core  # noqa: E402
from ckp.settings import definition as D, files, service  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """A configuration folder under CP_HOME and an action log in the temporary folder."""
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    return dict(config=tmp_path / "home" / "config", log=tmp_path / "actions.jsonl")


def owner_set(cfg, key, value, scope=None, name=None, **kw):
    return settings.set(key, value, scope, name, by=kw.pop("by", "owner"), action_log=cfg["log"], **kw)


def log_lines(cfg):
    return [json.loads(x) for x in cfg["log"].read_text().splitlines()] if cfg["log"].exists() else []


# ---------- the definition ----------
def test_definition_is_well_formed():
    keys = [s["key"] for s in D.SETTINGS]
    assert len(keys) == len(set(keys))
    for s in D.SETTINGS:
        assert tuple(s) == D.FIELDS, s["key"]
        assert s["type"] in D.TYPES and s["scope"] in D.SCOPES and s["label"] and s["description"]
        assert all(x in D.SCOPES and x != s["scope"] for x in s["override"])
        assert service.problem(s["key"], s["default"]) is None or s["type"] == "secret_path", s["key"]
        assert not isinstance(s["default"], dict)
        if s["type"] == "int":
            lo, hi = s["minimum"], s["maximum"]
            assert (lo is None or s["default"] >= lo) and (hi is None or s["default"] <= hi)


def test_dispatcher_group_matches_the_dispatcher_defaults():
    group = {s["key"]: s["default"] for s in D.SETTINGS if s["group"] == "dispatcher"}
    assert group == queue_core.DEFAULTS


def test_page_bounds_are_those_of_today():
    from ckp.core import settings as old
    for k, v in old.SETTING_MINIMUMS.items():
        assert D.bounds(D.BY_KEY[k])[0] == v
    for k, v in old.SETTING_MAXIMUMS.items():
        assert D.bounds(D.BY_KEY[k])[1] == v
    assert D.BY_KEY["retries"]["minimum"] == 0


def test_project_identity_is_not_a_setting():
    assert not {"id", "name", "repo", "short"} & set(D.BY_KEY)


def test_no_os_path_in_the_definition():
    for s in D.SETTINGS:
        if s["type"] in ("path", "secret_path"):
            assert s["default"] == ""


# ---------- get and the files ----------
def test_get_returns_the_default_then_the_files_value(cfg):
    r = settings.get("workers")
    assert r["ok"] and r["data"]["value"] == 6 and r["data"]["source"] == "default"
    files.write(files.path("global"), {"workers": 3})
    r = settings.get("workers")
    assert r["data"]["value"] == 3 and r["data"]["source"] == "file"
    assert settings.get("retries")["data"]["value"] == 0


def test_the_three_scopes_use_their_own_files(cfg):
    assert owner_set(cfg, "workers", 4)["ok"]
    assert owner_set(cfg, "first", 7, "project", "alpha")["ok"]
    assert owner_set(cfg, "port", 8801, "environment", "production")["ok"]
    c = cfg["config"]
    assert json.loads((c / "settings.json").read_text()) == {"version": 1, "workers": 4}
    assert json.loads((c / "projects" / "alpha.json").read_text()) == {"version": 1, "first": 7}
    assert json.loads((c / "environments" / "production.json").read_text()) == {"version": 1, "port": 8801}
    assert settings.get("first", "project", "beta")["data"]["value"] == 1
    assert settings.get("port", "environment", "test")["data"]["value"] == 8795


def test_layout_without_cp_home_is_the_config_dir(monkeypatch):
    monkeypatch.delenv("CP_HOME", raising=False)
    from ckp.store import layout
    assert files.path("global") == layout.CONFIG_DIR / "settings.json"


def test_atomic_write_with_mode_0600_and_version(cfg, monkeypatch):
    old = os.umask(0)
    try:
        assert owner_set(cfg, "workers", 4)["ok"]
    finally:
        os.umask(old)
    f = cfg["config"] / "settings.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert not [p for p in f.parent.iterdir() if p.name.endswith(".tmp")]
    seen = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (seen.append((a, b)), real(a, b)))
    assert owner_set(cfg, "workers", 5)["ok"]
    assert seen and pathlib.Path(seen[0][1]) == f and json.loads(f.read_text())["workers"] == 5


def test_show_lists_the_scope_with_values_and_defaults(cfg):
    owner_set(cfg, "label", "com.example.job", "environment", "production")
    r = settings.show("environment", "production")
    rows = {x["key"]: x for x in r["data"]["settings"]}
    assert set(rows) == {"port", "label", "data_dir", "token_file"}
    assert rows["label"]["value"] == "com.example.job" and rows["port"]["source"] == "default"
    assert not settings.show("project")["ok"]


# ---------- set: refusals write nothing ----------
@pytest.mark.parametrize("key,value,scope,name,why", [
    ("nope", 1, "global", None, "unknown setting"),
    ("workers", "6", None, None, "not of type int"),
    ("workers", True, None, None, "not of type int"),
    ("workers", 0, None, None, "below the minimum"),
    ("runaway_minutes", 29, None, None, "below the minimum 30"),
    ("hold_pressure_level", 5, None, None, "above the maximum 4"),
    ("port", 80, "environment", "production", "below the minimum"),
    ("enabled", 1, None, None, "not of type bool"),
    ("workers", {"a": 1}, None, None, "never an object"),
    ("workers", [1], None, None, "not a list"),
    ("backup_time", "3:30", None, None, "does not have the form"),
    ("drive_folder", "relative/dir", None, None, "not an absolute path"),
    ("workers", 3, "project", "alpha", "not of the project scope"),
    ("first", 3, "project", None, "needs a name"),
    ("first", 3, "project", "../x", "needs a name"),
    ("first", 3, "global", None, "not of the global scope"),
])
def test_set_refuses_and_writes_nothing(cfg, key, value, scope, name, why):
    r = owner_set(cfg, key, value, scope, name)
    assert not r["ok"] and why in r["error"]
    assert not cfg["config"].exists() and not log_lines(cfg)


def test_set_refuses_a_worker_or_anyone_else(cfg):
    for by in ("worker", None, "Owner", ""):
        r = settings.set("workers", 3, by=by, action_log=cfg["log"])
        assert not r["ok"] and "owner" in r["error"]
    assert not cfg["config"].exists() and not log_lines(cfg)


def test_interactive_change_needs_its_reference(cfg):
    for ref in (None, "", "the owner said so", "1262"):
        r = owner_set(cfg, "workers", 3, by="interactive", ref=ref)
        assert not r["ok"] and "F-number" in r["error"]
    assert not cfg["config"].exists()
    assert owner_set(cfg, "workers", 3, by="interactive", ref="F-1262")["ok"]


def test_the_action_log_holds_before_after_by_and_ref(cfg):
    assert owner_set(cfg, "workers", 3)["ok"]
    assert owner_set(cfg, "workers", 5, by="interactive", ref="F-1262")["ok"]
    a, b = log_lines(cfg)
    assert (a["before"], a["after"], a["by"], a["ref"]) == (6, 3, "owner", None)
    assert (b["before"], b["after"], b["by"], b["ref"]) == (3, 5, "interactive, on instruction", "F-1262")
    assert b["key"] == "workers" and b["scope"] == "global" and b["action"] == "settings.set"
    assert stat.S_IMODE(cfg["log"].stat().st_mode) == 0o600


def test_set_without_a_log_path_uses_the_existing_function(cfg, monkeypatch, tmp_path):
    from ckp.api import context, queue
    monkeypatch.setattr(context, "DATA_DIR", tmp_path / "data")
    assert settings.set("first", 2, "project", "alpha", by="owner")["ok"]
    assert queue.action_log_path({"name": "alpha"}) == tmp_path / "data" / "alpha" / "actions.jsonl"
    assert json.loads((tmp_path / "data" / "alpha" / "actions.jsonl").read_text())["after"] == 2


def test_a_failed_log_write_undoes_the_change(cfg, tmp_path):
    (tmp_path / "blocker").write_text("a file, so no folder can be made under it")
    assert owner_set(cfg, "workers", 3)["ok"]
    r = settings.set("workers", 4, by="owner", action_log=tmp_path / "blocker" / "actions.jsonl")
    assert not r["ok"] and settings.get("workers")["data"]["value"] == 3


def test_set_does_not_overwrite_an_unreadable_file(cfg):
    f = files.path("global")
    f.parent.mkdir(parents=True)
    f.write_text("[1, 2]")
    r = owner_set(cfg, "workers", 3)
    assert not r["ok"] and f.read_text() == "[1, 2]"


def test_a_list_type_takes_a_flat_list_only(cfg, monkeypatch):
    monkeypatch.setitem(D.BY_KEY, "extra", dict(D.BY_KEY["workers"], key="extra", type="list:int", default=[]))
    assert service.problem("extra", [1, 2]) is None
    assert "not of type int" in service.problem("extra", [1, "2"])
    assert "not a list" in service.problem("extra", [[1]])
    assert "never an object" in service.problem("extra", [{"a": 1}])
    assert service.parse("extra", "[1, 2]") == [1, 2]


# ---------- secret paths ----------
@pytest.fixture
def never_read(monkeypatch):
    """arm(*paths): from then on any open of those files raises, as reading their content would; the settings must use stat only."""
    armed = set()

    def guard(fn):
        def wrapped(file, *a, **kw):
            if isinstance(file, (str, os.PathLike)) and os.path.abspath(os.fspath(file)) in armed:
                raise AssertionError(f"the secret {file} was opened")
            return fn(file, *a, **kw)
        return wrapped
    monkeypatch.setattr(builtins, "open", guard(builtins.open))
    monkeypatch.setattr(_io, "open", guard(_io.open))
    monkeypatch.setattr(os, "open", guard(os.open))
    return lambda *paths: armed.update(os.path.abspath(p) for p in paths)


def test_secret_path_is_checked_without_reading_it(cfg, tmp_path, never_read):
    s = tmp_path / "keys" / "secret-token"
    s.parent.mkdir()
    s.write_bytes(b"\xff\xfe not text")   # also unreadable as text
    os.chmod(s, 0o600)
    never_read(s)
    r = owner_set(cfg, "token_file", str(s), "environment", "production")
    assert r["ok"], r
    assert settings.get("token_file", "environment", "production")["data"]["value"] == str(s)
    assert settings.check()["ok"]


def test_secret_path_refuses_a_wrong_mode_a_missing_file_and_a_git_tree(cfg, tmp_path, never_read):
    s = tmp_path / "secret-a"
    s.write_text("x")
    os.chmod(s, 0o644)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    g = repo / "sub" / "secret-b"
    g.parent.mkdir()
    g.write_text("x")
    os.chmod(g, 0o600)
    never_read(s, g, tmp_path / "secret-missing")
    r = owner_set(cfg, "token_file", str(g), "environment", "production")
    assert not r["ok"] and "git working tree" in r["error"]
    r = owner_set(cfg, "token_file", str(s), "environment", "production")
    assert not r["ok"] and "mode 0644" in r["error"]
    r = owner_set(cfg, "token_file", str(tmp_path / "secret-missing"), "environment", "production")
    assert not r["ok"] and "does not exist" in r["error"]
    assert not cfg["config"].exists()


# ---------- check ----------
def test_check_is_clean_on_nothing_and_on_good_files(cfg):
    from ckp.store import registry
    assert settings.check()["ok"]
    registry.save([{"name": "alpha", "repo": "own/alpha", "short": "AL"}])   # PC-211: a project file is named after a registered project
    owner_set(cfg, "workers", 3)
    owner_set(cfg, "first", 2, "project", "alpha")
    r = settings.check()
    assert r["ok"] and len(r["data"]["files"]) == 2


def test_check_finds_each_problem_and_changes_nothing(cfg, tmp_path):
    c = cfg["config"]
    (c / "projects").mkdir(parents=True)
    (c / "environments").mkdir()
    secret = tmp_path / "secret-loose"
    secret.write_text("x")
    os.chmod(secret, 0o644)
    files.write(c / "settings.json", {"workers": 0, "bogus": 1, "first": 2})
    files.write(c / "projects" / "alpha.json", {"first": 1, "workers": 2})
    files.write(c / "environments" / "production.json", {"token_file": str(secret), "port": 70000})
    files.write(c / "environments" / "test.json", {"token_file": str(tmp_path / "secret-gone")})
    (c / "projects" / "broken.json").write_text("{")
    (c / "stray.json").write_text("{}")
    before = {p: p.read_bytes() for p in c.rglob("*") if p.is_file()}
    r = settings.check()
    text = "\n".join(r["data"]["problems"])
    assert not r["ok"]
    assert "unknown setting 'bogus'" in text                                        # unknown key
    assert "workers: 0 is below the minimum" in text                                # out of bounds
    assert "port: 70000 is above the maximum" in text
    assert "first is a setting of the project scope" in text                        # wrong scope
    assert "workers is held in the scopes global, project" in text                  # two scopes, not overridable
    assert "stray.json is not in the settings layout" in text                       # outside the layout
    assert "mode 0644" in text and "does not exist" in text                         # secret paths
    assert "broken.json is not JSON" in text
    assert before == {p: p.read_bytes() for p in c.rglob("*") if p.is_file()}


# ---------- the command line ----------
def run_cli(argv, capsys):
    a = cli.build_parser().parse_args(argv)
    code = a.func(a)
    return code, json.loads(capsys.readouterr().out)


def test_cli_calls_the_same_functions(monkeypatch, capsys):
    calls = []
    for fn in ("show", "get", "set", "check"):
        monkeypatch.setattr(settings, fn, lambda *a, _fn=fn, **kw: (calls.append((_fn, a, kw)), {"ok": True, "error": None, "data": _fn})[1])
    run_cli(["settings", "show", "--scope", "project", "--name", "alpha"], capsys)
    run_cli(["settings", "get", "workers"], capsys)
    run_cli(["settings", "set", "workers", "3", "--by", "interactive", "--ref", "F-1262"], capsys)
    run_cli(["settings", "check"], capsys)
    assert calls == [("show", ("project", "alpha"), {}), ("get", ("workers", None, None), {}),
                     ("set", ("workers", 3, None, None), {"by": "interactive", "ref": "F-1262"}), ("check", (), {})]


def test_cli_end_to_end(cfg, capsys, monkeypatch):
    from ckp.api import context
    from ckp.store import registry
    monkeypatch.setattr(context, "DATA_DIR", cfg["log"].parent / "data")
    code, out = run_cli(["settings", "set", "workers", "3", "--by", "owner"], capsys)
    assert code == 1 and "no action log" in out["error"]          # no project registered, no log given
    registry.save([{"name": "alpha", "repo": "o/alpha"}])
    code, out = run_cli(["settings", "set", "workers", "3", "--by", "owner"], capsys)
    assert code == 0 and out["data"]["action_log"] == str(cfg["log"].parent / "data" / "alpha" / "actions.jsonl")
    code, out = run_cli(["settings", "set", "workers", "4", "--by", "owner", "--action-log", str(cfg["log"])], capsys)
    assert code == 0 and log_lines(cfg)[0]["before"] == 3
    code, out = run_cli(["settings", "set", "port", "8802", "--scope", "environment", "--name", "production", "--by", "owner"], capsys)
    assert code == 0 and out["data"]["after"] == 8802
    code, out = run_cli(["settings", "get", "port", "--scope", "environment", "--name", "production"], capsys)
    assert code == 0 and out["data"]["value"] == 8802
    code, out = run_cli(["settings", "set", "enabled", "maybe", "--by", "owner"], capsys)
    assert code == 1 and "true or false" in out["error"]
    code, out = run_cli(["settings", "set", "workers", "3", "--by", "interactive"], capsys)
    assert code == 1 and "F-number" in out["error"]
    code, out = run_cli(["settings", "check"], capsys)
    assert code == 0 and out["ok"]
    assert cli.main(["settings", "set", "workers", "3", "--by", "worker"]) == 2
