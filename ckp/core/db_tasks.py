"""Cut-over 3 (PC-199, ADR 0023): the page's task data from the workflow database, through the gate's reads (ckp/core/workflow.py).

`raw_copy()` turns the tasks of one project into the raw copy the page already derives its state from (the issues and events of
ckp/core/tasks_model.norm_issue and norm_events: the record shape of ckp/core/legacy_tasks.py read in reverse), so the derivation
(tasks_model.derive), the question list and the page's JavaScript stay as they are. A task's state, priority and deadline become the
labels the derivation reads; their label events carry the manager as actor, since the gate has already checked who may move a task.
The baseline schema (docs/erm-baseline.md) has no class (the derivation's default, nice, stands for every task), one kind of dependency
(a blocker) and the request `model` and `effort_level` of a task, carried as the labels `model:<model>` and `effort:<effort>`
that tasks_model.levels_of reads.
`history_events()` is the per-task history of the page, from the gate's `history`. Pure apart from reading the open connection."""
import logging
import re

from ckp.core import tasks_model as M, workflow as W

log = logging.getLogger("ckp.db_tasks")

STATE_LABEL = {"released": "released", "wip": "wip", "unmerged": "unmerged", "failed": "failed", "merged": "merged", "cancelled": "cancelled"}
CLOSED = {"merged": "completed", "cancelled": "not_planned"}   # the states whose task is closed, with the close reason
FILED_BY = re.compile(r"^filed by (\S+?)(?:;|$)")   # the gate's creation note (workflow.file_task)
REQUEST = {"model": "model", "effort": "effort_level"}   # the page's level -> the task's column (the request)
DISPATCHER = "Dispatcher"   # the actor shown for a move of the Dispatcher (a NULL actor in the gate)


def project_id(conn, repo):
    """The database's id of the project with this repository (case-insensitive), or None."""
    row = conn.execute("SELECT id FROM project WHERE lower(repo)=lower(?)", (repo,)).fetchone()
    return row[0] if row else None


def _ok(r):
    if not r["ok"]:
        raise RuntimeError(r["error"])
    return r["data"]


def number(task_id, pid):
    return W._number(task_id, pid)


def url(repo, task_id, n, created_detail):
    """The task's link: its old issue when it was imported from one (the import's creation note), else its Worker branch."""
    if f"imported from {repo}#{n} " in (created_detail or ""):
        return f"https://github.com/{repo}/issues/{n}"
    return f"https://github.com/{repo}/tree/{branch(task_id)}"


def branch(task_id):
    """The Worker's branch of a task (dispatcher/image/stop_hook.py): GitHub's data of the task is read by this name."""
    return f"worker/{task_id}"


def raw_copy(conn, pid, repo, manager):
    """The tasks of project `pid` -> dict(issues, events, project, histories): the raw copy of tasks_model (`project` holds the tokens
    the jobs used, as `used`), plus the gate's history per task number for history_events."""
    tasks = _ok(W.list_tasks(conn, pid))
    deps = conn.execute("SELECT d.task1_id, d.task2_id FROM task_dependency d JOIN task t ON t.task_id=d.task2_id"
                        " WHERE t.project_id=?", (pid,)).fetchall()
    blockers = {}
    for a, b in deps:
        if a.startswith(pid + "-"):
            blockers.setdefault(b, []).append(number(a, pid))
    issues, events, project, histories = [], [], {}, {}
    for t in tasks:
        n, tid = number(t["task_id"], pid), t["task_id"]
        hist = _ok(W.history(conn, tid))
        histories[n] = hist
        created = hist[0]["at"] if hist else t["first_event_at"]
        state = t["state"]
        last_into = {h["to_state"]: h["at"] for h in hist if h["to_state"]}   # the time of the latest move into each state
        labels = [f"type:{t['type']}"] + (["question"] if t["type"] == "question" else [])
        labels += [f"module:{t['module']}"] if t["module"] else []
        labels += [f"{k}:{t[col]}" for k, col in REQUEST.items() if t[col]]   # the request labels the model module reads (`model:<name>`, `effort:<level>`)
        protected = [(f"P{t['priority']}", created)] + ([(f"due:{t['deadline'][:10]}", created)] if t["deadline"] else [])
        if state in STATE_LABEL:
            protected.append((STATE_LABEL[state], last_into.get(state, created)))
        labels += [name for name, _ in protected]
        events += [dict(number=n, kind="labeled", name=name, actor=manager, t=at) for name, at in protected]
        closed = last_into.get(state) if state in CLOSED else None
        if closed:
            events.append(dict(number=n, kind="closed", name=CLOSED[state], actor=manager, t=closed))
        title = t["title"] if M.split_title(t["title"], n)[0] == tid else f"[{tid}] {t['title']}"   # an imported title keeps its key
        issues.append(dict(number=n, id=None, title=title, url=url(repo, tid, n, hist[0]["detail"] if hist else ""),
                           state="closed" if closed else "open", state_reason=CLOSED.get(state) if closed else None, created_at=created,
                           updated_at=None, closed_at=closed, edited=None, author=None, labels=labels, assignees=[],
                           parent=number(t["parent_id"], pid) if t["parent_id"] and t["parent_id"].startswith(pid + "-") else None,
                           blocked_by=sorted(blockers.get(tid, [])), body=t["description"], comments=[]))
        use = _ok(W.usage(conn, tid))
        if use["attempts"]:
            project[n] = dict(used=use["total"]["input_tokens"] + use["total"]["output_tokens"], jobs=len(use["attempts"]))
    log.info("%s: %d task(s) read from the database", pid, len(issues))
    return dict(issues=issues, events=events, project=project, histories=histories)


def lookups(conn):
    """The values the page's model and effort controls offer: the models of the table `model` that are not retired (by name) and the
    efforts of `effort_level` (in their own order). -> {"model": [...], "effort": [...]}."""
    models = [m["name"] for m in _ok(W.models(conn)) if not m["retired"]]
    return {"model": models, "effort": [r[0] for r in conn.execute("SELECT name FROM effort_level ORDER BY rowid")]}


def history_text(h):
    """One gate event in the words of the page's history."""
    to = h["to_state"]
    if to is None:
        return "filed"
    return {"released": "released", "cancelled": "cancelled", "merged": "merged"}.get(to, f"state {to}")


def history_events(histories, pid):
    """The gate's events of every task -> the page's task events [{t, actor, key, text, kind}], newest first (tasks_model.task_events)."""
    out = []
    for n, hist in histories.items():
        for h in hist:
            if h["to_state"] is None:
                m = FILED_BY.search(h["detail"] or "")
                actor, kind = m.group(1) if m else "import" if (h["detail"] or "").startswith("imported") else "unknown", "created"
            else:
                actor, kind = h["actor"] or DISPATCHER, "closed" if h["to_state"] in CLOSED else "labeled"
            out.append((h["at"], h["id"], dict(t=h["at"].replace("T", " ")[:16], actor=actor, key=f"{pid}-{n}", text=history_text(h), kind=kind)))
    return [e for *_, e in sorted(out, key=lambda x: x[:2], reverse=True)]   # the gate's event id orders the moves of one second
