"""The task functions of one project (PC-140 slice 2, part B; contract docs/contracts/registry-interfaces.md): list, show, file, comment, release, cancel, close.

Thin and project-scoped over dispatcher.tasks. `project` is the project record `{"repo": "owner/name", "short": ..., ...}`; every
GitHub call goes through the injected `run(args) -> stdout` (default: the real `gh`). `file_task` makes an embryo only; `release_task` adds the label `released` to a clear embryo (owner, 2026-11-28);
`cancel_task` and `close_task` end a task for the interactive agent on the owner's instruction (owner, 2026-12-01); priority is not exposed here (it stays the owner's). Every function returns a Result `{ok, error, data}`.
"""
import logging
import re

import logic as L
from ckp.adapters import github, run as _run
from dispatcher import tasks as T

log = logging.getLogger("ckp.tasks")

RETIRED = ("interactive-only",)   # removed by the owner 2026-11-25: nothing may set it
_FORBIDDEN = lambda name: L.is_protected(name) or name in L.STATES or name in RETIRED   # noqa: E731 - labels only the owner or the Dispatcher sets


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


def _source(project, run):
    short = project.get("short") or project["repo"].split("/")[1]

    def no_git(args, cwd):
        raise RuntimeError("the task functions use no local git")
    return T.GitHubTasks(project["repo"], github.gh_of(run), no_git, project.get("repo_dir") or ".", short=short), short


def _view(t, short, with_text=False):
    d = dict(id=f"{short}-{t['number']}", number=t["number"], title=t["title"], stage=t["stage"], priority=t["prio"] or 2,
             deadline=t["deadline"], labels=t["labels"], url=t["url"], blocked_by=t["blockedBy"], filed_by=t["filed_by"])
    if with_text:
        d["text"] = t["text"]
    return d


def _derived(project, run):
    src, short = _source(project, run)
    issues, events = src._issues()
    tasks, _ = L.derive(issues, events, {}, src.manager, [], False)
    return src, short, tasks


