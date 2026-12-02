"""The gate (ADR 0023, PC-165): the plain functions over an open workflow store (ckp/store/taskdb.py), the only code that writes to it.

Every function returns the Result of ckp/core/tasks.py `{ok, error, data}`, writes inside one transaction (BEGIN IMMEDIATE), logs
the operation and takes an explicit `actor`: `owner`, `interactive`, or None for the Dispatcher; a Worker never writes. A refusal
writes nothing and comes back as a Result with a clear message, never as a traceback. A dependency (task1, task2) reads
"task1 blocks task2": task1 is the blocker (the only kind of dependency). Times are ISO 8601 UTC strings (`2026-12-01T10:00:00Z`)."""
import datetime as dt
import functools
import hashlib
import json
import logging
import sqlite3

log = logging.getLogger("ckp.workflow")

WRITERS = ("owner", "interactive")   # the actors who file, edit, analyse and relate; None (the Dispatcher) only moves
EDITABLE = {"title": "title", "description": "description", "type": "type", "module": "module", "priority": "priority",
            "deadline": "deadline", "parent": "parent_id", "model": "model", "effort_level": "effort_level"}
REQUEST = ("model", "effort_level")        # what a task requests of its Worker (each nullable on its own: the policy default)
REQUEST_CHANGE = ("embryo", "released")    # the states in which a task's model and effort may change
OUTCOMES = ("unmerged", "failed", "refused", "killed", "gave_up")   # how a job ended
COUNTS = ("requests", "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens")
NOT_STARTABLE = ("question", "deployment")   # task types never assigned to a Worker: never auto-released, never started
QUOTA_RECORDERS = ("owner", "interactive", None)   # who records a quota reading; never a Worker
QUOTA_SOURCES = ("statusline", "proxy")
QUOTA_WINDOWS = ("five_hour", "seven_day")


class Refused(Exception):
    """A request the gate refuses; its message goes back to the caller."""


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


def _gate(fn):
    """Turn a refusal or a database error into a Result; nothing raised reaches the caller."""
    @functools.wraps(fn)
    def wrapper(*args, **kw):
        try:
            return _result(True, fn(*args, **kw))
        except Refused as e:
            log.warning("%s refused: %s", fn.__name__, e)
            return _result(False, error=str(e))
        except sqlite3.Error as e:
            log.warning("%s failed in the database: %s", fn.__name__, e)
            return _result(False, error=f"database: {e}")
        except Exception as e:  # noqa: BLE001 - a function returns its failure as a Result
            log.exception("%s failed", fn.__name__)
            return _result(False, error=f"{type(e).__name__}: {e}")
    return wrapper


def _write(conn, work):
    """Run `work()` in one transaction: commit on success, roll back on anything else."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        out = work()
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return out


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _one(conn, sql, args=()):
    rows = _rows(conn, sql, args)
    return rows[0] if rows else None


def _now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value):
    """A datetime or an ISO string -> an aware datetime (naive means UTC)."""
    t = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _stamp(at):
    if at is None:
        return _now()
    try:
        return _time(at).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        raise Refused(f"not a time: {at!r}") from None


def text_hash(title, description):
    """The hash of title and description together (unambiguous: a JSON pair)."""
    return hashlib.sha256(json.dumps([title, description]).encode()).hexdigest()


def _who(actor):
    return "the Dispatcher" if actor is None else actor


# --- checks (each raises Refused)

def _actor(actor, allowed):
    if actor == "worker":
        raise Refused("a Worker never writes to the workflow store")
    if actor not in allowed:
        raise Refused(f"actor {actor!r} may not do this; allowed: {', '.join(_who(a) for a in allowed)}")


def _lookup(conn, table, value, what):
    if conn.execute(f"SELECT 1 FROM {table} WHERE name=?", (value,)).fetchone() is None:  # table is ours, never the caller's
        names = [r[0] for r in conn.execute(f"SELECT name FROM {table} ORDER BY rowid")]
        raise Refused(f"unknown {what} {value!r}; one of {', '.join(names)}")


def _effort(conn, value):
    """None (the policy default) or a row of the lookup `effort_level`; an unknown effort is refused."""
    if value is None:
        return
    if not isinstance(value, str):
        raise Refused(f"effort level must be text, not {value!r}")
    _lookup(conn, "effort_level", value, "effort level")


def _model(conn, name, register=False):
    """None (no model) or a model name as text (the vendor's name with its version, the string the Worker's --model takes); with
    `register`, a name not yet in the table `model` is added (retired 0) inside the caller's transaction. Returns True when it
    was registered."""
    if name is None:
        return False
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        raise Refused(f"a model must be a model name as text, not {name!r}")
    if not register or conn.execute("SELECT 1 FROM model WHERE name=?", (name,)).fetchone():
        return False
    conn.execute("INSERT INTO model (name, retired) VALUES (?, 0)", (name,))
    log.info("model %s registered", name)
    return True


def _request_note(request):
    """The model and effort given ({name: value or None}) in words for an event's detail and the log; '' when none is given."""
    return "; ".join(f"{k} {v}" for k, v in request.items() if v is not None)


