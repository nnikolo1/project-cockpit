"""The OS jobs rendered from settings (ADR 0024: the files of the operating system are generated from the settings, never edited), and
`ckp jobs apply NAME [--apply]` (PC-175), the one tool that installs and reloads such a job.

Three jobs: `quota`, the one queue's quota collector (StartInterval from `quota_interval_minutes`; its file
<home>/task-queue/launchd/<label>.plist, PC-172), and `token-inputs`, the refresh of the token inputs (StartInterval from
`token_inputs_interval_minutes`; its file in the user's LaunchAgents folder, where the production jobs are rendered), and `backup`, the daily backup to Drive (a fixed calendar time, no setting; the Drive folder is a
local setting, given with `--drive` when no job is installed, else taken from the installed file). Any other name is refused; one call touches one job only.

`apply` renders the job with the committed renderer (ckp/queue/launchd.py) from the settings; the arguments that are not settings (the
python program, the code folder, the projects file, the log) are taken from the installed file, else from the caller. A dry run (the
default) returns the file it would write and the difference from the installed one and touches nothing. With `apply=True` it keeps the
old file as `<file name>.bak-<date>`, writes the new one, reloads the job (loads it when it was not loaded), checks that it is loaded, and
returns the old and the new definition; a failed reload or a job that is not loaded afterwards puts the old file back (reloaded when it
was loaded), and is returned as a failure. Each applied call writes one line to the action log with the before and after of the keys that
changed. The launchd calls go through the injected adapter (`ckp/adapters/launchctl.py`).

`change` is the one function that changes a setting, for the command line (`ckp settings set`) and the page alike: the service's `set`,
then, for a setting a job is rendered from and when that job is installed, `apply` of that job. A job that is not installed is not
started by a setting change: the interval applies when it is applied or rendered.
"""
import datetime as dt
import difflib
import logging
import os
import pathlib
import plistlib
import shutil
import sys

from ckp.settings import service
from ckp.store import io, layout

log = logging.getLogger("ckp.settings")

QUOTA = "quota_interval_minutes"
TOKEN_INPUTS = "token_inputs_interval_minutes"
SETTING_JOB = {QUOTA: "quota", TOKEN_INPUTS: "token-inputs"}   # the settings an OS job is rendered from, and that job
BACKUP = "backup"
NAMES = (*SETTING_JOB.values(), BACKUP)


def default_projects_file():
    """The projects file in the Cockpit's data folder: a bare list of {name, repo, repo_dir, short, first}."""
    return layout.home() / "projects.json"


def default_adapter():
    from ckp.adapters.launchctl import Launchctl
    return Launchctl()


def _env(env=None):
    from ckp.queue import launchd
    return env or os.environ.get("CP_ENV") or launchd.PRODUCTION


def _queue_root():
    return layout.home() / "task-queue"


def job_label(name, env=None):
    from ckp.queue import launchd
    if name == "quota":
        return launchd.label("quota", launchd.QUEUE, _env(env))
    return launchd.backup_label(_env(env)) if name == BACKUP else launchd.token_inputs_label(_env(env))


def default_file(name, env=None, adapter=None):
    """The installed file of the job `name`: the quota job under the queue's launchd folder, the token-inputs job in the LaunchAgents."""
    folder = layout.queue(_queue_root())["launchd"] if name == "quota" else (adapter or default_adapter()).agents_dir()
    return pathlib.Path(folder) / f"{job_label(name, env)}.plist"


def quota_job_file(env=None):
    return default_file("quota", env)


def _read_job(file):
    """The job's definition as a dict; ValueError when the file is not a property list."""
    try:
        job = plistlib.loads(pathlib.Path(file).read_bytes())
    except (plistlib.InvalidFileException, ValueError) as e:
        raise ValueError(f"{file} is not a property list ({e})") from None
    if not isinstance(job, dict) or "Label" not in job:
        raise ValueError(f"{file} is not a launchd job")
    return job


def _arg(job, flag):
    args = job.get("ProgramArguments") or []
    return args[args.index(flag) + 1] if flag in args[:-1] else None


