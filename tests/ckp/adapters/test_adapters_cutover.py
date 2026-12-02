"""PC-200: the live adapter of `ckp cutover` over temporary folders: the freeze switch, the setting task_store, the sandbox's copies;
PC-211: the highest legacy number, the firing check through the consumers' own keys, and a rehearsal over copies with a fake legacy
source (the registry under the test's CP_HOME, tests/conftest.py)."""
import json

from ckp.adapters import cutover as A
from ckp.core import cutover as C
from ckp.core import workflow as W
from ckp.settings import files
from ckp.store import registry, taskdb
from tests.ckp.core import test_legacy_tasks as LT


def live(tmp_path, **kw):
    return A.Live(home=tmp_path / "home", config=tmp_path / "config", queue_root=tmp_path / "queue", action_log=tmp_path / "actions.jsonl",
                  **kw)


def test_the_freeze_switches_the_dispatcher_off_and_puts_it_back(tmp_path):
    ad = live(tmp_path)
    f = tmp_path / "queue" / "dispatcher-settings.json"
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"workers": 4}))
    before = ad.freeze()
    assert json.loads(f.read_text()) == {"workers": 4, "enabled": False}
    ad.unfreeze(before)
    assert json.loads(f.read_text()) == {"workers": 4}
    f.write_text(json.dumps({"enabled": True}))
    ad.unfreeze(ad.freeze())
    assert json.loads(f.read_text()) == {"enabled": True}


def test_task_store_is_a_project_setting_logged_with_before_and_after(tmp_path):
    ad = live(tmp_path)
    assert ad.get_store("PC") == "github"
    assert ad.set_store("PC", "database")["ok"] and ad.get_store("PC") == "database"
    line = json.loads((tmp_path / "actions.jsonl").read_text().splitlines()[-1])
    assert (line["key"], line["before"], line["after"], line["scope"], line["name"]) == ("task_store", "github", "database", "project", "PC")
    assert not ad.set_store("PC", "elsewhere")["ok"]
    assert not live(tmp_path, by="interactive").set_store("PC", "github")["ok"]   # the IA needs the owner's instruction


def test_the_sandbox_works_on_copies(tmp_path):
    ad = live(tmp_path)
    ad.set_store("PC", "github")
    db = tmp_path / "live.db"
    taskdb.open_db(db).close()
    before = db.read_bytes()
    box = ad.sandbox(tmp_path / "box", db)
    assert box.db().exists() and box.db() != db
    assert box.set_store("PC", "database")["ok"] and box.get_store("PC") == "database"
    assert ad.get_store("PC") == "github" and db.read_bytes() == before
    assert box.freeze() is None and box.running_workers() == []
    assert box.notice_dir({"name": "cp"}).is_relative_to(tmp_path / "box")


CP = {"name": "project-cockpit", "short": "PC", "repo": "own/project-cockpit", "repo_dir": "/r/pc"}
NODES = [LT.node(1, ["type:feature"]), LT.node(2, ["released", "type:feature"], [LT.ev("released", LT.T1)]),
         LT.node(12, state="CLOSED", reason="COMPLETED", closed=LT.T3)]   # a closed issue: not imported, its number still counts


def test_the_firing_check_reads_through_the_consumers_own_keys(tmp_path):
    registry.save([CP])
    ad = live(tmp_path)
    db = tmp_path / "w.db"
    assert "the commands read the setting task_store of project-cockpit as github" in ad.fire(str(db), CP)[1]
    ad.set_store("project-cockpit", "database")
    assert "finds no database" in ad.fire(str(db), CP)[1]
    conn = taskdb.open_db(db)
    W.add_project(conn, "PC", "project-cockpit", CP["repo"], "owner")
    conn.close()
    assert ad.fire(str(db), CP) == (True, "0 released task(s) read")
    f = tmp_path / "queue" / "dispatcher-settings.json"
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"projects": [{"short": "project-cockpit", "repo": CP["repo"], "repo_dir": "/r/pc"}]}))
    assert "lists project-cockpit under its name, not under its short PC" in ad.fire(str(db), CP)[1]
    assert "do not resolve XX" in ad.fire(str(db), dict(CP, short="XX"))[1]


def test_one_legacy_read_gives_the_open_issues_and_the_highest_number(tmp_path):
    run = LT.Run(NODES)
    ad = A.Live(run=run, config=tmp_path / "config")
    assert [r["number"] for r in ad.legacy(CP)] == [1, 2] and ad.highest(CP) == 12
    calls = len(run.calls)
    assert ad.highest(CP) == 12 and len(run.calls) == calls   # the last read's
    assert A.Live(run=LT.Run(NODES)).highest(CP) == 12         # a read when there was none


def test_the_rehearsal_exercises_the_four_seams_on_copies(tmp_path):
    """The setting under the registered name, `first` from the highest legacy number, the Dispatcher's keys mapped in a copy of its file,
    and the check through the commands' and the Dispatcher's own keys; nothing live changes."""
    registry.save([CP])
    config, queue = tmp_path / "config", tmp_path / "queue"
    files.write(files.path("project", "project-cockpit", config), {"effort_bug": "high"})
    disp = queue / "dispatcher-settings.json"
    disp.parent.mkdir(parents=True)
    disp.write_text(json.dumps({"enabled": True, "projects": [{"short": "project-cockpit", "repo": CP["repo"], "repo_dir": "/r/pc"},
                                                              {"short": "other", "repo": "own/other", "repo_dir": "/r/o"}]}))
    live_before = {p: p.read_bytes() for p in (*config.rglob("*.json"), disp)}
    ad = A.Live(run=LT.Run(NODES), config=config, queue_root=queue, action_log=tmp_path / "actions.jsonl")
    db = tmp_path / "live" / "workflow.db"
    p = C.plan(ad, apply=True, db=str(db), by="owner", defaults={"type": "feature", "priority": 2})
    assert p["ok"], p["error"]
    box = tmp_path / "box"
    r = C.rehearse(ad, p["data"]["file"], box, apply=True)
    assert r["ok"], r["error"]
    steps = {s["step"]: s["detail"] for s in r["data"]["steps"]}
    assert steps["numbering"] == "first = project-cockpit 13" and steps["check"]
    assert steps["keys"].startswith(f"project-cockpit -> PC in {box / 'dispatcher-settings.json'}")
    assert files.read(box / "config" / "projects" / "project-cockpit.json") == {"effort_bug": "high", "task_store": "database", "first": 13}
    assert not (box / "config" / "projects" / "PC.json").exists()
    assert [e["short"] for e in json.loads((box / "dispatcher-settings.json").read_text())["projects"]] == ["PC", "other"]
    assert live_before == {p: p.read_bytes() for p in (*config.rglob("*.json"), disp)} and not db.exists()
    assert ad.get_store("project-cockpit") == "github"
