"""The `ckp task` commands over the workflow database (PC-198, ADR 0023; the baseline ERM of docs/erm-baseline.md, PC-205): the functions
of ckp/core/tasks.py with the same arguments, the same Result `{ok, error, data}` and the same dry-run-then-apply rule, through the gate
(ckp/core/workflow.py) as the owner or the interactive actor (`Store.actor`; `Store.ref` is the F-number of the owner's instruction,
written into the details the gate keeps).

The labels of a task on the hosting service have equivalents here: `type:<T>` the type, `module:<M>` the module, `P<N>` the priority,
`due:<date>` the deadline, `model:<name>` and `effort:<level>` the request, a state label the state; a task has no class. `list` and
`show` return the fields of ckp/core/tasks.py, the labels as those equivalents and no url (a task here is not an issue). The authority
analysis is the latest analysis whose result is clear, flagged or stale; `comment` records its text as an analysis (no comments table,
owner decision): the marker form `<!-- analysis: clear|flagged|stale ... -->` with that result, any other text with the result
`comment` and the text as its detail. `mark_merged` moves an unmerged task to merged (PC-212, the merge commit in the event's detail).
`close` ends a question by the move to cancelled (the only end the transitions give a question) and leaves a merged task as it is
(merged is final here; there is no issue to close)."""
import datetime as dt
import functools
import logging
import re

import logic as L
from ckp.core import tasks as T
from ckp.core import tasks_model as M
from ckp.core import workflow as W

log = logging.getLogger("ckp.tasks_db")

AUTHORITY = ("clear", "flagged", "stale")   # the results of an authority analysis; any other result is a note


class Store:
    """An open workflow database and the actor who writes through the gate (the shape `tasks.set_levels` takes as `store`)."""

    def __init__(self, conn, actor=None, ref=None):
        self.conn, self.actor, self.ref = conn, actor, ref


class _Refused(Exception):
    pass


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kw):
        try:
            return fn(*args, **kw)
        except _Refused as e:
            log.warning("%s refused: %s", fn.__name__, e)
            return _result(False, error=str(e))
        except Exception as e:  # noqa: BLE001 - a function returns its failure as a Result
            log.exception("%s failed", fn.__name__)
            return _result(False, error=f"{type(e).__name__}: {e}")
    return wrapper


def _gate(r):
    """The data of a gate Result, or _Refused with its message."""
    if not r["ok"]:
        raise _Refused(r["error"])
    return r["data"]


def _pid(project):
    return project.get("short") or project["repo"].split("/")[1]


def _row(store, project, task_id):
    """The task row with its state; refused for an id of another project and for a task that does not exist."""
    pid = _pid(project)
    if not re.fullmatch(rf"{re.escape(pid)}-\d+", str(task_id)):
        raise _Refused(f"not a task of {pid}: {task_id!r}")
    rows = W._rows(store.conn, "SELECT t.*, s.state FROM task t JOIN task_state s USING (task_id) WHERE t.task_id=?", (task_id,))
    if not rows:
        raise _Refused(f"no task {task_id} in the workflow database")
    return rows[0]


def _analysis(conn, task_id):
    """The authority analysis: the result of the latest analysis that is clear, flagged or stale; None when there is none."""
    row = conn.execute(f"SELECT result FROM analysis WHERE task_id=? AND result IN ({', '.join('?' * len(AUTHORITY))})"
                       " ORDER BY id DESC LIMIT 1", (task_id, *AUTHORITY)).fetchone()
    return row[0] if row else None


def _labels(t):
    """The label equivalents of a task row (with its state), sorted."""
    out = [f"type:{t['type']}", f"P{t['priority']}"]
    out += [f"module:{t['module']}"] if t["module"] else []
    out += [f"due:{str(t['deadline'])[:10]}"] if t["deadline"] else []
    out += [f"model:{t['model']}"] if t["model"] else []
    out += [f"effort:{t['effort_level']}"] if t["effort_level"] else []
    out += [t["state"]] if t["state"] != "embryo" else []
    return sorted(out)


