"""The command line, `cockpit` and `ckp` (PC-140): thin; every command calls a function of the Cockpit and prints its Result as JSON.

    ckp env set --project P --env production --port 8800 --label com.example.job --data-dir DIR [--token-file F]
    ckp open --project P [--env production] [--host 127.0.0.1]   (the viewer in the browser at its first-visit address; the token is never printed)
    ckp env show --project P                       (the Environments view: environments, live and previous release, deploy log)
    ckp deploy --project P --repo OWNER/NAME --repo-dir DIR [--env production] [--tag vYYYY.MM.DD-N | --rollback] [--task ID] [--from-release] [--apply]
    ckp heartbeat set --job J --url PING_URL [--every-hours H]
    ckp heartbeat run --job J -- COMMAND ...        (runs the command, then pings the job's check: success or fail by its exit code)
    ckp watch [--project P ...]                     (a desktop notification for each missing heartbeat or failed or stale backup)

    ckp task list|show|file|comment|release --project P [--repo OWNER/NAME --short S] ...   (file makes embryos only; P a registered
                                                    name or short needs no --repo, PC-211)
    ckp task file|release|set ... [--model NAME|none] [--effort low|medium|high|xhigh|max|none]   (PC-205: the request; set and release
                                                    up to WIP; on GitHub the labels model:<name> and effort:<level>, created when lacking)
    ckp task priority ID P1|P2|P3 --project P --by owner|interactive [--ref F-n] [--db FILE] [--apply]   (PC-196, PC-205: up to WIP)
    ckp task merged ID --project P [--ref-commit SHA] --by owner|interactive [--ref F-n] [--db FILE] [--apply]   (PC-212: unmerged
                                                    to merged, then `ckp task close`; on GitHub the label swap)
    ckp task ... [--db FILE --by owner|interactive [--ref F-n]]   (PC-198: the store is the project setting task_store, github or
                                                    database; under database every write goes through the gate as --by)
    ckp task file ... [--priority N] [--blocked-by ID ...]   (database store only; no class: must and nice are refused)
    ckp models list [--db FILE] | set NAME [--retired 0|1] --by owner|interactive [--ref F-n] [--db FILE] [--apply]   (the model lookup)
    ckp task export-legacy --project P [--repo OWNER/NAME --short S] [--out FILE]   (the existing tasks as JSON records; read-only)
    ckp task import --project P --db FILE [--repo OWNER/NAME --short S] [--by owner|interactive]
                    [--default-type T --default-priority N] [--apply]   (PC-182: a plan unless --apply)
    ckp queue proxy restart --token-file F [--data-root DIR] [--apply --by owner|interactive [--ref F-n]] [--action-log F]   (PC-174)
    ckp queue image rebuild [--rollback] [--data-root DIR] [--apply --by owner|interactive [--ref F-n]] [--action-log F]   (PC-189)
    ckp settings show [--scope S --name N] | get KEY | set KEY VALUE --by owner|interactive [--ref F-n] | check   (ADR 0024)
    ckp settings check --fix --by owner|interactive [--ref F-n] [--apply]   (PC-211: a project file named after a short folded into the name's)
    ckp jobs apply quota|token-inputs|backup [--apply] [--cockpit-dir D --python P --projects-file F --drive D --action-log F]   (PC-175)
    ckp usage ingest --db F [--data-root DIR] [--plog F ...] [--usage F ...] [--quota F ...] [--apply]   (PC-183)
    ckp cutover plan --db F [--projects P ...] [--release TAG] [--default-type T ...] [--out F] [--apply]   (PC-200)
    ckp cutover approve --plan F --digest D | rehearse --plan F [--folder D] | apply --plan F [--scheduled --at T] | rollback
    ckp cutover schedule --at DATETIME --plan F [--cockpit-dir D] | schedule --cancel   (each a dry run unless --apply)

`jobs apply` renders one job from the settings and, with `--apply`, installs and reloads it (ckp/settings/jobs.py); without, a dry run.
`deploy`, `queue proxy restart` and `queue image rebuild` are dry runs unless `--apply` is given; a rollback is a deploy of an installed (older) tag, `--rollback` names the previous one;
every applied deploy writes a line to the deploy log (<home>/deploy-log.jsonl) and pings the heartbeat job `deploy-<project>`. A new tag is
published as a GitHub Release with the archive of the tagged tree; `--from-release` installs from that asset instead of the clone.
Exit status: 0 ok, 1 the result is not ok, 2 usage (`heartbeat run`: the command's own exit status).
"""
import argparse
import datetime as dt
import json
import logging
import pathlib
import sys
import urllib.parse

from ckp.adapters import git as git_adapter
from ckp.adapters.deploy import GitDeployAdapter
from ckp.adapters import browser, notify
from ckp.core import deploy as core_deploy
from ckp.core import environments as core_environments
from ckp.core import legacy_import, legacy_tasks
from ckp.core import monitor
from ckp.core import projects as core_projects
from ckp.core import tasks as core_tasks
from ckp.store import env as store_env, io as store_io, layout, releases

log = logging.getLogger("ckp.cli")


def _out(result):
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0 if result.get("ok") else 1


def cmd_env_set(a):
    envs = store_env.load(a.project)
    envs[a.env] = {"port": a.port, "data_dir": a.data_dir, "label": a.label, **({"token_file": a.token_file} if a.token_file else {})}
    problems = store_env.validate({a.project: envs})
    if problems:
        return _out({"ok": False, "error": "; ".join(problems), "data": None})
    store_env.save(a.project, envs)
    return _out({"ok": True, "data": {"project": a.project, "environments": envs}, "error": None})


TASK_STORE = None   # the deployment-task store (core_deploy.WorkflowTaskStore); None until the database is the live store (cut-over)


