"""Cut-over 3 (PC-199, ADR 0023): the page's task data from the workflow database for a project whose setting `task_store` is `database`.

The setting is per project (the project's settings file, named after the page's project), read at each use; `github` (the default),
a missing database file or a database without the project keep the project on GitHub. For a database project the state is built
from the gate (ckp/core/db_tasks.py) on every look (a local read, no GitHub call and no hourly cache), and the page's task actions go
through the gate as the owner; GitHub is asked only for what it alone holds: the module deadlines (its variable, hourly cache) and a
task's pull request and merge commit, read by the task's branch name.

The baseline schema (ERM baseline 5 of 6, docs/erm-baseline.md): no class; blockers only; a task's request is its `model` and
`effort_level`, offered by the page's two controls with the lookups' values (the state's `levels`, db_tasks.lookups) and saved through
the gate's file_task and edit_task, the functions the `ckp task` commands write through; the page writes nothing the commands cannot."""
import contextlib
import json
import logging
import time

from ckp.api import cache as api_cache, context as api_context, gh as api_gh
from ckp.core import db_tasks, tasks_model as core_tasks_model, workflow as W
from ckp.store import layout, taskdb

log = logging.getLogger("cockpit")

DB_FILE = "workflow.db"
ACTOR = "owner"   # the page is the owner's alone (settings.save_setting)
GITHUB_ACTIONS = ("moddl",)   # the page's actions on what GitHub still holds for a database project (the module deadlines)
TYPE_OF = {"decision": "question", "doc": "documentation"}   # the page's task types the gate names otherwise (legacy_import.TYPE_GUESSES)
NEW_PRIORITY = 2   # the gate needs a priority at filing; the page's new-task form has none (the release sets it)


def db_path():
    """The workflow database: <home>/workflow.db (docs/contracts/persistence.md)."""
    return layout.home() / DB_FILE


def setting(p):
    """The project's `task_store` setting, read now; `github` when it cannot be read."""
    from ckp.settings import service
    r = service.get("task_store", "project", p.get("name") or p["repo"].split("/")[-1])
    if not r["ok"]:
        log.warning("task_store of %s unreadable (%s): github", p.get("name", ""), r["error"])
        return "github"
    return r["data"]["value"]


def store_of(p):
    """None (GitHub) or the database's id of the project: the setting says `database`, the file exists and holds the project."""
    if setting(p) != "database":
        return None
    path = db_path()
    if not path.is_file():
        log.warning("%s: task_store is database but %s does not exist: the tasks are read from GitHub", p.get("name", ""), path)
        return None
    with connect() as conn:
        pid = db_tasks.project_id(conn, p["repo"])
    if pid is None:
        log.warning("%s: task_store is database but %s has no project %s: the tasks are read from GitHub", p.get("name", ""), path, p["repo"])
    return pid


@contextlib.contextmanager
def connect():
    conn = taskdb.open_db(db_path())
    try:
        yield conn
    finally:
        conn.close()


def module_deadlines(p):
    """The module deadlines, still GitHub's variable (not task data): hourly cache, {} when GitHub cannot be asked."""
    from ckp.api import fetch as api_fetch
    try:
        return api_cache.cached(api_context.pk(p, "moddl"), lambda: api_fetch.fetch_module_deadlines(p), api_gh.GH_REFRESH_S, persist=True,
                                disk_fresh=api_gh.DISK_FRESH_S)
    except Exception as ex:
        log.warning("%s: module deadlines unavailable: %s", p.get("name", ""), str(ex)[:120])
        return {}


def build_state(p, pid):
    """The page's state of a database project: the gate's tasks as the raw copy, derived as GitHub's are (api.state.state_from_raw);
    the history is the gate's."""
    from ckp.api import state as api_state
    t0 = time.time()
    with connect() as conn:
        raw = db_tasks.raw_copy(conn, pid, p["repo"], p["manager"])
        levels = db_tasks.lookups(conn)
    histories = raw.pop("histories")
    S = api_state.state_from_raw(p, raw, module_deadlines(p), source=dict(
        name=p.get("name", ""), repo=p["repo"], steering=api_context.CFG["steer"], simulate=False, project=p.get("project"), manager=p["manager"],
        user=ACTOR, fetched=time.strftime("%H:%M:%S"), fetchedAt=time.time(), store="database"))
    jobs = {n: v["jobs"] for n, v in raw["project"].items()}
    S["tasks"] = [dict(t, store="database", jobs=jobs.get(t["number"], 0)) for t in S["tasks"]]
    S["events"] = db_tasks.history_events(histories, pid)[:400]
    S["levels"] = levels   # the values of the page's model and effort controls: the lookups
    log.info("state of %s from the database: %d tasks in %.2fs", p.get("name", ""), len(S["tasks"]), time.time() - t0)
    return S


