"""`ckp task import` (PC-182, ADR 0023): the legacy tasks of a project (ckp/core/legacy_tasks.py) written into the workflow database
through the gate (ckp/core/workflow.py), with a plan shown before it is applied (owner, 2026-12-02, F-1399).

Only the open tasks are migrated (owner, 2026-12-02, PC-201): the closed ones (merged, cancelled and the like) are left out, a blocker
or a parent that is closed is dropped (the open task is no longer blocked by it, the child has no parent), each drop one line of the
plan; the counts, the verification after apply and a second run compare against the open set.

`plan()` is pure: it maps every open legacy record onto a task row, a creation event and the transitions, and lists every guess. A dry run
reads the database read-only (or a fresh in-memory one when the file is missing) and changes nothing. `apply_plan()` writes through
the gate only, after a dated backup of the database file; the gate's refusals stand. Comments, and with them the old analysis
markers, are not imported.

The baseline ERM (docs/erm-baseline.md, PC-203): a blocker becomes a row of `task_dependency` (task1 blocks task2); the legacy
`must`/`nice` labels (no `class`, F-1555) and `related` links (F-1556) are not carried, and the plan counts what is dropped; no
request levels (`task.model`, `task.effort_level`) are carried from the legacy labels: they stay null, the policy default."""
import collections
import datetime as dt
import logging
import pathlib
import sqlite3

from ckp.core import legacy_tasks
from ckp.core import workflow as W
from ckp.store import taskdb

log = logging.getLogger("ckp.legacy_import")

TYPE_GUESSES = {"decision": "question", "doc": "documentation", "docs": "documentation"}   # legacy type label -> task type, no clean equivalent
AUTO_RELEASE_DAYS = 10     # release_aged's default
SHIFT_DAYS = 8             # an old embryo's creation is set to the import minus 8 days: released 2 days after the import (F-1367)
CREATED = "legacy created {}"   # the marker in the creation detail that makes a second run skip the task
ANALYSIS_NOTE = ("The old analysis markers (comments) are not imported: every open embryo starts as not analysed; "
                 "the analyses are recorded anew through the gate.")
FIELDS = ("type", "priority")


def _iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _graph(conn):
    g = collections.defaultdict(dict)
    for frm, to, actor in conn.execute("SELECT from_state, to_state, actor FROM transition ORDER BY id"):
        g[frm].setdefault(to, []).append(actor)
    return g


def _path(g, frm, to):
    """The shortest list of states from `frm` (excluded) to `to` (included) over the transitions, or None."""
    if frm == to:
        return []
    prev, todo = {frm: None}, collections.deque([frm])
    while todo:
        s = todo.popleft()
        for n in g.get(s, {}):
            if n not in prev:
                prev[n] = s
                if n == to:
                    out = [n]
                    while prev[out[-1]] != frm:
                        out.append(prev[out[-1]])
                    return out[::-1]
                todo.append(n)
    return None


def _actor(g, frm, to, by):
    actors = g[frm][to]
    return by if by in actors else None if None in actors else actors[0]


def _history(rec, task_id, g, by, guesses):
    """The transitions of one record: its label events in order, the states between them reconstructed, ending at its stage."""
    steps, now, final = [], "embryo", rec["stage"]

    def walk(to, at, label):
        nonlocal now
        path = _path(g, now, to)
        for s in path:
            own = label is not None and s == to
            detail = (f"imported: legacy label event '{label}' at {at}" if own else
                      ("imported, reconstructed: no legacy event for this move; time taken from "
                       + (f"the legacy event '{label}'" if label else "the issue's closing time or its last legacy event")))
            if not own:
                guesses.append(f"{task_id}: {now} -> {s} reconstructed at {at} (no legacy event holds it)")
            steps.append(dict(frm=now, to=s, actor=_actor(g, now, s, by), at=at, detail=detail, reconstructed=not own))
            now = s

    for e in rec["events"]:
        to = e["name"]
        if to == now:
            guesses.append(f"{task_id}: label event '{to}' at {e['at']} ignored: the task is in {to} already")
        elif _path(g, now, to) is None or (to != final and _path(g, to, final) is None):
            guesses.append(f"{task_id}: label event '{to}' at {e['at']} ignored: it does not lead to the derived stage {final}")
        else:
            walk(to, e["at"], to)
    if now != final:
        if _path(g, now, final) is None:
            guesses.append(f"{task_id}: the derived stage {final} cannot be reached from {now}; the gate will refuse")
            steps.append(dict(frm=now, to=final, actor=by, at=rec["closed_at"] or rec["created_at"], reconstructed=True,
                              detail="imported, reconstructed: no legal path to the legacy stage"))
        else:
            at = rec["closed_at"] or (rec["events"][-1]["at"] if rec["events"] else rec["created_at"])
            walk(final, at, None)
    return steps