def cmd_deploy(a, adapter=None, today=None, store=None):
    """A deploy; with a live task store (`store`, else TASK_STORE) an applied deploy to production needs `--task ID`, a released task
    of type deployment of the project and environment (PC-177), and its end moves the task: success to merged, failure or rollback
    to failed, the deploy log's line as the detail. A refused or not-started deploy leaves the task as it is."""
    store = store if store is not None else TASK_STORE
    task_id = getattr(a, "task", None)
    envs = store_env.load(a.project)
    if a.env not in envs:
        return _out({"ok": False, "error": f"no environment {a.env!r} for {a.project}: create it with `ckp env set`", "data": None})
    if a.rollback:
        if a.tag:
            return _out({"ok": False, "error": "--rollback and --tag exclude one another: --rollback deploys the previous release", "data": None})
        a.tag = releases.previous(a.project)
        if not a.tag:
            return _out({"ok": False, "error": f"no previous release of {a.project} to roll back to", "data": None})
    task = None
    if task_id:
        if store is None:
            return _out({"ok": False, "error": f"--task {task_id}: the task store is not live yet (it is switched on at the cut-over)", "data": None})
        try:
            task = store.task(task_id)
        except Exception as e:  # noqa: BLE001 - an unreadable store refuses, it never deploys unsanctioned
            log.exception("task %s not read", task_id)
            return _refused(a, f"task {task_id} not read: {type(e).__name__}: {e}")
        bad = core_deploy.check_task(task, task_id, a.project, a.env, None)
        if bad:
            return _refused(a, bad)
        named = core_deploy.task_tags(task)
        if named and not a.tag:   # the task's text carries the tag: that tag is deployed (created at HEAD when it does not exist yet)
            a.tag = named[0] if git_adapter.has_tag(a.repo_dir, named[0]) else None
            if a.tag is None:
                a.new_tag = named[0]
    elif store is not None and a.apply and core_deploy.needs_task(a.env):
        return _refused(a, f"an applied deploy to {a.env} needs --task ID: a released task of type deployment of {a.project}")
    ad = adapter or GitDeployAdapter(a.project, a.repo, a.repo_dir, a.env, from_release=getattr(a, "from_release", False))
    tag = a.tag or getattr(a, "new_tag", None) or git_adapter.next_tag(a.repo_dir, today or dt.date.today())
    if task is not None:
        bad = core_deploy.check_task(task, task_id, a.project, a.env, tag)
        if bad:
            return _refused(a, bad, tag)
    res, beat = _deploy(a, ad, envs, tag)
    if not isinstance(res.get("data"), dict):
        res["data"] = {}
    if not task_id and core_deploy.needs_task(a.env) and not a.apply:   # a dry run needs no task: it says which one the deploy needs
        res["data"]["task_needed"] = core_deploy.needed_task(a.project, a.env, tag)
    if a.apply:
        if beat:
            monitor.beat(f"deploy-{a.project}", res.get("ok"), ping=notify.ping)
        rec = _log_line(a, res)
        to = core_deploy.task_outcome(res) if task_id else None
        if to:
            try:
                store.move(task_id, to, json.dumps(rec, sort_keys=True))
                log.info("task %s moved to %s", task_id, to)
                res["data"]["task"] = {"task_id": task_id, "to": to}
            except Exception as e:  # noqa: BLE001 - the move of the task must not undo the deploy; it is reported
                log.exception("task %s not moved to %s", task_id, to)
                res["data"]["task"] = {"task_id": task_id, "to": to, "error": f"{type(e).__name__}: {e}"}
    return _out(res)


def _refused(a, error, tag=None):
    """A refusal before the deploy starts; an applied one gets its line in the deploy log. The task is left as it is."""
    res = {"ok": False, "error": error, "data": {"project": a.project, "tag": tag or a.tag, "task": getattr(a, "task", None)},
           "dry_run": not a.apply}
    return _out(_logged(a, res) if a.apply else res)


def _deploy(a, ad, envs, tag):
    try:
        if a.apply and not a.tag:
            pre = core_deploy.deploy(a.project, tag, envs[a.env], ad, dry_run=True)   # readiness first: a refused deploy leaves no tag behind
            if not pre["ok"]:
                return pre, False   # refused before the tag: logged, no heartbeat
            git_adapter.tag(a.repo_dir, tag, "HEAD")
            try:
                git_adapter.push_tag(a.repo_dir, tag)
                log.info("release asset of %s published: %s", tag, ad.publish(tag))
            except Exception as e:  # noqa: BLE001 - a missing remote must not stop a local deploy; the record will say so
                log.warning("tag %s not pushed or its release asset not published: %s", tag, e)
        res = core_deploy.deploy(a.project, tag, envs[a.env], ad, dry_run=not a.apply)
    except Exception as e:  # noqa: BLE001 - a command prints its failure as a Result, never a traceback
        log.exception("deploy failed")
        res = {"ok": False, "error": f"{type(e).__name__}: {e}", "data": {"project": a.project, "tag": tag}, "dry_run": not a.apply}
    return res, True


def cmd_open(a, opener=None):
    """Open the environment's viewer at `http://HOST:PORT/?t=TOKEN` (the viewer sets its cookie on that first visit, once per host name).
    The token file is the record's `token_file`, else `<data_dir>/token`. The token is never printed, logged or put in an error."""
    def refuse(error):
        return _out({"ok": False, "error": error, "data": None})
    try:
        rec = store_env.load(a.project).get(a.env)
    except ValueError as e:
        return refuse(str(e))
    if not rec:
        return refuse(f"no environment {a.env!r} for {a.project}: create it with `ckp env set`")
    if not rec.get("token_file") and not rec.get("data_dir"):
        return refuse(f"{a.project}/{a.env} names neither a token file nor a data folder: set them with `ckp env set`")
    path = pathlib.Path(str(rec.get("token_file") or pathlib.Path(str(rec["data_dir"])) / "token")).expanduser()
    try:
        token = path.read_text().strip()
    except OSError as e:
        return refuse(f"token file {path} not readable ({type(e).__name__}): start the viewer with --token-file {path} once")
    if not token:
        return refuse(f"token file {path} is empty")
    address = f"http://{a.host}:{rec['port']}/"
    try:
        (opener or browser.open_url)(f"{address}?t={urllib.parse.quote(token, safe='')}")
    except browser.OpenerError as e:
        return refuse(f"{address} not opened: {e}")
    log.info("opened %s in the browser (first-visit address, token not shown)", address)
    return _out({"ok": True, "data": {"project": a.project, "env": a.env, "address": address}, "error": None})