def github_facts(p, task_id, run=api_gh.run_gh):
    """GitHub's data of a task, by its branch name: the pull requests of `worker/<task id>` with their state and merge commit.
    -> dict(branch, pulls, error)."""
    b = db_tasks.branch(task_id)
    try:
        pulls = json.loads(run(["pr", "list", "-R", p["repo"], "--head", b, "--state", "all", "--json", "number,url,state,mergeCommit"]) or "[]")
        return dict(branch=b, pulls=[dict(number=x.get("number"), url=x.get("url"), state=x.get("state"),
                                          merge_commit=(x.get("mergeCommit") or {}).get("oid")) for x in pulls], error=None)
    except Exception as ex:   # the task itself is the database's: GitHub's part may be missing
        return dict(branch=b, pulls=[], error=str(ex)[:200])


def get_task(p, pid, n, run=api_gh.run_gh):
    """One task of a database project now: {n, stage, title} as for GitHub (PC-136), with its history and jobs from the gate and its
    branch's pull requests from GitHub."""
    tid = f"{pid}-{int(n)}"
    with connect() as conn:
        got, hist, jobs = W.get_task(conn, tid), W.history(conn, tid), W.jobs(conn, tid)
    if not got["ok"]:
        raise ValueError(got["error"])
    t = got["data"]
    return dict(n=int(n), stage=t["state"], title=t["title"], blocked=t["blocked"], history=hist["data"], jobs=jobs["data"], usage=t["usage"],
                github=github_facts(p, tid, run))


def applied(p, pid, form):
    """Whether an interrupted action's effect is in the database now (as actions.applied_now on GitHub); None: cannot be told."""
    a = form.get("action")
    try:
        with connect() as conn:
            got = W.get_task(conn, f"{pid}-{int(form.get('n'))}")
    except (TypeError, ValueError):
        return None
    if not got["ok"] or a not in core_tasks_model.CHECKABLE_ACTIONS:
        return None
    t = got["data"]
    if a == "release":
        return t["state"] not in ("embryo",)
    if a == "cancel":
        return t["state"] == "cancelled"
    return t["title"] == (form.get("title") or "").strip() and core_tasks_model.split_text(t["description"])[0] == core_tasks_model.split_text(form.get("body"))[0]


def _check(r):
    if not r["ok"]:
        raise ValueError(r["error"])
    return r["data"]


def _prio_due(form):
    """The priority and deadline of a release or change form as edit_task fields ('' clears the deadline). ValueError."""
    from ckp.api import actions as api_actions
    fields = {}
    if form.get("p"):
        fields["priority"] = int(api_actions._prio(form["p"])[1])
    if "d" in form:
        fields["deadline"] = api_actions._date(form["d"]) if form["d"] else None
    return fields


def _request(conn, form, current=None, keep=False):
    """The model and effort of a form as the gate's fields {model, effort_level}: '' or 'none' clears one (None: the policy default),
    a value must be one the page's controls offer (db_tasks.lookups) or the task's own already; with `keep` a level the form leaves out
    is left as it is. ValueError for any other value."""
    offered, fields = db_tasks.lookups(conn), {}
    for k, col in db_tasks.REQUEST.items():
        v = form.get(k)
        if v is None and keep:
            continue
        v = None if v in core_tasks_model.CLEAR or v is None else v
        if v is not None and v not in offered[k] and v != (current or {}).get(col):
            raise ValueError(f"unknown {k} {v!r}; one of {', '.join(offered[k]) or 'none known'} (or none for the default)")
        fields[col] = v
    return fields


