"""The processing log (spec docs/specs/dispatcher-and-workers.md: 5a-5e, 3g).

One JSON line per entry in `<data_dir>/processing.jsonl`. The data folder and the backup configuration must lie outside any git
repository (5d, 5e). The backup (5e) takes the configuration path and an injected `upload(config, path)`; it runs at most once a day.
"""
import datetime as dt
import json
import logging
import pathlib
import re

log = logging.getLogger("dispatcher.plog")

REASONS = ("no start", "over N minutes", "no activity", "no note", "unusable note", "no commit in the bundle", "the Worker gave up",
           "refused repeatedly", "effort rejected")   # 5b; N is the runaway limit; PC-167: a task the vendor refused too often in a row;
# PC-208: the effective effort is not a row of the lookup effort_level
LOG_NAME, STAMP_NAME = "processing.jsonl", "backup.stamp"


def _outside_git(path):
    p = pathlib.Path(path).resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            raise ValueError(f"{path} lies inside a git repository ({d}); the processing log and its backup settings must not")


class ProcessingLog:
    def __init__(self, data_dir, now=dt.datetime.now, project_of=None):
        """project_of(task_id) -> the task's project; given when one queue serves several projects, so that every record of a task carries a `project` field."""
        _outside_git(data_dir)
        self.dir = pathlib.Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / LOG_NAME
        self.now, self.project_of = now, project_of

    def _write(self, **rec):
        t = self.now()
        rec = dict(time=(t if t.tzinfo else t.astimezone()).isoformat(timespec="seconds"), **rec)   # with the offset (PC-134): 2026-11-25T09:59:01+02:00
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        log.info("processing log: %s", rec)

    def _project(self, task_id):
        if self.project_of is None or task_id == "-":   # "-" marks an entry about no task (proxy started, WIP reconciliation)
            return {}
        try:
            return {"project": self.project_of(task_id)}
        except ValueError:
            return {}

    def event(self, task_id, task_folder, state, reason=None, worker=None, levels=None):
        """levels (PC-208): {"model", "effort"} of the run, on its start (what is passed) and its end (what ran); the model may be null."""
        self._write(task=task_id, **self._project(task_id), folder=str(task_folder), state=state, **({"reason": reason} if reason else {}), **({"worker": worker} if worker else {}),
                    **({"model": levels.get("model"), "effort": levels.get("effort")} if levels else {}))

    def runs(self, task_id):
        """PC-170: the number of the task's earlier runs, its `launched` entries; the next run's attempt is this plus one."""
        n = 0
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    n += isinstance(rec, dict) and rec.get("task") == task_id and rec.get("state") == "launched"
        except FileNotFoundError:
            pass
        return n

    def failure(self, task_id, task_folder, reason, levels=None):
        if reason not in REASONS and not re.fullmatch(r"over \d+ minutes", reason):
            raise ValueError(f"unknown failure reason {reason!r}; expected one of {REASONS}")
        self.event(task_id, task_folder, "failed", reason, levels=levels)

    def sleep(self, start, end, minutes):
        """3i: the host slept (or the Dispatcher was down) from `start` to `end` (epoch seconds)."""
        self._write(event="sleep", start=start, end=end, minutes=minutes)

    def heartbeat(self, line):
        self._write(heartbeat=line)

    def backup_due(self):
        """True when no backup was made today."""
        try:
            return (self.dir / STAMP_NAME).read_text().strip() != self.now().date().isoformat()
        except FileNotFoundError:
            return True

    def backup(self, config_path, upload):
        """Once a day: read the access details from the configuration file (a JSON file outside git) and call upload(config, log_path).
        -> True if uploaded; False if not due or the upload failed (the failure is logged, the next firing retries)."""
        if not self.backup_due():
            return False
        _outside_git(config_path)
        config = json.loads(pathlib.Path(config_path).read_text())
        try:
            upload(config, self.path)
        except Exception as ex:
            log.error("processing log backup failed: %s: %s", type(ex).__name__, str(ex)[:200])
            return False
        (self.dir / STAMP_NAME).write_text(self.now().date().isoformat())
        log.info("processing log backed up")
        return True
