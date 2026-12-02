"""The definition of the settings, as data (ADR 0024): one record per setting; validation, `ckp settings` and the Settings page derive
from it. No OS path and no command here: a path setting defaults to "" (unset) and its location comes from the owner.

A record: key, group, type, default, minimum/maximum (what a consumer accepts), ui_minimum/ui_maximum (the page's narrower range, the
rule of SETTING_MINIMUMS and SETTING_MAXIMUMS of ckp/core/settings.py), choices, pattern (a regular expression a text must match), label,
description, scope (global, project or environment), override (the narrower scopes that may override a global value; none today),
restart (whether a running process must be restarted to pick the change up) and unit (the unit a form shows next to a number, or None).

Types: bool, int, str, path, secret_path (a path to a secret, mode 0600, outside every git working tree; its content is never read), or a
flat list of one of these, written "list:<type>". A value is a scalar or a flat list of scalars, never an object. Defaults exist only here.
"""

SCOPES = ("global", "project", "environment")
SCALAR_TYPES = ("bool", "int", "str", "path", "secret_path")
TYPES = SCALAR_TYPES + tuple(f"list:{t}" for t in SCALAR_TYPES)
WORKER_TYPES = ("feature", "bug", "test", "research", "documentation", "devops")   # the task types a Worker runs (not question, deployment)
EFFORTS = ("low", "medium", "high", "xhigh", "max")   # the seed rows of the lookup effort_level (migration 0001)
FIELDS = ("key", "group", "type", "default", "minimum", "maximum", "ui_minimum", "ui_maximum", "choices", "pattern", "label", "description",
          "scope", "override", "restart", "unit")


def _s(key, group, type_, default, label, description, scope="global", restart=False, **more):
    rec = dict(key=key, group=group, type=type_, default=default, minimum=None, maximum=None, ui_minimum=None, ui_maximum=None, choices=None,
               pattern=None, label=label, description=description, scope=scope, override=(), restart=restart, unit=None)
    rec.update(more)
    return rec


def _n(key, default, label, description, ui_minimum=None):
    """A whole number of the Dispatcher, at least 1."""
    return _s(key, "dispatcher", "int", default, label, description, minimum=1, ui_minimum=ui_minimum)