def _row(rec, project_id, defaults, guesses, lacking, known_types):
    task_id = f"{project_id}-{rec['number']}"
    t = rec["type"]
    if t in TYPE_GUESSES:
        guesses.append(f"{task_id}: label type:{t} -> type {TYPE_GUESSES[t]}")
        t = TYPE_GUESSES[t]
    elif t is not None and t not in known_types:
        guesses.append(f"{task_id}: label type:{t} has no task type; treated as lacking a type")
        t = None
    row = {"type": t, "priority": rec["priority"]}
    missing = [k for k in FIELDS if row[k] is None]
    if missing:
        lacking.append({"task_id": task_id, "lacks": missing})
        row.update({k: defaults.get(k) for k in missing})
    return task_id, row


def plan(records, project, conn, by="interactive", defaults=None, now=None):
    """The import plan of one project's legacy records against an open (read) connection. Pure apart from reading `conn`.
    records: all of them (read_legacy(open_only=False)) or the open ones only; the closed ones are left out and counted, and the links
    of an open task to them are dropped and listed. project: {"short", "name", "repo"}; defaults: {"type", "priority"} named by
    the owner (None where not given)."""
    records, closed = legacy_tasks.split_open(records)
    closed_numbers = {r["number"] for r in closed}
    defaults = {k: v for k, v in (defaults or {}).items() if v is not None}
    now = W._time(now or W._now())
    pid = project["short"]
    g = _graph(conn)
    known_types = {r[0] for r in conn.execute("SELECT name FROM task_type")}
    numbers = {r["number"] for r in records}
    guesses, lacking, shifted, tasks, present, clashes, dropped = [], [], [], [], [], [], []
    for rec in records:
        task_id, marker = f"{pid}-{rec['number']}", CREATED.format(rec["created_at"])
        if conn.execute("SELECT 1 FROM task WHERE task_id=?", (task_id,)).fetchone():
            have = conn.execute("SELECT detail FROM event WHERE task_id=? AND transition_id IS NULL", (task_id,)).fetchone()
            (present if have and f"({marker})" in have[0] else clashes).append(task_id)
            continue
        task_id, row = _row(rec, pid, defaults, guesses, lacking, known_types)
        created = W._time(rec["created_at"])
        at, detail = _iso(created), f"imported from {project['repo']}#{rec['number']} ({marker})"
        if (rec["stage"] == "embryo" and row["type"] not in W.NOT_STARTABLE
                and now - created > dt.timedelta(days=AUTO_RELEASE_DAYS)):
            at = _iso(now - dt.timedelta(days=SHIFT_DAYS))
            detail += (f"; an embryo older than {AUTO_RELEASE_DAYS} days at the import: creation time set to the import minus"
                       f" {SHIFT_DAYS} days, so the automatic release comes {AUTO_RELEASE_DAYS - SHIFT_DAYS} days after it (F-1367);"
                       f" real creation {rec['created_at']}")
            shifted.append({"task_id": task_id, "created": rec["created_at"], "at": at})
        refs = {}
        for name, nums in (("parent", [rec["parent"]] if rec["parent"] is not None else []), ("blocked_by", rec["blocked_by"])):
            refs[name] = []
            for n in nums:
                ref = f"{pid}-{n}"
                if n in closed_numbers:
                    dropped.append(f"{task_id}: " + (f"parent #{n} is closed; the task is imported without a parent" if name == "parent"
                                                     else f"blocker #{n} is closed; the link is dropped, the task is no longer blocked by it"))
                elif n in numbers or conn.execute("SELECT 1 FROM task WHERE task_id=?", (ref,)).fetchone():
                    refs[name].append(ref)
                else:
                    guesses.append(f"{task_id}: {name} #{n} is not a task of {pid}; the link is dropped")
        tasks.append(dict(task_id=task_id, number=rec["number"], title=rec["title"], description=rec["description"], **row,
                          module=rec["module"], deadline=rec["deadline"], parent=(refs["parent"] or [None])[0],
                          blocked_by=refs["blocked_by"], created=dict(at=at, detail=detail), legacy_stage=rec["stage"],
                          transitions=_history(rec, task_id, g, by, guesses)))
    exists = conn.execute("SELECT name, repo FROM project WHERE id=?", (pid,)).fetchone()
    needed = [k for k in FIELDS if any(k in x["lacks"] for x in lacking) and k not in defaults]
    bad = [f"--default-{k} {v!r}" for k, v in defaults.items() if not (v in known_types if k == "type" else v in (1, 2, 3))]
    return {
        "project": pid, "repo": project["repo"], "by": by, "import_time": _iso(now),
        "add_project": exists is None,
        "counts": {"tasks": len(records), "by_state": legacy_tasks.stage_counts(records),
                   "blocked_by": sum(len(r["blocked_by"]) for r in records), "parents": sum(r["parent"] is not None for r in records),
                   "to_write": len(tasks), "present": len(present), "closed_left_out": len(closed),
                   "related_dropped": sum(len(r.get("related") or ()) for r in records),
                   "must_dropped": sum(r.get("class") == "must" for r in records),
                   "nice_dropped": sum(r.get("class") == "nice" for r in records)},
        "not_carried": (f"{pid}: not carried (baseline ERM): the legacy related links and the must/nice labels;"
                        " no request levels (the model and the effort stay null, the policy default)"),
        "left_out": f"{len(closed)} closed task(s) of {pid} left out: only the open tasks are migrated",
        "closed_links_dropped": dropped,
        "guesses": guesses + [f"actor of the imported moves: {by} where the transition allows it, else the Dispatcher"
                              " (the legacy mover is not recorded)"] * bool(tasks),
        "lacking": lacking, "defaults_needed": needed, "defaults": defaults, "bad_defaults": bad,
        "embryos_shifted": shifted, "present": present, "clashes": clashes, "analysis": ANALYSIS_NOTE, "tasks": tasks,
    }