def _project(conn, project_id):
    if conn.execute("SELECT 1 FROM project WHERE id=?", (project_id,)).fetchone() is None:
        raise Refused(f"unknown project {project_id!r}")


def _task(conn, task_id):
    row = _one(conn, "SELECT * FROM task WHERE task_id=?", (task_id,))
    if row is None:
        raise Refused(f"unknown task {task_id!r}")
    return row


def _state(conn, task_id):
    return conn.execute("SELECT state FROM task_state WHERE task_id=?", (task_id,)).fetchone()[0]


def _number(task_id, project_id):
    return int(task_id[len(project_id) + 1:])


def _fields(conn, row):
    """Check the editable fields of a task row (dict with the column names); raise Refused for a bad one."""
    for k in ("title", "description"):
        if not isinstance(row[k], str) or (k == "title" and not row[k].strip()):
            raise Refused(f"a task needs a {k}" if k == "title" else "the description must be text")
    _lookup(conn, "task_type", row["type"], "task type")
    if isinstance(row["priority"], bool) or not isinstance(row["priority"], int) or not 1 <= row["priority"] <= 3:
        raise Refused(f"priority must be 1, 2 or 3, not {row['priority']!r}")
    if row["module"] is not None and not isinstance(row["module"], str):
        raise Refused(f"module must be text, not {row['module']!r}")
    if row["deadline"] is not None:
        try:
            dt.date.fromisoformat(str(row["deadline"])[:10])
        except ValueError:
            raise Refused(f"deadline must be an ISO date, not {row['deadline']!r}") from None
    _effort(conn, row["effort_level"])
    _model(conn, row["model"])
    if row["parent_id"] is not None:
        _task(conn, row["parent_id"])
        seen, p = {row["task_id"]}, row["parent_id"]
        while p is not None:   # the parent chain must not come back to the task
            if p in seen:
                raise Refused(f"{row['parent_id']} as the parent of {row['task_id']} would make a cycle of parents")
            seen.add(p)
            p = conn.execute("SELECT parent_id FROM task WHERE task_id=?", (p,)).fetchone()[0]


# --- writes

@_gate
def add_project(conn, project_id, name, repo, actor):
    """Add a project row; the same row again is no change, a different row under the same id is refused."""
    _actor(actor, WRITERS)
    for k, v in (("id", project_id), ("name", name), ("repo", repo)):
        if not isinstance(v, str) or not v.strip():
            raise Refused(f"a project needs its {k}")

    def work():
        row = _one(conn, "SELECT * FROM project WHERE id=?", (project_id,))
        if row is not None:
            if (row["name"], row["repo"]) != (name, repo):
                raise Refused(f"project {project_id} exists already as {row['name']} ({row['repo']})")
            return False
        conn.execute("INSERT INTO project (id, name, repo) VALUES (?,?,?)", (project_id, name, repo))
        return True

    added = _write(conn, work)
    log.info("project %s %s by %s", project_id, "added" if added else "exists already", actor)
    return {"project_id": project_id, "added": added}


