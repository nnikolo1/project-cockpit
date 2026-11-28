"""The token-usage inputs of one project, read from wherever they are written now (PC-156).

Before the one queue every input lay in the project's data folder `<data dir>/<name>/`. The one queue writes the Workers' proxy usage,
the quota readings, the processing log and the task folders under its shared root (`layout.queue`); the transcript and statistics-cache
files stay per project. `load` returns the texts the Token Usage tab, the reconciliation and the gap check read, each the union of both
places: the project's own file (its history) and the queue's lines that belong to the project:
  plog   the queue's records with `project` == name (a record without one: its folder lies in `area/<name>/`)
  proxy  the queue's proxy lines that fall in a span of one of those tasks (launch to last record, open while the task is still
         running) and come from the task's Worker (any Worker when the launch named none)
  quota  all the queue's readings: the vendor quota is the account's, the same for every project
Lines are sorted by time, a line found in both places counted once. `inputs_age_h` gives the hours since each input was last written, whichever
project or file: the input of the generalized staleness check of the policy (ckp.core.health.input_staleness).
"""
import json
import pathlib

from ckp.core.usage import _epoch, _json_lines
from ckp.store import layout

FILES = dict(proxy="proxy-usage.jsonl", plog="processing/processing.jsonl", quota="quota-history.jsonl",
             transcript="transcript-usage.jsonl", aggregate="stats-cache-usage.jsonl")
OPEN_STATES = ("launched", "wip")         # a task whose last record is one of these is still running


def _read(path):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _time(rec):
    return _epoch(rec.get("ts") or rec.get("time"))


def _merge(*parts):
    """JSON-lines texts (None: missing) -> one text, lines sorted by time and counted once; None when every part is missing."""
    if all(p is None for p in parts):
        return None
    seen, out = set(), []
    for p in parts:
        for line in (p or "").splitlines():
            if line.strip() and line not in seen:
                seen.add(line)
                out.append(line)
    keyed = []
    for i, line in enumerate(out):
        try:
            rec = json.loads(line)
        except ValueError:
            rec = None
        t = _time(rec) if isinstance(rec, dict) else None
        keyed.append((t if t is not None else float("-inf"), i, line))
    return "".join(line + "\n" for _, _, line in sorted(keyed))


def project_plog(text, name):
    """The queue's processing-log lines of project `name`."""
    keep = []
    for line in (text or "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        p = rec.get("project")
        if p == name or (p is None and pathlib.PurePath(str(rec.get("folder") or "")).parent.name == name
                         and pathlib.PurePath(str(rec.get("folder"))).parent.parent.name == "area"):
            keep.append(line)
    return None if text is None else "".join(x + "\n" for x in keep)


def task_spans(plog_text):
    """[(start, end, worker|None)] of the launched tasks of a processing-log text; end is infinite while the task still runs."""
    spans = {}
    for rec in _json_lines(plog_text) or []:
        t, task = _time(rec), rec.get("task")
        if t is None or not task or task == "-":
            continue
        s = spans.setdefault(task, dict(start=None, end=t, last=(t, None), worker=None))
        if rec.get("state") == "launched":
            s["start"], s["worker"] = t, rec.get("worker") or None
        s["end"] = max(s["end"], t)
        if t >= s["last"][0]:
            s["last"] = (t, rec.get("state"))
    return [(s["start"], float("inf") if s["last"][1] in OPEN_STATES else s["end"], s["worker"]) for s in spans.values() if s["start"] is not None]


def project_usage(usage_text, spans):
    """The proxy lines inside one of the spans, from the span's Worker."""
    if usage_text is None:
        return None
    keep = []
    for line in usage_text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        t = _time(rec) if isinstance(rec, dict) else None
        if t is not None and any(a <= t <= b and (w is None or rec.get("worker") == w) for a, b, w in spans):
            keep.append(line)
    return "".join(x + "\n" for x in keep)


def combine(name, own, queue):
    """Pure: own = {key: text|None} of the project's folder, queue = {key: text|None} of the queue's root (or {} without one)."""
    plog = project_plog(queue.get("plog"), name)
    out = dict(own)
    out["plog"] = _merge(own.get("plog"), plog)
    out["proxy"] = _merge(own.get("proxy"), project_usage(queue.get("proxy"), task_spans(plog)))
    out["quota"] = _merge(own.get("quota"), queue.get("quota"))
    return out


def paths(name, data_dir=None, queue_root=None):
    """{key: [paths]} where each input of project `name` is written: its own folder, and for the queue's inputs also the queue root."""
    d = layout.project_dir(name, data_dir)
    q = layout.queue(queue_root or layout.home() / "task-queue")
    qf = dict(proxy=q["usage"], plog=q["plog"], quota=q["quota"])
    return {k: [d / f] + ([qf[k]] if k in qf else []) for k, f in FILES.items()}


def load(name, data_dir=None, queue_root=None):
    """The texts of the project's inputs (None when missing everywhere) plus `areas`: the folders that hold its task folders."""
    d = layout.project_dir(name, data_dir)
    q = layout.queue(queue_root or layout.home() / "task-queue", name)
    own = {k: _read(d / f) for k, f in FILES.items()}
    queue = dict(proxy=_read(q["usage"]), plog=_read(q["plog"]), quota=_read(q["quota"]))
    out = combine(name, own, queue)
    out["areas"] = [d / "area", q["area"]]
    return out


def goodbye_tokens(areas, folder):
    """The `tokens` of a task's good-bye note, looked up by the folder's name in each area in turn, or None."""
    for a in areas:
        try:
            t = json.loads(_read(pathlib.Path(a) / pathlib.PurePath(folder).name / "outbox" / "goodbye.json")).get("tokens")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(t, int) and not isinstance(t, bool):
            return t
    return None


def inputs_age_h(mtimes, now):
    """Pure: {key: [epoch of the last write of each place, None when missing]} -> {key: hours since the newest write, None when nowhere}."""
    out = {}
    for k, ts in mtimes.items():
        have = [t for t in ts if t is not None]
        out[k] = round((now - max(have)) / 3600, 1) if have else None
    return out


def mtimes(name, data_dir=None, queue_root=None):
    """{key: [mtime or None per place]} of the project's inputs."""
    def m(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return None
    return {k: [m(p) for p in ps] for k, ps in paths(name, data_dir, queue_root).items()}