def cmd_env_show(a):
    return _out(core_environments.view(a.project))


def cmd_heartbeat_set(a):
    return _out(monitor.set_check(a.job, a.url, a.every_hours))


def cmd_heartbeat_run(a, call=None):
    """Run the wrapped command, record and ping its outcome; the exit status is the command's."""
    import subprocess
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        return _out({"ok": False, "data": None, "error": "no command given after --"})
    try:
        code = (call or subprocess.call)(cmd)
    except OSError as e:
        log.error("%s could not be started: %s", cmd[0], e)
        code = 127
    _out(monitor.beat(a.job, code == 0, ping=notify.ping))
    return code


def cmd_watch(a):
    return _out(monitor.watch(notify=lambda title, text: notify.desktop(title, text), projects=a.project or None))


def _log_line(a, res):
    """One line per applied deploy, rollback or refusal in the deploy log (<home>/deploy-log.jsonl, outside every repository); the
    deployment task, the owner's sanction, stands next to the tag (PC-177). Returns the line."""
    data = res.get("data") or {}
    rec = {"time": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "project": a.project, "env": a.env,
           "tag": data.get("tag", a.tag), "task": getattr(a, "task", None), "rollback": bool(a.rollback), "ok": bool(res.get("ok")),
           "error": res.get("error")}
    try:
        store_io.append_jsonl(layout.deploy_log(), rec)
    except OSError as e:
        log.warning("deploy log not written: %s", e)
    return rec


def _logged(a, res):
    _log_line(a, res)
    return res


# --- project registry (PC-140 slice 2, part A) ---
def cmd_project(a, run=None):
    if a.sub == "add":
        rec = {"name": a.name, "repo": a.repo, "repo_dir": a.repo_dir, "short": a.short, "first": a.first}
        return _out(core_projects.add_project(rec, dry_run=a.dry_run, **({"run": run} if run else {})))
    if a.sub == "list":
        return _out(core_projects.list_projects())
    if a.sub == "show":
        return _out(core_projects.get_project(a.name))
    return _out(core_projects.remove_project(a.name))


def _project_parser(sub):
    ps = sub.add_parser("project", help="the project registry").add_subparsers(dest="sub", required=True)
    add = ps.add_parser("add", help="register a project (like git init; --dry-run changes nothing)")
    add.add_argument("--name", required=True)
    add.add_argument("--repo", required=True, help="OWNER/NAME on the hosting service")
    add.add_argument("--repo-dir", required=True)
    add.add_argument("--short", help="task-id prefix (default: the name in capitals)")
    add.add_argument("--first", type=int, help="first task number (default 1)")
    add.add_argument("--dry-run", action="store_true")
    ps.add_parser("list")
    ps.add_parser("show").add_argument("name")
    ps.add_parser("remove", help="remove the registry entry only; data is kept").add_argument("name")
    for p in ps.choices.values():
        p.set_defaults(func=cmd_project)
# --- ckp settings (ADR 0024, step 1): the same functions as the service, ckp/settings ---
def cmd_settings(a):
    from ckp import settings
    from ckp.settings import service
    if a.sub == "show":
        return _out(settings.show(a.scope, a.name))
    if a.sub == "get":
        return _out(settings.get(a.key, a.scope, a.name))
    if a.sub == "check":
        if a.fix:
            return _out(service.fix(a.apply, a.by, a.ref, action_log=a.action_log))
        return _out(settings.check())
    try:
        value = service.parse(a.key, a.value)
    except ValueError as e:
        return _out({"ok": False, "error": str(e), "data": None})
    return _out(settings.set(a.key, value, a.scope, a.name, by=a.by, ref=a.ref, **({"action_log": a.action_log} if a.action_log else {})))


def _settings_parser(sub):
    ss = sub.add_parser("settings", help="the settings: show, get, set (owner or interactive on instruction), check").add_subparsers(
        dest="sub", required=True)
    p = ss.add_parser("show", help="every setting of a scope with its value and default")
    p.add_argument("--scope", default="global", choices=("global", "project", "environment"))
    p = ss.add_parser("get", help="one setting: the file's value or the default")
    p.add_argument("key")
    p = ss.add_parser("set", help="change one setting; logged with before and after to the action log")
    p.add_argument("key")
    p.add_argument("value", help="true/false, a whole number, a text or path, or a JSON array for a list")
    p.add_argument("--by", required=True, choices=("owner", "interactive"))
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction in the feedback log, e.g. F-1262")
    p.add_argument("--action-log", help="the action log the change is written to (default: the viewer's default project's, from its job's --projects file or the registry, see ckp/settings/service.py)")
    p = ss.add_parser("check", help="read-only: unknown keys, keys in a wrong scope, stray files, bad secret paths, values out of bounds, "
                      "an installed job whose interval differs from its setting, a project file named after a short or no registered project")
    p.add_argument("--fix", action="store_true", help="fold each project file named after a short into the file of the registered name "
                   "and remove it (a dry run unless --apply; needs --by)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--by", choices=("owner", "interactive"))
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction in the feedback log, e.g. F-1262")
    p.add_argument("--action-log", help="the action log (default: the project's own)")
    for name, p in ss.choices.items():
        if name in ("get", "set"):
            p.add_argument("--scope", choices=("global", "project", "environment"), help="default: the setting's own scope")
        if name != "check":
            p.add_argument("--name", help="the project id or the environment of the scope")
        p.set_defaults(func=cmd_settings)


