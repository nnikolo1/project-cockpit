"""The `ckp task` commands over the workflow database (PC-198, ADR 0023): the functions of ckp/core/tasks.py with the same arguments,
the same Result `{ok, error, data}` and the same dry-run-then-apply rule, through the gate (ckp/core/workflow.py) as the owner or the
interactive actor (`Store.actor`; `Store.ref` is the F-number of the owner's instruction, written into the details the gate keeps).

The labels of a task on the hosting service have equivalents here: `type:<T>` the type, `must`/`nice` the class, `module:<M>` the
module, `P<N>` the priority, `due:<date>` the deadline, the level labels the levels, a state label the state. `list` and `show` return
the fields of ckp/core/tasks.py, the labels as those equivalents and no url (a task here is not an issue). The authority analysis is
the latest analysis of type `brief compliance`; `comment` records its text as an analysis (no comments table, owner decision): the
marker form `<!-- analysis: clear|flagged|stale ... -->` as a `brief compliance` with that result, any other text as a `research`
record with the text as its detail. `close` ends a question by the move to cancelled (the only end the transitions give a question)
and leaves a merged task as it is (merged is final here; there is no issue to close)."""
import functools
import logging
import re

import logic as L
from ckp.core import tasks as T
from ckp.core import tasks_model as M
from ckp.core import workflow as W

log = logging.getLogger("ckp.tasks_db")

BRIEF = "brief compliance"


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
    row = conn.execute("SELECT result FROM analysis WHERE task_id=? AND type=? ORDER BY id DESC LIMIT 1", (task_id, BRIEF)).fetchone()
    return row[0] if row else None


def _labels(t):
    """The label equivalents of a task row (with its state), sorted."""
    out = [f"type:{t['type']}", t["class"], f"P{t['priority']}"]
    out += [f"module:{t['module']}"] if t["module"] else []
    out += [f"due:{str(t['deadline'])[:10]}"] if t["deadline"] else []
    out += [f"{k}-level:{t[k + '_level']}" for k in M.LEVELS if t.get(k + "_level")]
    out += [t["state"]] if t["state"] != "embryo" else []
    return sorted(out)


def _view(conn, t, with_text=False):
    """A task row with its state as ckp/core/tasks.py shows a task."""
    pid, tid = t["project_id"], t["task_id"]
    number = W._number(tid, pid)
    rows = conn.execute("SELECT d.task1_id, t.project_id, t.title FROM task_dependency d JOIN task t ON t.task_id = d.task1_id"
                        " WHERE d.task2_id=? AND d.type='blocks'", (tid,)).fetchall()
    rows.sort(key=lambda r: (r[1], W._number(r[0], r[1])))
    blockers = [b for b, _, _ in rows]
    keys = [M.split_title(title, W._number(b, bp))[0] if bp == pid else b for b, bp, title in rows]
    d = dict(id=tid, number=number, title=M.split_title(t["title"], number)[1], stage=t["state"], priority=t["priority"],
             deadline=t["deadline"], labels=_labels(t), url=None, blocked_by=keys, filed_by=M.parse_filed_by(t["description"]),
             type=t["type"], module=t["module"], levels={k: t.get(k + "_level") for k in M.LEVELS}, blockers=blockers,
             parent=t["parent_id"], analysis=_analysis(conn, tid), **{"class": t["class"]})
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
    """One task with its text, its request and, once it has finished a run, what ran (`run_levels`)."""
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
    """The label equivalents given to `file` -> {type, class, module}; refused for a label that has no equivalent here."""
    out, bad = {}, []
    for l in labels:
        if l.startswith("type:"):
            out["type"] = l[5:]
        elif l in ("must", "nice"):
            out["class"] = l
        elif l.startswith("module:"):
            out["module"] = l[7:]
        elif l.startswith("author:"):
            continue   # the author is the actor (--by)
        else:
            bad.append(l)
    if bad:
        raise _Refused(f"labels with no equivalent in the workflow database: {', '.join(bad)}; give type:<T>, must or nice, module:<M>")
    return out