def _view(conn, t, with_text=False):
    """A task row with its state as ckp/core/tasks.py shows a task: its blockers and the model and effort it requests among the fields."""
    pid, tid = t["project_id"], t["task_id"]
    number = W._number(tid, pid)
    rows = conn.execute("SELECT d.task1_id, t.project_id, t.title FROM task_dependency d JOIN task t ON t.task_id = d.task1_id"
                        " WHERE d.task2_id=?", (tid,)).fetchall()
    rows.sort(key=lambda r: (r[1], W._number(r[0], r[1])))
    blockers = [b for b, _, _ in rows]
    keys = [M.split_title(title, W._number(b, bp))[0] if bp == pid else b for b, bp, title in rows]
    d = dict(id=tid, number=number, title=M.split_title(t["title"], number)[1], stage=t["state"], priority=t["priority"],
             deadline=t["deadline"], labels=_labels(t), url=None, blocked_by=keys, filed_by=M.parse_filed_by(t["description"]),
             type=t["type"], module=t["module"], model=t["model"], effort=t["effort_level"], blockers=blockers,
             parent=t["parent_id"], analysis=_analysis(conn, tid))
    if with_text:
        d["text"] = M.split_text(t["description"])[0]
    return d


def _on(store, verb):
    """The text a gate detail carries for this actor: `<verb> by <actor>[ on instruction F-n]`."""
    return f"{verb} by {store.actor}" + (f" on instruction {store.ref}" if store.ref else "")


def _may(store, frm, to):
    """Refused unless the transition table lets the actor move a task from `frm` to `to` (checked before a dry run answers)."""
    if store.conn.execute("SELECT 1 FROM transition WHERE from_state=? AND to_state=? AND actor IS ?", (frm, to, store.actor)).fetchone() is None:
        raise _Refused(f"{W._who(store.actor)} may not move a task from {frm} to {to}")


@_safe
def list_tasks(store, project, state=None):
    """All tasks of the project, optionally only those in `state`."""
    if state is not None and state not in L.STAGES:
        return _result(False, error=f"unknown state {state!r}; one of {', '.join(L.STAGES)}")
    pid = _pid(project)
    rows = _gate(W.list_tasks(store.conn, pid, state))
    out = [_view(store.conn, t) for t in rows]
    log.info("%s: %d task(s) listed from the database (state=%s)", pid, len(out), state)
    return _result(True, {"project": pid, "tasks": out})


@_safe
def get_task(store, project, task_id):
    """One task with its text, its blockers, its request and, once it has finished a run, what ran (`run_levels`)."""
    t = _row(store, project, task_id)
    return _result(True, dict(_view(store.conn, t, with_text=True), **run_levels(store.conn, t)))


FINISHED = ("unmerged", "merged", "failed", "cancelled")   # PC-208: the states in which `show` names what ran


def run_levels(conn, t):
    """PC-208: a task row's request {"model", "effort_level"} (each None: the setting for its type) and, for a finished task with a job,
    `ran`: the latest job's {"job_id", "model", "effort_level", "outcome"}; else None."""
    ran = None
    if t["state"] in FINISHED:
        jobs = _gate(W.jobs(conn, t["task_id"]))
        ran = {k: jobs[-1][k] for k in ("job_id", "model", "effort_level", "outcome")} if jobs else None
    return {"request": {"model": t["model"], "effort_level": t["effort_level"]}, "ran": ran}


def _fields_of(labels):
    """The label equivalents given to `file` -> {type, module}; refused for a label that has no equivalent here."""
    out, bad = {}, []
    for l in labels:
        if l.startswith("type:"):
            out["type"] = l[5:]
        elif l.startswith("module:"):
            out["module"] = l[7:]
        elif l.startswith("author:"):
            continue   # the author is the actor (--by)
        else:
            bad.append(l)
    if bad:
        raise _Refused(f"labels with no equivalent in the workflow database: {', '.join(bad)}; give type:<T>, module:<M>")
    return out