@_gate
def file_task(conn, project_id, title, description, type, priority, actor, module=None, deadline=None, parent=None,
              number=None, at=None, detail=None, model=None, effort_level=None):
    """File a task (an embryo) and its creation event. The number is the project's highest plus one unless given; `detail`
    (the import's note on the creation) replaces the default `filed by <actor>`. The requested model and effort (each None on
    its own: the policy default; an unknown effort is refused, an unknown model is registered) are named in the creation
    event's detail."""
    _actor(actor, WRITERS)
    if detail is not None and not isinstance(detail, str):
        raise Refused("detail must be text")
    stamp = _stamp(at)
    request = {"model": model, "effort_level": effort_level}

    def work():
        _project(conn, project_id)
        if number is None:
            have = [_number(r[0], project_id) for r in conn.execute("SELECT task_id FROM task WHERE project_id=?", (project_id,))]
            n = max(have, default=0) + 1
        elif isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise Refused(f"a task number must be a positive whole number, not {number!r}")
        else:
            n = number
        task_id = f"{project_id}-{n}"
        if conn.execute("SELECT 1 FROM task WHERE task_id=?", (task_id,)).fetchone():
            raise Refused(f"task {task_id} exists already")
        row = dict(task_id=task_id, project_id=project_id, parent_id=parent, title=title, description=description, type=type,
                   module=module, priority=priority, deadline=deadline, **request)
        _fields(conn, row)
        _model(conn, model, register=True)
        row["text_hash"] = text_hash(title, description)
        conn.execute(f"INSERT INTO task ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        note = "; ".join(x for x in (detail or f"filed by {_who(actor)}", _request_note(request)) if x)
        conn.execute("INSERT INTO event (at, task_id, transition_id, detail) VALUES (?,?,NULL,?)", (stamp, task_id, note))
        return task_id

    task_id = _write(conn, work)
    log.info("%s filed by %s", task_id, _who(actor))
    return {"task_id": task_id}


def _move(conn, task_id, to_state, actor, detail, stamp):
    """The move inside an open transaction; returns the transition id."""
    task = _task(conn, task_id)
    _lookup(conn, "state", to_state, "state")
    if actor is None and to_state == "wip" and task["type"] in NOT_STARTABLE:
        raise Refused(f"{task_id}: a task of type {task['type']} is never assigned to a Worker")
    if actor is None and to_state == "wip":
        pending = _pending_deployments(conn)
        if pending:
            raise Refused(f"{task_id}: no Worker starts while a deployment is pending ({', '.join(pending)}), in any project")
    now = _state(conn, task_id)
    row = conn.execute("SELECT id FROM transition WHERE from_state=? AND to_state=? AND actor IS ?", (now, to_state, actor)).fetchone()
    if row is None:
        raise Refused(f"{task_id}: {_who(actor)} may not move a task from {now} to {to_state}")
    conn.execute("INSERT INTO event (at, task_id, transition_id, detail) VALUES (?,?,?,?)", (stamp, task_id, row[0], detail))
    return now


@_gate
def move(conn, task_id, to_state, actor, detail="", at=None):
    """Move a task along a transition of the table for this actor; the trigger is the last line of defence."""
    _actor(actor, WRITERS + (None,))
    if not isinstance(detail, str):
        raise Refused("detail must be text")
    stamp = _stamp(at)
    frm = _write(conn, lambda: _move(conn, task_id, to_state, actor, detail, stamp))
    log.info("%s moved %s -> %s by %s", task_id, frm, to_state, _who(actor))
    return {"task_id": task_id, "from": frm, "to": to_state}


@_gate
def release(conn, task_id, actor, model=None, effort_level=None, at=None):
    """Move a task to released (from embryo or failed) and, in the same transaction, set the model and the effort given (None
    keeps the task's own; an unknown effort is refused, an unknown model is registered); the release event's detail names them."""
    _actor(actor, WRITERS)
    stamp = _stamp(at)
    request = {k: v for k, v in (("model", model), ("effort_level", effort_level)) if v is not None}

    def work():
        _effort(conn, effort_level)
        _model(conn, model)
        detail = "; ".join(x for x in (f"released by {actor}", _request_note(request)) if x)
        frm = _move(conn, task_id, "released", actor, detail, stamp)
        _model(conn, model, register=True)
        if request:
            conn.execute(f"UPDATE task SET {', '.join(k + '=?' for k in request)} WHERE task_id=?", [*request.values(), task_id])
        return frm

    frm = _write(conn, work)
    log.info("%s released (from %s) by %s%s", task_id, frm, actor, f": {_request_note(request)}" if request else "")
    return {"task_id": task_id, "from": frm, "to": "released", **request}


@_gate
def edit_task(conn, task_id, actor, **fields):
    """Change title, description (text_hash recomputed), type, module, priority, deadline, parent, and the requested model and
    effort_level (each None on its own: the policy default; an unknown effort is refused, an unknown model is registered),
    these two only while the task is embryo or released."""
    _actor(actor, WRITERS)
    bad = [k for k in fields if k not in EDITABLE]
    if bad:
        raise Refused(f"cannot edit {', '.join(bad)}; editable: {', '.join(EDITABLE)}")
    if not fields:
        raise Refused("nothing to edit")

    def work():
        row = _task(conn, task_id)
        new = dict(row, **{EDITABLE[k]: v for k, v in fields.items()})
        _fields(conn, new)
        new["text_hash"] = text_hash(new["title"], new["description"])
        cols = [c for c in new if c not in ("task_id", "project_id") and new[c] != row[c]]
        if any(c in REQUEST for c in cols) and (now := _state(conn, task_id)) not in REQUEST_CHANGE:
            raise Refused(f"{task_id}: its model and effort may change only while it is {' or '.join(REQUEST_CHANGE)}, not {now}")
        if "model" in cols:
            _model(conn, new["model"], register=True)
        if cols:
            conn.execute(f"UPDATE task SET {', '.join(c + '=?' for c in cols)} WHERE task_id=?", [new[c] for c in cols] + [task_id])
        return cols

    cols = _write(conn, work)
    log.info("%s edited by %s: %s", task_id, actor,
             ", ".join(f"{c} {fields[c]}" if c in REQUEST else c for c in cols) or "no change")
    return {"task_id": task_id, "changed": cols}


@_gate
def record_analysis(conn, task_id, actor, result, ref="", detail="", at=None):
    """Record an analysis of a task. A record, not a guard: nothing elsewhere is refused for want of one (owner, 2026-12-01).
    The Dispatcher (None) records none: the analysis names its actor."""
    _actor(actor, WRITERS)
    for name, v in (("result", result), ("ref", ref), ("detail", detail)):
        if not isinstance(v, str):
            raise Refused(f"{name} must be text")
    if not result.strip():
        raise Refused("an analysis needs a result")
    stamp = _stamp(at)

    def work():
        _task(conn, task_id)
        return conn.execute("INSERT INTO analysis (at, task_id, actor, result, ref, detail) VALUES (?,?,?,?,?,?)",
                            (stamp, task_id, actor, result, ref, detail)).lastrowid

    aid = _write(conn, work)
    log.info("%s: analysis (%s) recorded by %s", task_id, result, actor)
    return {"id": aid, "task_id": task_id}


def _blockers_reach(conn, start, goal):
    """True when `goal` blocks `start` directly or through a chain (goal ... blocks ... start)."""
    seen, todo = set(), [start]
    while todo:
        t = todo.pop()
        for (b,) in conn.execute("SELECT task1_id FROM task_dependency WHERE task2_id=?", (t,)):
            if b == goal:
                return True
            if b not in seen:
                seen.add(b)
                todo.append(b)
    return False


def _dep_pair(conn, task1_id, task2_id):
    _task(conn, task1_id)
    _task(conn, task2_id)
    if task1_id == task2_id:
        raise Refused(f"a task cannot depend on itself ({task1_id})")


@_gate
def add_dependency(conn, task1_id, task2_id, actor):
    """task1 blocks task2; a duplicate or a cycle is refused."""
    _actor(actor, WRITERS)

    def work():
        _dep_pair(conn, task1_id, task2_id)
        if conn.execute("SELECT 1 FROM task_dependency WHERE task1_id=? AND task2_id=?", (task1_id, task2_id)).fetchone():
            raise Refused(f"{task1_id} blocks {task2_id} already")
        if _blockers_reach(conn, task1_id, task2_id):
            raise Refused(f"{task1_id} blocks {task2_id} would make a cycle: {task2_id} already blocks {task1_id},"
                          " directly or through other tasks")
        conn.execute("INSERT INTO task_dependency (task1_id, task2_id) VALUES (?,?)", (task1_id, task2_id))

    _write(conn, work)
    log.info("dependency %s blocks %s added by %s", task1_id, task2_id, actor)
    return {"task1_id": task1_id, "task2_id": task2_id}


@_gate
def remove_dependency(conn, task1_id, task2_id, actor):
    """Remove the dependency task1 blocks task2."""
    _actor(actor, WRITERS)

    def work():
        _dep_pair(conn, task1_id, task2_id)
        if conn.execute("DELETE FROM task_dependency WHERE task1_id=? AND task2_id=?", (task1_id, task2_id)).rowcount == 0:
            raise Refused(f"no dependency {task1_id} blocks {task2_id}")

    _write(conn, work)
    log.info("dependency %s blocks %s removed by %s", task1_id, task2_id, actor)
    return {"task1_id": task1_id, "task2_id": task2_id}


@_gate
def release_aged(conn, now, days=10):
    """The Dispatcher's own move: embryo -> released for every task whose first event is older than `days`, the types never
    assigned to a Worker (NOT_STARTABLE: question, deployment) excepted."""
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
        raise Refused(f"days must be a number of days, not {days!r}")
    try:
        limit = _time(now) - dt.timedelta(days=days)
    except (TypeError, ValueError):
        raise Refused(f"not a time: {now!r}") from None
    stamp = _stamp(now)

    def work():
        rows = conn.execute("SELECT s.task_id, s.first_event_at FROM task_state s JOIN task t USING (task_id)"
                            f" WHERE s.state='embryo' AND t.type NOT IN ({', '.join('?' * len(NOT_STARTABLE))})"
                            " ORDER BY s.task_id", NOT_STARTABLE).fetchall()
        moved = [t for t, first in rows if first is not None and _time(first) < limit]
        for t in moved:
            _move(conn, t, "released", None, f"released by the Dispatcher: an embryo older than {days} days", stamp)
        return moved

    moved = _write(conn, work)
    log.info("release_aged: %d task(s) released (%s)", len(moved), ", ".join(moved) or "none")
    return {"released": moved}


def _count(name, v, least=0):
    if isinstance(v, bool) or not isinstance(v, int) or v < least:
        raise Refused(f"{name} must be a whole number of at least {least}, not {v!r}")


@_gate
def record_job(conn, task_id, worker, started_at, ended_at, outcome, requests, input_tokens, output_tokens,
               cache_creation_tokens, cache_read_tokens, *, actor, model=None, effort_level=None, detail="", attempt=None,
               imported=False):
    """Record one Worker run on a task. The attempt is the task's earlier jobs plus one, counted in the transaction, unless
    given (an import). The model and the effort as run are required, an essential processing metric (owner); only
    `imported=True`, the one-time import of old runs by the owner or the interactive actor, allows nulls. A model not yet in
    the table `model` is registered first, in the same transaction (retired 0). Append-only: no function updates or deletes a
    job."""
    _actor(actor, WRITERS if imported else WRITERS + (None,))
    if not imported:
        missing = [n for n, v in (("model", model), ("effort_level", effort_level))
                   if v is None or (isinstance(v, str) and not v.strip())]
        if missing:
            raise Refused(f"a job needs its {', '.join(missing)} (only an import of old runs may leave them out)")
    if outcome not in OUTCOMES:
        raise Refused(f"unknown outcome {outcome!r}; one of {', '.join(OUTCOMES)}")
    for name, v in zip(COUNTS, (requests, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens)):
        _count(name, v)
    if attempt is not None:
        _count("attempt", attempt, 1)
    if not isinstance(worker, str) or not worker.strip():
        raise Refused("a job needs the Worker's slot")
    _model(conn, model)
    if detail is not None and not isinstance(detail, str):
        raise Refused("detail must be text")
    if started_at is None or ended_at is None:
        raise Refused("a job needs its start and end times")
    start, end = _stamp(started_at), _stamp(ended_at)
    if end < start:   # one format, so the strings order as the times
        raise Refused(f"a job cannot end ({end}) before it starts ({start})")

    def work():
        _task(conn, task_id)
        _effort(conn, effort_level)
        n = attempt or conn.execute("SELECT count(*) FROM job WHERE task_id=?", (task_id,)).fetchone()[0] + 1
        job_id = f"{task_id}/{n}"
        if conn.execute("SELECT 1 FROM job WHERE job_id=?", (job_id,)).fetchone():
            raise Refused(f"job {job_id} exists already")
        _model(conn, model, register=True)
        conn.execute("INSERT INTO job (job_id, task_id, attempt, worker, model, effort_level, started_at, ended_at,"
                     " outcome, requests, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, detail)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (job_id, task_id, n, worker, model, effort_level, start, end, outcome, requests, input_tokens,
                      output_tokens, cache_creation_tokens, cache_read_tokens, detail))
        return job_id, n

    job_id, n = _write(conn, work)
    log.info("job %s (%s, %s, %s/%s%s) recorded by %s", job_id, worker, outcome, model, effort_level,
             ", imported" if imported else "", _who(actor))
    return {"job_id": job_id, "task_id": task_id, "attempt": n}


