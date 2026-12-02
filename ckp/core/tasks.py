"""The task functions of one project (PC-140 slice 2, part B; contract docs/contracts/registry-interfaces.md): list, show, file, comment, release, cancel, close.

Thin and project-scoped over dispatcher.tasks. `project` is the project record `{"repo": "owner/name", "short": ..., ...}`; every
GitHub call goes through the injected `run(args) -> stdout` (default: the real `gh`). `file_task` makes an embryo only; `release_task` adds the label `released` to a clear embryo (owner, 2026-11-28);
`cancel_task` and `close_task` end a task for the interactive agent on the owner's instruction (owner, 2026-12-01); `mark_merged` records
the merge of an unmerged task's result (PC-212: the label `unmerged` swapped for `merged`); `set_priority` sets the
priority label by the owner or by the interactive agent on the owner's instruction (owner, 2026-12-02).
The model and the effort a task requests (PC-205, replacing the levels of PC-193) are the labels `model:<name>` and `effort:<level>`, set at
filing, at release or by `set_levels` while the task is not yet WIP; the labels the repository lacks for the values given are created by
the write that needs them (at filing, and with `apply` at release and by `set_levels`). A task has no class (docs/erm-baseline.md): the
labels `must` and `nice` are refused at filing. Every function returns a Result `{ok, error, data}`.
"""
import datetime as dt
import logging
import re

import logic as L
from ckp.adapters import github, run as _run
from ckp.core import tasks_model as M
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


def task_id_of(project, number):
    """`<short>-<number>`, the task id these functions take."""
    return f"{project.get('short') or project['repo'].split('/')[1]}-{number}"


def _after(labels, prefix):
    return next((l[len(prefix):] for l in labels if l.startswith(prefix)), None)


def _view(t, short, with_text=False):
    """A task as `list` and `show` give it; the fields from `type` on are the label equivalents ckp/core/tasks_db.py gives too (PC-198)."""
    labels = t["labels"]
    d = dict(id=f"{short}-{t['number']}", number=t["number"], title=t["title"], stage=t["stage"], priority=t["prio"] or 2,
             deadline=t["deadline"], labels=labels, url=t["url"], blocked_by=t["blockedBy"], filed_by=t["filed_by"],
             type=_after(labels, "type:"), module=_after(labels, "module:"), model=t["levels"]["model"], effort=t["levels"]["effort"],
             blockers=[f"{short}-{n}" for n in t["blocker_numbers"]], parent=t["parent_id"], analysis=t.get("analysis"))
    if with_text:
        d["text"] = t["text"]
    return d


def _derived(project, run):
    src, short = _source(project, run)
    issues, events = src._issues()
    tasks, _ = L.derive(issues, events, {}, src.manager, [], False)
    by_number = {i["number"]: i for i in issues}
    for t in tasks:
        i = by_number[t["number"]]
        t["blocker_numbers"] = sorted(i.get("blocked_by") or [])
        t["parent_id"] = f"{short}-{i['parent']}" if i.get("parent") is not None else None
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


def missing_labels(project, wanted, *, run=_run):
    """The labels of `wanted` the repository lacks (`gh issue create` and `edit` fail on them); no call when `wanted` is empty."""
    if not wanted:
        return []
    have = github.label_names(project["repo"], run=run)
    return [l for l in wanted if l not in have]


def missing_error(project, missing):
    return (f"labels missing in {project['repo']}: {', '.join(missing)}; `ckp task file`, `ckp task release --apply` and "
            f"`ckp task set --apply` create them")


def _create_missing(project, missing, *, run):
    """Create exactly the labels `missing` (`model:<name>`, `effort:<level>`) and check that none is still lacking; logged before and
    after. RuntimeError when one is still missing."""
    log.info("%s: request labels missing before: %s", project["repo"], missing)
    for name in missing:
        k, v = name.split(":", 1)
        github.create_label(project["repo"], name, f"the {k} a task requests for its Worker: {v}", run=run)
    still = missing_labels(project, missing, run=run)
    log.info("%s: request labels missing after: %s", project["repo"], still or "none")
    if still:
        raise RuntimeError(f"labels still missing in {project['repo']} after creating them: {', '.join(still)}")