def _render(name, old, env, config, cockpit_dir=None, python=None, projects_file=None, drive=None):
    """The job `name` rendered by the committed renderer from the settings, with the installed job's other arguments (or the given ones)."""
    from ckp.queue import launchd
    cockpit_dir = cockpit_dir or (old or {}).get("WorkingDirectory")
    if not cockpit_dir:
        raise ValueError(f"no installed {name} job to take the code folder from: give --cockpit-dir (production: the release link "
                         "<home>/releases/<project>/current)")
    cockpit_dir = os.path.abspath(os.path.expanduser(cockpit_dir))   # not resolved: a `current` link stays a link
    if env == launchd.PRODUCTION and launchd.in_working_clone(cockpit_dir):
        raise ValueError(f"production must start from a release folder, not from the working clone {cockpit_dir}")
    python = python or ((old or {}).get("ProgramArguments") or [None])[0] or shutil.which("python3") or sys.executable
    if name == "quota":
        history = old and _arg(old, "--history")
        root = pathlib.Path(history).parent if history else _queue_root()
        return launchd.quota_plist(None, queue_root=root, cockpit_dir=cockpit_dir, python=python, env=env, config=config)
    projects_file = projects_file or (old and _arg(old, "--projects-file")) or default_projects_file()
    if name == BACKUP:
        drive = drive or (old and _arg(old, "--drive"))
        if not drive:
            raise ValueError("no installed backup job to take the Drive folder from: give --drive (the folder the Drive desktop app syncs)")
        when = (old or {}).get("StartCalendarInterval") or {}
        return launchd.backup_plist(os.path.abspath(os.path.expanduser(drive)), launchd.queue_paths(_queue_root())["settings"],
                                    os.path.abspath(os.path.expanduser(projects_file)),
                                    (old or {}).get("StandardOutPath") or layout.home() / "backup.log", cockpit_dir, python, env,
                                    when.get("Hour", launchd.BACKUP_HOUR), when.get("Minute", launchd.BACKUP_MINUTE))
    log_file =(old or {}).get("StandardOutPath") or launchd.TOKEN_INPUTS_LOG
    return launchd.token_inputs_plist(os.path.abspath(os.path.expanduser(projects_file)), log_file, cockpit_dir, python, env, config=config)


def _text(job):
    return plistlib.dumps(job).decode() if job is not None else ""


def _changes(old, new):
    """The keys whose value differs: ({key: before}, {key: after}); a job that was not installed has every key new."""
    old = old or {}
    keys = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
    return {k: old.get(k) for k in keys}, {k: new.get(k) for k in keys}


def _backup(f, now):
    """Copy the installed file to <name>.bak-<date> (a further one of the same day gets -2, -3 ...); its path."""
    stem = f"{f.name}.bak-{now.date().isoformat()}"
    b, n = f.with_name(stem), 2
    while b.exists():
        b, n = f.with_name(f"{stem}-{n}"), n + 1
    shutil.copy2(f, b)
    return b


def _record(action_log, now, **kw):
    rec = dict(t=now.isoformat(timespec="seconds"), source="jobs", action="jobs.apply", **kw)
    try:
        service._append_log(action_log, rec)
    except OSError as e:
        log.error("the record of the job %s was not written to %s: %s", kw.get("job"), action_log, e)


def _call(fn, *args):
    try:
        return fn(*args)
    except Exception as e:   # an adapter that raises is a failed call, answered rather than raised
        return False, f"{getattr(fn, '__name__', 'launchctl')} failed: {e}"


def _loaded(adapter, label):
    try:
        return bool(adapter.loaded(label))
    except Exception as e:   # an adapter that cannot tell counts the job as not loaded
        log.warning("whether %s is loaded is unknown: %s", label, e)
        return False