@_gate
def set_model(conn, name, actor, retired=None):
    """Register a model by name before its first use (retired 0 unless given), or set the `retired` flag of a known one (None keeps
    it). The owner or the interactive actor; returns the row before (None when it was new) and after."""
    _actor(actor, WRITERS)
    if retired is not None and retired not in (0, 1):
        raise Refused(f"retired must be 0 or 1, not {retired!r}")
    if name is None:
        raise Refused("a model needs its name")

    def work():
        _model(conn, name)
        before = _one(conn, "SELECT name, retired FROM model WHERE name=?", (name,))
        if before is None:
            conn.execute("INSERT INTO model (name, retired) VALUES (?, ?)", (name, retired or 0))
        elif retired is not None and retired != before["retired"]:
            conn.execute("UPDATE model SET retired=? WHERE name=?", (retired, name))
        return before, _one(conn, "SELECT name, retired FROM model WHERE name=?", (name,))

    before, after = _write(conn, work)
    log.info("model %s set by %s: %s -> %s", name, actor, before, after)
    return {"before": before, "after": after}


@_gate
def record_quota(conn, actor, at, source, window, percent, resets_at):
    """Record one quota reading: the Dispatcher, the owner or the interactive actor; never a Worker.
    Append-only: no function updates or deletes a reading."""
    _actor(actor, QUOTA_RECORDERS)
    if source not in QUOTA_SOURCES:
        raise Refused(f"unknown quota source {source!r}; one of {', '.join(QUOTA_SOURCES)}")
    if window not in QUOTA_WINDOWS:
        raise Refused(f"unknown quota window {window!r}; one of {', '.join(QUOTA_WINDOWS)}")
    if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
        raise Refused(f"percent must be a whole number from 0 to 100, not {percent!r}")
    _count("resets_at", resets_at)
    if at is None:
        raise Refused("a quota reading needs its time")
    stamp = _stamp(at)
    rid = _write(conn, lambda: conn.execute(
        "INSERT INTO quota_reading (at, source, window, percent, resets_at) VALUES (?,?,?,?,?)",
        (stamp, source, window, percent, resets_at)).lastrowid)
    log.info("quota reading %d (%s %s %d%%) recorded by %s", rid, source, window, percent, _who(actor))
    return {"id": rid}