# --- ckp queue proxy restart (PC-174): the same function as the page will call, ckp/queue/proxy_restart ---
def cmd_queue_proxy_restart(a, probes=None):
    import os
    from ckp.queue import proxy_restart, runtime
    from ckp.settings import service
    from ckp.store import layout
    root = layout.queue(a.data_root or layout.QUEUE_ROOT)
    state = a.state or str(root["state"])
    if probes is None:
        # the new proxy runs `python -m dispatcher.proxy` from this command's own code (the deployed release), as the job's PYTHONPATH does
        code = str(pathlib.Path(__file__).resolve().parents[1])
        os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (code, os.environ.get("PYTHONPATH")) if p)
        sock = a.socket or str(root["socket"])
        cfg = runtime.Config(area=str(root["area"]), socket=sock, container=a.container_tool, name=a.container_name)
        probes = proxy_restart.real_probes(sock, a.token_file, a.usage_file or str(root["usage"]), state,
                                           a.image_workers or runtime.Config.image_workers, runtime.Runtime(cfg), a.relay_path)
    action_log = a.action_log
    if a.apply and not action_log:
        try:
            action_log = service.default_action_log("global", None)
        except Exception as e:  # noqa: BLE001 - no project to log under: the function refuses
            log.warning("no default action log: %s", e)
    return _out(proxy_restart.restart(probes, by=a.by, ref=a.ref, apply=a.apply, action_log=action_log))


def _queue_parser(sub):
    q = sub.add_parser("queue", help="the task queue's host processes").add_subparsers(dest="sub", required=True)
    px = q.add_parser("proxy", help="the host proxy of the Workers").add_subparsers(dest="action", required=True)
    p = px.add_parser("restart", help="restart the proxy while no Worker runs, so that its deployed code goes live (a dry run unless --apply)")
    p.add_argument("--token-file", required=True, help="the proxy's credential file, as the Dispatcher's job passes it")
    p.add_argument("--data-root", help="the queue's data root (default: the Dispatcher's, see ckp/store/layout.py)")
    p.add_argument("--state", help="the Dispatcher's state file (default: in the data root)")
    p.add_argument("--socket", help="the proxy's socket (default: in the data root)")
    p.add_argument("--usage-file", help="the proxy's usage file (default: in the data root)")
    p.add_argument("--image-workers", type=int, help="the Worker users in the image (default: the runtime's)")
    p.add_argument("--container-tool", default="container", help="the container tool, for the check through the relay (PC-188)")
    p.add_argument("--container-name", default="cockpit-workers", help="the Workers' container (default: the Dispatcher's)")
    p.add_argument("--relay-path", default="/opt/relay.py", help="the relay script inside the image, named when the relay needs a restart")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--by", choices=("owner", "interactive"), help="required with --apply")
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction, e.g. F-1387")
    p.add_argument("--action-log", help="the action log the restart is written to (default: as for `ckp settings set`)")
    p.set_defaults(func=cmd_queue_proxy_restart)
    im = q.add_parser("image", help="the Workers' image").add_subparsers(dest="action", required=True)
    p = im.add_parser("rebuild", help="rebuild the Workers' images from this code and bring the container up on them while no Worker runs "
                      "(a dry run unless --apply); --rollback goes back to the previous images")
    p.add_argument("--rollback", action="store_true", help="point the `:latest` tags back at the `:previous` images instead")
    p.add_argument("--repo-dir", help="the repository whose layout is built (default: this command's own code, the deployed release)")
    p.add_argument("--data-root", help="the queue's data root (default: the Dispatcher's, see ckp/store/layout.py)")
    p.add_argument("--state", help="the Dispatcher's state file (default: in the data root)")
    p.add_argument("--area", help="the Workers' area (default: in the data root)")
    p.add_argument("--container-tool", default="container")
    p.add_argument("--container-name", default="cockpit-workers")
    p.add_argument("--image", default="cockpit-worker:latest")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--by", choices=("owner", "interactive"), help="required with --apply")
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction, e.g. F-1387")
    p.add_argument("--action-log", help="the action log the rebuild is written to (default: as for `ckp settings set`)")
    p.set_defaults(func=cmd_queue_image_rebuild)


# --- ckp queue image rebuild (PC-189): ckp/queue/image_rebuild ---
def cmd_queue_image_rebuild(a, rt=None):
    from ckp.queue import image_rebuild, proxy_restart, runtime
    from ckp.settings import service
    root = layout.queue(a.data_root or layout.QUEUE_ROOT)
    state = a.state or str(root["state"])
    if rt is None:
        rt = runtime.Runtime(runtime.Config(area=a.area or str(root["area"]), socket=str(root["socket"]), container=a.container_tool,
                                            name=a.container_name, image=a.image))
    action_log = a.action_log
    if a.apply and not action_log:
        try:
            action_log = service.default_action_log("global", None)
        except Exception as e:  # noqa: BLE001 - no project to log under: the function refuses
            log.warning("no default action log: %s", e)
    kw = dict(by=a.by, ref=a.ref, apply=a.apply, action_log=action_log)
    read_state = lambda: proxy_restart.read_state(state)  # noqa: E731 - strict: a missing state refuses
    if a.rollback:
        return _out(image_rebuild.rollback(rt, read_state, **kw))
    repo = a.repo_dir or str(pathlib.Path(__file__).resolve().parents[1])
    return _out(image_rebuild.rebuild(rt, read_state, repo, **kw))


def cmd_jobs_apply(a, adapter=None):
    from ckp.settings import jobs
    return _out(jobs.apply(a.name, a.apply, adapter=adapter, action_log=a.action_log, cockpit_dir=a.cockpit_dir, python=a.python,
                           projects_file=a.projects_file, drive=a.drive))


