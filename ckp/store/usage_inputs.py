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
import datetime as _dt
import json
import pathlib

from ckp.core.usage import _epoch, _json_lines
from ckp.store import layout, registry

FILES = dict(proxy="proxy-usage.jsonl", plog="processing/processing.jsonl", quota="quota-history.jsonl",
             transcript="transcript-usage.jsonl", aggregate="stats-cache-usage.jsonl")
# The job that writes each input (the label of its launchd definition): the test of the renderer fails for an input whose producer is not scheduled.
DISPATCHER, QUOTA, INPUTS = "com.project-cockpit.dispatcher.queue", "com.project-cockpit.quota.queue", "com.project-cockpit.token-inputs"
PRODUCERS = dict(proxy=DISPATCHER, plog=DISPATCHER, quota=QUOTA, transcript=INPUTS, aggregate=INPUTS)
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


def keys_of(name, home=None):
    """The keys a processing-log record may name project `name` by: its name and, when registered, its short (PC-211: the log of the cut-over
    carries the short, `PC`; the lines before it the name). Missing this was why the page stopped at the cut-over (2026-12-03)."""
    r = registry.find(name, home)
    return {name} | ({registry.short_of(r)} if r and registry.short_of(r) else set())


def project_plog(text, name):
    """The queue's processing-log lines of project `name` (a name, or a set of the keys it goes by)."""
    names = {name} if isinstance(name, str) else set(name)
    keep = []
    for line in (text or "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        p = rec.get("project")
        if p in names or (p is None and pathlib.PurePath(str(rec.get("folder") or "")).parent.name in names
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


def combine(name, own, queue, keys=None):
    """Pure: own = {key: text|None} of the project's folder, queue = {key: text|None} of the queue's root (or {} without one)."""
    plog = project_plog(queue.get("plog"), keys or name)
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
    out = combine(name, own, queue, keys_of(name, data_dir))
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


def attribution_gaps(queue_root, data_dir, now, window_h=24):
    """The end-to-end check of the page: what the queue wrote and the page cannot show, as sentences ([] when all is accounted for).
    (1) a processing-log record naming a project that is none of the registered names or shorts; (2) a proxy line of the last `window_h`
    hours inside no task of any registered project. Either means the page lags the proxy, whatever the age of the files (the failure of
    2026-12-03: the files were fresh, the page was not)."""
    q = layout.queue(queue_root or layout.home() / "task-queue")
    plog, proxy = _read(q["plog"]), _read(q["usage"])
    recs = registry.load(data_dir)
    known = set().union(*(keys_of(r["name"], data_dir) for r in recs if r.get("name"))) if recs else set()
    out = []
    unknown = sorted({str(r.get("project")) for r in _json_lines(plog) or []
                      if r.get("task") and r.get("project") and r["project"] not in known})
    if unknown:
        out.append(f"processing log names project(s) not in the registry: {', '.join(unknown)}")
    if proxy is not None and known:
        spans = task_spans(project_plog(plog, known))
        lo = now.timestamp() - window_h * 3600
        orphans = [t for t in (_time(r) for r in _json_lines(proxy) or []) if t is not None and t >= lo
                   and not any(a <= t <= b for a, b, _ in spans)]
        if orphans:
            last = max(orphans)
            out.append(f"{len(orphans)} proxy line(s) of the last {window_h} hours belong to no task of a registered project "
                       f"(newest {_dt.datetime.fromtimestamp(last, _dt.timezone.utc):%Y-%m-%d %H:%M} UTC), so the page does not count them")
    return out


def _newest_time(path, tail=65536):
    """The epoch of the newest `time` among the last `tail` bytes of the processing log (it gets a heartbeat line every few minutes), or None."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    ts = [t for rec in _json_lines(text) or [] for t in [_epoch(rec.get("time"))] if t is not None]
    return max(ts, default=None)


def account(names, data_dir=None, queue_root=None, snapshot=None):
    """The inputs of the whole account, whichever project: the queue's proxy lines and quota readings united with every project's own files,
    the transcript and statistics-cache files of each project in `names` (lists), the status line's snapshot text and the times of the last runs
    of the producers: `quota_ran_at` (the collector touches its history on every run), `transcripts_ran_at` (the newest write of a transcript file)."""
    q = layout.queue(queue_root or layout.home() / "task-queue")
    ds = [layout.project_dir(n, data_dir) for n in names]
    out = dict(proxy=_merge(_read(q["usage"]), *[_read(d / FILES["proxy"]) for d in ds]),
               quota=_merge(_read(q["quota"]), *[_read(d / FILES["quota"]) for d in ds]),
               transcripts=[t for t in (_read(d / FILES["transcript"]) for d in ds) if t is not None],
               aggregates=[t for t in (_read(d / FILES["aggregate"]) for d in ds) if t is not None],
               snapshot=_read(pathlib.Path(snapshot).expanduser()) if snapshot else None)

    def mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return None
    ran = [mtime(q["quota"])]
    out["quota_ran_at"] = max((t for t in ran if t is not None), default=None)
    out["workers_checked_at"] = _newest_time(q["plog"]) or mtime(q["usage"])   # the Dispatcher's heartbeat line: the proxy file is current as of it
    out["transcripts_ran_at"] = max((t for t in (mtime(d / FILES["transcript"]) for d in ds) if t is not None), default=None)
    return out