# --- reads

def _pending_deployments(conn):
    """The deployment tasks in the state released, oldest release first (the time of the move, then the event id)."""
    return [r[0] for r in conn.execute(
        "SELECT s.task_id FROM task_state s JOIN task t USING (task_id) WHERE t.type='deployment' AND s.state='released'"
        " ORDER BY (SELECT e.at FROM event e WHERE e.task_id=s.task_id ORDER BY e.id DESC LIMIT 1),"
        " (SELECT MAX(e.id) FROM event e WHERE e.task_id=s.task_id)")]


@_gate
def pending_deployments(conn):
    """The ids of the pending deployments (type deployment, state released), oldest first: while there is one, the Dispatcher
    starts no Worker in any project (constitution, "A pending deployment blocks every start"). Derived, never stored."""
    return _pending_deployments(conn)


def _by_deployment(task, pending):
    """The pending deployment that holds back the start of a released task, or None."""
    if task["state"] != "released" or task["type"] in NOT_STARTABLE or not pending:
        return None
    return pending[0]


def _blocked(conn, task_id):
    return conn.execute("SELECT 1 FROM task_dependency d JOIN task_state s ON s.task_id = d.task1_id"
                        " WHERE d.task2_id=? AND s.state<>'merged'", (task_id,)).fetchone() is not None