def _jobs_parser(sub):
    js = sub.add_parser("jobs", help="the OS jobs rendered from the settings").add_subparsers(dest="sub", required=True)
    p = js.add_parser("apply", help="render one job (quota, token-inputs or backup) from the settings; with --apply install it, keep the old file "
                      "as <file>.bak-<date>, reload (or load) the job and log it; without, a dry run with the difference")
    p.add_argument("name", help="quota, token-inputs or backup")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--cockpit-dir", help="the code folder the job starts from, when no job is installed (production: the release link)")
    p.add_argument("--python", help="the absolute python program, when no job is installed (default: the python3 on PATH)")
    p.add_argument("--projects-file", help="token-inputs, when no job is installed: the projects file (default <data dir>/projects.json)")
    p.add_argument("--drive", help="backup, when no job is installed: the folder the Drive desktop app syncs (a local setting, kept only in the job file)")
    p.add_argument("--action-log", help="the action log the change is written to (default: as `ckp settings set`)")
    p.set_defaults(func=cmd_jobs_apply)


def cmd_usage_ingest(a):
    """PC-183: the runs and quota readings of the raw logs into the job and quota_reading tables (ckp/core/usage_ingest.py)."""
    from ckp.core import usage_ingest
    from ckp.store import taskdb
    db = pathlib.Path(a.db).expanduser()
    if not db.is_file():
        return _out({"ok": False, "error": f"no database at {db}: the task import creates it", "data": None})
    root = layout.queue(a.data_root or layout.QUEUE_ROOT)

    def texts(given, default):
        out = []
        for p in given or [default]:
            try:
                out.append((str(p), pathlib.Path(p).expanduser().read_text(encoding="utf-8", errors="replace")))
            except FileNotFoundError:
                out.append((str(p), None))
        return out
    conn = taskdb.open_db(db)
    try:
        return _out(usage_ingest.ingest(conn, texts(a.plog, root["plog"]), texts(a.usage, root["usage"]), texts(a.quota, root["quota"]),
                                        apply=a.apply))
    finally:
        conn.close()


def _usage_parser(sub):
    us = sub.add_parser("usage", help="the token usage records").add_subparsers(dest="sub", required=True)
    p = us.add_parser("ingest", help="the Workers' runs and the quota readings from the raw logs into the database (a dry run unless --apply)")
    p.add_argument("--db", required=True, help="the workflow-state database (it must exist)")
    p.add_argument("--data-root", help="the queue's data root, where the default logs are (default: the Dispatcher's)")
    for name, what in (("plog", "processing log"), ("usage", "proxy's usage file"), ("quota", "quota history")):
        p.add_argument(f"--{name}", action="append", help=f"a {what} to read, repeatable for rotated files (default: the one in the data root)")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_usage_ingest)


# --- ckp cutover (PC-200): ckp/core/cutover.py over the live adapter ckp/adapters/cutover.py ---
def cmd_cutover(a, ad=None, launchctl=None):
    from ckp.adapters import cutover as live
    from ckp.core import cutover
    if a.sub == "schedule":
        from ckp.settings import jobs
        try:
            at = dt.datetime.fromisoformat(a.at).astimezone() if a.at else None
        except ValueError:
            return _out({"ok": False, "error": f"--at {a.at!r} is not an ISO date and time", "data": None})
        return _out(jobs.schedule_cutover(at, a.plan, a.apply, cancel=a.cancel, adapter=launchctl, action_log=a.action_log,
                                          cockpit_dir=a.cockpit_dir, python=a.python, by=a.by))
    by, ref = getattr(a, "by", None), getattr(a, "ref", None)
    if a.sub == "apply" and ad is None:   # the writes of the night are the approved plan's actor's
        body = store_io.read_json(a.plan, {})
        by, ref = (body.get("plan") or {}).get("by"), (body.get("plan") or {}).get("ref")
    ad = ad or live.Live(by=by or "owner", ref=ref, action_log=a.action_log)
    if a.sub == "plan":
        defaults = {"type": a.default_type, "priority": a.default_priority}
        release = {"project": a.release_project, "tag": a.release} if a.release else None
        return _out(cutover.plan(ad, a.out, a.apply, names=a.projects or None, db=a.db, by=a.by, ref=a.ref, defaults=defaults,
                                 release=release))
    if a.sub == "approve":
        return _out(cutover.approve(ad, a.plan, a.digest, a.by, a.ref, a.apply))
    if a.sub == "rehearse":
        folder = a.folder or str(pathlib.Path(ad.folder()) / f"rehearsal-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}")
        return _out(cutover.rehearse(ad, a.plan, folder, a.apply))
    if a.sub == "apply":
        return _out(cutover.apply(ad, a.plan, a.apply, a.scheduled, a.at, a.drain_minutes))
    return _out(cutover.rollback(ad, a.projects or None, a.apply))


def _cutover_parser(sub):
    cs = sub.add_parser("cutover", help="the cut-over of the tasks to the workflow database (each a dry run unless --apply)").add_subparsers(
        dest="sub", required=True)

    def common(p, by=True):
        p.add_argument("--apply", action="store_true")
        p.add_argument("--action-log", help="the action log (default: as for `ckp settings set`)")
        if by:
            p.add_argument("--by", choices=("owner", "interactive"), default="owner")
            p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction")
        p.set_defaults(func=cmd_cutover)
    p = cs.add_parser("plan", help="the import plan, the usage-ingest plan and the checks for every project; --apply writes the plan file")
    p.add_argument("--projects", nargs="*", help="the projects (default: every registered one)")
    p.add_argument("--db", required=True, help="the workflow database file the cut-over writes")
    p.add_argument("--out", help="the plan file (default: <home>/cutover/plan-<time>.json)")
    p.add_argument("--release", help="the release tag that carries the consumers of task_store (checked at go/no-go)")
    p.add_argument("--release-project", default="project-cockpit", help="the project whose live release is checked")
    p.add_argument("--default-type")
    p.add_argument("--default-priority", type=int, choices=(1, 2, 3))
    common(p)
    p = cs.add_parser("approve", help="the owner's approval of a plan by its digest (<plan>.approved)")
    p.add_argument("--plan", required=True)
    p.add_argument("--digest", required=True)
    common(p)
    p = cs.add_parser("rehearse", help="the whole cut-over against a copy of the live data in a throwaway folder")
    p.add_argument("--plan", required=True)
    p.add_argument("--folder", help="the throwaway folder (default: <home>/cutover/rehearsal-<time>)")
    common(p, by=False)
    p = cs.add_parser("apply", help="the cut-over of an approved plan; without --apply the go/no-go only")
    p.add_argument("--plan", required=True)
    p.add_argument("--scheduled", action="store_true", help="the run of the scheduled job: only within hours after --at")
    p.add_argument("--at", help="with --scheduled: the time the job was scheduled for")
    p.add_argument("--drain-minutes", type=int, default=60, help="how long to wait for the running Workers")
    common(p, by=False)
    p = cs.add_parser("rollback", help="task_store back to github for every project, the freeze lifted; the database is kept")
    p.add_argument("--projects", nargs="*")
    common(p)
    p = cs.add_parser("schedule", help="a one-shot launchd job that runs `cutover apply --scheduled` at --at; --cancel removes it")
    p.add_argument("--at", help="the local date and time, ISO (2026-12-03T02:00)")
    p.add_argument("--plan")
    p.add_argument("--cancel", action="store_true")
    p.add_argument("--cockpit-dir", help="the code folder the job starts from (production: the release link)")
    p.add_argument("--python")
    common(p)


