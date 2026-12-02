"""Deploy orchestration (PC-84, part B): pure; every effect goes through the store
functions or the injected adapter object `ad` (contract: docs/contracts/deploy-interfaces.md).

Adapter functions used beyond the contract's list (the contract does not name how the
core learns the facts, so the adapter supplies them): `ad.facts(project, tag, env) -> dict`,
`ad.changed_paths(project, tag) -> list[str]`, `ad.running_workers() -> list[str]`,
optionally `ad.lock_path` (default: `layout.deploy_lock()`).

A rollback is the same deploy with an older tag (PC-84 phase 2): when `facts["installed"]` is true the release folder of the tag
exists already, so the clone and test checks are skipped (that tree was checked when it was installed; the working clone is not
what is deployed) and fetch, selftest and install are skipped; the switch, restart, health check and record run as for a new tag.
"""
import logging
import re

try:  # the store is written in a parallel branch; tests replace these two names
    from ckp.store import lock, releases
except ImportError:  # pragma: no cover
    lock = releases = None

log = logging.getLogger("ckp.deploy")

WORKER_FACING = (   # the code moved to ckp/queue/ (the old paths are shims until the purge); relay.py and image/ stay standalone files
    "dispatcher/proxy.py", "dispatcher/relay.py", "dispatcher/runtime.py",
    "dispatcher/image/", "dispatcher/agent.py",
    "ckp/queue/proxy.py", "ckp/queue/runtime.py", "ckp/queue/agent.py",
)

_CHECKS = (  # (fact key, name, sentence when false, None counts as ok)
    ("clean", "clean", "the working clone has uncommitted or unpushed changes", False),
    ("tests_green", "tests", "the tests are not green", False),
    ("ahead_of_live", "ahead", "there is nothing new compared with the live release", False),
    ("ci_ok", "ci", "continuous integration is not green", True),
    ("problems_open", "problems", "heartbeat or backup problems are open", True),
    ("rollback_target", "rollback", "no previous release exists to roll back to", False),
)


def touches_workers(changed_paths):
    return [p for p in changed_paths if any(p.startswith(w) for w in WORKER_FACING)]


_INSTALLED_SKIPS = ("clean", "tests_green")   # facts of the working clone, not of an installed release


def readiness(facts):
    out = []
    for key, name, bad, none_ok in _CHECKS:
        v = facts.get(key)
        if facts.get("installed") and key in _INSTALLED_SKIPS:
            out.append({"name": name, "ok": True, "detail": "not needed: the release is installed already"})
            continue
        if v is None and none_ok:
            out.append({"name": name, "ok": True, "detail": "unknown"})
        else:
            ok = (not v) if key == "problems_open" else bool(v)
            out.append({"name": name, "ok": ok, "detail": "" if ok else bad})
    running = bool(facts.get("deploy_running"))
    out.append({"name": "no deploy running", "ok": not running,
                "detail": "another deploy is running" if running else ""})
    return out


def plan(changed_paths, running_workers):
    hit = touches_workers(changed_paths)
    if not hit:
        return {"mode": "hot", "reasons": ["no Worker-facing path changed"]}
    reasons = ["Worker-facing paths changed: " + ", ".join(hit)]
    if running_workers:
        reasons.append("held: Workers still running: " + ", ".join(running_workers))
    return {"mode": "held", "reasons": reasons}


def _result(ok, data, error=None, dry_run=True):
    return {"ok": ok, "data": data, "error": error, "dry_run": dry_run}


def deploy(project, tag, env, ad, dry_run=True):
    data = {"project": project, "tag": tag, "steps": []}

    def step(name, ok=True, detail=""):
        data["steps"].append({"step": name, "ok": ok, "detail": detail})
        (log.info if ok else log.error)("deploy %s %s: %s %s", project, tag, name, detail)

    def stop(error):
        step("stopped", False, error)
        return _result(False, data, error, dry_run)

    facts = ad.facts(project, tag, env)
    installed = bool(facts.get("installed"))
    data["installed"] = installed
    checks = readiness(facts)
    data["readiness"] = checks
    bad = [c for c in checks if not c["ok"]]
    if bad:
        return stop("not ready: " + "; ".join(c["name"] + ": " + c["detail"] for c in bad))
    step("readiness")

    running = list(ad.running_workers())
    pl = plan(ad.changed_paths(project, tag), running)
    data["plan"] = pl
    if pl["mode"] == "held" and running:
        return stop("; ".join(pl["reasons"]))
    step("plan", True, pl["mode"])

    if dry_run:
        step("dry run: nothing changed")
        return _result(True, data, None, True)

    lock_path = getattr(ad, "lock_path", None)
    if lock_path is None:
        from ckp.store import layout
        lock_path = layout.deploy_lock()
    try:
        with lock.exclusive(lock_path):
            return _run(project, tag, env, ad, data, step, installed)
    except lock.Busy:
        return stop("another deploy holds the lock")