def act(p, pid, form, S):
    """One page action on a database task, through the gate as the owner; the same checks as the GitHub path (actions._plan) where
    they are the page's own. -> the message. ValueError: refused (nothing written, or the gate's refusal)."""
    from ckp.api import actions as api_actions
    a = form.get("action")
    with connect() as conn:
        if a == "new":
            title, typ, mod = (form.get("title") or "").strip(), form.get("type") or "", form.get("module") or None
            if not title or typ not in api_actions.TYPES:
                raise ValueError("a title and a known type are required")
            if mod and not any(m["id"] == mod and not m.get("virtual") for m in S["modules"]):
                raise ValueError(f"unknown module {mod!r}")
            parent = f"{pid}-{api_actions._task(S, form['parent'])['number']}" if form.get("parent") else None
            r = _check(W.file_task(conn, pid, title, form.get("desc") or "", TYPE_OF.get(typ, typ), NEW_PRIORITY, ACTOR, module=mod,
                                   parent=parent, **_request(conn, form)))
            return f"task filed as an embryo: {r['task_id']} {title}"
        t = api_actions._task(S, form.get("n"))
        tid = f"{pid}-{t['number']}"
        if a == "edit":
            if t["stage"] not in api_actions.EDITABLE:
                raise ValueError(f"{t['key']} is {t['stage']}; only embryo and released tasks can be edited")
            title, text = (form.get("title") or "").strip(), core_tasks_model.split_text(form.get("body"))[0]
            if not title:
                raise ValueError("a title is required")
            if title == t["title"] and text == t["text"]:
                return f"{t['key']}: nothing changed"
            _check(W.edit_task(conn, tid, ACTOR, title=title, description=core_tasks_model.join_text(text, t["kept"])))
            return f"{t['key']} text saved"
        if a == "release":
            if t["stage"] != "embryo":
                raise ValueError(f"{t['key']} is {t['stage']}; only embryos can be released")
            fields = _prio_due({"p": form.get("p") or "2", **({"d": form["d"]} if form.get("d") else {})})   # no deadline: keep the task's
            _check(W.edit_task(conn, tid, ACTOR, **fields))
            _check(W.release(conn, tid, ACTOR))
            return f"{t['key']} released as P{fields['priority']}" + (f", deadline {form['d']}" if form.get("d") else "")
        if a == "change":
            if t["stage"] not in ("released", "wip"):
                raise ValueError(f"{t['key']} is {t['stage']}; priority and deadline change only on released tasks")
            fields = _prio_due(form)
            if fields:
                _check(W.edit_task(conn, tid, ACTOR, **fields))
            return f"{t['key']} updated"
        if a == "cancel":
            if t["stage"] not in ("embryo", "released", "wip"):
                raise ValueError(f"{t['key']} is {t['stage']}")
            _check(W.move(conn, tid, "cancelled", ACTOR, "cancelled by the owner on the page"))
            return f"{t['key']} cancelled"
        if a in ("block", "unblock"):
            b = api_actions._task(S, form.get("b"))
            if b["number"] == t["number"]:
                raise ValueError("cannot change blockers of this task")
            fn = W.add_dependency if a == "block" else W.remove_dependency
            _check(fn(conn, f"{pid}-{b['number']}", tid, ACTOR))
            return f"{t['key']} blocked by {b['key']}" if a == "block" else f"{t['key']} no longer blocked by {b['key']}"
        if a == "levels":   # the task's model and effort (the request), through the gate's edit_task as the commands
            if form.get("model") is None and form.get("effort") is None:
                raise ValueError("nothing to set: give a model, an effort or both")
            cur = _check(W.get_task(conn, tid))
            if cur["state"] not in core_tasks_model.LEVEL_STAGES:
                raise ValueError(f"{t['key']} is {cur['state']}; its model and effort can be set only while it is "
                                 f"{' or '.join(core_tasks_model.LEVEL_STAGES)} (not yet WIP)")
            _check(W.edit_task(conn, tid, ACTOR, **_request(conn, form, cur, keep=True)))
            got = _check(W.get_task(conn, tid))
            return f"{t['key']}: model {got['model'] or 'default'}, effort {got['effort_level'] or 'default'}"
    raise ValueError(f"{a} is not offered for a project whose tasks are in the database")
