"""The account-wide Token Usage view (owner, 2026-12-03, F-1576): the total first, and how it comes about.

The vendor's quota readings are the authority for the total (the 5-hour and the weekly window, their percentages). The Cockpit counts three slices of
it: WORKERS (the proxy's lines), IA (the interactive sessions and their sub-agents: the transcripts of every project) and HEADLESS (headless
transcripts of the older design). What no source can count (CW: Claude on the web, Cowork, other devices, the tool's own overhead) is the remainder
between the reading and the counted tokens, labelled as such and never hidden. Pure functions over the texts of the input files; no I/O.

Calibration of the remainder: tokens per quota percent are not known; the highest ratio counted tokens / reading over the windows with a reading of
at least CALIBRATION_MIN_PCT percent is taken as the capacity of one percent (the window that lost least to uncounted use), so a remainder is a
lower bound, never negative.
"""
import datetime as dt

from ckp.core import usage as U

WORKERS, IA, HEADLESS, CACHE, CW = "Workers", "IA", "headless sessions", "statistics cache", "CW and other devices (not counted)"
CALIBRATION_MIN_PCT = 5
COLLECTOR_INTERVAL_MIN = 3                          # the quota job's StartInterval (180 s)
COLLECTOR_STALE_MIN = 5 * COLLECTOR_INTERVAL_MIN    # a collector that has not run within five intervals is stale
SNAPSHOT_STALE_H = 24                               # the status line's snapshot (what the collector reads) older than this is stale
TRANSCRIPT_STALE_MIN = 10                           # a read of the page refreshes the transcripts after 3 min (ckp.api.usage); older than this the IA slice is stale


def _blank(**kw):
    return dict(kw, **{k: 0 for k in (*U.USAGE_FIELDS, "total")}, sources={})


def _bump(row, c, source):
    U._add(row, c)
    row["sources"][source] = row["sources"].get(source, 0) + c["total"]


def newest_reading(quota_text):
    """The newest reading of the quota history -> dict(ts, five_hour, seven_day, resets_at) or None."""
    best = None
    for rec in U._json_lines(quota_text) or []:
        t = U._epoch(rec.get("ts"))
        if t is not None and (best is None or t >= best[0]):
            best = (t, rec)
    if not best:
        return None
    last = {}   # a reading may carry one window only: each window's value is the newest the history has for it
    for rec in sorted((r for r in U._json_lines(quota_text) or [] if U._epoch(r.get("ts")) is not None), key=lambda r: U._epoch(r["ts"])):
        for k in ("five_hour", "seven_day"):
            if U._pct(rec.get(k), "used_percentage") is not None:
                last[k] = rec[k]
    f, w = last.get("five_hour"), last.get("seven_day")
    return dict(ts=U._iso(best[0]), t=best[0], five_hour=U._pct(f, "used_percentage"), seven_day=U._pct(w, "used_percentage"),
                resets_at=U._iso(f.get("resets_at") if isinstance(f, dict) else None))