def _first(project):
    """The project's `first` setting: the lowest number a new task may take. The closed legacy tasks are not imported but keep their
    numbers, so a new task never reuses one (found at the cut-over, 2026-12-03: PC-199 would have been a second PC-199)."""
    try:
        from ckp.settings import service
        got = service.get("first", "project", project.get("name") or project.get("short"))
        return int(got["data"]["value"]) if got["ok"] else 1
    except Exception:   # noqa: BLE001 - an unreadable setting must not stop filing; the highest number still counts
        log.warning("the setting first of %s could not be read", project.get("name"))
        return 1


@_safe
def file_task(store, project, title, body, labels=(), *, model=None, effort=None, priority=None, blocked_by=()):
    """File an embryo with its type, priority (default 2), module, request and blockers (blocker rows only). Refused as in
    ckp/core/tasks.py (an empty title, a label the owner or the Dispatcher sets, a class label, a request given as a label, an unknown
    effort, a bad model name), and for a missing type and a blocker that does not exist; nothing is written then."""
    if not title or not title.strip():
        return _result(False, error="a task needs a title")
    bad = [l for l in labels if T._FORBIDDEN(l)]
    if bad:
        return _result(False, error=f"labels not allowed on a new task (the owner sets them): {', '.join(bad)}")
    cls = [l for l in labels if l in T.NO_CLASS]
    if cls:
        return _result(False, error=f"a task has no class: {', '.join(cls)} not allowed")
    lv = [l for l in labels if M.is_level_label(l)]
    if lv:
        return _result(False, error=f"set the model and effort with --model and --effort, not as labels: {', '.join(lv)}")
    try:
        M.level_change("the new task", "embryo", [], model, effort)
    except ValueError as e:
        return _result(False, error=str(e))
    f = _fields_of(labels)
    if "type" not in f:
        return _result(False, error="a task in the workflow database needs its type: --label type:<T>")
    for b in blocked_by:
        if store.conn.execute("SELECT 1 FROM task WHERE task_id=?", (b,)).fetchone() is None:
            return _result(False, error=f"unknown blocker {b!r}")
    req = {"model": model, "effort_level": effort}
    req = {k: (None if v in M.CLEAR else v) for k, v in req.items()}
    pid = _pid(project)
    highest = max((W._number(r[0], pid) for r in store.conn.execute("SELECT task_id FROM task WHERE project_id=?", (pid,))), default=0)
    tid = _gate(W.file_task(store.conn, pid, title.strip(), body or "", f["type"], 2 if priority is None else priority,
                            store.actor, module=f.get("module"), detail=_on(store, "filed"), number=max(highest + 1, _first(project)),
                            **req))["task_id"]
    for b in blocked_by:
        r = W.add_dependency(store.conn, b, tid, store.actor)
        if not r["ok"]:
            return _result(False, {"id": tid, "number": W._number(tid, _pid(project)), "url": None},
                           f"{tid} filed, but {b} blocks {tid} was refused: {r['error']}")
    log.info("%s: task filed as an embryo in the database by %s", tid, store.actor)
    return _result(True, {"id": tid, "number": W._number(tid, _pid(project)), "url": None})


@_safe
def comment(store, project, task_id, text):
    """Record the text as an analysis of the task: the marker form with its result (clear, flagged, stale), else the result `comment`."""
    if not text or not text.strip():
        return _result(False, error="a comment needs text")
    t = _row(store, project, task_id)
    m = M.ANALYSIS.search(text)
    res = m.group(1) if m else "comment"
    a = _gate(W.record_analysis(store.conn, task_id, store.actor, res, ref=store.ref or "", detail=text))
    return _result(True, {"id": task_id, "number": W._number(task_id, t["project_id"]), "analysis": {"id": a["id"], "result": res}})