def _run(project, tag, env, ad, data, step, installed=False):
    def fail(error, detail):
        step("failed", False, error)
        ad.record(project, tag, env, "failure", detail)
        return _result(False, data, error, False)

    if installed:
        step("install", True, "installed already: reused")
    else:
        try:
            tree = ad.fetch(tag)
            step("fetch", True, str(tree))
            ok, detail = ad.selftest(tree)
            step("selftest", ok, detail)
            if not ok:
                return fail("selftest failed", detail)
            releases.install_release(project, tag, tree)
            step("install")
        except Exception as e:  # nothing is switched yet: no rollback needed
            log.exception("deploy %s %s failed before the switch", project, tag)
            return fail("failed before the switch: %s" % e, str(e))

    try:
        releases.switch_current(project, tag)
        step("switch")
        ok, detail = ad.restart(project, env)
        step("restart", ok, detail)
        if ok:
            ok, detail = ad.health(env)
            step("health", ok, detail)
        if not ok:
            raise RuntimeError(detail)
    except Exception as e:
        log.exception("deploy %s %s failed after the switch; rolling back", project, tag)
        reason = str(e)
        try:
            back = releases.rollback(project)
            step("rollback", True, back)
            rok, rdetail = ad.restart(project, env)
            step("restart after rollback", rok, rdetail)
        except Exception as e2:
            step("rollback", False, str(e2))
            return fail("rollback failed: %s (after: %s)" % (e2, reason), reason)
        return fail("rolled back: " + reason, reason)

    ad.record(project, tag, env, "success", "deployed")
    step("record", True, "success")
    return _result(True, data, None, False)


# --- the deployment task (PC-177): a deployment is a task, its release is the owner's sanction ---

TAG_RE = re.compile(r"\bv\d{4}\.\d{2}\.\d{2}-\d+\b")
ENV_RE = re.compile(r"\benv(?:ironment)?\s*:\s*([A-Za-z0-9_.-]+)", re.IGNORECASE)
TASK_ENVS = ("production",)   # the environments whose applied deploy needs a released deployment task (when the task store is live)


def needs_task(env_name):
    return env_name in TASK_ENVS


def _text(task):
    return f"{task.get('title') or ''}\n{task.get('description') or ''}"


def task_tags(task):
    """The distinct release tags the task's text names, in order of appearance."""
    return list(dict.fromkeys(TAG_RE.findall(_text(task))))


def task_env(task):
    """The environment the task's text names (`environment: NAME` or `env: NAME`); production when it names none."""
    m = ENV_RE.search(_text(task))
    return m.group(1) if m else "production"


def check_task(task, task_id, project, env_name, tag=None):
    """None when `task` sanctions the deploy of `tag` (None: not known yet) of `project` to `env_name`, else the refusal as a
    sentence. `task` is the store's record (`project_id`, `project`, `type`, `state`, `title`, `description`) or None."""
    if task is None:
        return f"no task {task_id}"
    if task.get("type") != "deployment":
        return f"{task_id} is of type {task.get('type')}, not deployment"
    if task.get("state") != "released":
        return f"{task_id} is {task.get('state')}, not released: its release is the owner's sanction of the deploy"
    if project not in (task.get("project_id"), task.get("project")):
        return f"{task_id} belongs to project {task.get('project') or task.get('project_id')}, not {project}"
    if task_env(task) != env_name:
        return f"{task_id} names the environment {task_env(task)}, not {env_name}"
    tags = task_tags(task)
    if len(tags) > 1:
        return f"{task_id} names more than one tag: {', '.join(tags)}"
    if tag is not None and tags and tags[0] != tag:
        return f"{task_id} names the tag {tags[0]}, not {tag}: the tag in the task is the tag deployed"
    return None


def needed_task(project, env_name, tag):
    """The sentence a dry run gives: which task an applied deploy needs."""
    return (f"an applied deploy to {env_name} needs --task ID: a task of type deployment of project {project}, released, naming"
            f" the environment {env_name} (or none: production) and the tag {tag} (or none: the tag is created)")


def task_outcome(res):
    """The state a deploy's end moves its task to: merged on success, failed on a failed or rolled-back deploy, None when the deploy
    was refused or did not start (a dry run, a readiness or plan stop, a busy lock, an error before the core ran)."""
    if res.get("dry_run", True):
        return None
    steps = [s.get("step") for s in ((res.get("data") or {}).get("steps") or [])]
    if res.get("ok") and "record" in steps:
        return "merged"
    if "failed" in steps:
        return "failed"
    return None


class WorkflowTaskStore:
    """The task store over the workflow database (ckp.core.workflow), switched on at the cut-over when the database is the live
    store: `task(task_id) -> dict | None`, `move(task_id, to_state, detail)`; the moves are the interactive session's (the IA's tool).
    The transition table must allow released -> merged and released -> failed for that actor (not in this task: no DDL)."""

    def __init__(self, conn, actor="interactive"):
        self.conn, self.actor = conn, actor

    def task(self, task_id):
        from ckp.core import workflow
        r = workflow.get_task(self.conn, task_id)
        if not r["ok"]:
            return None
        t = dict(r["data"])
        row = self.conn.execute("SELECT name FROM project WHERE id=?", (t["project_id"],)).fetchone()
        t["project"] = row[0] if row else None
        return t

    def move(self, task_id, to_state, detail):
        from ckp.core import workflow
        r = workflow.move(self.conn, task_id, to_state, self.actor, detail)
        if not r["ok"]:
            raise RuntimeError(r["error"])
        return r["data"]
