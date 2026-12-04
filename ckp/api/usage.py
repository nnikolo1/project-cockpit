"""API group `usage`: the Token Usage report from the project's proxy, processing and transcript files."""
import logging
import datetime as dt
import importlib.util
import json
import pathlib
import sys
import threading
import time

from ckp.core import health, usage as core_usage, usage_account
from ckp.queue import quota as quota_collect
from ckp.api import cache as api_cache, context as api_context

from ckp.api.result import ok
from ckp.store import usage_inputs
log = logging.getLogger("cockpit")


# The Token Usage tab's files, under DATA_DIR/<project name>/ (the folder the Settings page uses)
USAGE_FILE, PLOG_FILE, AREA_DIR, QUOTA_FILE = "proxy-usage.jsonl", "processing/processing.jsonl", "area", "quota-history.jsonl"


TRANSCRIPT_FILE, AGGREGATE_FILE = "transcript-usage.jsonl", "stats-cache-usage.jsonl"


SNAPSHOT_REFRESH_FILE = "code-snapshot-refresh.json"  # the last result of tools/code_snapshot_refresh.py (card-metadata contract)


def _inputs(p, data_dir=None):
    """The project's token-usage inputs from where they are written now: its data folder and the queue's root (ckp.store.usage_inputs)."""
    return usage_inputs.load(p.get("name") or p["repo"].split("/")[-1], data_dir or api_context.DATA_DIR, api_context.QUEUE_ROOT)


def _usage_one(p, data_dir=None, src=None):
    src = src or _inputs(p, data_dir)
    return core_usage.usage_report(src["proxy"], src["plog"], lambda folder: usage_inputs.goodbye_tokens(src["areas"], folder), src["quota"])


def _reports(p):
    """The project's daily session reports as {day: link} (core_usage.report_links): the file names of its `session_reports` folder in its
    local clone (`git`); {} without the setting, the clone or the folder. The reports' text is never read."""
    if not p.get("session_reports") or not p.get("git"):
        return {}
    try:
        names = [f.name for f in (pathlib.Path(p["git"]) / p["session_reports"]).iterdir() if f.is_file()]
    except OSError:
        return {}
    return core_usage.report_links(names, p["repo"], p["session_reports"])


WINDOW_DAYS = 7
REFRESH_AFTER_S =180     # the transcripts older than this are collected again on a read (owner, 2026-12-04, F-1576); the job stays the backstop
REFRESH_WAIT_S = 2.0      # a read waits this long for the collection and serves what it has when it takes longer
_refresh = dict(lock=threading.Lock(), thread=None)


def refresh_transcripts(projects, data_dir, now=None, run=None):
    """Refresh on read: when the transcript files are older than REFRESH_AFTER_S, run the existing collector (tools/token_inputs_refresh.py) in a
    background thread, one at a time (a read that finds one running starts none), and wait up to REFRESH_WAIT_S for it. -> True when this call
    started a collection. `run(projects, data_dir)` replaces the collector in tests."""
    now = now if now is not None else time.time()
    names = [q.get("name") or q["repo"].split("/")[-1] for q in projects]
    ts = [t for t in (usage_inputs.mtimes(n, data_dir, api_context.QUEUE_ROOT)["transcript"][0] for n in names) if t is not None]
    if ts and now - max(ts) <= REFRESH_AFTER_S:
        return False
    if not _refresh["lock"].acquire(blocking=False):
        return False
    t = None
    try:
        def work():
            try:
                log.info("transcript collection started by a read of the Token Usage tab")
                (run or (lambda ps, d: _tool("token_inputs_refresh").refresh(ps, d)))(projects, data_dir)
                for q in projects:   # the next read draws the fresh files
                    api_cache.drop_cache(api_context.pk(q, "usage"))
            except Exception:  # the page must never depend on it
                log.exception("transcript collection failed")
            finally:
                _refresh["lock"].release()
        t = _refresh["thread"] = threading.Thread(target=work, daemon=True)
        t.start()
    except BaseException:
        if t is None:
            _refresh["lock"].release()
        raise
    t.join(REFRESH_WAIT_S)
    return True


def usage_served(p):
    refresh_transcripts(list((api_context.PROJECTS or {p.get("name", ""): p}).values()), api_context.DATA_DIR)
    return api_cache.cached(api_context.pk(p, "usage"), lambda: get_usage(p), 15, swr=True)


