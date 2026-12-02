"""The existing tasks of a project (its issues, questions included; the open ones by default, any state for the legacy export) as plain
records, for the one-time import into the workflow store (ADR 0023; PC-163, PC-201). Read-only: no write anywhere. Every hosting-service call goes through the injected `run`, as in ckp/core/tasks.py.
Comments are not part of a record (no comments table; the old issues stay on the hosting service as a read-only record).
A record describes the legacy task as it is, its `must`/`nice` label (`class`) and its `related` links included (the hosting service's
reader names none); the import does not carry them (PC-203) and counts them."""
import logging

import logic as L
from ckp.adapters import github, run as _run
from ckp.api import fetch
from ckp.core import tasks as core_tasks

log = logging.getLogger("ckp.legacy_tasks")

STAGE_EVENTS = ("released", "wip", "unmerged", "merged", "failed", "cancelled")   # the label events that set a stage


class LegacyReadError(RuntimeError):
    """The existing tasks could not be read completely."""


def _after(labels, prefix):
    return next((l[len(prefix):] for l in labels if l.startswith(prefix)), None)


def _record(issue, task, events):
    labels = issue["labels"]
    return dict(
        number=issue["number"], title=issue["title"], description=issue.get("body") or "", state=issue.get("state"), stage=task["stage"],
        type=_after(labels, "type:"), **{"class": "must" if "must" in labels else "nice" if "nice" in labels else None},
        module=_after(labels, "module:"), priority=task["prio"], deadline=task["deadline"], parent=issue.get("parent"),
        blocked_by=list(issue.get("blocked_by") or []), related=list(issue.get("related") or []), author=_after(labels, "author:"), created_at=issue["created_at"],
        closed_at=issue.get("closed_at"), state_reason=issue.get("state_reason"),
        events=[dict(at=e["t"], name=e["name"]) for e in sorted(events, key=lambda e: e["t"])])


def is_open(record):
    """Whether the issue of a record is open on the hosting service (closed: merged, cancelled and the like)."""
    return record.get("state", "open") == "open"   # a record without a state comes from a reader that already left the closed ones out


def split_open(records):
    """records -> (the open ones, the closed ones), each in the given order."""
    return [r for r in records if is_open(r)], [r for r in records if not is_open(r)]


def read_legacy(project, run=_run, open_only=True):
    """project: {"repo": "owner/name", "short": ...} -> the records of its open issues (with `open_only`, the default; owner,
    2026-12-02: only the tasks not closed yet are migrated) or of all its issues (`open_only=False`, the legacy export), sorted by
    number. The stage, priority and deadline are those of the existing derivation (L.derive: only the manager's protected labels count); the events are the label events that set a
    stage, oldest first. Label events GitHub thinned on the page are re-read per issue (as the viewer does); a failing call raises
    LegacyReadError."""
    try:
        src, _ = core_tasks._source(project, run)
        issues, events = src._issues()
        failed = []

        def timelines(numbers):
            try:
                return fetch.fetch_timelines(project, numbers, gh=github.gh_of(run))
            except Exception as e:
                failed.append(e)
                raise
        events = fetch.repair_events(project, issues, events, fetch=timelines, cache={})
        if failed:
            raise failed[0]
        tasks, _ = L.derive(issues, events, {}, src.manager, [], False)
    except Exception as e:
        raise LegacyReadError(f"reading the issues of {project.get('repo')} failed: {type(e).__name__}: {e}") from e
    by_number = {t["number"]: t for t in tasks}
    stage_events = {}
    for e in events:
        if e["kind"] == "labeled" and e["name"] in STAGE_EVENTS:
            stage_events.setdefault(e["number"], []).append(e)
    out = [_record(i, by_number[i["number"]], stage_events.get(i["number"], [])) for i in sorted(issues, key=lambda i: i["number"])]
    if open_only:
        out, closed = split_open(out)
        log.info("%s: %d open legacy task(s) read, %d closed left out", project.get("repo"), len(out), len(closed))
    else:
        log.info("%s: %d legacy task(s) read", project.get("repo"), len(out))
    return out


def stage_counts(records):
    """{stage: count} in the order of the stages."""
    return {s: n for s in L.STAGES if (n := sum(r["stage"] == s for r in records))}