def blockers(p):
    """Why the plan cannot be applied: clashes and the defaults the owner has not named."""
    out = []
    if p["clashes"]:
        out.append(f"a different task has the same id: {', '.join(p['clashes'])}; nothing written")
    if p["bad_defaults"]:
        out.append(f"not a valid default: {', '.join(p['bad_defaults'])}")
    if p["defaults_needed"]:
        out.append(f"{len(p['lacking'])} task(s) lack {', '.join(p['defaults_needed'])}: name the default(s) with "
                   + " ".join(f"--default-{k}" for k in p["defaults_needed"]))
    return out


def backup(path, now):
    """A consistent copy of the database file next to it (SQLite's backup call), dated; None when there is no file yet."""
    path = pathlib.Path(path)
    if not path.exists():
        return None
    dest = path.with_name(f"{path.name}.backup-{now.strftime('%Y%m%dT%H%M%SZ')}")
    src, dst = sqlite3.connect(path), sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    log.info("database backed up to %s", dest)
    return str(dest)


def apply_plan(conn, p, project):
    """Write the plan through the gate: the project, every task with its number, its creation, then parents, blockers and the
    transitions in order. -> the list of refusals (empty when all went through)."""
    by, refused = p["by"], []

    def gate(what, r):
        if not r["ok"]:
            refused.append(f"{what}: {r['error']}")
        return r["ok"]

    if p["add_project"]:
        if not gate(f"project {p['project']}", W.add_project(conn, p["project"], project["name"], project["repo"], by)):
            return refused
    filed = set()
    for t in p["tasks"]:
        if gate(t["task_id"], W.file_task(conn, p["project"], t["title"], t["description"], t["type"], t["priority"], by,
                                          module=t["module"], deadline=t["deadline"], number=t["number"], at=t["created"]["at"],
                                          detail=t["created"]["detail"])):
            filed.add(t["task_id"])
    for t in p["tasks"]:
        if t["task_id"] in filed and t["parent"]:
            gate(f"{t['task_id']} parent", W.edit_task(conn, t["task_id"], by, parent=t["parent"]))
        for b in t["blocked_by"] if t["task_id"] in filed else ():
            gate(f"{b} blocks {t['task_id']}", W.add_dependency(conn, b, t["task_id"], by))
    for t in p["tasks"]:
        for s in t["transitions"] if t["task_id"] in filed else ():
            if not gate(f"{t['task_id']} {s['frm']} -> {s['to']}", W.move(conn, t["task_id"], s["to"], s["actor"], s["detail"], s["at"])):
                break
    return refused


