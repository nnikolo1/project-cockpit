"""The live adapter of `ckp cutover` (PC-200, ckp/core/cutover.py): the one place that knows where the cut-over's facts and effects are.

- the projects: the registry (`name`, `short`, `repo`); the legacy tasks: ckp/core/legacy_tasks.py through the injected `run` (read-only;
  one read of every issue gives the open ones and the highest number, open or closed);
- `task_store` (PC-197) and `first`: project settings under the registered name, through the settings service (`by`, `ref`: the owner,
  or the IA on the owner's instruction);
- the freeze: the Dispatcher's switch `enabled` in the queue's settings file (the drain: a firing starts no new Worker while it is false;
  the running Workers finish), its old value put back when the freeze is lifted; the running Workers: the Dispatcher's state file; the
  same file holds the Dispatcher's project keys the cut-over maps;
- the go/no-go facts: the open heartbeat and backup problems and the backup job's last run (ckp/core/monitor.py), the live release;
- the probes: the released set of the database as the task source reads it (`workflow.list_tasks`), and the firing check through the
  consumers' own readers and keys: the commands resolve the project by its short and read `database`, the Dispatcher lists it under its
  short and its source reads `database` under that key, the database answers for it.
`Sandbox` is the same over copies in a throwaway folder (the rehearsal): the database, the settings and the Dispatcher's settings file are
copied, nothing live is written.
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
        self._highest = {}

    def projects(self, names=None):
        recs = [r for r in registry.load(self.home) if r.get("name") and r.get("repo")]
        recs = [dict(r, short=registry.short_of(r)) for r in recs]
        if names:
            unknown = sorted(set(names) - {r["name"] for r in recs} - {r["short"] for r in recs})
            if unknown:
                raise C.Abort(f"not registered: {', '.join(unknown)}")
            recs = [r for r in recs if r["name"] in names or r["short"] in names]
        return recs

    def legacy(self, project):
        try:
            recs = legacy_tasks.read_legacy(project, run=self.run, open_only=False)
        except legacy_tasks.LegacyReadError as e:
            raise C.Abort(str(e)) from e
        self._highest[project["repo"]] = max((r["number"] for r in recs), default=0)
        return legacy_tasks.split_open(recs)[0]

    def highest(self, project):
        """The highest issue number of the project, open or closed, as of the last legacy read (a read when there was none)."""
        if project["repo"] not in self._highest:
            self.legacy(project)
        return self._highest[project["repo"]]

    def logs(self):
        def texts(path):
            return [(str(path), io.read_text(path))]
        return texts(self.queue["plog"]), texts(self.queue["usage"]), texts(self.queue["quota"])

    def _get(self, key, name):
        r = service.get(key, "project", name, config=self.config)
        return r["data"]["value"] if r["ok"] else None

    def _set(self, key, name, value):
        return service.set(key, value, "project", name, self.by, self.ref, config=self.config, action_log=self._log())

    def get_store(self, name):
        return self._get(KEY, name)

    def set_store(self, name, value):
        return self._set(KEY, name, value)

    def get_first(self, name):
        return self._get("first", name)

    def set_first(self, name, value):
        return self._set("first", name, value)

    def dispatcher_settings(self):
        return self.queue["settings"]

    def freeze(self):
        f = self.dispatcher_settings()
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

    def fire(self, db, project):
        """The consumers' own readers with their own keys (PC-211): the commands' (`--project <short>`), the Dispatcher's (its listed key)."""
        from ckp.core import task_store
        from ckp.queue import tasks_db
        name, pid = project["name"], project["short"]
        rec = registry.find(pid)   # as `ckp task --project <short>` finds it (ckp/cli.py, _task_project)
        if not rec or rec.get("name") != name:
            return False, f"the commands do not resolve {pid} to the registered project {name}"
        if task_store.setting(rec, config=self.config) != C.DATABASE:
            return False, f"the commands read the setting {KEY} of {name} as github"
        listed = io.read_json(self.dispatcher_settings(), {})
        listed = listed.get("projects") if isinstance(listed, dict) else None
        if isinstance(listed, list) and name != pid and name in {e.get("short") for e in listed if isinstance(e, dict)}:
            return False, f"the Dispatcher lists {name} under its name, not under its short {pid}"
        try:
            if tasks_db.task_store(pid, db, self.config) != C.DATABASE:
                return False, f"the Dispatcher's source reads the setting {KEY} of {pid} as github or finds no database at {db}"
        except ValueError as e:
            return False, str(e)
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
    """The live adapter over copies in `folder`: the database file, the settings folder and the Dispatcher's settings file are copied
    there; the freeze and the notices are the folder's; the registry, the legacy store and the logs are only read."""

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
        self._settings = folder / "dispatcher-settings.json"
        if pathlib.Path(live.dispatcher_settings()).is_file() and not self._settings.exists():
            shutil.copy(live.dispatcher_settings(), self._settings)
        super().__init__(live.run, live.home, config, live.queue["dir"], live.by, live.ref, folder / "actions.jsonl")
        self.box = folder

    def db(self):
        return self._db

    def dispatcher_settings(self):
        return self._settings

    def freeze(self):
        return None

    def running_workers(self):
        return []

    def notice_dir(self, project):
        return self.box / "notices" / project["name"]

    def folder(self):
        return self.box