@_gate
def get_task(conn, task_id, now=None):
    """The task row, its derived state, its age (first event, days), whether it is blocked, the pending deployment that holds
    back its start (blocked_by_deployment, derived on read), its dependencies (each: task1 blocks task2), its latest analysis
    (None when there is none), its number of jobs and its usage in total."""
    row = _task(conn, task_id)
    st = _one(conn, "SELECT state, first_event_at FROM task_state WHERE task_id=?", (task_id,))
    age = None
    if st["first_event_at"]:
        age = (_time(now or _now()) - _time(st["first_event_at"])).total_seconds() / 86400
    deps = _rows(conn, "SELECT task1_id, task2_id FROM task_dependency WHERE ? IN (task1_id, task2_id)"
                       " ORDER BY task1_id, task2_id", (task_id,))
    latest = _one(conn, "SELECT * FROM analysis WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,))
    return dict(row, state=st["state"], first_event_at=st["first_event_at"], age_days=age, blocked=_blocked(conn, task_id),
                blocked_by_deployment=_by_deployment(dict(row, state=st["state"]), _pending_deployments(conn)),
                dependencies=deps, analysis=latest, jobs=len(_jobs(conn, task_id)), usage=_usage(conn, task_id)["total"])


@_gate
def list_tasks(conn, project_id=None, state=None, type=None):
    """The tasks with their derived state, optionally of one project, in one state, of one type; by project and number."""
    if project_id is not None:
        _project(conn, project_id)
    if state is not None:
        _lookup(conn, "state", state, "state")
    if type is not None:
        _lookup(conn, "task_type", type, "task type")
    rows = _rows(conn, "SELECT t.*, s.state, s.first_event_at FROM task t JOIN task_state s USING (task_id)"
                       " WHERE (? IS NULL OR t.project_id=?) AND (? IS NULL OR s.state=?) AND (? IS NULL OR t.type=?)",
                 (project_id, project_id, state, state, type, type))
    rows.sort(key=lambda r: (r["project_id"], _number(r["task_id"], r["project_id"])))
    pending = _pending_deployments(conn)
    for r in rows:
        r["blocked"] = _blocked(conn, r["task_id"])
        r["blocked_by_deployment"] = _by_deployment(r, pending)
    return rows


def _jobs(conn, task_id):
    return _rows(conn, "SELECT * FROM job WHERE task_id=? ORDER BY attempt", (task_id,))


def _usage(conn, task_id):
    def sums(rows):
        out = {k: sum(r[k] for r in rows) for k in COUNTS}
        out["duration_s"] = sum((_time(r["ended_at"]) - _time(r["started_at"])).total_seconds() for r in rows)
        return out
    rows = _jobs(conn, task_id)
    return {"attempts": [dict(sums([r]), job_id=r["job_id"], attempt=r["attempt"], model=r["model"],
                              effort_level=r["effort_level"]) for r in rows], "total": sums(rows)}


@_gate
def jobs(conn, task_id):
    """The task's jobs, oldest (lowest attempt) first."""
    _task(conn, task_id)
    return _jobs(conn, task_id)


@_gate
def usage(conn, task_id):
    """The requests, the four token counts and the duration in seconds, per attempt (with its model and effort) and in total."""
    _task(conn, task_id)
    return _usage(conn, task_id)


@_gate
def usage_by_model(conn, project_id=None, per_type=False, per_day=False):
    """Per model and effort level as run (None: an imported job without them), the number of jobs, the requests and the four
    token sums; optionally of one project, per task type (`type`) and per day of the job's start (`day`, UTC). Ordered by
    model name, then the effort in its own order, None first."""
    if project_id is not None:
        _project(conn, project_id)
    keys = ["j.model", "j.effort_level"] + (["t.type"] if per_type else []) + (["substr(j.started_at, 1, 10)"] if per_day else [])
    names = ["model", "effort_level"] + (["type"] if per_type else []) + (["day"] if per_day else [])
    cols = ", ".join(f"{k} AS {n}" for k, n in zip(keys, names))
    sums = ", ".join(f"SUM(j.{c}) AS {c}" for c in COUNTS)
    order = ["j.model", "(SELECT rowid FROM effort_level WHERE name=j.effort_level)"] + keys[2:]
    return _rows(conn, f"SELECT {cols}, COUNT(*) AS jobs, {sums} FROM job j JOIN task t USING (task_id)"
                       f" WHERE (? IS NULL OR t.project_id=?) GROUP BY {', '.join(keys)} ORDER BY {', '.join(order)}",
                 (project_id, project_id))


@_gate
def models(conn):
    """The model table, by name."""
    return _rows(conn, "SELECT name, retired FROM model ORDER BY name")


@_gate
def history(conn, task_id):
    """The events of a task with their transitions, oldest first (from_state, to_state, actor are None for the creation)."""
    _task(conn, task_id)
    return _rows(conn, "SELECT e.id, e.at, e.transition_id, tr.from_state, tr.to_state, tr.actor, e.detail FROM event e"
                       " LEFT JOIN transition tr ON tr.id = e.transition_id WHERE e.task_id=? ORDER BY e.id", (task_id,))


@_gate
def quota_readings(conn, source=None, window=None, since=None):
    """The quota readings, oldest first (by time, then by id), optionally of one source, of one window, at or after `since`."""
    if source is not None and source not in QUOTA_SOURCES:
        raise Refused(f"unknown quota source {source!r}; one of {', '.join(QUOTA_SOURCES)}")
    if window is not None and window not in QUOTA_WINDOWS:
        raise Refused(f"unknown quota window {window!r}; one of {', '.join(QUOTA_WINDOWS)}")
    start = None if since is None else _stamp(since)
    return _rows(conn, "SELECT * FROM quota_reading WHERE (? IS NULL OR source=?) AND (? IS NULL OR window=?)"
                       " AND (? IS NULL OR at>=?) ORDER BY at, id", (source, source, window, window, start, start))