# --- ckp models (PC-205): the model lookup of the workflow database, ckp/core/tasks_db.py ---
def cmd_models(a):
    from ckp.core import tasks_db
    from ckp.store import taskdb
    db = pathlib.Path(a.db).expanduser() if a.db else layout.workflow_db()
    if not db.is_file():
        return _out({"ok": False, "error": f"no database at {db}: import the tasks first (`ckp task import`)", "data": None})
    conn = taskdb.open_db(db)
    try:
        if a.sub == "list":
            return _out(tasks_db.models(conn))
        return _out(tasks_db.set_model(conn, a.name, a.retired, a.apply, by=a.by, ref=a.ref))
    finally:
        conn.close()


def _models_parser(sub):
    ms = sub.add_parser("models", help="the model lookup: list, set (register a model before its first use, or retire it)").add_subparsers(
        dest="sub", required=True)
    p = ms.add_parser("list", help="the models by name with their retired flag")
    p.add_argument("--db", help="the workflow database (default: <home>/workflow.db)")
    p.set_defaults(func=cmd_models)
    p = ms.add_parser("set", help="register a model by name or set its retired flag (a dry run unless --apply)")
    p.add_argument("name", help="the vendor's model name with its version, e.g. claude-opus-5-5")
    p.add_argument("--retired", type=int, choices=(0, 1), help="1 hides the model from the dropdown (default for a new model: 0)")
    p.add_argument("--by", required=True, choices=("owner", "interactive"))
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction, e.g. F-1262")
    p.add_argument("--db", help="the workflow database (default: <home>/workflow.db)")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_models)


# --- ckp task (PC-140 slice 2, part B) ---
def _task_project(a):
    """The project record of the task commands: the registered project named `a.project` or whose short it is (PC-211), else from
    --repo/--short."""
    from ckp.store import registry
    rec = registry.find(a.project)
    if rec and rec.get("repo"):
        return dict(rec, short=registry.short_of(rec))
    if not a.repo:
        return None
    return {"name": a.project, "repo": a.repo, "short": a.short or a.repo.split("/")[1]}


WRITES = ("file_task", "comment", "release_task", "set_levels", "set_priority", "cancel_task", "close_task",
          "mark_merged")   # under `database`: --by is required


def _task_cmd(a, name, *args, run=None, db_only=None, **kw):
    """Run the task function `name` against the project's store (the setting task_store, PC-198): ckp/core/tasks.py for github,
    ckp/core/tasks_db.py over the workflow database for database. `db_only`: options only the database store takes ({name: value})."""
    from ckp.core import task_store
    proj = _task_project(a)
    if proj is None:
        return _out({"ok": False, "error": f"unknown project {a.project!r}: register it or give --repo OWNER/NAME", "data": None})
    if getattr(a, "by", None) is not None and (bad := task_store.actor_problem(a.by, a.ref)):
        return _out({"ok": False, "error": bad, "data": None})
    where = task_store.for_command(proj, db=getattr(a, "db", None))
    if not where["ok"]:
        return _out(where)
    given = {k: v for k, v in (db_only or {}).items() if v}
    if where["data"]["store"] == task_store.GITHUB:
        if given:
            return _out({"ok": False, "data": None, "error": f"{', '.join('--' + k.replace('_', '-') for k in given)}: only with the task store "
                                                              "database; on GitHub the owner sets them"})
        return _out(getattr(core_tasks, name)(proj, *args, **kw, **({"run": run} if run else {})))
    from ckp.core import tasks_db
    from ckp.store import taskdb
    if name in WRITES and (bad := task_store.actor_problem(getattr(a, "by", None), getattr(a, "ref", None))):
        return _out({"ok": False, "error": bad, "data": None})
    try:
        conn = taskdb.open_db(where["data"]["db"])
    except Exception as e:  # noqa: BLE001 - a newer schema or an unreadable file is the command's failure, not a traceback
        log.exception("workflow database not opened")
        return _out({"ok": False, "data": None, "error": f"the workflow database {where['data']['db']} could not be opened: {type(e).__name__}: {e}"})
    fn = getattr(tasks_db, name, None)
    if fn is None:   # a command the database store does not have yet (found at the merge of PC-196 with PC-198: the priority)
        conn.close()
        return _out({"ok": False, "data": None, "error": f"{name} is not available with the task store database yet"})
    try:
        return _out(fn(tasks_db.Store(conn, getattr(a, "by", None), getattr(a, "ref", None)), proj, *args, **kw, **given))
    finally:
        conn.close()


def cmd_task_list(a, run=None):
    return _task_cmd(a, "list_tasks", a.state, run=run)


def cmd_task_show(a, run=None):
    return _task_cmd(a, "get_task", a.id, run=run)


