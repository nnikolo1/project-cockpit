"""PC-200: `ckp cutover` (ckp/core/cutover.py, the one-shot job in ckp/settings/jobs.py): a temporary database, a fake legacy source,
a fake adapter and a fake launchd; no network."""
import copy
import datetime as dt
import json
import pathlib
import plistlib
import shutil
import sqlite3

import pytest

from ckp import cli
from ckp.core import cutover as C
from ckp.core import workflow as W
from ckp.settings import jobs
from ckp.store import taskdb

NOW = dt.datetime(2026, 12, 3, 1, 0, tzinfo=dt.timezone.utc)
PROJECT = {"name": "cp", "short": "PC", "repo": "own/cockpit"}


def rec(n, stage, parent=None, blocked_by=(), closed=None):
    return {"number": n, "title": f"task {n}", "description": "", "stage": stage, "type": "feature", "class": "must", "module": None,
            "priority": 2, "deadline": None, "parent": parent, "blocked_by": list(blocked_by), "author": None,
            "created_at": "2026-11-30T10:00:00Z", "closed_at": closed, "state_reason": None, "events": []}


RECORDS = [rec(1, "embryo"), rec(2, "released", parent=1), rec(3, "released", blocked_by=[2]),
           rec(4, "merged", closed="2026-12-01T10:00:00Z"), rec(5, "wip")]


class Fake:
    """The cut-over's adapter over memory and a temporary folder."""

    def __init__(self, tmp, records=None):
        self.tmp = pathlib.Path(tmp)
        self.reads = [copy.deepcopy(records or RECORDS)]   # each legacy read takes the next list; the last one stays
        self.stores, self.enabled, self.running, self.log = {}, True, [], []
        self.t, self.probs, self.backup, self.release = NOW, [], ("2026-12-02T03:30:00Z", True), "v2026.12.02-3"
        self.fire_ok, self.probe_hook, self.set_fail = True, None, False

    def projects(self, names=None):
        return [dict(PROJECT)]

    def legacy(self, project):
        return copy.deepcopy(self.reads.pop(0) if len(self.reads) > 1 else self.reads[0])

    def logs(self):
        return [("plog", "")], [("usage", "")], [("quota", "")]

    def get_store(self, pid):
        return self.stores.get(pid, "github")

    def set_store(self, pid, value):
        if self.set_fail:
            return {"ok": False, "error": "refused", "data": None}
        self.stores[pid] = value
        return {"ok": True, "error": None, "data": {}}

    def freeze(self):
        before, self.enabled = self.enabled, False
        return {"enabled": before}

    def unfreeze(self, before):
        self.enabled = before["enabled"] if before else self.enabled

    def running_workers(self):
        return self.running.pop(0) if self.running else []

    def notice_dir(self, project):
        return self.tmp / "data" / project["name"]

    def folder(self):
        return self.tmp / "cutover"

    def problems(self):
        return self.probs

    def backup_run(self):
        return self.backup

    def live_release(self, project):
        return self.release

    def probe(self, conn, pid):
        if self.probe_hook:
            return self.probe_hook(conn, pid)
        ids = [t["task_id"] for t in W.list_tasks(conn, pid, "released")["data"]]
        return {"task source": ids, "task list": ids}

    def fire(self, db, pid):
        return self.fire_ok, "fired" if self.fire_ok else "the firing read github"

    def record(self, r):
        self.log.append(r)

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += dt.timedelta(seconds=s)

    def sandbox(self, folder, db):
        box = Fake(folder, self.reads[0])
        pathlib.Path(folder).mkdir(parents=True, exist_ok=True)
        box._db = pathlib.Path(folder) / "workflow.db"
        if pathlib.Path(db).exists():
            shutil.copy(db, box._db)
        return box

    def db(self):
        return self._db


@pytest.fixture
def ad(tmp_path):
    return Fake(tmp_path)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "live" / "workflow.db"


RELEASE = {"project": "project-cockpit", "tag": "v2026.12.02-3"}


def planned(ad, db, approve=True, **kw):
    r = C.plan(ad, apply=True, db=str(db), by="owner", defaults={}, release=RELEASE, **kw)
    assert r["ok"], r["error"]
    if approve:
        assert C.approve(ad, r["data"]["file"], r["data"]["digest"], "owner", apply=True)["ok"]
    return r["data"]["file"]