def compare(conn, project_id, legacy):
    """The counts per state in the database against the legacy counts (of the open set) -> the differences, one line each."""
    rows = conn.execute("SELECT s.state, count(*) FROM task t JOIN task_state s USING (task_id) WHERE t.project_id=? GROUP BY s.state",
                        (project_id,)).fetchall()
    have = dict(rows)
    return [f"{s}: legacy {legacy.get(s, 0)}, database {have.get(s, 0)}" for s in sorted(set(legacy) | set(have), key=str)
            if legacy.get(s, 0) != have.get(s, 0)]


def _reader(path):
    """A connection that cannot change the file: read-only on an existing database, a fresh in-memory one otherwise."""
    path = pathlib.Path(path)
    if path.exists():
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        if taskdb.version(conn) >= 1:
            return conn
        conn.close()
    return taskdb.open_db(":memory:")


def run_import(project, db_path, apply=False, by="interactive", defaults=None, now=None, run=None):
    """The command: read the legacy tasks, plan, and with `apply` back up, write and compare. -> Result {ok, error, data}."""
    def result(ok, data, error=None):
        return {"ok": ok, "error": error, "data": data}
    if by not in W.WRITERS:
        return result(False, None, f"--by must be one of {', '.join(W.WRITERS)}")
    try:
        records = legacy_tasks.read_legacy(project, open_only=False, **({"run": run} if run else {}))   # the closed ones name the dropped links
    except legacy_tasks.LegacyReadError as e:
        return result(False, None, str(e))
    at = W._time(now or W._now())
    try:
        conn = _reader(db_path)
    except (sqlite3.Error, taskdb.TooNew, ValueError) as e:
        return result(False, None, f"database {db_path}: {e}")
    try:
        p = plan(records, project, conn, by, defaults, at)
    finally:
        conn.close()
    if not apply:
        log.info("%s: import plan, dry run: %d to write, %d present, %d closed left out", p["project"], len(p["tasks"]), len(p["present"]),
                 p["counts"]["closed_left_out"])
        return result(True, dict(p, applied=False))
    problems = blockers(p)
    if problems:
        log.warning("%s: import refused: %s", p["project"], "; ".join(problems))
        return result(False, dict(p, applied=False), "; ".join(problems))
    try:
        saved = backup(db_path, at)
        conn = taskdb.open_db(db_path)
    except (OSError, sqlite3.Error, taskdb.TooNew, ValueError) as e:
        return result(False, dict(p, applied=False), f"database {db_path}: {e}")
    try:
        refused = apply_plan(conn, p, project)
        diffs = compare(conn, p["project"], p["counts"]["by_state"])
    finally:
        conn.close()
    data = dict(p, applied=True, backup=saved, refused=refused, differences=diffs)
    log.info("%s: import applied: %d task(s), %d refusal(s), %d difference(s)", p["project"], len(p["tasks"]), len(refused), len(diffs))
    errors = refused[:1] and [f"{len(refused)} refusal(s) by the gate"]
    errors += diffs[:1] and [f"the counts per state differ from the legacy counts: {'; '.join(diffs)}"]
    return result(not errors, data, "; ".join(errors) or None)
