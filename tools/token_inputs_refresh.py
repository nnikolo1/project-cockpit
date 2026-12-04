#!/usr/bin/env python3
"""Refreshes the token-usage inputs nothing else refreshes, for every project of the projects file (PC-156): the transcript usage and the
statistics-cache backfill. The scheduled job `token-inputs` (dispatcher.launchd, every `token_inputs_interval_minutes`, default 60) runs it, so both stay within the 24 hours of
the standing policy on project metadata. The Workers' proxy usage, the quota readings and the processing log are written by the queue.

    python3 tools/token_inputs_refresh.py [--projects-file F] [--data-dir D] [--transcripts-dir ~/.claude/projects]
                                          [--stats-cache ~/.claude/stats-cache.json] [--dry-run]

Per project, into `<data dir>/<name>/`:
  transcript-usage.jsonl   tools/transcript_usage.py over the transcript folders in --transcripts-dir that belong to the project (its
                           `transcript_sources`, else the folder rule of the Token Usage page, ckp.core.usage.source_projects)
  stats-cache-usage.jsonl  tools/stats_cache_usage.py from the project's `stats_cache`, else from --stats-cache when the project already has
                           this file; the days with transcript data of any project are left out
A project without transcript folders and without a cache gets nothing written. --dry-run prints the plan and writes nothing.
Exit code: 0 done, 1 at least one input failed, 2 unusable arguments.
"""
import argparse
import json
import logging
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import stats_cache_usage  # noqa: E402
import transcript_usage  # noqa: E402
from ckp.api.context import projects_from_file  # noqa: E402
from ckp.core.usage import source_projects  # noqa: E402
from ckp.store import layout  # noqa: E402

log = logging.getLogger("token_inputs_refresh")
DEFAULT_PROJECTS = "~/.config/project-cockpit/projects.json"
# The coding tool's specifics (Claude Code): where it keeps the session transcripts and its statistics cache.
TRANSCRIPTS_DIR = "~/.claude/projects"
STATS_CACHE = "~/.claude/stats-cache.json"
TRANSCRIPT_FILE, AGGREGATE_FILE = "transcript-usage.jsonl", "stats-cache-usage.jsonl"


def plan(projects, data_dir, labels, transcripts_dir, stats_cache):
    """Pure: -> [dict(name, out, sources=[(label, dir)], cache|None, cache_out)] per project. `labels`: the folder names in transcripts_dir;
    `projects`: the parsed projects file entries."""
    rule = [dict(name=p["name"], dir=pathlib.Path(p["git"]).name if p.get("git") else p["name"], sources=p.get("transcript_sources")) for p in projects]
    out = []
    for p in projects:
        d = pathlib.Path(data_dir) / p["name"]
        sources = [(lb, str(pathlib.Path(transcripts_dir) / lb)) for lb in sorted(labels) if p["name"] in source_projects(lb, rule)]
        cache = p.get("stats_cache") or (stats_cache if (d / AGGREGATE_FILE).exists() else None)
        out.append(dict(name=p["name"], out=d / TRANSCRIPT_FILE, sources=sources, cache=cache, cache_out=d / AGGREGATE_FILE))
    return out


def plan_for(projects, data_dir, transcripts_dir=TRANSCRIPTS_DIR, stats_cache=STATS_CACHE):
    """The plan over the coding tool's folders as they are now (the viewer's refresh on read uses it too, F-1576)."""
    tdir = pathlib.Path(transcripts_dir).expanduser()
    try:
        labels = [x.name for x in tdir.iterdir() if x.is_dir()]
    except OSError:
        log.warning("no transcript folder at %s", tdir)
        labels = []
    return plan(projects, pathlib.Path(data_dir).expanduser(), labels, tdir, os.path.expanduser(stats_cache))


def refresh(projects, data_dir, transcripts_dir=TRANSCRIPTS_DIR, stats_cache=STATS_CACHE):
    """The whole refresh over `projects` (the entries of the projects file); -> the number of inputs that failed."""
    return apply(plan_for(projects, data_dir, transcripts_dir, stats_cache))


def apply(steps):
    """Runs the plan: first every transcript collection, then every cache import (which leaves out all the days with transcripts)."""
    failed = 0
    for s in steps:
        if not s["sources"]:
            continue
        try:
            s["out"].parent.mkdir(parents=True, exist_ok=True)
            transcript_usage.collect([(lb, folder) for lb, folder in s["sources"]], str(s["out"]))
        except OSError as e:
            failed += 1
            log.error("project %s: transcript usage not refreshed: %s", s["name"], type(e).__name__)
    exact = [str(s["out"]) for s in steps]
    for s in steps:
        if not s["cache"]:
            continue
        try:
            s["cache_out"].parent.mkdir(parents=True, exist_ok=True)
            stats_cache_usage.run(s["cache"], str(s["cache_out"]), exact)
        except (OSError, ValueError) as e:
            failed += 1
            log.error("project %s: statistics cache not imported, output untouched: %s", s["name"], type(e).__name__)
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--projects-file", default=DEFAULT_PROJECTS)
    ap.add_argument("--data-dir", default=str(layout.DATA_DIR), help="the Cockpit's data folder (default: %(default)s)")
    ap.add_argument("--transcripts-dir", default=TRANSCRIPTS_DIR, help="the coding tool's transcript folders (default: %(default)s)")
    ap.add_argument("--stats-cache", default=STATS_CACHE, help="the coding tool's statistics cache (default: %(default)s)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    a = ap.parse_args(argv)
    try:
        projects, _ = projects_from_file(json.loads(pathlib.Path(a.projects_file).expanduser().read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        log.error("projects file unusable: %s", e)
        return 2
    steps = plan_for(projects, a.data_dir, a.transcripts_dir, a.stats_cache)
    for s in steps:
        log.info("project %s: %d transcript folder(s) -> %s; statistics cache %s", s["name"], len(s["sources"]), s["out"] if s["sources"] else "nothing",
                 f"-> {s['cache_out']}" if s["cache"] else "not imported")
    if a.dry_run:
        return 0
    return 1 if apply(steps) else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    sys.exit(main())
