"""PC-200: the live adapter of `ckp cutover` over temporary folders: the freeze switch, the setting task_store, the sandbox's copies."""
import json

from ckp.adapters import cutover as A
from ckp.store import taskdb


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


def test_the_firing_check_reads_the_setting_and_the_database(tmp_path):
    ad = live(tmp_path)
    db = tmp_path / "w.db"
    assert not ad.fire(str(db), "PC")[0]
    ad.set_store("PC", "database")
    assert "no database" in ad.fire(str(db), "PC")[1]