SETTINGS = (
    # --- the Dispatcher (spec docs/specs/dispatcher-and-workers.md 6a; the values of DEFAULTS in ckp/queue/core.py) ---
    _s("enabled", "dispatcher", "bool", True, "enabled", "whether the Dispatcher starts new Workers"),
    _n("interval_minutes", 2, "interval", "minutes between two firings of the Dispatcher"),
    _s("retries", "dispatcher", "int", 0, "retries", "how often a failed task is started again", minimum=0),
    _s("workers", "dispatcher", "int", 6, "workers",
       "the ceiling of Workers running at once; the consumer also caps it at the worker users defined in the image", minimum=1),
    _n("runaway_minutes", 40, "runaway limit", "minutes after which a running Worker is stopped as a runaway", ui_minimum=30),
    _n("idle_minutes", 20, "no-activity limit", "minutes without activity after which a Worker is stopped", ui_minimum=10),
    _n("start_minutes", 1, "no-start limit", "minutes a Worker may take to write its start marker", ui_minimum=1),
    _s("hold_pressure_level", "dispatcher", "int", 2, "memory pressure level",
       "no new Worker starts at or above this memory pressure level (1 normal, 2 warn, 4 critical)", minimum=1, ui_maximum=4),
    _n("max_swap_gib", 8, "swap limit", "no new Worker starts while the swap in use is above this many GiB"),
    _n("min_free_memory_gib", 2, "free memory floor", "no new Worker starts while the free memory is below this many GiB"),
    _n("min_free_disk_gib", 10, "free disk floor", "no new Worker starts while the free disk is below this many GiB", ui_minimum=10),
    _s("max_container_memory_percent", "dispatcher", "int", 85, "container memory limit",
       "no new Worker starts while the container uses more than this percentage of its memory limit", minimum=1, ui_maximum=100),
    # --- the quota collector, the heartbeat of the status-line snapshot (owner, 2026-12-01: every 30 seconds was too often) ---
    _s("quota_interval_minutes", "quota", "int", 3, "quota reading interval",
       "minutes between two readings of the quota collector; a change re-renders and reloads its job", minimum=1, ui_maximum=60, restart=True, unit="minutes"),
    # --- the jobs (owner, 2026-12-02: the 6-hour refresh of the token inputs becomes hourly, a setting, F-1388) ---
    _s("token_inputs_interval_minutes", "jobs", "int", 60, "token inputs refresh interval",
       "minutes between two refreshes of the token inputs (transcript usage, statistics cache); a change re-renders and reloads its job",
       minimum=5, ui_maximum=1440, restart=True, unit="minutes"),
    # --- the raw logs (owner, 2026-12-01: they rotate monthly and are purged; the distilled facts live in the database) ---
    _s("log_retention_days", "logs", "int", 90, "raw log retention",
       "days a raw log file (the processing log, the usage lines) is kept before it is purged; the files rotate monthly", minimum=7,
       restart=False),
    # --- a vendor refusal (PC-167): the pause after one, and how often in a row before the task fails ---
    _s("refusal_pause_minutes", "dispatcher", "int", 30, "pause after a refusal",
       "minutes during which no Worker starts after the vendor refused a Worker (a rate limit or a quota)", minimum=1, ui_minimum=5,
       ui_maximum=720),
    _n("refusal_max_in_a_row", 3, "refusals in a row", "how many refusals in a row requeue a task before it fails with 'refused repeatedly'"),
    # --- PC-160: the package relay of the host proxy (owner, 2026-12-01: "installation of tools ... via allowlist"); empty by default ---
    _s("package_hosts", "proxy", "list:str", [], "package hosts",
       "the hosts the Workers may read packages and web pages (with fetch) from through the host proxy (read-only); empty: none",
       pattern=r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"),
    # --- PC-187: the relay's reach (owner, 2026-12-02: "Workers shall not be impeded in research tasks"); the default changes nothing ---
    _s("fetch_policy", "proxy", "str", "allowlist", "fetch policy",
       "allowlist: the Workers read only the package hosts; open_for_research: a Worker on a task of type research reads any https host "
       "(read-only), every other task keeps the allowlist", choices=("allowlist", "open_for_research")),
    # --- the cut-over (PC-197, ADR 0023): where a project's tasks live; read per project at each use, github when the database is missing ---
    _s("task_store", "tasks", "str", "github", "task store",
       "github: the project's tasks are GitHub issues; database: they are in the workflow database (ADR 0023) and never read from GitHub",
       choices=("github", "database"), override=("project",)),
    # --- PC-208: the model and the effort a Worker runs with, per task type; a task's own request overrides them (ckp/queue/levels.py) ---
    *(s for t in WORKER_TYPES for s in (
        _s(f"model_{t}", "levels", "str", "", f"model ({t})",
           f"the model a Worker on a {t} task runs with, the vendor's name with its version as --model takes it; empty: the tool's default",
           pattern=r"(\S+)?", override=("project",)),
        _s(f"effort_{t}", "levels", "str", "xhigh", f"effort ({t})",
           f"the effort a Worker on a {t} task runs with (a row of the lookup effort_level)", choices=EFFORTS, override=("project",)))),
    # --- an environment (today <home>/env/<project>.json, ckp/store/env.py) ---
    _s("port", "environment", "int", 8795, "port", "the port the viewer of this environment listens on", scope="environment", restart=True,
       minimum=1024, maximum=65535),
    _s("label", "environment", "str", "", "job label", "the label of the service job of this environment", scope="environment", restart=True),
    _s("data_dir", "environment", "path", "", "data folder", "the data folder of this environment; unset: the Cockpit's home",
       scope="environment", restart=True),
    _s("token_file", "environment", "secret_path", "", "token file",
       "the viewer's token file; unset: <data folder>/token; a path only, never read by the settings", scope="environment", restart=True),
    # --- a project: local facts only (its id, name and repository belong to the workflow database, ADR 0023) ---
    _s("repo_dir", "project", "path", "", "clone", "the local clone of the project's repository", scope="project", restart=True),
    _s("first", "project", "int", 1, "first task number", "the number of the first task the Cockpit counts", scope="project", minimum=1),
    # --- the daily backup (the --drive and --backup-time of the backup job, ckp/queue/launchd.py) ---
    _s("drive_folder", "backup", "path", "", "Drive folder",
       "the folder the Drive desktop app syncs, where the daily backup is written; unset: no backup job", restart=True),
    _s("backup_time", "backup", "str", "03:30", "backup time", "the local time of day the backup runs, HH:MM", restart=True,
       pattern=r"([01][0-9]|2[0-3]):[0-5][0-9]"),
)

BY_KEY = {s["key"]: s for s in SETTINGS}


def bounds(s):
    """The range `set` and `check` apply: the page's narrower one where it exists, else the consumer's."""
    lo = s["ui_minimum"] if s["ui_minimum"] is not None else s["minimum"]
    hi = s["ui_maximum"] if s["ui_maximum"] is not None else s["maximum"]
    return lo, hi


def allowed_scopes(s):
    """The scopes whose file may hold the setting: its own and the narrower ones its definition lets override it."""
    return (s["scope"],) + tuple(s["override"])
