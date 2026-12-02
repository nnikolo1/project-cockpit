"""The settings service (ADR 0024): show, get, set and check over the definition and the per-scope files. Every function returns a Result
`{ok, error, data}`.

A change is made by the owner (`by="owner"`) or by the Interactive Agent on the owner's instruction (`by="interactive"` with `ref`, the
F-number of that instruction in the assistant's feedback log, stored as given); anything else, a Worker included, is refused. Every change is
logged with its before and after values to the Cockpit's action log (`actions.jsonl`). A `secret_path` setting holds a path only: its file
is checked with stat (exists, mode 0600, outside every git working tree) and never opened.

A project's settings are held under its registered name (PC-211): a project scope named by its short (the Dispatcher's key, the
database's id) reads and writes the file of the registered project with that short; a name the registry does not know is taken as given.
"""
import builtins
import datetime as dt
import json
import logging
import os
import pathlib
import re
import stat

from ckp.settings import definition as D, files
from ckp.store import io, registry

log = logging.getLogger("ckp.settings")

BY = {"owner": "owner", "interactive": "interactive, on instruction"}
_REF = re.compile(r"^F-\d+$")
_PY = {"bool": bool, "int": int, "str": str, "path": str, "secret_path": str}


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


# ---------- validation, derived from the definition ----------
def _in_git_tree(p):
    """Whether `p` lies inside a git working tree: a `.git` entry in one of its folders (stat only)."""
    return any((d / ".git").exists() for d in p.parents)


def secret_problem(value):
    """The problem of a secret path as a sentence, or None. Uses stat only: the file is never opened."""
    p = pathlib.Path(value).expanduser()
    try:
        st = p.stat()
    except OSError:
        return f"the secret file {value} does not exist"
    if not stat.S_ISREG(st.st_mode):
        return f"the secret file {value} is not a file"
    if stat.S_IMODE(st.st_mode) != 0o600:
        return f"the secret file {value} has mode {stat.S_IMODE(st.st_mode):04o}, not 0600"
    if _in_git_tree(p.resolve()):
        return f"the secret file {value} is inside a git working tree"
    return None


def _scalar_problem(s, t, v):
    if isinstance(v, (dict, list, tuple, builtins.set)):
        return f"{s['key']}: {'never an object' if isinstance(v, dict) else 'not a list'}; a value is a scalar or a flat list of scalars"
    if not isinstance(v, _PY[t]) or (t != "bool" and isinstance(v, bool)):
        return f"{s['key']}: {v!r} is not of type {t}"
    if t == "int":
        lo, hi = D.bounds(s)
        if lo is not None and v < lo:
            return f"{s['key']}: {v} is below the minimum {lo}"
        if hi is not None and v > hi:
            return f"{s['key']}: {v} is above the maximum {hi}"
    if s["choices"] is not None and v not in s["choices"]:
        return f"{s['key']}: {v!r} is not one of {', '.join(map(str, s['choices']))}"
    if t == "str" and s["pattern"] and not re.fullmatch(s["pattern"], v):
        return f"{s['key']}: {v!r} does not have the form {s['pattern']}"
    if t in ("path", "secret_path") and v:
        if not os.path.isabs(os.path.expanduser(v)):
            return f"{s['key']}: {v!r} is not an absolute path"
        if t == "secret_path":
            return (p := secret_problem(v)) and f"{s['key']}: {p}"
    return None


def problem(key, value):
    """Why `value` is not a valid value of setting `key`, as a sentence; None when it is valid."""
    s = D.BY_KEY.get(key)
    if s is None:
        return f"unknown setting {key!r}"
    if isinstance(value, dict):
        return f"{key}: a value is a scalar or a flat list, never an object"
    t = s["type"]
    if t.startswith("list:"):
        if not isinstance(value, list):
            return f"{key}: {value!r} is not a list"
        return next((p for v in value if (p := _scalar_problem(s, t[5:], v))), None)
    return _scalar_problem(s, t, value)