def get_usage(p, data_dir=None, projects=None, today=None):
    """The selected project's report plus `estimates` (the quota per vendor window, measured or estimated) and `monthly`: every project the Cockpit serves per month (L.monthly_by_project), from each one's
    proxy file and processing log and from the transcript and statistics-cache files of all their data folders."""
    src = _inputs(p, data_dir)
    rep = _usage_one(p, data_dir, src)
    d = (data_dir or api_context.DATA_DIR) / (p.get("name") or p["repo"].split("/")[-1])
    ps = list((projects or api_context.PROJECTS or {p.get("name", ""): p}).values())
    srcs = [_inputs(q, data_dir) for q in ps]
    now = (dt.datetime.combine(today, dt.time.max, dt.timezone.utc) if today else dt.datetime.now(dt.timezone.utc)).timestamp()
    acc = usage_inputs.account([q.get("name") or q["repo"].split("/")[-1] for q in ps], data_dir or api_context.DATA_DIR, api_context.QUEUE_ROOT,
                               quota_collect.DEFAULT_SNAPSHOT)
    cov = {} if today else dict(ia=acc["transcripts_ran_at"] if acc["transcripts"] else now, workers=acc["workers_checked_at"])   # up to when each source was collected
    view = usage_account.build(acc["proxy"], acc["quota"], acc["transcripts"], acc["aggregates"], now, coverage=cov)
    all_t, all_a = usage_inputs._merge(*acc["transcripts"]), usage_inputs._merge(*acc["aggregates"])
    if acc["proxy"] is not None or acc["quota"] is not None or acc["transcripts"]:   # nothing anywhere: "no data", not empty tables
        rep.update(windows=view["windows"], days=view["days"], quota=view["quota"])   # the account's rows, not one project's (owner, 2026-12-03, F-1576)
    rep["account"] = dict(now=view["now"], calibration=view["calibration"], slices=view["slices"], coverage=view["coverage"],
                          collector=usage_account.collector_status(acc["snapshot"], acc["quota_ran_at"], now))
    rep["sessions"] = core_usage.transcript_report(all_t, rep["quota"], all_a)
    rep["heatmap"] = core_usage.heat_days(view["proxy_days"], rep["sessions"])
    rep["reports"] = _reports(p)  # the days of the selected project's session reports, for the heatmap's hover text (PC-79)
    try:  # the plan start and the weak threshold live with the card settings (Settings > Module cards > Quota estimates)
        qs = json.loads(api_context._read_text(d / "cockpit-settings.json") or "{}")
    except ValueError:
        qs = {}
    rep["estimates"] = core_usage.quota_estimates(acc["quota"], acc["proxy"], all_t, qs if isinstance(qs, dict) else {})
    cut = now - WINDOW_DAYS * 86400   # the 5-hour windows listed are those of the last 7 days (owner, 2026-12-04, F-1624)
    rep["windows"] = [w for w in rep.get("windows") or [] if core_usage._epoch(w["key"].replace(" ", "T") + ":00Z") >= cut]
    if (rep["estimates"] or {}).get("five_hour"):
        f = rep["estimates"]["five_hour"]
        f["rows"] = [r for r in f["rows"] if core_usage._epoch(r["start"]) >= cut]
    rep["monthly"] = core_usage.monthly_by_project(
        [dict(name=q.get("name") or q["repo"].split("/")[-1], dir=pathlib.Path(q["git"]).name if q.get("git") else q.get("name") or q["repo"].split("/")[-1],
              sources=q.get("transcript_sources"), start=q.get("start_month"), usage=s["proxy"], plog=s["plog"], reports=_reports(q))
         for q, s in zip(ps, srcs)],
        [s["transcript"] for s in srcs], [s["aggregate"] for s in srcs],
        today or dt.datetime.now(dt.timezone.utc).date())
    rep["stale"] = _stale(p, src, view, acc, now, data_dir, today)
    rep["reconcile"] = _reconcile_card(d, p.get("stats_cache"), api_context.QUEUE_ROOT)
    return rep


def _stale(p, src, view, acc, now, data_dir=None, today=None):
    """What the page cannot vouch for, as sentences the page shows at its top (owner, F-1576: current at all times, or plainly stale and since when):
    the page's newest row against the newest quota reading, Worker request and interactive message; the collector's and the transcript job's own
    runs; an input older than 24 hours (ckp.core.health); what the queue wrote that no registered project counts. [] when the page is current.
    `today` (tests) fixes the clock and skips the run times and file ages."""
    name = p.get("name") or p["repo"].split("/")[-1]
    home = data_dir or api_context.DATA_DIR
    nowdt = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    try:
        out = usage_account.lag_gaps(view, acc["quota"], acc["proxy"], acc["transcripts"])
        if not today:
            out += usage_account.collector_status(acc["snapshot"], acc["quota_ran_at"], now)["stale"] if acc["quota"] is not None else []
            out += usage_account.transcript_gap(None, acc["transcripts_ran_at"], now) if acc["transcripts"] else []
            ages = usage_inputs.inputs_age_h(usage_inputs.mtimes(name, home, api_context.QUEUE_ROOT), now)
            out += [g["what"] + ("" if g["age_h"] is None else f" ({g['age_h']:g} h)")
                    for g in health.input_staleness(name, dict(src, ages=ages), nowdt, 24)]
        return out + usage_inputs.attribution_gaps(api_context.QUEUE_ROOT, home, nowdt)
    except Exception:  # the warning must never take the page down
        log.exception("staleness check failed")
        return []


def _reconcile_card(d, cache=None, queue_root=None):
    """The card "How these numbers fit": tools/token_reconcile.py on the same inputs (local day: the server's zone); None if it fails."""
    try:
        R = _tool("token_reconcile")
        return R.card(R.reconcile(R.load(d, cache, queue_root)))
    except Exception:  # a defect of the analysis must not take the Token Usage page down
        log.exception("token reconciliation failed")
        return None


def _tool(name):
    """A module of tools/ (not a package), loaded once."""
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, api_context.ROOT / "tools" / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


# ---------- API entry points (Result) ----------
def usage(ctx):
    """GET /api/usage: the Token Usage report."""
    return ok(usage_served(ctx.p))
