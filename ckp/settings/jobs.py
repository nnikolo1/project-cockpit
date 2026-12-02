"""The OS jobs rendered from settings (ADR 0024: the files of the operating system are generated from the settings, never edited).

`change` is the one function that changes a setting, for the command line (`ckp settings set`) and the page alike: it calls the service's
`set` (validation, the file, the action log's before and after) and, for a setting a job is rendered from, re-renders the job's file and
reloads the job in the same call. If the reload fails the setting stays changed, the job file is put back and the job reloaded with it, so the
job keeps its old interval; the failure is returned and logged, and `check` reports the job whose interval differs from the setting.

Today one setting has a job: `quota_interval_minutes`, the StartInterval of the one queue's quota collector
(<home>/task-queue/launchd/<label>.plist, the file the installer loads). A job file that does not exist is not installed here: nothing to
re-render; the interval applies when the job is rendered. The reload is injected (`reload(label, file) -> (ok, detail)`); the default is the
launchd restart of the process adapter, the one macOS-dependent place.
"""
import datetime as dt
import logging
import os
import pathlib
import plistlib

from ckp.settings import service
from ckp.store import io, layout

log = logging.getLogger("ckp.settings")

QUOTA = "quota_interval_minutes"


def quota_job_file(env=None):
    """The installed quota job of the one queue: <home>/task-queue/launchd/<label>.plist; `env` default $CP_ENV, else production."""
    from ckp.queue import launchd   # late: launchd reads the settings service
    env = env or os.environ.get("CP_ENV") or launchd.PRODUCTION
    return layout.queue(layout.home() / "task-queue")["launchd"] / f"{launchd.label('quota', launchd.QUEUE, env)}.plist"


def launchd_reload(label, file):
    """Unload and load the job `label` from `file` (launchctl bootout, bootstrap): `(ok, detail)`."""
    from ckp.adapters import process
    return process.restart_service(label, plist=file)


def _read_job(file):
    """The job's definition as a dict; ValueError when the file is not a property list."""
    try:
        job = plistlib.loads(pathlib.Path(file).read_bytes())
    except (plistlib.InvalidFileException, ValueError) as e:
        raise ValueError(f"{file} is not a property list ({e})") from None
    if not isinstance(job, dict) or "Label" not in job:
        raise ValueError(f"{file} is not a launchd job")
    return job


def _write_job(file, job):
    io.atomic_write_text(file, plistlib.dumps(job).decode(), mode=0o600)


def _reload(reload, label, file):
    try:
        return reload(label, file)
    except Exception as e:   # an injected or adapter reload that raises is a failed reload, answered rather than raised
        return False, f"reload of {label} failed: {e}"


def _record(action_log, now, **kw):
    rec = dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="settings", action="settings.job", **kw)
    try:
        service._append_log(action_log, rec)
    except OSError as e:
        log.error("the job record of %s was not written to %s: %s", kw.get("key"), action_log, e)


def apply_quota(*, config=None, job_file=None, reload=None, action_log=None, now=None):
    """Re-render the quota job's StartInterval from the setting and reload the job: a Result whose data describes the job
    (file, label, before, after in seconds, reloaded). Nothing to do when the job file does not exist."""
    from ckp.queue import launchd
    reload = reload or launchd_reload
    f = pathlib.Path(job_file or quota_job_file())
    if not f.exists():
        log.info("no quota job at %s: nothing to re-render; the interval applies when the job is rendered", f)
        return service._result(True, dict(file=str(f), installed=False, reloaded=False))
    try:
        old_bytes = f.read_bytes()
        job = _read_job(f)
        after = launchd.quota_interval(config)
        label, before = job["Label"], job.get("StartInterval")
        _write_job(f, {**job, "StartInterval": after})
    except (OSError, ValueError) as e:
        log.error("quota job %s not re-rendered: %s", f, e)
        return service._result(False, dict(file=str(f), installed=True, reloaded=False), f"the quota job {f} was not re-rendered ({e})")
    ok, detail = _reload(reload, label, f)
    data = dict(file=str(f), label=label, installed=True, before=before, after=after, reloaded=ok, detail=detail)
    if ok:
        log.info("quota job %s re-rendered (StartInterval %s -> %s s) and reloaded", label, before, after)
        if action_log:
            _record(action_log, now, key=QUOTA, label=label, file=str(f), before=before, after=after, outcome="ok", detail=detail)
        return service._result(True, data)
    io.atomic_write_text(f, old_bytes.decode(), mode=0o600)   # the old definition back: the job keeps its old interval
    back, back_detail = _reload(reload, label, f)
    data.update(restored=back, restore_detail=back_detail)
    err = (f"the setting {QUOTA} is changed, but the quota job {label} was not reloaded ({detail}); its file is put back and the job keeps "
           f"its old interval of {before} s" + ("" if back else f" once loaded again (the reload of the old file failed too: {back_detail})")
           + "; `ckp settings check` reports the difference")
    log.error(err)
    if action_log:
        _record(action_log, now, key=QUOTA, label=label, file=str(f), before=before, after=after, outcome="failed", detail=err)
    return service._result(False, data, err)


JOBS = {QUOTA: apply_quota}   # the settings an OS job is rendered from, and the function that re-renders and reloads it


def change(key, value, scope=None, name=None, by=None, ref=None, *, config=None, action_log=None, now=None, reload=None, job_file=None):
    """Change one setting (service.set: validated, written, logged with before and after) and, for a setting a job is rendered from,
    re-render and reload that job in the same call. The Result of a failed reload is not ok, carries the error and the data of the change
    (the setting stays changed); a refused change is the service's refusal, with nothing written and no job touched."""
    r = service.set(key, value, scope, name, by, ref, config=config, action_log=action_log, now=now)
    if not r["ok"] or key not in JOBS:
        return r
    j = JOBS[key](config=config, job_file=job_file, reload=reload, action_log=r["data"]["action_log"], now=now)
    return service._result(j["ok"], {**r["data"], "job": j["data"]}, j["error"])


def job_problems(*, config=None, job_file=None):
    """The installed jobs whose rendered value differs from their setting, as sentences (read-only)."""
    from ckp.queue import launchd
    f = pathlib.Path(job_file or quota_job_file())
    if not f.exists():
        return []
    try:
        job = _read_job(f)
        want = launchd.quota_interval(config)
    except (OSError, ValueError) as e:
        return [f"{f}: the quota job cannot be compared with the setting {QUOTA} ({e})"]
    have = job.get("StartInterval")
    if have == want:
        return []
    return [f"{f}: the quota job runs every {have} s, the setting {QUOTA} asks for {want} s ({want // 60} min); "
            f"`ckp settings set {QUOTA} {want // 60} --by owner` re-renders and reloads it"]


def check(*, config=None, job_file=None):
    """The service's check of the settings files, plus the installed jobs whose interval differs from the setting."""
    r = service.check(config=config)
    problems = r["data"]["problems"] + job_problems(config=config, job_file=job_file)
    return service._result(not problems, dict(r["data"], problems=problems), None if not problems else f"{len(problems)} problem(s)")