def tasks(db):
    with sqlite3.connect(db) as c:
        return dict(c.execute("SELECT task_id, state FROM task_state ORDER BY task_id").fetchall())


def assert_untouched(ad, db, existed=False):
    assert ad.enabled is True and ad.stores == {}
    assert not (ad.folder() / C.FREEZE).exists() and not (ad.notice_dir(PROJECT) / C.NOTICE).exists()
    assert db.exists() is existed


# --- the plan and its digest

def test_the_plan_reads_only_and_its_digest_covers_it(ad, db):
    r = C.plan(ad, db=str(db), by="owner", release=RELEASE)
    assert r["ok"] and r["data"]["applied"] is False and r["data"]["file"] is None
    body = r["data"]["plan"]
    assert r["data"]["digest"] == C.digest(body)
    imp = body["imports"]["PC"]
    assert imp["counts"]["to_write"] == 5 and imp["blockers"] == [] and imp["task_ids"][0] == "PC-1"
    assert {c["name"] for c in body["checks"]} >= {"schema", "problems", "backup", "consumers", "not switched"}
    assert not db.exists() and not ad.folder().exists()
    assert ad.log[-1]["action"] == "cutover.plan" and ad.log[-1]["applied"] is False

    f = planned(ad, db, approve=False)
    got, d = C.read_plan(f)
    assert d == C.digest(got)
    doc = json.loads(pathlib.Path(f).read_text())
    doc["plan"]["db"] = "/elsewhere.db"
    pathlib.Path(f).write_text(json.dumps(doc))
    with pytest.raises(C.Abort, match="does not match its digest"):
        C.read_plan(f)


def test_a_plan_needs_the_actor_and_the_database(ad):
    assert "--db" in C.plan(ad, db=None)["error"]
    assert "--ref" in C.plan(ad, db="x.db", by="interactive")["error"]


def test_the_approval_is_by_the_digest(ad, db):
    f = planned(ad, db, approve=False)
    assert "is not the plan's" in C.approve(ad, f, "0" * 64, "owner", apply=True)["error"]
    assert not C.approval_file(f).exists()
    d = C.read_plan(f)[1]
    assert C.approve(ad, f, d, "owner", apply=False)["ok"] and not C.approval_file(f).exists()
    assert C.approve(ad, f, d, "owner", apply=True)["ok"] and json.loads(C.approval_file(f).read_text())["digest"] == d


# --- go/no-go and the aborts before the switch

def test_the_dry_run_of_apply_is_the_go_no_go_only(ad, db):
    f = planned(ad, db)
    r = C.apply(ad, f)
    assert r["ok"] and r["data"]["applied"] is False and all(c["ok"] for c in r["data"]["checks"])
    assert_untouched(ad, db)
    assert ad.log[-1]["action"] == "cutover.apply" and ad.log[-1]["before"] == ad.log[-1]["after"]


@pytest.mark.parametrize("spoil, words", [
    (lambda ad, db, f: C.approval_file(f).unlink(), "approved"),
    (lambda ad, db, f: setattr(ad, "probs", ["no heartbeat of backup recorded"]), "problems"),
    (lambda ad, db, f: setattr(ad, "backup", ("2026-12-01T20:00:00Z", True)), "backup"),
    (lambda ad, db, f: setattr(ad, "backup", ("2026-12-02T23:00:00Z", False)), "backup"),
    (lambda ad, db, f: setattr(ad, "release", "v2026.12.02-2"), "consumers"),
    (lambda ad, db, f: ad.stores.update(PC="database"), "not switched"),
])
def test_go_no_go_refuses_and_changes_nothing(ad, db, spoil, words):
    f = planned(ad, db)
    spoil(ad, db, f)
    stores = dict(ad.stores)
    r = C.apply(ad, f, apply=True)
    assert not r["ok"] and r["error"].startswith("no go") and words in r["error"]
    assert ad.enabled is True and ad.stores == stores and not db.exists()
    assert ad.log[-1]["outcome"] == "failed" and ad.log[-1]["before"] == ad.log[-1]["after"]