def parse(key, text):
    """A value of setting `key` from the command line's text: bool true/false, int, a list as a JSON array, the rest as given.
    ValueError when the text is not of the type (validation proper is `problem`)."""
    s = D.BY_KEY.get(key)
    if s is None:
        raise ValueError(f"unknown setting {key!r}")
    t = s["type"]
    if t.startswith("list:"):
        try:
            return json.loads(text)
        except ValueError:
            raise ValueError(f"{key}: a list is written as a JSON array") from None
    if t == "bool":
        if text.lower() in ("true", "on", "yes"):
            return True
        if text.lower() in ("false", "off", "no"):
            return False
        raise ValueError(f"{key}: true or false")
    if t == "int":
        try:
            return int(text)
        except ValueError:
            raise ValueError(f"{key}: {text!r} is not a whole number") from None
    return text


def _check_place(key, scope, name):
    """The setting's definition, or ValueError when the key is unknown or not allowed in the scope."""
    s = D.BY_KEY.get(key)
    if s is None:
        raise ValueError(f"unknown setting {key!r}")
    if scope not in D.allowed_scopes(s):
        raise ValueError(f"{key} is a setting of the {s['scope']} scope, not of the {scope} scope")
    files.path(scope, name)   # the name is usable
    return s


# ---------- the service ----------
def _named(scope, name):
    """The name of a scope's file: for the project scope the registered name (by name or by short, PC-211), else the name as given."""
    return registry.setting_name(name) if scope == "project" and name else name


def _value(key, scope, name, config):
    """The effective value: the scope's file, else the global file for a global setting overridden in a narrower scope, else the default."""
    s = D.BY_KEY[key]
    own = files.read(files.path(scope, name, config))
    if key in own:
        return own[key], "file"
    if scope != s["scope"]:
        top = files.read(files.path(s["scope"], None, config))
        if key in top:
            return top[key], s["scope"]
    return s["default"], "default"


def get(key, scope=None, name=None, *, config=None):
    """The value of a setting in a scope (default: the setting's own scope): the file's value or the default."""
    try:
        scope = scope or (D.BY_KEY[key]["scope"] if key in D.BY_KEY else None)
        name = _named(scope, name)
        _check_place(key, scope, name)
        v, source = _value(key, scope, name, config)
        return _result(True, dict(key=key, scope=scope, name=name, value=v, source=source))
    except ValueError as e:
        return _result(False, error=str(e))


def show(scope, name=None, *, config=None):
    """Every setting a scope may hold, with its value, its default, where the value comes from and its definition's label and group."""
    try:
        name = _named(scope, name)
        f = files.path(scope, name, config)
        rows = []
        for s in D.SETTINGS:
            if scope in D.allowed_scopes(s):
                v, source = _value(s["key"], scope, name, config)
                rows.append(dict(key=s["key"], group=s["group"], type=s["type"], value=v, default=s["default"], source=source,
                                 label=s["label"], restart=s["restart"]))
        return _result(True, dict(scope=scope, name=name, file=str(f), settings=rows))
    except ValueError as e:
        return _result(False, error=str(e))