def _levels(a):
    return {"model": a.model, "effort": a.effort}


def cmd_task_file(a, run=None):
    return _task_cmd(a, "file_task", a.title, a.body, a.label, **_levels(a), run=run,
                     db_only={"priority": a.priority, "blocked_by": a.blocked_by})


def cmd_task_comment(a, run=None):
    return _task_cmd(a, "comment", a.id, a.text, run=run)


def cmd_task_release(a, run=None):
    return _task_cmd(a, "release_task", a.id, a.apply, **_levels(a), run=run)


def cmd_task_set(a, run=None):
    """PC-205: set or clear the model and effort a task requests while it is not yet WIP (a dry run unless --apply)."""
    return _task_cmd(a, "set_levels", a.id, apply=a.apply, **_levels(a), run=run)


def cmd_task_cancel(a, run=None):
    return _task_cmd(a, "cancel_task", a.id, a.apply, run=run)


def cmd_task_priority(a, run=None, log_action=None):
    """PC-196: set the priority P1, P2 or P3 by the owner or by the interactive agent on instruction (a dry run unless --apply); under the
    database store the gate's edit of the priority (PC-205)."""
    return _task_cmd(a, "set_priority", a.id, a.priority, a.apply, run=run, by=a.by, ref=a.ref,
                     **({"log_action": log_action} if log_action else {}))


def cmd_task_close(a, run=None):
    return _task_cmd(a, "close_task", a.id, a.apply, run=run)


def cmd_task_merged(a, run=None):
    """PC-212: record the merge of an unmerged task (a dry run unless --apply); `close` follows."""
    return _task_cmd(a, "mark_merged", a.id, a.apply, ref_commit=a.ref_commit, run=run)


def cmd_task_export_legacy(a, run=None):
    """PC-163: the existing tasks as plain records (JSON) to --out or standard output; the counts per stage on standard error. Read-only."""
    proj = _task_project(a)
    if proj is None:
        return _out({"ok": False, "error": f"unknown project {a.project!r}: register it or give --repo OWNER/NAME", "data": None})
    try:
        records = legacy_tasks.read_legacy(proj, open_only=False, **({"run": run} if run else {}))
    except legacy_tasks.LegacyReadError as e:
        return _out({"ok": False, "error": str(e), "data": None})
    text = json.dumps(records, indent=2, sort_keys=True) + "\n"
    if a.out:
        pathlib.Path(a.out).write_text(text)
    else:
        sys.stdout.write(text)
    counts = legacy_tasks.stage_counts(records)
    sys.stderr.write(f"{len(records)} task(s): " + ", ".join(f"{s} {n}" for s, n in counts.items()) + "\n")
    return 0


def cmd_task_import(a, run=None, now=None):
    """PC-182: the legacy tasks into the workflow database; the plan only, unless --apply (ckp/core/legacy_import.py)."""
    proj = _task_project(a)
    if proj is None:
        return _out({"ok": False, "error": f"unknown project {a.project!r}: register it or give --repo OWNER/NAME", "data": None})
    proj = dict(proj, short=proj.get("short") or a.short)
    defaults = {"type": a.default_type, "priority": a.default_priority}
    return _out(legacy_import.run_import(proj, a.db, apply=a.apply, by=a.by, defaults=defaults, now=now, run=run))


def level_options(p):
    """--model and --effort (PC-205); `none` clears one."""
    from ckp.core.tasks_model import EFFORTS
    p.add_argument("--model", help="the model the task requests: the vendor's name with its version, e.g. claude-opus-5-5 (none clears it)")
    p.add_argument("--effort", choices=(*EFFORTS, "none"), help="the effort the task requests (none clears it)")


