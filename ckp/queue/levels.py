"""The model and the effort of a Worker's run (PC-208): what the Dispatcher passes at the start and what it records at the end.

At the start: the effective effort is the task's request, else the setting `effort_<type>` (global, overridden per project), and must be
a row of the lookup `effort_level`; the effective model is the task's request, else the setting `model_<type>`, else none (the Worker
starts without --model: the tool's own default). At the end: the model that ran is the one most of the run's usage lines name (the
proxy saw it in the responses), else the requested one, else none (a run that made no request); the effort is the one passed."""
import collections
import json
import logging
import os
import sqlite3

from ckp.core import usage_ingest
from ckp.settings import definition as D, service

log = logging.getLogger("dispatcher.levels")


class Rejected(ValueError):
    """The effective effort is not a row of the lookup effort_level: the run fails before it starts."""


def efforts(db=None):
    """The rows of the lookup effort_level: from the workflow database when it exists, else the migration's seed rows."""
    if db and os.path.isfile(db):
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return tuple(r[0] for r in conn.execute("SELECT name FROM effort_level ORDER BY rowid"))
        finally:
            conn.close()
    return D.EFFORTS


def _setting(key, project, config):
    got = service.get(key, "project", project, config=config) if project else service.get(key, config=config)
    if not got["ok"]:
        raise Rejected(f"the setting {key} cannot be read: {got['error']}")
    return got["data"]["value"]


def resolve(task, config=None, allowed=D.EFFORTS):
    """-> (model or None, effort) for a task (its `type`, `project`, requested `model` and `effort_level`). A type no Worker setting
    names (none, or a type the Dispatcher never starts) takes the definition's defaults. Raises Rejected for an effort not in `allowed`."""
    ttype, project = getattr(task, "type", None), getattr(task, "project", None)
    known = ttype in D.WORKER_TYPES
    model = getattr(task, "model", None) or (_setting(f"model_{ttype}", project, config) if known else None) or None
    effort = getattr(task, "effort_level", None) or (_setting(f"effort_{ttype}", project, config) if known
                                                     else D.BY_KEY["effort_feature"]["default"])
    if effort not in allowed:
        raise Rejected(f"effort {effort!r} is not a row of the lookup effort_level ({', '.join(allowed)})")
    return model, effort


def run_usage(path, job):
    """The proxy's usage lines of one run (its `job` key, PC-170) summed as the job table counts them: requests, the four token
    counts and `model`, the model most of the lines name (None when no line names one). No file (or a missing one) gives zero counts."""
    lines = []
    try:
        with open(path or os.devnull, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("job") == job:
                    lines.append(rec)
    except OSError:
        pass
    used = usage_ingest._sums(lines)
    models = collections.Counter(r["model"] for r in lines if isinstance(r.get("model"), str) and r["model"])
    used["model"] = models.most_common(1)[0][0] if models else None   # the model most of the run's lines name (the ingest takes it from the log)
    return used


def described(model, effort):
    """The levels as the page and the log rows show them: `model: <name>` (`model: tool default` when none) and `effort: <level>`."""
    return f"model: {model or 'tool default'} · effort: {effort or '?'}"