def apply(name, apply=False, *, env=None, config=None, job_file=None, adapter=None, action_log=None, now=None, only_installed=False,
          cockpit_dir=None, python=None, projects_file=None, drive=None, by=None):  # noqa: A002 - the command's name
    """Render the job `name` (quota, token-inputs or backup) from the settings and, with `apply`, install it and reload it. A Result whose data
    holds file, label, installed, diff, before and after (the old and the new definition); applied: also backup, was_loaded, loaded,
    action (loaded or reloaded). `only_installed`: a job that is not installed is left alone (the settings change path)."""
    if name not in NAMES:
        return service._result(False, error=f"unknown job {name!r}: `ckp jobs apply` knows {', '.join(NAMES)}")
    adapter = adapter or default_adapter()
    env = _env(env)
    f = pathlib.Path(job_file or default_file(name, env, adapter))
    label = job_label(name, env)
    if only_installed and not f.exists():
        log.info("no %s job at %s: nothing to re-render; the interval applies when the job is applied", name, f)
        return service._result(True, dict(job=name, file=str(f), label=label, installed=False, reloaded=False))
    old_bytes = None
    try:
        old_bytes = f.read_bytes() if f.exists() else None
        old = _read_job(f) if old_bytes is not None else None
        new = _render(name, old, env, config, cockpit_dir, python, projects_file, drive)
    except (OSError, ValueError) as e:
        log.error("%s job %s not rendered: %s", name, f, e)
        return service._result(False, dict(job=name, file=str(f), label=label, installed=old_bytes is not None),
                               f"the {name} job {f} was not rendered ({e})")
    diff = "".join(difflib.unified_diff(_text(old).splitlines(True), _text(new).splitlines(True), f"{f} (installed)", f"{f} (rendered)"))
    data = dict(job=name, file=str(f), label=label, installed=old is not None, diff=diff, before=old, after=new, applied=False)
    if not apply:
        log.info("dry run of the %s job %s: %s", name, f, "no difference" if not diff else "it would change")
        return service._result(True, data)
    now = now or dt.datetime.now(dt.timezone.utc)
    action_log = action_log or service.default_action_log("global", None)
    if not action_log:
        return service._result(False, data, "no action log to record the change in: register a project or pass --action-log")
    was_loaded = _loaded(adapter, label)
    try:
        backup = _backup(f, now) if old is not None else None
        io.atomic_write_text(f, _text(new), mode=0o600)
    except OSError as e:
        log.error("%s job %s not written: %s", name, f, e)
        return service._result(False, data, f"the {name} job {f} was not written ({e})")
    ok, detail = _call(adapter.reload, label, f)
    loaded = _loaded(adapter, label) if ok else False
    before, after = _changes(old, new)
    rec = dict(job=name, label=label, file=str(f), backup=str(backup) if backup else None, before=before, after=after, by=by)
    data.update(applied=True, backup=str(backup) if backup else None, was_loaded=was_loaded, loaded=loaded, reloaded=ok and loaded,
                action="reloaded" if was_loaded else "loaded", detail=detail)
    if ok and loaded:
        log.info("%s job %s %s from %s: %s -> %s", name, label, data["action"], f, before, after)
        _record(action_log, now, **rec, outcome="ok", detail=detail)
        return service._result(True, data)
    if ok:
        detail = f"{label} is not loaded after the reload ({detail})"
    if old_bytes is None:   # nothing was installed: the new file goes again
        f.unlink(missing_ok=True)
        back, back_detail = True, "no old file"
    else:
        io.atomic_write_text(f, old_bytes.decode(), mode=0o600)
        back, back_detail = _call(adapter.reload, label, f) if was_loaded else (True, "the old job was not loaded")
        backup.unlink(missing_ok=True)   # the old file is in place again
    data.update(backup=None, restored=back, restore_detail=back_detail)
    err = (f"the {name} job {label} was not {data['action']} ({detail}); "
           + ("its old file is back in place" + ("" if back else f", but the reload of the old file failed too: {back_detail}")
              if old_bytes is not None else "the new file is removed, nothing is installed"))
    log.error(err)
    _record(action_log, now, **{**rec, "backup": None}, outcome="failed", detail=err)
    return service._result(False, data, err)


def change(key, value, scope=None, name=None, by=None, ref=None, *, config=None, action_log=None, now=None, adapter=None, job_file=None):
    """Change one setting (service.set: validated, written, logged with before and after) and, for a setting a job is rendered from,
    apply that installed job in the same call (`apply`). The Result of a failed reload is not ok, carries the error and the data of the
    change (the setting stays changed); a refused change is the service's refusal, with nothing written and no job touched."""
    r = service.set(key, value, scope, name, by, ref, config=config, action_log=action_log, now=now)
    if not r["ok"] or key not in SETTING_JOB:
        return r
    j = apply(SETTING_JOB[key], True, config=config, job_file=job_file, adapter=adapter, action_log=r["data"]["action_log"], now=now,
              only_installed=True, by=service.BY.get(by, by))
    if not j["ok"]:
        j["error"] = f"the setting {key} is changed, but {j['error']}; `ckp settings check` reports the difference"
    return service._result(j["ok"], {**r["data"], "job": j["data"]}, j["error"])


def job_problems(*, config=None, adapter=None):
    """The installed jobs whose StartInterval differs from their setting, as sentences (read-only)."""
    from ckp.queue import launchd
    out = []
    for key, name in SETTING_JOB.items():
        f = default_file(name, adapter=adapter)
        if not f.exists():
            continue
        try:
            have, want = _read_job(f).get("StartInterval"), launchd.interval(key, config)
        except (OSError, ValueError) as e:
            out.append(f"{f}: the {name} job cannot be compared with the setting {key} ({e})")
            continue
        if have != want:
            out.append(f"{f}: the {name} job runs every {have} s, the setting {key} asks for {want} s ({want // 60} min); "
                       f"`ckp jobs apply {name} --apply` re-renders and reloads it")
    return out