@_safe
def release_task(store, project, task_id, apply=False, *, model=None, effort=None):
    """The gate's release of a clear embryo, with the model and effort when given (none clears one). Refused as in ckp/core/tasks.py:
    a task that is not an embryo, a task whose authority analysis is not `clear`, an unknown effort, a bad model name; and a move the
    actor may not make. A dry run unless `apply`; before and after are the label equivalents."""
    t = _row(store, project, task_id)
    if t["state"] != "embryo":
        return _result(False, error=f"{task_id} is {t['state']}; only embryos can be released")
    analysis = _analysis(store.conn, task_id)
    if analysis != "clear":
        return _result(False, error=f"{task_id}: authority analysis is {analysis or 'not recorded'}; only a clear task can be released")
    try:
        M.level_change(task_id, t["state"], [], model, effort)
    except ValueError as e:
        return _result(False, error=str(e))
    _may(store, "embryo", "released")
    want = {k: v for k, v in (("model", model), ("effort_level", effort)) if v is not None}
    new = dict(t, state="released", **{k: (None if v in M.CLEAR else v) for k, v in want.items()})
    data = {"id": task_id, "before": _labels(t), "after": _labels(new), "applied": bool(apply)}
    if want:
        data["request"] = {"model": new["model"], "effort": new["effort_level"]}
    if apply:
        clears = {k: None for k, v in want.items() if v in M.CLEAR and t[k] is not None}
        if clears:
            _gate(W.edit_task(store.conn, task_id, store.actor, **clears))
        _gate(W.release(store.conn, task_id, store.actor, **{k: v for k, v in want.items() if v not in M.CLEAR}))
    log.info("%s: release %s in the database by %s%s", task_id, "applied" if apply else "dry run", store.actor,
             f" on instruction {store.ref}" if store.ref else "")
    return _result(True, data)


def set_levels(store, project, task_id, model=None, effort=None, apply=False):
    """The request through the gate's `edit_task` (ckp/core/tasks.py `set_levels` with a store)."""
    try:
        _row(store, project, task_id)
    except _Refused as e:
        return _result(False, error=str(e))
    return T.set_levels(project, task_id, model, effort, apply, store=store)


@_safe
def set_priority(store, project, task_id, priority, apply=False, *, by=None, ref=None, log_action=T._log_action, now=None):
    """`ckp task priority` under the database store: the gate's edit of the priority, with the rules of ckp/core/tasks.py `set_priority`
    (P1, P2 or P3; by the owner, or by the interactive agent with `ref`, the F-number of the owner's instruction; a task that is embryo,
    released or WIP). A dry run unless `apply`; before and after are the label equivalents; an applied change is one line in the action log."""
    if priority not in M.PRIO:
        return _result(False, error=f"bad priority {priority!r}; one of {', '.join(M.PRIO)}")
    if by not in T._BY:
        return _result(False, error=f"a priority is set by the owner or by the interactive agent on instruction, not by {by!r}")
    if by == "interactive" and not (isinstance(ref, str) and T._REF.match(ref)):
        return _result(False, error="a priority set by the interactive agent needs --ref, the F-number of the owner's instruction (e.g. F-1262)")
    t = _row(store, project, task_id)
    if t["state"] not in T.PRIORITY_STAGES:
        return _result(False, error=f"{task_id} is {t['state']}; a priority is set only on a task that is {', '.join(T.PRIORITY_STAGES)}")
    before, after = _labels(t), _labels(dict(t, priority=int(priority[1])))
    data = {"id": task_id, "before": before, "after": after, "priority": priority, "applied": bool(apply)}
    if apply:
        _gate(W.edit_task(store.conn, task_id, by, priority=int(priority[1])))
        log_action(project, dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="cli",
                                 action="task.priority", task=task_id, before=before, after=after, by=T._BY[by],
                                 ref=ref if by == "interactive" else None, outcome="ok"))
    log.info("%s: priority %s %s in the database by %s%s", task_id, priority, "applied" if apply else "dry run", T._BY[by],
             f" ({ref})" if by == "interactive" else "")
    return _result(True, data)


