"""`ckp usage ingest` (PC-183, ADR 0025): the Workers' runs and the quota readings distilled from the raw logs, which rotate, into the
durable `job` and `quota_reading` tables. A dry run (the plan) unless `apply`; the writes go through the gate: the
readings as the Dispatcher, the jobs as the interactive actor.

- The model and the effort of a job are those the Dispatcher's start and end entries carry (`model`, `effort_level`; the launch's
  value first; PC-203). A run whose entries carry neither predates them: it is written as an import of an old run (`imported=True`,
  both null, PC-191); a run that carries only one is written the same way, with the one it carries. The plan counts each kind.

- A run is a `launched` entry of the processing log up to the task's next end entry; its attempt is the order of the task's launches in
  the logs given, oldest first (as the proxy numbers its `job` key, PC-170). The end maps onto the job's outcome (END below); an end that
  fits none, a run launched again before an end, a run still open and a launch without its slot are listed and not written.
- A usage line with a `job` key counts for that job; a line without one counts for the run of its slot whose window holds its time.
  `requests` counts the answered lines (a refused line has no tokens). A model name not yet in the table `model` is registered by
  the gate as the job is written (PC-195); the plan lists it.
- A run with no usage line is written with zero counts only when the usage logs cover its window; otherwise it is listed as not covered.
- Readings: `statusline` from the quota history, one per window of a line; `proxy` from the rate-limit headers of the usage lines, a row
  only when a window's percent (`round(100 * utilization)`, the persistence contract's units note) or reset changes.
- Keys: a job by its job_id, a reading by (source, window, time); a second run adds nothing. A task missing from the database is an orphan.
- Ids (PC-209): the logs written before the cut-over name a task by its project's name, the legacy folder (`project-cockpit-50`); a run
  id `<name>-<n>/<attempt>` and a usage line's `job` key become `<short>-<n>/<attempt>` by the project registry ({name: short});
  the database's own form passes unchanged. The attempt stays the log's (the Dispatcher counts the launches of the id it logs). An
  orphan of a prefix the registry does not know (neither a name nor a short) is counted under that prefix; two runs that become the
  same id (a task that ran under both) are listed, the later one not written.
"""
import bisect
import collections
import datetime as dt
import json
import logging
import re

from ckp.core import workflow as W
from ckp.store import registry

log = logging.getLogger("ckp.usage_ingest")

ACTOR = None   # the Dispatcher, for the quota readings
JOB_ACTOR = "interactive"   # the writer of the jobs; a run without both levels is an import of an old run (PC-191): imported=True
LEVELS = ("model", "effort_level")   # what the Dispatcher's start and end entries carry of a run (PC-203)
KILLED = ("no start", "no activity")   # the reasons of a run the Dispatcher killed (core.manage), with "over N minutes"
TOKENS = (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
          ("cache_creation_input_tokens", "cache_creation_tokens"), ("cache_read_input_tokens", "cache_read_tokens"))
HEADER = {"five_hour": "5h", "seven_day": "7d"}   # anthropic-ratelimit-unified-<5h|7d>-<utilization|reset>


def outcome(state, reason):
    """The job outcome of a processing-log end entry, or None when it fits none."""
    if state in ("unmerged", "refused"):
        return state
    if state != "failed":
        return None
    if reason == "the Worker gave up":
        return "gave_up"
    if reason == "refused repeatedly":
        return "refused"
    if reason in KILLED or re.fullmatch(r"over \d+ minutes", reason or ""):
        return "killed"
    return "failed"


def _time(s):
    """An aware datetime of an ISO time (a trailing Z is UTC, no zone is local time, as the older log lines were written), or None."""
    try:
        t = dt.datetime.fromisoformat(re.sub(r"Z$", "+00:00", s))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.astimezone()