NO_CLASS = ("must", "nice")   # the class of a task was dropped (docs/erm-baseline.md, F-1555)


def file_task(project, title, body, labels=(), *, model=None, effort=None, run=_run):
    """File an embryo, with the model and effort it requests when given; the request labels the repository lacks are created first.
    Refused: an empty title, any label that releases, cancels, ranks, dates or sets a state, a class label (must, nice), a request label
    given as a label (the options set them), an unknown effort and a bad model name."""
    try:
        if not title or not title.strip():
            return _result(False, error="a task needs a title")
        bad = [l for l in labels if _FORBIDDEN(l)]
        if bad:
            return _result(False, error=f"labels not allowed on a new task (the owner sets them): {', '.join(bad)}")
        cls = [l for l in labels if l in NO_CLASS]
        if cls:
            return _result(False, error=f"a task has no class: {', '.join(cls)} not allowed")
        lv = [l for l in labels if M.is_level_label(l)]
        if lv:
            return _result(False, error=f"set the model and effort with --model and --effort, not as labels: {', '.join(lv)}")
        try:
            add, _ = M.level_change("the new task", "embryo", [], model, effort)
        except ValueError as e:
            return _result(False, error=str(e))
        missing = missing_labels(project, add, run=run)
        if missing:
            _create_missing(project, missing, run=run)
        labels = [*labels, *add]
        _, short = _source(project, run)
        # A task is filed by and through the Interactive Agent (owner, 2026-11-30): without an author label the Dispatcher counted it as the
        # owner's and released it at once (found 2026-12-01), so a task without one is the Interactive Agent's, released after 10 days.
        labels = list(labels) if any(str(l).startswith("author:") for l in labels) else [*labels, "author:interactive"]
        url = github.create_issue(project["repo"], title.strip(), body or "", list(labels), run=run)
        m = re.search(r"/(\d+)\s*$", url)
        number = int(m.group(1)) if m else None
        log.info("%s: task filed as an embryo: %s", short, url)
        return _result(True, {"id": f"{short}-{number}" if number else None, "number": number, "url": url,
                              **({"labels_created": missing} if missing else {})})
    except Exception as e:  # noqa: BLE001
        log.exception("file_task failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def release_task(project, task_id, apply=False, *, model=None, effort=None, run=_run):
    """Release an embryo for the interactive agent (owner, 2026-11-28): add the label `released` and, when given, set the model and effort
    the task requests (priority and deadline stay the owner's). Refused unless the task is an embryo whose latest authority analysis is
    `clear`, and for an unknown effort or a bad model name. A dry run unless `apply`; the result holds the labels before and after and
    the request labels the repository lacks (created when applied). The release in the workflow database is ckp/core/tasks_db.py."""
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
        req = None
        if model is not None or effort is not None:
            req = set_levels(project, f"{short}-{number}", model, effort, apply, current=t, run=run)
            if not req["ok"]:
                return req
        before = sorted(t["labels"])
        after = sorted({*(req["data"]["after"] if req else before), "released"})
        data = {"id": f"{short}-{number}", "before": before, "after": after, "applied": bool(apply),
                **({k: req["data"][k] for k in ("request", "labels_missing")} if req else {})}
        if apply:
            github.add_label(project["repo"], number, "released", run=run)
        log.info("%s: release %s: labels %s -> %s", short, "applied" if apply else "dry run", before, data["after"])
        return _result(True, data)
    except Exception as e:  # noqa: BLE001
        log.exception("release_task failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def set_levels(project, task_id, model=None, effort=None, apply=False, *, current=None, run=_run, store=None):
    """Set or clear the model and effort a task requests: the labels `model:<name>` and `effort:<level>`, the previous label replaced,
    never kept next to the new one; None leaves one as it is, 'none' (or '') clears it. The one function `ckp task set`, `ckp task
    release` and the page call. Refused: nothing given, an unknown effort, a bad model name, a task that is WIP or later. `current` is
    the task as the caller holds it ({stage, labels}; the page's cached copy), else it is read. A dry run unless `apply`: the result
    holds the labels before and after and the request labels the repository lacks (`labels_missing`), which `apply` creates before the
    edit. With a task `store` (the workflow database) the request goes through the gate's `edit_task` instead (`model`, `effort_level`)."""
    try:
        if model is None and effort is None:
            return _result(False, error="nothing to set: give a model, an effort or both")
        if store is not None:
            return _db_levels(store, task_id, model, effort, apply)
        src, short = _source(project, run)
        number = int(src._number(task_id))
        t = current
        if t is None:
            _, _, tasks = _derived(project, run)
            t = next((t for t in tasks if t["number"] == number), None)
            if t is None:
                return _result(False, error=f"no task {task_id} in {project['repo']}")
        key = f"{short}-{number}"
        try:
            add, remove = M.level_change(key, t["stage"], t["labels"], model, effort)
        except ValueError as e:
            return _result(False, error=str(e))
        missing = missing_labels(project, add, run=run)
        before = sorted(t["labels"])
        after = sorted((set(before) - set(remove)) | set(add))
        data = {"id": key, "before": before, "after": after, "request": M.levels_of(after), "labels_missing": missing,
                "applied": bool(apply)}
        if apply and missing:
            _create_missing(project, missing, run=run)
        if apply and (add or remove):
            github.edit_labels(project["repo"], number, add, remove, run=run)
        log.info("%s: request %s: labels %s -> %s", key, "applied" if apply else "dry run", before, after)
        return _result(True, data)
    except Exception as e:  # noqa: BLE001
        log.exception("set_levels failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


def _db_levels(store, task_id, model, effort, apply):
    """The database path of `set_levels`: the task's state from the gate, the request through the gate's `edit_task` (none clears)."""
    from ckp.core import workflow as W
    got = W.get_task(store.conn, task_id)
    if not got["ok"]:
        return got
    t = got["data"]
    try:
        M.level_change(task_id, t["state"], [], model, effort)
    except ValueError as e:
        return _result(False, error=str(e))
    fields = {f: (None if v in M.CLEAR else v) for f, v in (("model", model), ("effort_level", effort)) if v is not None}
    before = {"model": t.get("model"), "effort": t.get("effort_level")}
    after = dict(before, **{("effort" if f == "effort_level" else f): v for f, v in fields.items()})
    if apply:
        r = W.edit_task(store.conn, task_id, store.actor, **fields)
        if not r["ok"]:
            return r
    log.info("%s: request %s in the database: %s -> %s", task_id, "applied" if apply else "dry run", before, after)
    return _result(True, {"id": task_id, "before": before, "after": after, "request": after, "applied": bool(apply)})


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


COMMIT = re.compile(r"^[0-9a-fA-F]{7,64}$")   # a commit SHA, abbreviated or full (SHA-1 or SHA-256)


def commit_problem(ref_commit):
    """None, or why `ref_commit` is not a commit SHA (None: no commit given)."""
    if ref_commit is None or (isinstance(ref_commit, str) and COMMIT.match(ref_commit)):
        return None
    return f"--ref-commit {ref_commit!r} is not a commit SHA (7 to 64 hexadecimal digits)"


def mark_merged(project, task_id, apply=False, *, ref_commit=None, run=_run):
    """`ckp task merged` (PC-212): record that the result of an unmerged task was merged, as the label script of a consuming project did
    (scripts/mark_merged.py): the label `unmerged` swapped for `merged` in one edit; the issue stays open (`close_task` closes it).
    Refused for a task in any other state and for a `ref_commit` that is not a commit SHA. The merge commit is given back in the result
    (a label carries no detail). A dry run unless `apply`."""
    try:
        if (bad := commit_problem(ref_commit)):
            return _result(False, error=bad)
        src, short, tasks = _derived(project, run)
        number = int(src._number(task_id))
        t = next((t for t in tasks if t["number"] == number), None)
        if t is None:
            return _result(False, error=f"no task {task_id} in {project['repo']}")
        key = f"{short}-{number}"
        if t["stage"] != "unmerged":
            return _result(False, error=f"{key} is {t['stage']}; only an unmerged task can be marked merged")
        before = sorted(t["labels"])
        after = sorted((set(before) - {"unmerged"}) | {"merged"})
        data = {"id": key, "before": before, "after": after, "to": "merged", "ref_commit": ref_commit, "applied": bool(apply)}
        if apply:
            github.edit_labels(project["repo"], number, ["merged"], ["unmerged"], run=run)
        log.info("%s: merged %s: labels %s -> %s%s", key, "applied" if apply else "dry run", before, after,
                 f", merge commit {ref_commit}" if ref_commit else "")
        return _result(True, data)
    except Exception as e:  # noqa: BLE001
        log.exception("mark_merged failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


PRIORITY_STAGES = ("embryo", "released", "wip")   # the label orders what has not started; a running task may still be re-ranked
_BY = {"owner": "owner", "interactive": "interactive, on instruction"}
_REF = re.compile(r"^F-\d+$")


def _log_action(project, rec):
    from ckp.api import queue   # late: the action log lives in the viewer's API layer
    queue.log_action(project, rec)


def set_priority(project, task_id, priority, apply=False, *, by=None, ref=None, run=_run, log_action=_log_action, now=None):
    """`ckp task priority` (PC-196): set the priority label P1, P2 or P3 of a task by the owner, or by the interactive agent on the owner's
    instruction (`ref`, its F-number; owner, 2026-12-02), replacing any other priority label (never two); every other label is kept. Allowed
    for an embryo, a released and a WIP task. Refused: another value, another actor, `interactive` without `ref`, an unknown task, a task
    past WIP. A dry run unless `apply`; the result holds the labels before and after; an applied change is one line in the action log."""
    try:
        if priority not in M.PRIO:
            return _result(False, error=f"bad priority {priority!r}; one of {', '.join(M.PRIO)}")
        p = priority
        if by not in _BY:
            return _result(False, error=f"a priority is set by the owner or by the interactive agent on instruction, not by {by!r}")
        if by == "interactive" and not (isinstance(ref, str) and _REF.match(ref)):
            return _result(False, error="a priority set by the interactive agent needs --ref, the F-number of the owner's instruction (e.g. F-1262)")
        src, short, tasks = _derived(project, run)
        number = int(src._number(task_id))
        t = next((t for t in tasks if t["number"] == number), None)
        if t is None:
            return _result(False, error=f"no task {task_id} in {project['repo']}")
        key = f"{short}-{number}"
        if t["stage"] not in PRIORITY_STAGES:
            return _result(False, error=f"{key} is {t['stage']}; a priority is set only on a task that is {', '.join(PRIORITY_STAGES)}")
        add, remove = M.swap_priority(set(t["labels"]), p)
        before = sorted(t["labels"])
        after = sorted((set(before) - set(remove)) | set(add))
        data = {"id": key, "before": before, "after": after, "priority": p, "applied": bool(apply)}
        if apply and (add or remove):
            github.edit_labels(project["repo"], number, add, remove, run=run)
        if apply:
            log_action(project, dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="cli",
                                     action="task.priority", task=key, before=before, after=after, by=_BY[by],
                                     ref=ref if by == "interactive" else None, outcome="ok"))
        log.info("%s: priority %s %s by %s%s: labels %s -> %s", key, p, "applied" if apply else "dry run", _BY[by],
                 f" ({ref})" if by == "interactive" else "", before, after)
        return _result(True, data)
    except Exception as e:  # noqa: BLE001
        log.exception("set_priority failed")
        return _result(False, error=f"{type(e).__name__}: {e}")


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