def test_go_no_go_refuses_an_old_schema(ad, db):
    db.parent.mkdir(parents=True)
    taskdb.open_db(db).close()
    f = planned(ad, db)
    with sqlite3.connect(db) as c:
        c.execute(f"PRAGMA user_version = {taskdb.VERSION - 1}")   # older than the code's
    r = C.apply(ad, f, apply=True)
    assert f"schema version {taskdb.VERSION - 1}" in r["error"] and ad.enabled is True


def test_a_drain_timeout_aborts_lifts_the_freeze_and_removes_the_database(ad, db):
    f = planned(ad, db)
    ad.running = [["PC-5"]] * 1000
    r = C.apply(ad, f, apply=True, drain_minutes=2)
    assert not r["ok"] and "did not finish within 2 min" in r["error"]
    assert_untouched(ad, db)
    assert [s["step"] for s in r["data"]["steps"]][-1] == "aborted"


def test_the_drain_waits_for_the_running_workers(ad, db):
    f = planned(ad, db)
    ad.running = [["PC-5"], ["PC-5"]]
    r = C.apply(ad, f, apply=True)
    assert r["ok"], r["error"]
    assert ad.t == NOW + dt.timedelta(seconds=2 * C.POLL_S)


def test_a_verification_mismatch_aborts(ad, db):
    f = planned(ad, db)
    ad.probe_hook = lambda conn, pid: {"task source": ["PC-2"], "task list": ["PC-2", "PC-3"]}
    r = C.apply(ad, f, apply=True)
    assert not r["ok"] and "task source returns ['PC-2']" in r["error"]
    assert_untouched(ad, db)


def test_an_integrity_failure_aborts(ad, db):
    f = planned(ad, db)

    def corrupt(conn, pid):   # a dangling relation, as a damaged file would hold it
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("INSERT INTO task_dependency (task1_id, task2_id) VALUES ('PC-1', 'PC-99')")
        ids = [t["task_id"] for t in W.list_tasks(conn, pid, "released")["data"]]
        return {"task source": ids}
    ad.probe_hook = corrupt
    r = C.apply(ad, f, apply=True)
    assert not r["ok"] and "foreign_key_check" in r["error"]
    assert_untouched(ad, db)


def test_an_abort_puts_an_existing_database_back(ad, db):
    db.parent.mkdir(parents=True)
    taskdb.open_db(db).close()
    before = db.read_bytes()
    f = planned(ad, db)
    ad.probe_hook = lambda conn, pid: {"task source": []}
    assert not C.apply(ad, f, apply=True)["ok"]
    assert tasks(db) == {} and before[:16] == db.read_bytes()[:16]
    assert_untouched(ad, db, existed=True)


# --- the whole run, the second pass, the switch and the rollback

def test_the_cut_over_switches_every_project_and_reports(ad, db):
    f = planned(ad, db)
    r = C.apply(ad, f, apply=True)
    assert r["ok"], r["error"]
    assert ad.stores == {"PC": "database"} and ad.enabled is True
    assert not (ad.folder() / C.FREEZE).exists() and not (ad.notice_dir(PROJECT) / C.NOTICE).exists()
    assert tasks(db) == {"PC-1": "embryo", "PC-2": "released", "PC-3": "released", "PC-4": "merged", "PC-5": "wip"}
    steps = [s["step"] for s in r["data"]["steps"]]
    assert steps == ["go/no-go", "freeze", "drain", "backup", "import", "verify", "second pass", "switch", "check", "unfreeze"]
    assert list((ad.folder() / "backup").glob("PC-legacy-*.json"))
    text = pathlib.Path(r["data"]["report"]).read_text()
    assert "| PC | 1 | 2 | 1 |" in text and "ckp cutover rollback --apply" in text
    last = ad.log[-1]
    assert last["action"] == "cutover.apply" and last["before"] == {"task_store": {"PC": "github"}}
    assert last["after"] == {"task_store": {"PC": "database"}}
    again = C.apply(ad, f, apply=True)   # idempotent: a second run refuses, nothing is imported twice
    assert not again["ok"] and "not switched" in again["error"] and len(tasks(db)) == 5


def test_the_freeze_notice_is_written_while_frozen(ad, db):
    f = planned(ad, db)
    seen = {}

    def look():
        seen["notice"] = (ad.notice_dir(PROJECT) / C.NOTICE).exists()
        seen["enabled"] = ad.enabled
        return []
    ad.running_workers = look
    assert C.apply(ad, f, apply=True)["ok"]
    assert seen == {"notice": True, "enabled": False}