@_safe
def _end(store, project, task_id, stages, to, verb, apply, question_ok=False):
    t = _row(store, project, task_id)
    question = question_ok and t["type"] == "question"
    if t["state"] not in stages and not question:
        return _result(False, error=f"{task_id} is {t['state']}; only a task that is {' or '.join(stages)} can be {verb}")
    move = to if t["state"] not in ("merged", "cancelled") else None
    if move:
        _may(store, t["state"], move)
    after = _labels(dict(t, state=move)) if move else _labels(t)
    data = {"id": task_id, "before": _labels(t), "after": after, "closed_as": "not planned" if verb == "cancelled" else "completed",
            "to": move, "applied": bool(apply)}
    if apply and move:
        _gate(W.move(store.conn, task_id, move, store.actor, _on(store, verb)))
    log.info("%s: %s %s in the database by %s: %s -> %s", task_id, verb, "applied" if apply else "dry run", store.actor, t["state"],
             move or t["state"])
    return _result(True, data)


def cancel_task(store, project, task_id, apply=False):
    """The move to cancelled of an embryo, released, WIP or unmerged task. A dry run unless `apply`."""
    return _end(store, project, task_id, ("embryo", "released", "wip", "unmerged"), "cancelled", "cancelled", apply)


def close_task(store, project, task_id, apply=False):
    """A merged task: nothing to move (merged is final). A question (an answered one): the move to cancelled. A dry run unless `apply`."""
    return _end(store, project, task_id, ("merged",), "cancelled", "closed", apply, question_ok=True)


@_safe
def mark_merged(store, project, task_id, apply=False, *, ref_commit=None):
    """`ckp task merged` (PC-212): the gate's move of an unmerged task to merged; the event's detail names the actor, the F-number of the
    instruction and the merge commit when given (`merged by interactive on instruction F-n; merge commit SHA`). Refused as in
    ckp/core/tasks.py `mark_merged` (a task in any other state, a `ref_commit` that is not a commit SHA) and for a move the actor may not
    make (a Worker, the Dispatcher). A dry run unless `apply`; before and after are the label equivalents. `close_task` then has nothing
    to move."""
    if (bad := T.commit_problem(ref_commit)):
        return _result(False, error=bad)
    t = _row(store, project, task_id)
    if t["state"] != "unmerged":
        return _result(False, error=f"{task_id} is {t['state']}; only an unmerged task can be marked merged")
    _may(store, "unmerged", "merged")
    data = {"id": task_id, "before": _labels(t), "after": _labels(dict(t, state="merged")), "to": "merged", "ref_commit": ref_commit,
            "applied": bool(apply)}
    detail = _on(store, "merged") + (f"; merge commit {ref_commit}" if ref_commit else "")
    if apply:
        _gate(W.move(store.conn, task_id, "merged", store.actor, detail))
    log.info("%s: merged %s in the database: %s", task_id, "applied" if apply else "dry run", detail)
    return _result(True, data)


# --- the model lookup (`ckp models`)

@_safe
def models(conn):
    """The model lookup, by name: {name, retired}."""
    return _result(True, {"models": _gate(W.models(conn))})


@_safe
def set_model(conn, name, retired=None, apply=False, *, by=None, ref=None):
    """`ckp models set`: register a model by its name (the vendor's, with its version) before its first use, or set its `retired` flag.
    By the owner, or by the interactive agent with `ref`. A dry run unless `apply`; the row before (None: new) and after."""
    from ckp.core import task_store
    bad = task_store.actor_problem(by, ref)
    if bad:
        return _result(False, error=bad)
    try:
        M.check_request(model=name)
    except ValueError as e:
        return _result(False, error=str(e))
    if name in M.CLEAR:
        return _result(False, error="a model needs its name")
    if retired is not None and retired not in (0, 1):
        return _result(False, error=f"retired must be 0 or 1, not {retired!r}")
    before = next((m for m in _gate(W.models(conn)) if m["name"] == name), None)
    after = {"name": name, "retired": (before or {}).get("retired", 0) if retired is None else retired}
    if apply:
        after = _gate(W.set_model(conn, name, by, retired))["after"]
    log.info("model %s %s by %s%s: %s -> %s", name, "applied" if apply else "dry run", by, f" ({ref})" if ref else "", before, after)
    return _result(True, {"name": name, "before": before, "after": after, "applied": bool(apply)})