def build(proxy_text, quota_text, transcripts, aggregates, now, plog_text=None, coverage=None):
    """-> dict(windows, days, quota, now, calibration, slices): the account's rows newest first, each row {key, kind, counts, sources, reading,
    counted_pct, uncounted_pct}. transcripts: [text of a transcript-usage file per project]; aggregates: [text of a statistics-cache file]."""
    base = U.usage_report(proxy_text, plog_text, lambda folder: None, quota_text)
    quota = base["quota"] or {}
    ends = [w["end"] for w in quota.get("windows", [])]
    peak = {U._utc(w["end"] - U.WINDOW_SECONDS): w["peak"] for w in quota.get("windows", [])}
    wins = {(r["key"], r["kind"]): dict(r, sources={WORKERS: r["total"]}) for r in base.get("windows") or []}
    days = {r["key"]: dict(r, sources={WORKERS: r["total"]}) for r in base.get("days") or []}
    for e in ends:
        k = U._utc(e - U.WINDOW_SECONDS)
        wins.setdefault((k, "vendor"), _blank(key=k, kind="vendor"))
    recs = [(t, rec) for text in transcripts for rec in U._json_lines(text) or [] for t in [U._epoch(rec.get("ts"))] if t is not None]
    lo = max((t for t, _ in recs), default=0) - U.HISTORY_DAYS * 86400
    exact_days = set()
    for t, rec in recs:
        if t < lo:
            continue
        c, src = U._counts(rec), HEADLESS if U.record_kind(rec) == "headless" else IA
        win = next((e for e in ends if e - U.WINDOW_SECONDS <= t < e), None)
        key, kind = (U._utc(win - U.WINDOW_SECONDS), "vendor") if win else (U._utc(t - t % U.WINDOW_SECONDS), "fixed")
        day = U._utc(t, "%Y-%m-%d")
        exact_days.add(day)
        for row in (wins.setdefault((key, kind), _blank(key=key, kind=kind)), days.setdefault(day, _blank(key=day))):
            _bump(row, c, src)
    for text in aggregates:   # the statistics cache counts a day only where no transcript exists (the exact data wins)
        for rec in U._json_lines(text) or []:
            d, n = rec.get("day"), rec.get("tokens")
            if rec.get("source") == "stats-cache" and isinstance(n, int) and not isinstance(n, bool) and d not in exact_days and U._epoch(f"{d}T00:00:00+00:00"):
                row = days.setdefault(d, _blank(key=d))
                row["total"] += n
                row["sources"][CACHE] = row["sources"].get(CACHE, 0) + n
    ratios = [r["total"] / peak[r["key"]] for r in wins.values() if r["kind"] == "vendor" and r["total"] and (peak.get(r["key"]) or 0) >= CALIBRATION_MIN_PCT]
    k = max(ratios) if ratios else None
    for r in wins.values():
        p = peak.get(r["key"]) if r["kind"] == "vendor" else None
        r["reading"] = p
        r["counted_pct"] = None if k is None or p is None else round(min(r["total"] / k, p), 1)
        r["uncounted_pct"] = None if r["counted_pct"] is None else round(p - r["counted_pct"], 1)
        r["uncounted_tokens"] = None if r["uncounted_pct"] is None else round(r["uncounted_pct"] * k)
    cov, nr = coverage or {}, newest_reading(quota_text)
    if cov and nr:
        days.setdefault(U._utc(nr["t"], "%Y-%m-%d"), _blank(key=U._utc(nr["t"], "%Y-%m-%d")))   # the day of the newest reading is a row
    for r in [*wins.values(), *days.values()]:
        _coverage(r, cov, now)
    return dict(windows=[v for _, v in sorted(wins.items(), reverse=True)], days=[v for _, v in sorted(days.items(), reverse=True) if v["total"] or v["missing"]],
                quota=base["quota"], now=nr, calibration=None if k is None else dict(tokens_per_percent=round(k)),
                slices=slices(proxy_text, transcripts, now), proxy_days=base["days"], coverage=_coverage_view(cov, now))


COVERED_BY = (("ia", IA), ("workers", WORKERS))


def _coverage(row, cov, now):
    """Marks what a row's counts can be trusted for (owner, 2026-12-04, F-1576: a 0 must be a measured zero). `cov` {ia, workers}: the epoch up to
    which each source was collected (None: never; absent key: not tracked). A source collected before the row opened has not counted it:
    row["missing"] {source: ISO time of its last collection or None}; a source collected after it opened and counting nothing is a measured zero:
    row["none"]. row["measured"] is False for a row with no tokens and a missing source: its counts are "not collected yet", not 0."""
    k = row["key"]
    start = U._epoch(k.replace(" ", "T") + ":00+00:00" if " " in k else k + "T00:00:00+00:00")
    row["missing"], row["none"] = {}, []
    for key, name in COVERED_BY:
        if key not in cov or start is None:
            continue
        at = cov[key]
        if at is None or at < start:
            row["missing"][name] = U._iso(at)
        elif not row["sources"].get(name):
            row["none"].append(name)
    row["measured"] = bool(row["total"]) or not row["missing"]


def _coverage_view(cov, now):
    """{source: minutes since its last collection or None} for the total card."""
    return {k: None if cov[k] is None else round((now - cov[k]) / 60, 1) for k in cov}