def check(*, config=None, adapter=None):
    """The service's check of the settings files, plus the installed jobs whose interval differs from the setting."""
    r = service.check(config=config)
    problems = r["data"]["problems"] + job_problems(config=config, adapter=adapter)
    return service._result(not problems, dict(r["data"], problems=problems), None if not problems else f"{len(problems)} problem(s)")


# --- the one-shot job of the cut-over (PC-200): `ckp cutover schedule`, with the same backup, reload, check and record as `apply` ---

CUTOVER = "cutover"


def schedule_cutover(at, plan, apply=False, *, cancel=False, env=None, job_file=None, adapter=None, action_log=None, now=None,
                     cockpit_dir=None, python=None, log_file=None, by=None):
    """Render the one-shot job that runs `ckp cutover apply --plan PLAN --scheduled` at `at` (an aware datetime) and, with `apply`,
    install and load it (the old file kept as <file>.bak-<date>; a failed load puts the old file back). `cancel`: unload and remove it.
    One line in the action log per applied call. A Result like `apply`'s."""
    from ckp.queue import launchd
    adapter = adapter or default_adapter()
    env = _env(env)
    label = launchd.cutover_label(env)
    f = pathlib.Path(job_file or pathlib.Path(adapter.agents_dir()) / f"{label}.plist")
    try:
        old_bytes = f.read_bytes() if f.exists() else None
        old = _read_job(f) if old_bytes is not None else None
        if cancel:
            new = None
        else:
            if at is None or plan is None:
                raise ValueError("schedule needs --at DATETIME and --plan FILE (or --cancel)")
            cockpit_dir = cockpit_dir or (old or {}).get("WorkingDirectory")
            if not cockpit_dir:
                raise ValueError("no installed cut-over job to take the code folder from: give --cockpit-dir (production: the release link)")
            cockpit_dir = os.path.abspath(os.path.expanduser(cockpit_dir))
            if env == launchd.PRODUCTION and launchd.in_working_clone(cockpit_dir):
                raise ValueError(f"production must start from a release folder, not from the working clone {cockpit_dir}")
            python = python or ((old or {}).get("ProgramArguments") or [None])[0] or shutil.which("python3") or sys.executable
            log_file = log_file or (old or {}).get("StandardOutPath") or str(layout.home() / "cutover" / "scheduled.log")
            new = launchd.cutover_plist(os.path.abspath(os.path.expanduser(str(plan))), at, log_file, cockpit_dir, python, env)
    except (OSError, ValueError) as e:
        return service._result(False, dict(job=CUTOVER, file=str(f), label=label), f"the cut-over job was not rendered ({e})")
    diff = "".join(difflib.unified_diff(_text(old).splitlines(True), _text(new).splitlines(True), f"{f} (installed)", f"{f} (rendered)"))
    data = dict(job=CUTOVER, file=str(f), label=label, installed=old is not None, diff=diff, before=old, after=new, applied=False)
    if not apply:
        return service._result(True, data)
    now = now or dt.datetime.now(dt.timezone.utc)
    action_log = action_log or service.default_action_log("global", None)
    if not action_log:
        return service._result(False, data, "no action log to record the change in: register a project or pass --action-log")
    before, after = _changes(old, new or {})
    rec = dict(job=CUTOVER, label=label, file=str(f), before=before, after=after, by=by)
    if cancel:
        ok, detail = _call(adapter.unload, label)
        if ok:
            f.unlink(missing_ok=True)
        data.update(applied=True, removed=ok, detail=detail)
        _record(action_log, now, **rec, outcome="ok" if ok else "failed", detail=detail)
        return service._result(ok, data, None if ok else f"the cut-over job was not unloaded ({detail})")
    try:
        backup = _backup(f, now) if old is not None else None
        io.atomic_write_text(f, _text(new), mode=0o600)
    except OSError as e:
        return service._result(False, data, f"the cut-over job {f} was not written ({e})")
    ok, detail = _call(adapter.reload, label, f)
    loaded = ok and _loaded(adapter, label)
    data.update(applied=True, backup=str(backup) if backup else None, loaded=loaded, detail=detail)
    if loaded:
        _record(action_log, now, **rec, backup=data["backup"], outcome="ok", detail=detail)
        return service._result(True, data)
    if old_bytes is None:
        f.unlink(missing_ok=True)
    else:
        io.atomic_write_text(f, old_bytes.decode(), mode=0o600)
        _call(adapter.reload, label, f)
        backup.unlink(missing_ok=True)
    data["backup"] = None
    err = f"the cut-over job {label} was not loaded ({detail}); " + ("its old file is back" if old_bytes else "nothing is installed")
    _record(action_log, now, **rec, outcome="failed", detail=err)
    return service._result(False, data, err)