@_safe
def file_task(store, project, title, body, labels=(), *, model_level=None, effort_level=None, priority=None, blocked_by=()):
    """File an embryo with its type, class, priority (default 2), module, levels and blockers. Refused as in ckp/core/tasks.py (an
    empty title, a label the owner or the Dispatcher sets, a level given as a label, an unknown level), and for a missing type or
    class and a blocker that does not exist; nothing is written then."""
    if not title or not title.strip():
        return _result(False, error="a task needs a title")
    bad = [l for l in labels if T._FORBIDDEN(l)]
    if bad:
        return _result(False, error=f"labels not allowed on a new task (the owner sets them): {', '.join(bad)}")
    lv = [l for l in labels if M.is_level_label(l)]
    if lv:
        return _result(False, error=f"set the levels with the level options, not as labels: {', '.join(lv)}")
    try:
        M.level_change("the new task", "embryo", [], model_level, effort_level)
    except ValueError as e:
        return _result(False, error=str(e))
    f = _fields_of(labels)
    missing = [k for k in ("type", "class") if k not in f]
    if missing:
        return _result(False, error=f"a task in the workflow database needs its {' and '.join(missing)}: --label type:<T>, --label must|nice")
    for b in blocked_by:
        if store.conn.execute("SELECT 1 FROM task WHERE task_id=?", (b,)).fetchone() is None:
            return _result(False, error=f"unknown blocker {b!r}")
    lvl = {"model_level": model_level, "effort_level": effort_level}
    lvl = {k: (None if v in M.CLEAR else v) for k, v in lvl.items()}
    tid = _gate(W.file_task(store.conn, _pid(project), title.strip(), body or "", f["type"], f["class"], 2 if priority is None else priority,
                            store.actor, module=f.get("module"), detail=_on(store, "filed"), **lvl))["task_id"]
    for b in blocked_by:
        r = W.add_dependency(store.conn, b, tid, "blocks", store.actor)
        if not r["ok"]:
            return _result(False, {"id": tid, "number": W._number(tid, _pid(project)), "url": None},
                           f"{tid} filed, but {b} blocks {tid} was refused: {r['error']}")
    log.info("%s: task filed as an embryo in the database by %s", tid, store.actor)
    return _result(True, {"id": tid, "number": W._number(tid, _pid(project)), "url": None})


@_safe
def comment(store, project, task_id, text):
    """Record the text as an analysis of the task: the marker form as `brief compliance` with its result, else `research`."""
    if not text or not text.strip():
        return _result(False, error="a comment needs text")
    t = _row(store, project, task_id)
    m = M.ANALYSIS.search(text)
    kind, res = (BRIEF, m.group(1)) if m else ("research", "comment")
    a = _gate(W.record_analysis(store.conn, task_id, kind, store.actor, res, ref=store.ref or "", detail=text))
    return _result(True, {"id": task_id, "number": W._number(task_id, t["project_id"]), "analysis": {"id": a["id"], "type": kind, "result": res}})


@_safe
def release_task(store, project, task_id, apply=False, *, model_level=None, effort_level=None):
    """The gate's release of a clear embryo, with the levels when given (none clears one). Refused as in ckp/core/tasks.py: a task
    that is not an embryo, a task whose latest brief-compliance analysis is not `clear`, an unknown level; and a move the actor may
    not make. A dry run unless `apply`; before and after are the label equivalents."""
    t = _row(store, project, task_id)
    if t["state"] != "embryo":
        return _result(False, error=f"{task_id} is {t['state']}; only embryos can be released")
    analysis = _analysis(store.conn, task_id)
    if analysis != "clear":
        return _result(False, error=f"{task_id}: authority analysis is {analysis or 'not recorded'}; only a clear task can be released")
    have = [f"{k}-level:{t[k + '_level']}" for k in M.LEVELS if t.get(k + "_level")]
    try:
        M.level_change(task_id, t["state"], have, model_level, effort_level)
    except ValueError as e:
        return _result(False, error=str(e))
    _may(store, "embryo", "released")
    want = {f"{k}_level": v for k, v in (("model", model_level), ("effort", effort_level)) if v is not None}
    new = dict(t, state="released", **{k: (None if v in M.CLEAR else v) for k, v in want.items()})
    data = {"id": task_id, "before": _labels(t), "after": _labels(new), "applied": bool(apply)}
    if want:
        data["levels"] = {k: new[k + "_level"] for k in M.LEVELS}
    if apply:
        clears = {k: None for k, v in want.items() if v in M.CLEAR and t[k] is not None}
        if clears:
            _gate(W.edit_task(store.conn, task_id, store.actor, **clears))
        _gate(W.release(store.conn, task_id, store.actor, **{k: v for k, v in want.items() if v not in M.CLEAR}))
    log.info("%s: release %s in the database by %s%s", task_id, "applied" if apply else "dry run", store.actor,
             f" on instruction {store.ref}" if store.ref else "")
    return _result(True, data)


def set_levels(store, project, task_id, model_level=None, effort_level=None, apply=False):
    """The levels through the gate's `edit_task` (ckp/core/tasks.py `set_levels` with a store)."""
    try:
        _row(store, project, task_id)
    except _Refused as e:
        return _result(False, error=str(e))
    return T.set_levels(project, task_id, model_level, effort_level, apply, store=store)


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


def level_labels(store, project, apply=False):
    """`ckp task labels`: in the database the levels are fields of the task, so no label is missing and none is created."""
    return _result(True, {"repo": project.get("repo"), "missing": [], "created": [], "applied": bool(apply),
                          "note": "the task store is the database: the levels are fields of the task, not labels"})