def _stamp(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lines(texts, key):
    """The records of several JSON-lines texts (None: a missing file) with a readable time under `key`, oldest first, and the
    date range of each text."""
    out, ranges = [], {}
    for name, text in texts:
        times = []
        for line in (text or "").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            t = _time(rec.get(key)) if isinstance(rec, dict) else None
            if t is not None:
                out.append((t, rec))
                times.append(t)
        ranges[name] = ({"first": _stamp(min(times)), "last": _stamp(max(times)), "lines": len(times)} if times
                        else {"first": None, "last": None, "lines": 0, **({"missing": True} if text is None else {})})
    out.sort(key=lambda p: p[0])
    return out, ranges


def registered():
    """{name: short} of the project registry (`ckp project list`); a record without both is left out."""
    return {r["name"]: r["short"] for r in registry.load() if isinstance(r.get("name"), str) and isinstance(r.get("short"), str)
            and r["short"]}


def _split(task):
    """(prefix, number) of a task id `<prefix>-<n>`, or (the id, None)."""
    m = re.fullmatch(r"(.+)-(\d+)", task)
    return (m[1], m[2]) if m else (task, None)


def task_id(task, names):
    """The database's id of a log's task id: `<name>-<n>` of a registered project becomes `<short>-<n>`; any other passes unchanged."""
    prefix, n = _split(task)
    return f"{names[prefix]}-{n}" if n and prefix in names and prefix not in names.values() else task


def job_id(job, names):
    """A run id or a usage line's `job` key `<task>/<attempt>` with its task mapped as by task_id."""
    task, sep, attempt = job.rpartition("/")
    return f"{task_id(task, names)}/{attempt}" if sep else job


def runs(plog, names=None):
    """The runs of the processing log's records [(time, rec)]: (ended runs, listed runs); a listed run carries `why`. With `names`
    ({name: short}) a run's task and job ids are the database's (task_id)."""
    open_, count, ended, listed, ids = {}, collections.Counter(), [], [], set()
    for t, rec in plog:
        task, state = rec.get("task"), rec.get("state")
        if not isinstance(task, str) or task == "-" or not isinstance(state, str) or state == "wip":
            continue
        if state == "launched":
            if task in open_:
                listed.append(dict(open_.pop(task), why="launched again before an end"))
            count[task] += 1
            tid = task_id(task, names or {})
            open_[task] = {"task_id": tid, "log_id": task, "attempt": count[task], "job_id": f"{tid}/{count[task]}",
                           "worker": rec.get("worker"), "start": t, **{k: _level(rec.get(k)) for k in LEVELS}}
            continue
        run = open_.pop(task, None)
        if run is None:
            continue   # an end whose launch is not in the logs given (rotated away), or a note about no run
        run.update(end=t, event=state, reason=rec.get("reason"), outcome=outcome(state, rec.get("reason")),
                   **{k: run[k] or _level(rec.get(k)) for k in LEVELS})
        if run["outcome"] is None:
            listed.append(dict(run, why=f"unknown end {state!r}"))
        elif not isinstance(run["worker"], str) or not run["worker"]:
            listed.append(dict(run, why="no Worker slot in the launch entry"))
        elif run["job_id"] in ids:
            listed.append(dict(run, why="the same job id as an earlier run (the task ran under two ids)"))
        else:
            ids.add(run["job_id"])
            ended.append(run)
    listed += [dict(r, why="still open (no end yet)") for r in open_.values()]
    return ended, listed


def _level(v):
    """A model or an effort as a log entry carries it, or None."""
    return v.strip() if isinstance(v, str) and v.strip() else None


def _imported(job):
    """A run that lacks its model or its effort is written as an import of an old run: only then does the gate allow a null."""
    return job["model"] is None or job["effort_level"] is None


def _sums(lines):
    c = {"requests": sum(1 for r in lines if not r.get("refused"))}
    for src, dst in TOKENS:
        c[dst] = sum(v for r in lines if isinstance(v := r.get(src), int) and not isinstance(v, bool) and v > 0)
    return c


def attribute(ended, usage, names=None):
    """{job_id: [usage records]}: by the line's `job` key (mapped as job_id), else by its slot and the run's window."""
    by_job, slots = collections.defaultdict(list), collections.defaultdict(list)
    for t, rec in usage:
        if isinstance(rec.get("job"), str) and rec["job"]:
            by_job[job_id(rec["job"], names or {})].append(rec)
        else:
            slots[rec.get("worker")].append((t, rec))
    out = {}
    for run in ended:
        lines = slots.get(run["worker"], [])
        times = [t for t, _ in lines]
        lo, hi = bisect.bisect_left(times, run["start"]), bisect.bisect_right(times, run["end"])
        out[run["job_id"]] = by_job.get(run["job_id"], []) + [rec for _, rec in lines[lo:hi]]
    return out


def statusline_readings(quota):
    out = []
    for t, rec in quota:
        for w in W.QUOTA_WINDOWS:
            b = rec.get(w)
            p, r = (b.get("used_percentage"), b.get("resets_at")) if isinstance(b, dict) else (None, None)
            if _number(p) and _number(r):
                out.append({"source": "statusline", "window": w, "at": _stamp(t), "percent": _percent(p), "resets_at": int(r)})
    return out


def proxy_readings(usage, last=None):
    """A reading per window whenever its (percent, reset) differs from the one before; `last`: {window: (percent, reset)} to start from."""
    prev, out = dict(last or {}), []
    for t, rec in usage:
        h = {str(k).lower(): v for k, v in (rec.get("ratelimit") or {}).items()} if isinstance(rec.get("ratelimit"), dict) else {}
        for w, tag in HEADER.items():
            try:
                u = float(h[f"anthropic-ratelimit-unified-{tag}-utilization"])
                r = int(float(h[f"anthropic-ratelimit-unified-{tag}-reset"]))
            except (KeyError, TypeError, ValueError):
                continue
            now = (_percent(100 * u), r)
            if prev.get(w) != now:
                prev[w] = now
                out.append({"source": "proxy", "window": w, "at": _stamp(t), "percent": now[0], "resets_at": r})
    return out


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _percent(v):
    return min(100, max(0, round(v)))


def _check(r, what):
    if not r["ok"]:
        raise RuntimeError(f"{what}: {r['error']}")
    return r["data"]


def ingest(conn, plog_texts, usage_texts, quota_texts, apply=False, names=None):
    """The plan (and with `apply` the writes) for the given logs, each a list of (name, text or None); `names`: {name: short} of the
    projects (default: the registry's). -> Result {ok, error, data}."""
    try:
        names = registered() if names is None else names
        return {"ok": True, "error": None, "data": _ingest(conn, plog_texts, usage_texts, quota_texts, apply, names)}
    except RuntimeError as e:
        log.error("usage ingest stopped: %s", e)
        return {"ok": False, "error": str(e), "data": None}


def _ingest(conn, plog_texts, usage_texts, quota_texts, apply, names):
    plog, r_plog = _lines(plog_texts, "time")
    usage, r_usage = _lines(usage_texts, "ts")
    quota, r_quota = _lines(quota_texts, "ts")
    ended, listed = runs(plog, names)
    lines = attribute(ended, usage, names)
    first, last = (usage[0][0], usage[-1][0]) if usage else (None, None)

    have, orphans, add, present, no_usage, uncovered = {}, [], [], [], [], []
    unknown = collections.Counter()   # the orphans of a prefix the registry does not know, by prefix
    for run in ended:
        tid = run["task_id"]
        if tid not in have:
            r = W.jobs(conn, tid)
            have[tid] = {j["job_id"] for j in r["data"]} if r["ok"] else None
        if have[tid] is None:
            orphans.append(run["job_id"])
            prefix = _split(tid)[0]
            if prefix not in names and prefix not in names.values():
                unknown[prefix] += 1
            continue
        if run["job_id"] in have[tid]:
            present.append(run["job_id"])
            continue
        mine = lines[run["job_id"]]
        if not mine:
            if first is None or run["start"] < first or run["end"] > last:
                uncovered.append(run["job_id"])
                continue
            no_usage.append(run["job_id"])
        add.append(dict(run, **_sums(mine)))

    stored = _check(W.quota_readings(conn), "quota readings")
    keys = {(q["source"], q["window"], q["at"]) for q in stored}
    start = {}
    for q in stored:   # the last proxy reading before the usage logs begin: a rotated log's first line is no change by itself
        if q["source"] == "proxy" and first is not None and q["at"] < _stamp(first):
            start[q["window"]] = (q["percent"], q["resets_at"])
    readings, seen = [], 0
    for q in statusline_readings(quota) + proxy_readings(usage, start):
        k = (q["source"], q["window"], q["at"])
        if k in keys:
            seen += 1
            continue
        keys.add(k)
        readings.append(q)

    plan = {
        "applied": bool(apply),
        "runs_found": len(ended) + len(listed),
        "runs_mapped": sum(r["task_id"] != r["log_id"] for r in ended + listed),
        "jobs_to_add": [{"job_id": j["job_id"], "worker": j["worker"], "outcome": j["outcome"], "model": j["model"],
                         "effort_level": j["effort_level"], "imported": _imported(j), **{k: j[k] for k in W.COUNTS}} for j in add],
        "jobs_with_levels": sum(not _imported(j) for j in add),
        "jobs_without_levels": sum(j["model"] is None and j["effort_level"] is None for j in add),
        "jobs_with_one_level": sum(_imported(j) and (j["model"] or j["effort_level"]) is not None for j in add),
        "jobs_present": present,
        "models_to_register": sorted({j["model"] for j in add if j["model"]} - {m["name"] for m in _check(W.models(conn), "models")}),
        "orphans": orphans,
        "orphan_prefixes": dict(unknown),
        "runs_without_usage": no_usage,
        "runs_not_covered_by_usage": uncovered,
        "runs_not_written": [{"job_id": r["job_id"], "why": r["why"], **({"event": r["event"]} if "event" in r else {}),
                              **({"reason": r["reason"]} if r.get("reason") else {})} for r in listed],
        "readings_to_add": dict(collections.Counter(q["source"] for q in readings)),
        "readings_present": seen,
        "ranges": {"processing": r_plog, "usage": r_usage, "quota": r_quota},
    }
    if apply:
        for j in add:
            _check(W.record_job(conn, j["task_id"], j["worker"], j["start"], j["end"], j["outcome"],
                                *(j[k] for k in W.COUNTS), actor=JOB_ACTOR, model=j["model"], effort_level=j["effort_level"],
                                detail=j.get("reason") or "", attempt=j["attempt"], imported=_imported(j)), f"job {j['job_id']}")
        for q in readings:
            _check(W.record_quota(conn, ACTOR, q["at"], q["source"], q["window"], q["percent"], q["resets_at"]),
                   f"{q['source']} reading {q['window']} at {q['at']}")
        log.info("usage ingest: %d job(s) and %d reading(s) written", len(add), len(readings))
    return plan