def list_tasks(project, state=None, *, run=_run):
    """All tasks of the project (any stage), optionally only those in `state` (embryo, released, wip, unmerged, failed, merged, cancelled)."""
    try:
        if state is not None and state not in L.STAGES:
            return _result(False, error=f"unknown state {state!r}; one of {', '.join(L.STAGES)}")
        _, short, tasks = _derived(project, run)
        out = [_view(t, short) for t in tasks if state in (None, t["stage"])]
        log.info("%s: %d task(s) listed (state=%s)", short, len(out), state)
        return _result(True, {"project": short, "tasks": out})
    except Exception as e:  # noqa: BLE001 - a function returns its failure as a Result
        log.exception("list_tasks failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def get_task(project, task_id, *, run=_run):
    """One task with its text. `task_id` is `<short>-<number>`."""
    try:
        src, short, tasks = _derived(project, run)
        number = int(src._number(task_id))
        for t in tasks:
            if t["number"] == number:
                return _result(True, _view(t, short, with_text=True))
        return _result(False, error=f"no task {task_id} in {project['repo']}")
    except Exception as e:  # noqa: BLE001
        log.exception("get_task failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def file_task(project, title, body, labels=(), *, run=_run):
    """File an embryo. Refused: an empty title, and any label that releases, cancels, ranks, dates or sets a state."""
    try:
        if not title or not title.strip():
            return _result(False, error="a task needs a title")
        bad = [l for l in labels if _FORBIDDEN(l)]
        if bad:
            return _result(False, error=f"labels not allowed on a new task (the owner sets them): {', '.join(bad)}")
        _, short = _source(project, run)
        # A task is filed by and through the Interactive Agent (owner, 2026-11-30): without an author label the Dispatcher counted it as the
        # owner's and released it at once (found 2026-12-01), so a task without one is the Interactive Agent's, released after 10 days.
        labels = list(labels) if any(str(l).startswith("author:") for l in labels) else [*labels, "author:interactive"]
        url = github.create_issue(project["repo"], title.strip(), body or "", list(labels), run=run)
        m = re.search(r"/(\d+)\s*$", url)
        number = int(m.group(1)) if m else None
        log.info("%s: task filed as an embryo: %s", short, url)
        return _result(True, {"id": f"{short}-{number}" if number else None, "number": number, "url": url})
    except Exception as e:  # noqa: BLE001
        log.exception("file_task failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def release_task(project, task_id, apply=False, *, run=_run):
    """Release an embryo for the interactive agent (owner, 2026-11-28): add the label `released`, nothing else (priority and deadline stay
    the owner's). Refused unless the task is an embryo whose latest authority analysis is `clear`. A dry run unless `apply`; the result
    holds the labels before and after."""
    try:
        src, short, tasks = _derived(project, run)
        number = int(src._number(task_id))
        t = next((t for t in tasks if t["number"] == number), None)
        if t is None:
            return _result(False, error=f"no task {task_id} in {project['repo']}")
        if t["stage"] != "embryo":
            return _result(False, error=f"{short}-{number} is {t['stage']}; only embryos can be released")
        if t.get("analysis") != "clear":
            return _result(False, error=f"{short}-{number}: authority analysis is {t.get('analysis') or 'not recorded'}; only a clear task can be released")
        before = sorted(t["labels"])
        data = {"id": f"{short}-{number}", "before": before, "after": sorted({*before, "released"}), "applied": bool(apply)}
        if apply:
            github.add_label(project["repo"], number, "released", run=run)
        log.info("%s: release %s: labels %s -> %s", short, "applied" if apply else "dry run", before, data["after"])
        return _result(True, data)
    except Exception as e:  # noqa: BLE001
        log.exception("release_task failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def _end_task(project, task_id, stages, labels, reason, apply, verb, run, question_ok=False):
    """Shared by cancel and close: the task must be in one of `stages` (or, when `question_ok`, be a question issue); `labels` are added and
    the issue closed with `reason`."""
    try:
        src, short, tasks = _derived(project, run)
        number = int(src._number(task_id))
        t = next((t for t in tasks if t["number"] == number), None)
        if t is None:
            return _result(False, error=f"no task {task_id} in {project['repo']}")
        if t["stage"] not in stages and not (question_ok and "question" in t["labels"]):
            return _result(False, error=f"{short}-{number} is {t['stage']}; only a task that is {' or '.join(stages)} can be {verb}")
        before = sorted(t["labels"])
        data = {"id": f"{short}-{number}", "before": before, "after": sorted({*before, *labels}), "closed_as": reason, "applied": bool(apply)}
        if apply:
            for label in labels:
                github.add_label(project["repo"], number, label, run=run)
            github.close_issue(project["repo"], number, reason, run=run)
        log.info("%s: %s %s: labels %s -> %s, closed as %s", short, verb, "applied" if apply else "dry run", before, data["after"], reason)
        return _result(True, data)
    except Exception as e:  # noqa: BLE001
        log.exception("%s failed", verb)
        return _result(False, error=f"{type(e).__name__}: {e}")


def cancel_task(project, task_id, apply=False, *, run=_run):
    """Cancel a task for the interactive agent on the owner's instruction (owner, 2026-12-01): the label `cancelled` and the issue closed as
    not planned; an embryo, released, WIP or unmerged task only. A dry run unless `apply`."""
    return _end_task(project, task_id, ("embryo", "released", "wip", "unmerged"), ("cancelled",), "not planned", apply, "cancelled", run)


def close_task(project, task_id, apply=False, *, run=_run):
    """Close the issue of a merged task, or of an answered question, as completed. A dry run unless `apply`."""
    return _end_task(project, task_id, ("merged",), (), "completed", apply, "closed", run, question_ok=True)


def comment(project, task_id, text, *, run=_run):
    """Add a comment to the task's issue."""
    try:
        if not text or not text.strip():
            return _result(False, error="a comment needs text")
        src, short = _source(project, run)
        number = int(src._number(task_id))
        github.comment_issue(project["repo"], number, text, run=run)
        return _result(True, {"id": f"{short}-{number}", "number": number})
    except Exception as e:  # noqa: BLE001
        log.exception("comment failed")
        return _result(False, error=f"{type(e).__name__}: {e}")