def viewer_projects_file(agents_dir=None, env=None):
    """PC-190: the `--projects` file of the viewer's installed job (`<agents_dir>/<viewer label>.plist`, default the user's LaunchAgents),
    or None when there is no such job or argument."""
    import plistlib
    from ckp.queue import launchd
    if agents_dir is None:
        from ckp.adapters.launchctl import Launchctl
        agents_dir = Launchctl().agents_dir()
    f = pathlib.Path(agents_dir) / f"{launchd.viewer_label(env or os.environ.get('CP_ENV') or launchd.PRODUCTION)}.plist"
    try:
        job = plistlib.loads(f.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    args = job.get("ProgramArguments") if isinstance(job, dict) else None
    if not isinstance(args, list) or "--projects" not in args[:-1]:
        return None
    return os.path.expanduser(str(args[args.index("--projects") + 1]))


def _default_project(projects_file):
    """The default project of a viewer's projects file (as the viewer reads it, ckp/api/context.projects_from_file), or None."""
    from ckp.api import context
    try:
        with open(projects_file, encoding="utf-8") as fh:
            projects, default = context.projects_from_file(json.load(fh))
    except (OSError, ValueError) as e:
        log.warning("the viewer's projects file %s gives no default project: %s", projects_file, e)
        return None
    return next(p for p in projects if p["name"] == default)


def default_action_log(scope, name, *, projects_file=None, registry_home=None):
    """The action log of today's code (ckp/api/queue.action_log_path; its single location is a later decision): a project's own log for
    the project scope; else the viewer's default project's: in the viewer its registered projects, outside it (PC-190) the default
    project of the `--projects` file of the viewer's job (`projects_file`, default `viewer_projects_file()`), else the first project of
    the registry; None without any."""
    from ckp.api import context, queue   # late: the settings package does not load the viewer's API layer to read a setting
    from ckp.store import registry
    if scope == "project":
        return queue.action_log_path({"name": name})
    if context.PROJECTS:
        return queue.action_log_path(context.proj())
    pf = projects_file or viewer_projects_file()
    if pf and (p := _default_project(pf)):
        return queue.action_log_path(p)
    first = next(iter(registry.load(registry_home)), None)
    return queue.action_log_path(first) if first else None


def _append_log(path, rec):
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def set(key, value, scope=None, name=None, by=None, ref=None, *, config=None, action_log=None, now=None):  # noqa: A001 - the brief's name
    """Validate and write one setting in a scope's file, and log the change with its before and after values. Refused, with nothing
    written: an unknown key, a key of another scope, a wrong type, a value out of bounds, an object, a bad secret path, a change not by
    the owner or the Interactive Agent, an interactive change without the F-number of the owner's instruction, a file that cannot be read.
    `action_log`: the log file (default: `default_action_log`)."""
    try:
        if by not in BY:
            raise ValueError(f"a setting is changed by the owner or by the interactive agent on instruction, not by {by!r}")
        if by == "interactive" and not (isinstance(ref, str) and _REF.match(ref)):
            raise ValueError("an interactive change needs --ref, the F-number of the owner's instruction (for example F-1262)")
        scope = scope or (D.BY_KEY[key]["scope"] if key in D.BY_KEY else None)
        name = _named(scope, name)
        _check_place(key, scope, name)
        if p := problem(key, value):
            raise ValueError(p)
        f = files.path(scope, name, config)
        old_text = io.read_text(f)
        overrides = files.read(f)
        before, _ = _value(key, scope, name, config)
        log_file = action_log or default_action_log(scope, name)
        if not log_file:
            raise ValueError("no action log to record the change in: register a project or pass the log's path")
    except ValueError as e:
        log.warning("settings change refused: %s", e)
        return _result(False, error=str(e))
    try:
        files.write(f, {**overrides, key: value})
    except OSError as e:
        log.error("setting %s not written to %s: %s", key, f, e)
        return _result(False, error=f"{f} could not be written ({e})")
    rec = dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="settings", action="settings.set",
               key=key, scope=scope, name=name, before=before, after=value, by=BY[by], ref=ref if by == "interactive" else None,
               file=str(f), outcome="ok")
    try:
        _append_log(log_file, rec)
    except OSError as e:
        if old_text is None:
            f.unlink(missing_ok=True)
        else:
            io.atomic_write_text(f, old_text, mode=0o600)
        log.error("settings change of %s undone: the action log %s was not written (%s)", key, log_file, e)
        return _result(False, error=f"the action log {log_file} could not be written ({e}); nothing changed")
    log.info("setting %s (%s%s) changed from %r to %r by %s", key, scope, f" {name}" if name else "", before, value, BY[by])
    return _result(True, dict(key=key, scope=scope, name=name, before=before, after=value, file=str(f), action_log=str(log_file)))


def _misnamed(found):
    """The project files not named after a registered name -> ([(file, the registered project whose short names it)], [the files named
    after no registered project])."""
    names = {r.get("name") for r in registry.load()}
    shorts, unknown = [], []
    for scope, name, f in found:
        if scope == "project" and name not in names:
            owner = registry.find(name)
            (shorts.append((f, owner)) if owner else unknown.append(f))
    return shorts, unknown


