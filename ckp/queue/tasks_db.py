"""The Dispatcher's task source over the gate (cut-over 1, PC-197, ADR 0023): DatabaseTasks, and ChosenTasks, which picks GitHubTasks or
DatabaseTasks for one project by the setting `task_store` at each call.

DatabaseTasks has exactly the methods of GitHubTasks (ckp/queue/tasks.py): released, set_state, requeue, reconcile_wip, fetch_branch. It acts
as the Dispatcher (actor None) through the gate's functions (ckp/core/workflow.py) only; a refusal of the gate comes back as tasks.Refused.
A task id is the project's abbreviation (its id in the database, which is the project's short name in the Dispatcher's settings) and the
task's number, `PC-197`, so the Workers' folders and branches keep their names. The branch and bundle logic is tasks.Branches, shared."""
import contextlib
import datetime as dt
import logging
import os

from ckp.core import workflow as W
from ckp.queue import tasks as T
from ckp.store import taskdb

log = logging.getLogger("dispatcher.tasks_db")

STORES = ("github", "database")
OPEN = ("embryo", "released", "wip")          # the open states whose blockers count as "unblocks" (tasks._unblock_counts)
MOVES = ("wip", "unmerged", "failed")         # the Dispatcher's own moves; released -> wip, wip -> unmerged, wip -> failed in the gate


def rank_key(t):
    """The order of the database's tasks (ERM baseline: no class): priority, deadline, what it unblocks, then the task number. It is
    core.rank_key without its last term, must before nice, which a database task never sets (Task.must stays False)."""
    return (t.priority, t.due or "9999-99-99", -t.unblocks, t.number)


def rank(tasks):
    """The Dispatcher's order over the database's tasks (rank_key)."""
    return sorted(tasks, key=rank_key)


class DatabaseTasks(T.Branches):
    def __init__(self, project_id, repo, git, repo_dir, db, now=None):
        """project_id: the project's id in the database (its abbreviation, `PC`); repo: `owner/name`, carried on the tasks; repo_dir: the
        project's clone on the host; db: the workflow database file (it must exist)."""
        self.project_id, self.repo, self.git, self.repo_dir, self.db = project_id, repo, git, repo_dir, db
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))

    @contextlib.contextmanager
    def _conn(self):
        if not os.path.isfile(self.db):   # open_db would create an empty database; the store switch must never do that
            raise T.Refused(f"no workflow database at {self.db}")
        conn = taskdb.open_db(self.db)
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _gate(result):
        if not result["ok"]:
            raise T.Refused(result["error"])
        return result["data"]

    def _number(self, task_id):
        m = T.TASK_ID.match(task_id or "")
        if not m or m["short"] != self.project_id:
            raise ValueError(f"not a task of {self.project_id}: {task_id!r}")
        return int(m["number"])

    def released(self):
        """The released tasks that are not blocked and not of a type never started (question, deployment), ranked as the Dispatcher ranks
        them, as Tasks with their type and the model and effort they request (each None: the policy default). The Dispatcher's own release of aged embryos (gate release_aged) runs first."""
        with self._conn() as conn:
            moved = self._gate(W.release_aged(conn, self.now()))["released"]
            if moved:
                log.info("%s: aged embryo(s) released: %s", self.project_id, ", ".join(moved))
            self._gate(W.list_tasks(conn, project_id=self.project_id))   # refuses an unknown project
            rows = self._gate(W.list_tasks(conn))                        # every project: blockers and parents may cross projects
            by_id = {r["task_id"]: r for r in rows}
            out = []
            for r in rows:
                if r["project_id"] != self.project_id or r["state"] != "released" or r["blocked"] or r["type"] in W.NOT_STARTABLE:
                    continue
                deps = self._gate(W.get_task(conn, r["task_id"]))["dependencies"]
                unblocks = sum(1 for d in deps if d["task1_id"] == r["task_id"]          # every dependency row is a blocker
                               and by_id.get(d["task2_id"], {}).get("state") in OPEN)
                out.append(T.Task(id=r["task_id"], repo=self.repo, number=self._number(r["task_id"]), title=r["title"], text=r["description"],
                                  priority=r["priority"], due=_deadline(r, by_id), blocked=False, unblocks=unblocks,
                                  project=self.project_id, type=r["type"], model=r["model"], effort_level=r["effort_level"],
                                  store="database"))
        log.info("%s: %d released task(s) in the database", self.project_id, len(out))
        return rank(out)

    def _state(self, conn, task_id):
        self._number(task_id)
        return self._gate(W.get_task(conn, task_id))["state"]

    def set_state(self, task_id, state, detail=""):
        """The Dispatcher's move to wip, unmerged or failed through the gate; the same state again is no change. Whatever the gate refuses
        (a pending deployment blocks every move to wip; a task in merged, failed or cancelled stays there) raises tasks.Refused."""
        if state not in MOVES:
            raise ValueError(f"unknown state {state!r}; the Dispatcher moves to {', '.join(MOVES)}")
        with self._conn() as conn:
            if self._state(conn, task_id) == state:
                return
            moved = self._gate(W.move(conn, task_id, state, None, detail or f"by the Dispatcher: {state}"))
        log.info("%s: %s -> %s", task_id, moved["from"], state)

    def requeue(self, task_id):
        """The task goes back to released without a failure of its own (PC-167): a released task stays as it is; a task in wip takes the
        gate's wip -> failed and failed -> released moves. A refusal of either raises tasks.Refused."""
        with self._conn() as conn:
            now = self._state(conn, task_id)
            if now == "released":
                log.info("%s: requeued, still released", task_id)
                return
            if now == "wip":
                self._gate(W.move(conn, task_id, "failed", None, "by the Dispatcher: refused by the vendor, requeued"))
            self._gate(W.move(conn, task_id, "released", None, "by the Dispatcher: requeued after a refusal by the vendor"))
        log.info("%s: %s -> released (requeued)", task_id, now)

    def reconcile_wip(self, running):
        """PC-98: a task in wip that no running Worker holds is moved to unmerged when its branch is in the clone, otherwise to failed.
        `running`: the task ids the Dispatcher's Workers hold. -> list of (task id, what was done)."""
        with self._conn() as conn:
            wip = [r["task_id"] for r in self._gate(W.list_tasks(conn, project_id=self.project_id, state="wip"))]
        done = []
        for tid in wip:
            if tid in running:
                continue
            state = "unmerged" if self._has_branch(tid) else "failed"
            self.set_state(tid, state, f"in wip but no Worker is running it: set to {state} (reconciliation, PC-98)")
            done.append((tid, f"wip with no Worker -> {state}"))
        return done