def slices(proxy_text, transcripts, now, hours=24):
    """The last `hours` hours by source, model and project-source label (sessions' folders), as {name: tokens} each, largest first."""
    lo = now - hours * 3600
    by = dict(source={}, model={}, folder={})

    def add(kind, name, n):
        by[kind][name] = by[kind].get(name, 0) + n
    for rec in U._json_lines(proxy_text) or []:
        t = U._epoch(rec.get("ts"))
        if t is not None and t >= lo:
            n = U._counts(rec)["total"]
            add("source", WORKERS, n), add("model", rec.get("model") or "?", n), add("folder", "Workers: " + str(rec.get("worker") or "?"), n)
    for text in transcripts:
        for rec in U._json_lines(text) or []:
            t = U._epoch(rec.get("ts"))
            if t is not None and t >= lo:
                n = U._counts(rec)["total"]
                s = HEADLESS if U.record_kind(rec) == "headless" else IA
                add("source", s, n), add("model", rec.get("model") or "?", n), add("folder", str(rec.get("source") or "?"), n)
    return {k: sorted(([n, v] for n, v in d.items()), key=lambda x: -x[1]) for k, d in by.items()}


def lag_gaps(view, quota_text, proxy_text, transcripts):
    """Sentences for what the page does not show: the newest quota reading, Worker request and interactive message each must fall in a 5-hour row
    ([start, start + 5 h)) of the view; the page compares itself with its sources, never with file ages."""
    rows = [(U._epoch(r["key"].replace(" ", "T") + ":00+00:00"), r["key"]) for r in view.get("windows") or []]
    top = max(rows, default=(None, None))[1]
    newest = lambda recs: max((t for r in recs or [] for t in [U._epoch(r.get("ts"))] if t is not None), default=None)
    reads = [r for r in U._json_lines(quota_text) or [] if isinstance(r.get("five_hour"), dict) and isinstance(r["five_hour"].get("resets_at"), (int, float))
             and U._pct(r["five_hour"], "used_percentage") is not None]
    srcs = (("quota reading", reads), ("Worker request", U._json_lines(proxy_text)), ("interactive message", [r for t in transcripts for r in U._json_lines(t) or []]))
    out = []
    for name, recs in srcs:
        t = newest(recs)
        if t is not None and not any(s is not None and s <= t < s + U.WINDOW_SECONDS for s, _ in rows):
            out.append(f"the newest 5-hour row ({top}) is older than the newest {name} ({U._utc(t)} UTC)")
    return out


def collector_status(snapshot_text, ran_at, now):
    """The quota collector's own freshness -> dict(read_at, read_age_min, five_hour, seven_day, ran_at, ran_age_min, stale=[sentences]).
    snapshot_text: the status line's snapshot (`observed_at`, `rate_limits`), None when missing; ran_at: epoch of the collector's last run (it touches
    its history file on every run that read a value), None when unknown."""
    import json
    try:
        snap = json.loads(snapshot_text)
        read_at, lim = float(snap["observed_at"]), snap.get("rate_limits") or {}
    except (TypeError, ValueError, KeyError, AttributeError):
        read_at, lim = None, {}
    mins = lambda t: None if t is None else round((now - t) / 60, 1)
    out = dict(read_at=U._iso(read_at), read_age_min=mins(read_at), five_hour=U._pct(lim.get("five_hour"), "used_percentage"),
               seven_day=U._pct(lim.get("seven_day"), "used_percentage"), ran_at=U._iso(ran_at), ran_age_min=mins(ran_at), stale=[])
    if out["ran_age_min"] is None or out["ran_age_min"] > COLLECTOR_STALE_MIN:
        out["stale"].append("the quota collector has not run for " + ("ever (no record)" if out["ran_age_min"] is None else f"{out['ran_age_min']:g} min")
                            + f" (it runs every {COLLECTOR_INTERVAL_MIN} min)")
    if out["read_age_min"] is None or out["read_age_min"] > SNAPSHOT_STALE_H * 60:
        out["stale"].append("the quota snapshot (the value the collector reads) is " + ("missing or unreadable" if out["read_age_min"] is None
                            else f"{out['read_age_min'] / 60:.1f} h old"))
    return out


def transcript_gap(newest_transcript_epoch, transcripts_ran_at, now, limit_min=TRANSCRIPT_STALE_MIN):
    """The transcript collection (the IA slice) is stale when it has not written within `limit_min` minutes."""
    if transcripts_ran_at is None or (now - transcripts_ran_at) / 60 > limit_min:
        age = "never" if transcripts_ran_at is None else f"{(now - transcripts_ran_at) / 60:.0f} min ago"
        return [f"the IA slice (interactive transcripts) was last collected {age} (limit {limit_min:g} min)"]
    return []
