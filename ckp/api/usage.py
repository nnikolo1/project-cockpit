"""API group `usage`: the Token Usage report from the project's proxy, processing and transcript files."""
import logging
import datetime as dt
import importlib.util
import json
import pathlib
import sys

from ckp.core import health, usage as core_usage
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


def usage_served(p):
    return api_cache.cached(api_context.pk(p, "usage"), lambda: get_usage(p), 15, swr=True)


def get_usage(p, data_dir=None, projects=None, today=None):
    """The selected project's report plus `estimates` (the quota per vendor window, measured or estimated) and `monthly`: every project the Cockpit serves per month (L.monthly_by_project), from each one's
    proxy file and processing log and from the transcript and statistics-cache files of all their data folders."""
    src = _inputs(p, data_dir)
    rep = _usage_one(p, data_dir, src)
    d = (data_dir or api_context.DATA_DIR) / (p.get("name") or p["repo"].split("/")[-1])
    rep["sessions"] = core_usage.transcript_report(src["transcript"], rep["quota"], src["aggregate"])
    rep["heatmap"] = core_usage.heat_days(rep.get("days"), rep["sessions"])
    rep["reports"] = _reports(p)  # the days of the selected project's session reports, for the heatmap's hover text (PC-79)
    try:  # the plan start and the weak threshold live with the card settings (Settings > Module cards > Quota estimates)
        qs = json.loads(api_context._read_text(d / "cockpit-settings.json") or "{}")
    except ValueError:
        qs = {}
    rep["estimates"] = core_usage.quota_estimates(src["quota"], src["proxy"], src["transcript"], qs if isinstance(qs, dict) else {})
    ps = list((projects or api_context.PROJECTS or {p.get("name", ""): p}).values())
    srcs = [_inputs(q, data_dir) for q in ps]
    rep["monthly"] = core_usage.monthly_by_project(
        [dict(name=q.get("name") or q["repo"].split("/")[-1], dir=pathlib.Path(q["git"]).name if q.get("git") else q.get("name") or q["repo"].split("/")[-1],
              sources=q.get("transcript_sources"), start=q.get("start_month"), usage=s["proxy"], plog=s["plog"], reports=_reports(q))
         for q, s in zip(ps, srcs)],
        [s["transcript"] for s in srcs], [s["aggregate"] for s in srcs],
        today or dt.datetime.now(dt.timezone.utc).date())
    rep["stale"] = _stale(p, src, data_dir, today)
    rep["reconcile"] = _reconcile_card(d, p.get("stats_cache"), api_context.QUEUE_ROOT)
    return rep


def _stale(p, src, data_dir=None, today=None):
    """What the page cannot vouch for, as sentences the page shows at its top (owner, F-1576: current at all times, or plainly stale and since when):
    an input older than 24 hours (the policy's generalized check, ckp.core.health) and what the queue wrote that no registered project counts
    (usage_inputs.attribution_gaps). [] when the page is current. `today` (tests) fixes the clock and skips the file ages."""
    name = p.get("name") or p["repo"].split("/")[-1]
    now = dt.datetime.combine(today, dt.time(), dt.timezone.utc) if today else dt.datetime.now(dt.timezone.utc)
    home = data_dir or api_context.DATA_DIR
    try:
        ages = {} if today else usage_inputs.inputs_age_h(usage_inputs.mtimes(name, home, api_context.QUEUE_ROOT), now.timestamp())
        out = [g["what"] + ("" if g["age_h"] is None else f" ({g['age_h']:g} h)") for g in health.input_staleness(name, dict(src, ages=ages), now, 24)]
        return out + usage_inputs.attribution_gaps(api_context.QUEUE_ROOT, home, now)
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