def _deadline(row, by_id):
    """The task's own deadline, else its parent chain's (as tasks._rank_inputs)."""
    seen, r = set(), row
    while r and r["task_id"] not in seen:
        seen.add(r["task_id"])
        if r["deadline"]:
            return r["deadline"]
        r = by_id.get(r["parent_id"])
    return None


def task_store(project, db, config=None):
    """The store of a project's tasks: the setting task_store (the project's file, else the global file, else the default), and github
    whenever the database file does not exist. A settings file that cannot be read raises: neither store is safe to guess. `project` is
    the Dispatcher's key, the short; the settings service reads the file of the registered project with that short (PC-211)."""
    from ckp.settings import service
    got = service.get("task_store", "project", project, config=config)
    if not got["ok"]:
        raise ValueError(f"{project}: the setting task_store cannot be read: {got['error']}")
    value = got["data"]["value"]
    if value not in STORES:
        raise ValueError(f"{project}: task_store is {value!r}; one of {', '.join(STORES)}")
    if value == "database" and not (db and os.path.isfile(db)):
        log.warning("%s: task_store is database but there is no database at %s: the tasks are read from GitHub", project, db)
        return "github"
    return value


class ChosenTasks:
    """One project's task source, chosen by its setting task_store at each call (no restart): its GitHubTasks or a DatabaseTasks. A project
    on the database store is never read from GitHub for tasks."""

    def __init__(self, github, project, repo, git, repo_dir, db, config=None, now=None):
        self.github, self.project, self.db, self.config = github, project, db, config
        self.database = DatabaseTasks(project, repo, git, repo_dir, db, now=now)

    def source(self):
        return self.database if task_store(self.project, self.db, self.config) == "database" else self.github

    def released(self):
        return self.source().released()

    def set_state(self, task_id, state):
        self.source().set_state(task_id, state)

    def requeue(self, task_id):
        self.source().requeue(task_id)

    def reconcile_wip(self, running):
        return self.source().reconcile_wip(running)

    def fetch_branch(self, task_id, bundle_path, branch):
        self.source().fetch_branch(task_id, bundle_path, branch)
