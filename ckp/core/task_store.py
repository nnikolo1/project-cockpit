"""Which store holds a project's tasks (the interface of PC-197): the project setting `task_store`, `github` (default) or `database`,
read at each use. `effective` is the interface's rule: `database` falls back to `github` while the database file does not exist.
`for_command` is the rule of the `ckp task` commands (PC-198): there a missing database file is one clear error, never a silent
fallback, so a command never writes to the store the owner switched away from. Writers to the database name themselves:
`actor_problem` is the rule of `ckp settings set` (owner, or interactive with the F-number of the owner's instruction)."""
import logging
import pathlib
import re

from ckp.store import layout

log = logging.getLogger("ckp.task_store")

GITHUB, DATABASE = "github", "database"
_REF = re.compile(r"^F-\d+$")


def setting(project, *, config=None):
    """The project's `task_store` setting, held under its registered name (the service resolves a short, PC-211); `github` when the
    project has no usable name or the setting cannot be read."""
    from ckp.settings import service
    name = project.get("name") or project.get("short")
    r = service.get("task_store", "project", name, config=config)
    if not r["ok"]:
        log.warning("task_store of %r not read (%s): github", name, r["error"])
        return GITHUB
    return r["data"]["value"]


def where(project, *, db=None, config=None):
    """{store: the setting, db: the database file, exists: whether it exists}."""
    path = pathlib.Path(db).expanduser() if db else layout.workflow_db()
    return {"store": setting(project, config=config), "db": str(path), "exists": path.is_file()}


def effective(project, *, db=None, config=None):
    """The store in use: the setting, but `github` while the database file does not exist."""
    w = where(project, db=db, config=config)
    return DATABASE if w["store"] == DATABASE and w["exists"] else GITHUB


def for_command(project, *, db=None, config=None):
    """The store a `ckp task` command uses, as a Result: data {store, db}; refused when the setting is `database` and the file is missing."""
    w = where(project, db=db, config=config)
    if w["store"] == DATABASE and not w["exists"]:
        name = project.get("name") or project.get("short")
        return {"ok": False, "data": None, "error": f"the task store of {name} is database, but there is no database at {w['db']}: "
                                                    f"import the tasks first (`ckp task import`) or set task_store back to github"}
    return {"ok": True, "data": {"store": w["store"], "db": w["db"]}, "error": None}


def actor_problem(by, ref):
    """None, or why `by` and `ref` may not write: the owner, or the interactive actor with the F-number of the owner's instruction."""
    if by not in ("owner", "interactive"):
        return "a write to the workflow database needs --by owner or --by interactive"
    if by == "interactive" and not (isinstance(ref, str) and _REF.match(ref)):
        return "--by interactive needs --ref, the F-number of the owner's instruction (for example F-1262)"
    return None