def check(*, config=None):
    """Read-only: the problems of the settings files as sentences: a file outside the layout, an unreadable file, an unknown key, a key
    in a scope its definition does not allow (so held in two scopes, or in the wrong one), an invalid value (wrong type, out of bounds),
    a secret path that is missing, has the wrong mode or lies in a git working tree, a project file named after a short or after no
    registered project (PC-211: a project's settings are read under its registered name only)."""
    found, stray = files.scan(config)
    problems = [f"{p} is not in the settings layout" for p in stray]
    shorts, unknown = _misnamed(found)
    problems += [f"{f}: named after the short {f.stem} of the project {o['name']}, whose settings are read under its name only; "
                 "`ckp settings check --fix` moves them there and removes this file" for f, o in shorts]
    problems += [f"{f}: named after neither the name nor the short of a registered project" for f in unknown]
    held = {}
    for scope, name, f in found:
        try:
            data = files.read(f)
        except files.Unreadable as e:
            problems.append(str(e))
            continue
        for key, v in data.items():
            s = D.BY_KEY.get(key)
            if s is None:
                problems.append(f"{f}: unknown setting {key!r}")
                continue
            held.setdefault(key, []).append(scope)
            if scope not in D.allowed_scopes(s):
                problems.append(f"{f}: {key} is a setting of the {s['scope']} scope and may not be set in the {scope} scope")
            if p := problem(key, v):
                problems.append(f"{f}: {p}")
    for key, scopes in held.items():
        if len(builtins.set(scopes)) > 1 and not builtins.set(scopes) <= builtins.set(D.allowed_scopes(D.BY_KEY[key])):
            problems.append(f"{key} is held in the scopes {', '.join(sorted(builtins.set(scopes)))}; the definition does not allow it to be overridden")
    log.info("settings check: %d file(s), %d problem(s)", len(found), len(problems))
    return _result(not problems, dict(files=[str(f) for _, _, f in found], problems=problems), None if not problems else f"{len(problems)} problem(s)")


def fix(apply=False, by=None, ref=None, *, config=None, action_log=None, now=None):
    """The fix-up of `check` (PC-211): a project file named after a registered project's short is folded into the file of its registered
    name, the one every reader reads, and removed: the keys the name's file lacks move there; a key both hold keeps the name's value (the
    short's is listed as dropped). A dry run unless `apply`; by the owner or the Interactive Agent on instruction, as `set`; one line per
    folded file in the project's action log (default `default_action_log`) with its before and after. A file named after no registered
    project is left to the owner (`check` reports it)."""
    if by not in BY:
        return _result(False, error=f"a settings file is folded by the owner or by the interactive agent on instruction, not by {by!r}")
    if by == "interactive" and not (isinstance(ref, str) and _REF.match(ref)):
        return _result(False, error="an interactive change needs --ref, the F-number of the owner's instruction (for example F-1262)")
    shorts, _ = _misnamed(files.scan(config)[0])
    folds, problems = [], []
    for f, owner in shorts:
        into = files.path("project", owner["name"], config)
        try:
            old, have = files.read(f), files.read(into)
        except files.Unreadable as e:
            problems.append(f"{e}; {f} is not folded")
            continue
        moved = {k: v for k, v in old.items() if k not in have}
        folds.append(dict(file=str(f), into=str(into), project=owner["name"], moved=moved,
                          dropped={k: v for k, v in old.items() if k in have and have[k] != v},
                          before={f.name: old, into.name: have}, after={into.name: {**have, **moved}}))
    done = []
    for x in folds if apply else ():
        f, into = pathlib.Path(x["file"]), pathlib.Path(x["into"])
        texts = {f: io.read_text(f), into: io.read_text(into)}
        log_file = action_log or default_action_log("project", x["project"])
        try:
            if not log_file:
                raise OSError("no action log to record the change in: pass the log's path")
            if x["moved"]:
                files.write(into, x["after"][into.name])
            f.unlink()
            _append_log(log_file, dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="settings",
                                       action="settings.fix", file=x["file"], into=x["into"], before=x["before"], after=x["after"],
                                       dropped=x["dropped"], by=BY[by], ref=ref if by == "interactive" else None, outcome="ok"))
        except OSError as e:
            for p, text in texts.items():
                (io.atomic_write_text(p, text, mode=0o600) if text is not None else p.unlink(missing_ok=True))
            problems.append(f"{f} not folded into {into} ({e}); nothing changed")
            continue
        done.append(x)
        log.info("settings file %s folded into %s: moved %s, dropped %s", f, into, sorted(x["moved"]), sorted(x["dropped"]))
    return _result(not problems, dict(applied=bool(apply), folds=done if apply else folds, problems=problems), "; ".join(problems) or None)