def test_the_second_pass_takes_what_changed_after_the_export_and_is_idempotent(ad, db):
    later = copy.deepcopy(RECORDS) + [rec(6, "embryo")]
    later[0]["stage"] = "released"
    ad.reads = [copy.deepcopy(RECORDS), later]
    f = planned(ad, db)
    ad.reads = [copy.deepcopy(RECORDS), later]
    r = C.apply(ad, f, apply=True)
    assert r["ok"], r["error"]
    assert r["data"]["second_pass"]["PC"] == {"new": 1, "moved": ["PC-1: embryo -> released"]}
    assert tasks(db)["PC-6"] == "embryo" and tasks(db)["PC-1"] == "released"
    conn = taskdb.open_db(db)
    try:
        body = C.read_plan(f)[0]
        _, again = C.second_pass(conn, ad, body, None, NOW)
    finally:
        conn.close()
    assert again["PC"] == {"new": 0, "moved": []}


def test_a_failure_after_the_switch_rolls_back(ad, db):
    f = planned(ad, db)
    ad.fire_ok = False
    r = C.apply(ad, f, apply=True)
    assert not r["ok"] and "does not read the database" in r["error"]
    assert ad.stores == {"PC": "github"} and ad.enabled is True and db.exists()
    assert r["data"]["steps"][-1]["step"] == "rolled back"


def test_a_refused_switch_rolls_back(ad, db):
    f = planned(ad, db)
    ad.set_fail = True
    r = C.apply(ad, f, apply=True)
    assert not r["ok"] and "task_store not set" in r["error"] and ad.enabled is True and db.exists()


def test_the_rollback(ad, db):
    f = planned(ad, db)
    assert C.apply(ad, f, apply=True)["ok"]
    C.freeze(ad, C.read_plan(f)[0], NOW)
    r = C.rollback(ad)
    assert r["ok"] and r["data"]["would"] == ["PC"] and ad.stores == {"PC": "database"} and ad.enabled is False
    r = C.rollback(ad, apply=True)
    assert r["ok"] and r["data"]["set_back"] == ["PC"] and r["data"]["lifted"] is True
    assert ad.stores == {"PC": "github"} and ad.enabled is True and db.exists()
    assert not (ad.notice_dir(PROJECT) / C.NOTICE).exists()
    assert ad.log[-1]["before"]["task_store"] == {"PC": "database"} and ad.log[-1]["after"]["task_store"] == {"PC": "github"}
    assert C.rollback(ad, apply=True)["data"]["set_back"] == []


# --- the rehearsal

def test_the_rehearsal_leaves_live_state_untouched(ad, db, tmp_path):
    db.parent.mkdir(parents=True)
    taskdb.open_db(db).close()
    before = db.read_bytes()
    f = planned(ad, db)
    box = tmp_path / "box"
    assert C.rehearse(ad, f, box)["data"]["applied"] is False and not box.exists()
    r = C.rehearse(ad, f, box, apply=True)
    assert r["ok"], r["error"]
    assert db.read_bytes() == before
    assert_untouched(ad, db, existed=True)
    assert len(tasks(box / "workflow.db")) == 5 and box in pathlib.Path(r["data"]["report"]).parents
    assert "freeze" not in [s["step"] for s in r["data"]["steps"]]
    assert ad.log[-1]["action"] == "cutover.rehearse"


# --- the schedule

class Launchd:
    def __init__(self, folder, ok=True):
        self.folder, self.ok, self.up, self.calls = pathlib.Path(folder), ok, set(), []

    def agents_dir(self):
        return self.folder

    def loaded(self, label):
        return label in self.up

    def reload(self, label, file):
        self.calls.append(("reload", label))
        if self.ok:
            self.up.add(label)
        return self.ok, "ok" if self.ok else "bootstrap failed"

    def unload(self, label):
        self.calls.append(("unload", label))
        self.up.discard(label)
        return True, "unloaded"


