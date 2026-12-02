"""The live adapter of `ckp cutover` (PC-200, ckp/core/cutover.py): the one place that knows where the cut-over's facts and effects are.

- the projects: the registry (`name`, `short`, `repo`); the legacy tasks: ckp/core/legacy_tasks.py through the injected `run` (read-only);
- `task_store` (PC-197): the project setting, through the settings service (`by`, `ref`: the owner, or the IA on the owner's instruction);
- the freeze: the Dispatcher's switch `enabled` in the queue's settings file (the drain: a firing starts no new Worker while it is false;
  the running Workers finish), its old value put back when the freeze is lifted; the running Workers: the Dispatcher's state file;
- the go/no-go facts: the open heartbeat and backup problems and the backup job's last run (ckp/core/monitor.py), the live release;
- the probes: the released set of the database as the task source reads it (`workflow.list_tasks`), and the firing check: the setting
  reads `database` and the database answers. The consumers' own sources (cut-over 1 to 3) plug in here.
`Sandbox` is the same over copies in a throwaway folder (the rehearsal): the database and the settings are copied, nothing live is written.
"""
import datetime as dt
import logging
import pathlib
import shutil
import sqlite3
import time

from ckp.adapters import process, run as _run
from ckp.core import cutover as C
from ckp.core import legacy_tasks, monitor
from ckp.core import workflow as W
from ckp.settings import files, service
from ckp.store import io, layout, registry, releases

log = logging.getLogger("ckp.adapters.cutover")

KEY = "task_store"


class Live:
    def __init__(self, run=_run, home=None, config=None, queue_root=None, by="owner", ref=None, action_log=None):
        self.run, self.home, self.config = run, home, config
        self.queue = layout.queue(queue_root or layout.QUEUE_ROOT)
        self.by, self.ref, self.action_log = by, ref, action_log

    def projects(self, names=None):
        recs = [r for r in registry.load(self.home) if r.get("name") and r.get("repo")]
        recs = [dict(r, short=r.get("short") or r["repo"].split("/")[1]) for r in recs]
        if names:
            unknown = sorted(set(names) - {r["name"] for r in recs} - {r["short"] for r in recs})
            if unknown:
                raise C.Abort(f"not registered: {', '.join(unknown)}")
            recs = [r for r in recs if r["name"] in names or r["short"] in names]
        return recs

    def legacy(self, project):
        try:
            return legacy_tasks.read_legacy(project, run=self.run)
        except legacy_tasks.LegacyReadError as e:
            raise C.Abort(str(e)) from e

    def logs(self):
        def texts(path):
            return [(str(path), io.read_text(path))]
        return texts(self.queue["plog"]), texts(self.queue["usage"]), texts(self.queue["quota"])

    def get_store(self, pid):
        r = service.get(KEY, "project", pid, config=self.config)
        return r["data"]["value"] if r["ok"] else None

    def set_store(self, pid, value):
        return service.set(KEY, value, "project", pid, self.by, self.ref, config=self.config, action_log=self._log())

    def freeze(self):
        f = self.queue["settings"]
        data = io.read_json(f, {})
        data = data if isinstance(data, dict) else {}
        before = {"file": str(f), "had": "enabled" in data, "enabled": data.get("enabled")}
        io.atomic_write_json(f, {**data, "enabled": False}, indent=1)
        log.info("the Dispatcher's switch in %s set to false for the cut-over (was %s)", f, before["enabled"])
        return before

    def unfreeze(self, before):
        if not before:
            return
        f = pathlib.Path(before["file"])
        data = io.read_json(f, {})
        data = data if isinstance(data, dict) else {}
        if before.get("had"):
            data["enabled"] = before["enabled"]
        else:
            data.pop("enabled", None)
        io.atomic_write_json(f, data, indent=1)
        log.info("the Dispatcher's switch in %s put back to %s", f, data.get("enabled", "its default"))

    def running_workers(self):
        return process.running_workers(self.queue["state"])

    def notice_dir(self, project):
        return layout.project_dir(project["name"], self.home)

    def folder(self):
        return (pathlib.Path(self.home).expanduser() if self.home else layout.home()) / "cutover"

    def problems(self):
        return [p["text"] for p in monitor.problems(self.home)]

    def backup_run(self):
        rec = monitor._state(self.home)["jobs"].get("backup") or {}
        return rec.get("last"), bool(rec.get("ok"))

    def live_release(self, project):
        try:
            return releases.current(project, self.home)
        except (OSError, ValueError):
            return None

    def probe(self, conn, pid):
        r = W.list_tasks(conn, pid, "released")
        ids = [t["task_id"] for t in r["data"]] if r["ok"] else [f"error: {r['error']}"]
        return {"task source": ids, "task list": ids}

    def fire(self, db, pid):
        if self.get_store(pid) != C.DATABASE:
            return False, f"the setting {KEY} of {pid} does not read database"
        if not pathlib.Path(db).is_file():
            return False, f"no database at {db}: the consumers fall back to github"
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                r = W.list_tasks(conn, pid, "released")
            finally:
                conn.close()
        except sqlite3.Error as e:
            return False, str(e)
        return (True, f"{len(r['data'])} released task(s) read") if r["ok"] else (False, r["error"])

    def _log(self):
        return self.action_log or service.default_action_log("global", None)

    def record(self, rec):
        f = self._log()
        if not f:
            raise OSError("no action log: register a project or pass --action-log")
        service._append_log(f, rec)

    def now(self):
        return dt.datetime.now(dt.timezone.utc)

    def sleep(self, s):
        time.sleep(s)

    def sandbox(self, folder, db):
        return Sandbox(self, folder, db)


class Sandbox(Live):
    """The live adapter over copies in `folder`: the database file and the settings folder are copied there; the freeze and the
    notices are the folder's; the legacy store and the logs are only read."""

    def __init__(self, live, folder, db):
        folder = pathlib.Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        config = folder / "config"
        src = files.config_dir(live.config)
        if src.is_dir() and not config.exists():
            shutil.copytree(src, config)
        config.mkdir(exist_ok=True)
        self._db = folder / "workflow.db"
        if pathlib.Path(db).exists() and not self._db.exists():
            s, d = sqlite3.connect(f"file:{db}?mode=ro", uri=True), sqlite3.connect(self._db)
            try:
                s.backup(d)
            finally:
                s.close()
                d.close()
        super().__init__(live.run, None, config, live.queue["dir"], live.by, live.ref, folder / "actions.jsonl")
        self.box = folder

    def db(self):
        return self._db

    def freeze(self):
        return None

    def running_workers(self):
        return []

    def notice_dir(self, project):
        return self.box / "notices" / project["name"]

    def folder(self):
        return self.box