def _add_task_parsers(sub):
    t = sub.add_parser("task", help="the tasks of a project: list, show, file (an embryo), comment, release, set (the model and effort), "
                       "priority, cancel, close, merged").add_subparsers(dest="sub", required=True)

    def common(p, store=False, by=True):
        p.add_argument("--project", required=True, help="the registered name or short; another name needs --repo")
        p.add_argument("--repo", help="OWNER/NAME, when the project is not in the registry")
        p.add_argument("--short", help="task-id prefix, when the project is not in the registry (default: the repository name)")
        if store:   # PC-198: the store is the project's setting task_store (github or database)
            p.add_argument("--db", help="the workflow database (default: <home>/workflow.db); used when task_store is database")
        if store and by:
            p.add_argument("--by", choices=("owner", "interactive"), help="the actor of a write to the database (required there)")
            p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction, e.g. F-1262")
    p = t.add_parser("list")
    common(p, True)
    p.add_argument("--state")
    p.set_defaults(func=cmd_task_list)
    p = t.add_parser("show")
    common(p, True)
    p.add_argument("id")
    p.set_defaults(func=cmd_task_show)
    p = t.add_parser("file")
    common(p, True)
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="")
    p.add_argument("--label", action="append", default=[],
                   help="a label; with the database store type:<T> and module:<M> are the task's type and module (no class)")
    p.add_argument("--priority", type=int, choices=(1, 2, 3), help="database store only: the priority (default 2)")
    p.add_argument("--blocked-by", action="append", default=[], help="database store only: a task that blocks the new one (repeatable; "
                   "a blocker row, nothing else)")
    level_options(p)
    p.set_defaults(func=cmd_task_file)
    p = t.add_parser("comment", help="a comment on the task's issue; with the database store (no comments there) an analysis record: "
                     "the marker <!-- analysis: clear DATE --> (or flagged, stale) with that result, any other text with the result "
                     "comment and the text as its detail")
    common(p, True)
    p.add_argument("id")
    p.add_argument("--text", required=True)
    p.set_defaults(func=cmd_task_comment)
    p = t.add_parser("release", help="release a clear embryo, with its model and effort when given (a dry run unless --apply)")
    common(p, True)
    p.add_argument("id")
    p.add_argument("--apply", action="store_true")
    level_options(p)
    p.set_defaults(func=cmd_task_release)
    p = t.add_parser("set", help="set or clear the model and effort a task not yet WIP requests (a dry run unless --apply)")
    common(p, True)
    p.add_argument("id")
    p.add_argument("--apply", action="store_true")
    level_options(p)
    p.set_defaults(func=cmd_task_set)
    p = t.add_parser("priority", help="set the priority P1, P2 or P3 of a task up to WIP, replacing any other (a dry run unless --apply)")
    common(p, True, by=False)
    p.add_argument("id")
    p.add_argument("priority", help="P1, P2 or P3")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--by", required=True, choices=("owner", "interactive"))
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction in the feedback log, e.g. F-1262")
    p.set_defaults(func=cmd_task_priority)
    for name, fn, text in (("cancel", cmd_task_cancel, "cancel a task and close its issue as not planned (a dry run unless --apply)"),
                           ("close", cmd_task_close, "close the issue of a merged task or an answered question as completed; with the "
                            "database store closing is a no-op beyond the state: a merged task stays merged (there is no issue to "
                            "close) and a question moves to cancelled (a dry run unless --apply)")):
        p = t.add_parser(name, help=text)
        common(p, True)
        p.add_argument("id")
        p.add_argument("--apply", action="store_true")
        p.set_defaults(func=fn)
    p = t.add_parser("merged", help="record that the result of an unmerged task was merged: unmerged to merged through the gate, the merge "
                     "commit in the event's detail; on GitHub the label unmerged swapped for merged. Then `ckp task close` "
                     "(a dry run unless --apply)")
    common(p, True, by=False)
    p.add_argument("id")
    p.add_argument("--ref-commit", help="the merge commit (its SHA), written into the gate's event detail")
    p.add_argument("--by", required=True, choices=("owner", "interactive"))
    p.add_argument("--ref", help="with --by interactive: the F-number of the owner's instruction in the feedback log, e.g. F-1559")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_task_merged)
    p = t.add_parser("export-legacy", help="the existing tasks as plain records for the one-time import (read-only; JSON)")
    common(p)
    p.add_argument("--out", help="the file to write (default: standard output)")
    p.set_defaults(func=cmd_task_export_legacy)
    p = t.add_parser("import", help="the legacy tasks into the workflow database through the gate (a plan unless --apply)")
    common(p)
    p.add_argument("--db", required=True, help="the workflow database file")
    p.add_argument("--by", default="interactive", choices=("owner", "interactive"), help="the actor of the import's writes")
    p.add_argument("--default-type", help="the type of the tasks that lack one (named by the owner; no default is proposed)")
    p.add_argument("--default-priority", type=int, choices=(1, 2, 3), help="the priority of the tasks that lack one")
    p.add_argument("--apply", action="store_true", help="back up the database, write, re-read and compare the counts")
    p.set_defaults(func=cmd_task_import)


def build_parser():
    p = argparse.ArgumentParser(prog="ckp", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    es = sub.add_parser("env", help="environment records").add_subparsers(dest="sub", required=True)
    es.add_parser("show", help="the Environments view of a project").add_argument("--project", required=True)
    es.choices["show"].set_defaults(func=cmd_env_show)
    e = es.add_parser("set")
    e.add_argument("--project", required=True)
    e.add_argument("--env", required=True)
    e.add_argument("--port", type=int, required=True)
    e.add_argument("--label", required=True)
    e.add_argument("--data-dir", required=True)
    e.add_argument("--token-file", help="the viewer's --token-file (default: <data dir>/token); read by `ckp open`")
    e.set_defaults(func=cmd_env_set)
    o = sub.add_parser("open", help="open the viewer in the browser at its first-visit address (the token is never printed)")
    o.add_argument("--project", required=True)
    o.add_argument("--env", default="production")
    o.add_argument("--host", default="127.0.0.1", help="the host name of the address; the cookie is set once per host name")
    o.set_defaults(func=cmd_open)
    d = sub.add_parser("deploy", help="deploy a release (a dry run unless --apply)")
    d.add_argument("--project", required=True)
    d.add_argument("--repo", required=True, help="OWNER/NAME on the hosting service")
    d.add_argument("--repo-dir", required=True)
    d.add_argument("--env", default="production")
    d.add_argument("--tag")
    d.add_argument("--task", help="the deployment task (type deployment, released): the owner's sanction; merged or failed when the deploy ends")
    d.add_argument("--apply", action="store_true")
    d.add_argument("--rollback", action="store_true", help="deploy the previous release again (no tag, no gate: it is installed)")
    d.add_argument("--from-release", action="store_true", help="install the tree from the tag's GitHub Release asset instead of the clone")
    d.set_defaults(func=cmd_deploy)
    hb = sub.add_parser("heartbeat", help="heartbeat pings to the monitoring service").add_subparsers(dest="sub", required=True)
    h = hb.add_parser("set", help="record a job's ping URL")
    h.add_argument("--job", required=True)
    h.add_argument("--url", required=True)
    h.add_argument("--every-hours", type=float, help="how often the job must run; without it a missing run is never reported")
    h.set_defaults(func=cmd_heartbeat_set)
    h = hb.add_parser("run", help="run a command and ping its outcome")
    h.add_argument("--job", required=True)
    h.add_argument("command", nargs=argparse.REMAINDER)
    h.set_defaults(func=cmd_heartbeat_run)
    w = sub.add_parser("watch", help="notify missing heartbeats and failed or stale backups")
    w.add_argument("--project", action="append", default=[], help="a project whose backup is checked (default: every registered project)")
    w.set_defaults(func=cmd_watch)
    _project_parser(sub)
    _add_task_parsers(sub)
    _settings_parser(sub)
    _queue_parser(sub)
    _jobs_parser(sub)
    _usage_parser(sub)
    _cutover_parser(sub)
    _models_parser(sub)
    return p


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s", stream=sys.stderr)
    try:
        a = build_parser().parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    return a.func(a)