def test_the_schedule_renders_a_one_shot_job_and_cancels_it(tmp_path):
    agents, log_ = tmp_path / "agents", tmp_path / "actions.jsonl"
    agents.mkdir()
    lc = Launchd(agents)
    at = dt.datetime(2026, 12, 3, 2, 30).astimezone()
    kw = dict(adapter=lc, action_log=log_, cockpit_dir=str(tmp_path / "release"), python="/usr/bin/python3", env="production")
    dry = jobs.schedule_cutover(at, tmp_path / "plan.json", **kw)
    assert dry["ok"] and not list(agents.iterdir()) and "StartCalendarInterval" in dry["data"]["diff"]
    r = jobs.schedule_cutover(at, tmp_path / "plan.json", True, **kw)
    assert r["ok"] and r["data"]["loaded"]
    job = plistlib.loads(pathlib.Path(r["data"]["file"]).read_bytes())
    assert job["StartCalendarInterval"] == {"Month": 12, "Day": 3, "Hour": 2, "Minute": 30}
    assert "StartInterval" not in job and "RunAtLoad" not in job and "KeepAlive" not in job
    args = job["ProgramArguments"]
    assert args[1:5] == ["-m", "ckp", "cutover", "apply"] and "--scheduled" in args and "--apply" in args
    assert args[args.index("--plan") + 1] == str(tmp_path / "plan.json") and dt.datetime.fromisoformat(args[args.index("--at") + 1]) == at
    assert json.loads(log_.read_text().splitlines()[-1])["outcome"] == "ok"
    c = jobs.schedule_cutover(None, None, True, cancel=True, **kw)
    assert c["ok"] and not pathlib.Path(r["data"]["file"]).exists() and ("unload", job["Label"]) in lc.calls


def test_a_failed_load_leaves_nothing_installed(tmp_path):
    lc = Launchd(tmp_path, ok=False)
    r = jobs.schedule_cutover(NOW, tmp_path / "p.json", True, adapter=lc, action_log=tmp_path / "a.jsonl",
                              cockpit_dir=str(tmp_path / "rel"), python="py", env="production")
    assert not r["ok"] and not pathlib.Path(r["data"]["file"]).exists()


def test_the_scheduled_run_rechecks_and_writes_its_reason(ad, db):
    f = planned(ad, db)
    r = C.apply(ad, f, apply=True, scheduled=True, at="2026-12-02T01:00:00+00:00")   # a day late: the job of last year, say
    assert not r["ok"] and "not the scheduled time" in r["error"]
    assert "not the scheduled time" in json.loads((ad.folder() / "scheduled-run.json").read_text())["reason"]
    ad.probs = ["the last run of backup failed"]
    r = C.apply(ad, f, apply=True, scheduled=True, at="2026-12-03T00:59:00+00:00")
    assert not r["ok"] and "problems" in json.loads((ad.folder() / "scheduled-run.json").read_text())["reason"]
    assert_untouched(ad, db)
    ad.probs = []
    assert C.apply(ad, f, apply=True, scheduled=True, at="2026-12-03T00:59:00+00:00")["ok"]   # rescheduled: it can run again
    assert json.loads((ad.folder() / "scheduled-run.json").read_text())["ok"] is True


# --- the command line

def test_the_command_line_parses_every_subcommand(tmp_path):
    p = cli.build_parser()
    for argv in (["plan", "--db", "x.db", "--release", "v2026.12.02-3"], ["approve", "--plan", "p", "--digest", "d", "--apply"],
                 ["rehearse", "--plan", "p"], ["apply", "--plan", "p", "--apply", "--scheduled", "--at", "2026-12-03T02:00"],
                 ["rollback", "--apply"], ["schedule", "--at", "2026-12-03T02:00", "--plan", "p"], ["schedule", "--cancel"]):
        assert p.parse_args(["cutover", *argv]).func is cli.cmd_cutover


def test_the_command_line_plan_and_rollback(ad, db, capsys):
    a = cli.build_parser().parse_args(["cutover", "plan", "--db", str(db), "--release", "v2026.12.02-3", "--apply"])
    assert cli.cmd_cutover(a, ad=ad) == 0
    out = json.loads(capsys.readouterr().out)
    assert pathlib.Path(out["data"]["file"]).exists()
    a = cli.build_parser().parse_args(["cutover", "rollback"])
    assert cli.cmd_cutover(a, ad=ad) == 0
