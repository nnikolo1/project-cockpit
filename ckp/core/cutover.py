"""`ckp cutover` (PC-200, ADR 0023): the cut-over of every project's tasks from the hosting service (the legacy store) to the workflow
database, and the switch of the per-project setting `task_store` (PC-197: `github` or `database`, default `github`, read at each use).

Subcommands, each a dry run unless `apply`, each writing one line with its before and after to the action log:
- `plan`: every project's legacy tasks (read-only) -> the import plan of `ckp task import`, the usage-ingest plan (both against a
  scratch copy of the database in memory) and the go/no-go checks; with `apply` the plan is written as a file with its digest. The owner
  approves a plan by its digest (`approve`: the file `<plan>.approved`).
- `rehearse`: the whole run against a copy of the live data in a throwaway folder (`ad.sandbox`); no live state is touched.
- `apply`: (a) go/no-go, (b) the freeze and the drain of the running Workers (a limit; on timeout abort), with a notice in each project's
  data folder, (c) the dated backup of each legacy export and of the database file, (d) the import and the usage ingest, (e) the
  verification, (f) a second import pass for what changed on the hosting service since (idempotent), (g) the numbering (the project
  setting `first`: the highest legacy issue number, open or closed, plus one), the switch of `task_store` to `database` and the
  Dispatcher's project keys (its names mapped to the registered shorts, the database's ids; the file backed up first), (h) the check of
  one Dispatcher firing from the database, then the freeze is lifted, (i) the report. A failure before (g) lifts the freeze and removes
  the new database (or puts the old file back); a failure from (g) on is the rollback.
- `rollback`: `task_store` back to `github` for every project, the Dispatcher's keys back to the names, the freeze lifted, the database
  kept for inspection.
- `schedule` (ckp/settings/jobs.py): a one-shot launchd job running `apply --scheduled` at a given time.

A project's settings are written and read under its registered name (PC-211), `name` in the plan; its `short` is its id in the database.

Deterministic, no model. Every effect goes through the injected adapter `ad` (ckp/adapters/cutover.py; the tests use a fake):
`projects(names)`, `legacy(project)` (the open issues), `highest(project)` (the highest issue number, open or closed), `logs()`,
`get_store(name)`, `set_store(name, value)`, `get_first(name)`, `set_first(name, value)`, `dispatcher_settings()` (the Dispatcher's
settings file), `freeze()`, `unfreeze(before)`, `running_workers()`, `notice_dir(project)`, `folder()`, `problems()`, `backup_run()`,
`live_release(project)`, `probe(conn, pid)`, `fire(db, project)`, `record(rec)`, `now()`, `sleep(s)`, `sandbox(folder, db)` (an adapter
over copies, with `db()`, the copy's database file). Results are `{ok, error, data}`.
"""
import datetime as dt
import hashlib
import json
import logging
import pathlib
import sqlite3

from ckp.core import legacy_import as LI
from ckp.core import legacy_tasks
from ckp.core import usage_ingest
from ckp.core import workflow as W
from ckp.store import io, taskdb

log = logging.getLogger("ckp.cutover")

GITHUB, DATABASE = "github", "database"
BACKUP_MAX_AGE_H = 24          # the backup job's last run must be younger than this
DRAIN_MINUTES = 60             # how long the freeze waits for the running Workers before it aborts
POLL_S = 30
SCHEDULED_WINDOW_H = 6         # a scheduled run starts only within this many hours after its time (the job is one-shot)
NOTICE = "cutover-freeze.md"   # the freeze notice in each project's data folder, for the projects' own sessions
FREEZE = "freeze.json"         # the freeze's own record in the cut-over folder: what to put back when it is lifted
KEYS = "dispatcher-keys.json"  # the record of the Dispatcher's mapped keys in the cut-over folder: what the rollback puts back


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


def _iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canon(body):
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)


def digest(body):
    return hashlib.sha256(_canon(body).encode()).hexdigest()


class Abort(Exception):
    """A step failed; the message names it."""


# --- the plan

def _scratch(db):
    """A database in memory: a copy of the file at `db` when it exists, else a fresh one (the live file is only read)."""
    p = pathlib.Path(db)
    if not p.exists():
        return taskdb.open_db(":memory:")
    mem = sqlite3.connect(":memory:", isolation_level=None)
    src = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        src.backup(mem)
    finally:
        src.close()
    mem.execute("PRAGMA foreign_keys=ON")
    return mem


def _summary(p):
    """The import plan without its task bodies (the plan file keeps the counts, the guesses and the ids)."""
    return {**{k: v for k, v in p.items() if k != "tasks"}, "task_ids": [t["task_id"] for t in p["tasks"]]}


def make_plan(ad, names=None, db=None, by="owner", ref=None, defaults=None, release=None, now=None):
    """The plan body: per project the import plan, the usage-ingest plan, the go/no-go checks as of now. Reads only."""
    now = now or ad.now()
    if not db:
        raise Abort("the plan needs --db, the workflow database file the cut-over writes")
    if by not in W.WRITERS:
        raise Abort(f"--by must be one of {', '.join(W.WRITERS)}")
    if by == "interactive" and not ref:
        raise Abort("--by interactive needs --ref, the F-number of the owner's instruction")
    projects = ad.projects(names)
    if not projects:
        raise Abort("no project to cut over: register one or name it with --projects")
    conn = _scratch(db)
    try:
        imports = {}
        for proj in projects:
            records = ad.legacy(proj)
            p = LI.plan(records, proj, conn, by, defaults, now)
            imports[proj["short"]] = dict(_summary(p), blockers=LI.blockers(p), legacy_digest=digest(records))
            if not LI.blockers(p):
                LI.apply_plan(conn, p, proj)   # into the scratch copy only, so that the usage plan sees the tasks
        r = usage_ingest.ingest(conn, *ad.logs(), apply=False)
        usage = r["data"] if r["ok"] else {"error": r["error"]}
    finally:
        conn.close()
    body = {"version": 1, "created": _iso(now), "db": str(db), "by": by, "ref": ref, "defaults": defaults or {},
            "release": release, "projects": [{k: p.get(k) for k in ("name", "short", "repo")} for p in projects],
            "imports": imports, "usage": usage}
    body["checks"] = gonogo(ad, body, None, now, planning=True)
    return body


def plan(ad, out=None, apply=False, **kw):
    try:
        body = make_plan(ad, **kw)
    except Abort as e:
        _record(ad, "plan", apply, {}, {}, "refused", str(e))
        return _result(False, None, str(e))
    d = digest(body)
    data = {"digest": d, "plan": body, "applied": False, "file": None}
    if apply:
        f = pathlib.Path(out) if out else pathlib.Path(ad.folder()) / f"plan-{body['created'].replace(':', '')}.json"
        io.atomic_write_json(f, {"digest": d, "plan": body}, indent=1)
        data.update(applied=True, file=str(f))
        log.info("cut-over plan written to %s, digest %s", f, d)
    _record(ad, "plan", apply, {}, {"digest": d, "file": data["file"]}, "ok")
    return _result(True, data)


def read_plan(path):
    """-> (body, digest); Abort when the file is unreadable or its body does not match its digest."""
    doc = io.read_json(path)
    if not isinstance(doc, dict) or not isinstance(doc.get("plan"), dict):
        raise Abort(f"{path} is not a cut-over plan")
    if digest(doc["plan"]) != doc.get("digest"):
        raise Abort(f"{path}: the plan does not match its digest (changed after it was written)")
    return doc["plan"], doc["digest"]


def approval_file(path):
    return pathlib.Path(f"{path}.approved")


def approve(ad, path, given, by, ref=None, apply=False):
    """The owner's approval of a plan by its digest: `<plan>.approved` (by the owner, or the IA on the owner's instruction)."""
    try:
        if by not in W.WRITERS or (by == "interactive" and not ref):
            raise Abort("a plan is approved by the owner, or by the interactive agent with --ref (the owner's instruction)")
        _, d = read_plan(path)
        if given != d:
            raise Abort(f"the digest given ({given}) is not the plan's ({d})")
    except Abort as e:
        _record(ad, "approve", apply, {}, {}, "refused", str(e))
        return _result(False, None, str(e))
    f = approval_file(path)
    before = io.read_json(f)
    rec = {"digest": d, "by": by, "ref": ref, "at": _iso(ad.now())}
    if apply:
        io.atomic_write_json(f, rec, indent=1)
    _record(ad, "approve", apply, {"approval": before}, {"approval": rec}, "ok")
    return _result(True, {"file": str(f), "approval": rec, "applied": apply})


# --- go/no-go (a)

def _check(name, ok, detail=""):
    return {"name": name, "ok": bool(ok), "detail": "" if ok else detail}


def _age_h(iso, now):
    try:
        t = W._time(iso)
    except (TypeError, ValueError):
        return None
    return (now - t).total_seconds() / 3600


def gonogo(ad, body, approved, now, planning=False):
    """The checks of (a) as [{name, ok, detail}]. `planning`: the approval is not looked at yet."""
    out = []
    db = pathlib.Path(body["db"])
    if db.exists():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                have = taskdb.version(c)
            finally:
                c.close()
            want = len(taskdb.migrations())
            out.append(_check("schema", have == want, f"{db}: schema version {have}, the code's is {want}"))
        except sqlite3.Error as e:
            out.append(_check("schema", False, f"{db}: {e}"))
    else:
        out.append(_check("schema", True))   # created at the current version by the import
    if not planning:
        d = digest(body)
        out.append(_check("approved", approved and approved.get("digest") == d,
                          f"the plan's digest {d} is not approved (`ckp cutover approve`)"))
    blocked = {pid: imp["blockers"] for pid, imp in body["imports"].items() if imp["blockers"]}
    out.append(_check("import", not blocked, "; ".join(f"{pid}: {'; '.join(b)}" for pid, b in blocked.items())))
    probs = ad.problems()
    out.append(_check("problems", not probs, "open problems: " + "; ".join(probs)))
    last, ok = ad.backup_run()
    age = _age_h(last, now) if last else None
    out.append(_check("backup", ok and age is not None and age < BACKUP_MAX_AGE_H,
                      f"the backup job's last run is {'missing' if age is None else f'{age:.1f} h old'}{'' if ok else ' or failed'};"
                      f" it must be younger than {BACKUP_MAX_AGE_H} h"))
    rel = body.get("release") or {}
    live = ad.live_release(rel.get("project")) if rel.get("project") else None
    out.append(_check("consumers", rel.get("tag") and live and _tag_key(live) >= _tag_key(rel["tag"]),
                      f"the consumers of task_store must be deployed: the plan names release {rel.get('tag')!r} of "
                      f"{rel.get('project')!r}, the live release is {live!r}"))
    stores = {p["name"]: ad.get_store(p["name"]) for p in body["projects"]}
    out.append(_check("not switched", all(v == GITHUB for v in stores.values()),
                      "task_store is database already for " + ", ".join(k for k, v in stores.items() if v != GITHUB)))
    return out


def _tag_key(tag):
    try:
        day, n = str(tag).lstrip("v").split("-")
        return (*map(int, day.split(".")), int(n))
    except ValueError:
        return (0,)


# --- the steps

def _conn(db):
    pathlib.Path(db).parent.mkdir(parents=True, exist_ok=True)
    return taskdb.open_db(db)


def import_all(conn, ad, body, now, records=None):
    """(d): the import and the usage ingest; -> ({pid: records}, numbers). Abort on a refusal."""
    records = records or {p["short"]: ad.legacy(p) for p in body["projects"]}
    out = {}
    for proj in body["projects"]:
        pid = proj["short"]
        p = LI.plan(records[pid], proj, conn, body["by"], body["defaults"], now)
        if b := LI.blockers(p):
            raise Abort(f"{pid}: import refused: {'; '.join(b)}")
        refused = LI.apply_plan(conn, p, proj)
        if refused:
            raise Abort(f"{pid}: the gate refused {len(refused)} write(s): {'; '.join(refused[:3])}")
        out[pid] = {"written": len(p["tasks"]), "present": len(p["present"])}
    r = usage_ingest.ingest(conn, *ad.logs(), apply=True)
    if not r["ok"]:
        raise Abort(f"usage ingest: {r['error']}")
    out["usage"] = {"jobs": len(r["data"]["jobs_to_add"]), "readings": sum(r["data"]["readings_to_add"].values())}
    return records, out


def verify(conn, ad, records):
    """(e): the problems as sentences; empty when the database holds what the legacy store holds."""
    bad = []
    for pid, recs in records.items():
        bad += [f"{pid}: {d}" for d in LI.compare(conn, pid, legacy_tasks.stage_counts(recs))]
        nums = {r["number"] for r in recs}
        parents = {(f"{pid}-{r['number']}", f"{pid}-{r['parent']}") for r in recs if r["parent"] in nums}
        have = set(conn.execute("SELECT task_id, parent_id FROM task WHERE project_id=? AND parent_id IS NOT NULL", (pid,)))
        bad += [f"{pid}: parent of {a} ({b}) missing" for a, b in sorted(parents - have)]
        blocks = {(f"{pid}-{b}", f"{pid}-{r['number']}") for r in recs for b in r["blocked_by"] if b in nums}
        have = set(conn.execute("SELECT task1_id, task2_id FROM task_dependency"))
        bad += [f"{pid}: {a} blocks {b} missing" for a, b in sorted(blocks - have)]
        legacy = sorted(f"{pid}-{r['number']}" for r in recs if r["stage"] == "released")
        for source, got in ad.probe(conn, pid).items():
            if sorted(got) != legacy:
                bad.append(f"{pid}: {source} returns {sorted(got)} as released, the legacy store {legacy}")
    ic = [r[0] for r in conn.execute("PRAGMA integrity_check")]
    if ic != ["ok"]:
        bad.append(f"integrity_check: {'; '.join(map(str, ic[:3]))}")
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk:
        bad.append(f"foreign_key_check: {len(fk)} row(s), first {fk[0]}")
    return bad


def second_pass(conn, ad, body, records, now):
    """(f): the issues created or changed on the hosting service since the first read: new ones imported, a changed stage moved
    along the transitions. Idempotent: a second call finds nothing. -> ({pid: records}, {pid: {"new": n, "moved": [..]}})."""
    fresh, done = {}, {}
    g = LI._graph(conn)
    for proj in body["projects"]:
        pid = proj["short"]
        recs = ad.legacy(proj)
        fresh[pid] = recs
        p = LI.plan(recs, proj, conn, body["by"], body["defaults"], now)
        if b := LI.blockers(p):
            raise Abort(f"{pid}: second pass refused: {'; '.join(b)}")
        refused = LI.apply_plan(conn, p, proj)
        moved, new = [], {t["task_id"] for t in p["tasks"]}
        for r in recs:
            tid = f"{pid}-{r['number']}"
            if tid in new:
                continue
            have = conn.execute("SELECT state FROM task_state WHERE task_id=?", (tid,)).fetchone()
            if have is None or have[0] == r["stage"]:
                continue
            path = LI._path(g, have[0], r["stage"])
            if path is None:
                refused.append(f"{tid}: no legal path from {have[0]} to {r['stage']}")
                continue
            frm = have[0]
            for s in path:
                x = W.move(conn, tid, s, LI._actor(g, frm, s, body["by"]), f"cut-over second pass: legacy stage {r['stage']}", _iso(now))
                if not x["ok"]:
                    refused.append(f"{tid} {frm} -> {s}: {x['error']}")
                    break
                frm = s
            moved.append(f"{tid}: {have[0]} -> {r['stage']}")
        if refused:
            raise Abort(f"{pid}: second pass: {'; '.join(refused[:3])}")
        done[pid] = {"new": len(new), "moved": moved}
    return fresh, done


# --- the freeze (b)

def _freeze_file(ad):
    return pathlib.Path(ad.folder()) / FREEZE


def freeze(ad, body, now):
    before = ad.freeze()
    io.atomic_write_json(_freeze_file(ad), {"before": before, "at": _iso(now), "projects": body["projects"]}, indent=1)
    for p in body["projects"]:
        io.atomic_write_text(pathlib.Path(ad.notice_dir(p)) / NOTICE,
                             f"# Cut-over freeze since {_iso(now)}\n\nThe tasks of {p['name']} move from the hosting service to the "
                             "workflow database. The Dispatcher starts no new Worker; do not file, release or move tasks until this "
                             "file is gone.\n")
    return before


def lift(ad):
    """Lift the freeze when one is recorded: the Dispatcher's switch back as it was, the notices removed. -> what was lifted or None."""
    f = _freeze_file(ad)
    rec = io.read_json(f)
    if not isinstance(rec, dict):
        return None
    ad.unfreeze(rec.get("before"))
    for p in rec.get("projects") or []:
        (pathlib.Path(ad.notice_dir(p)) / NOTICE).unlink(missing_ok=True)
    f.unlink(missing_ok=True)
    log.info("cut-over freeze lifted")
    return rec


# --- the numbering and the Dispatcher's keys (g)

def numbering(ad, projects):
    """The setting `first` of each project: its highest legacy issue number, open or closed, plus one; the closed legacy tasks are not
    imported but keep their numbers, so no new task takes one of them. -> the step's detail."""
    out = []
    for p in projects:
        want = ad.highest(p) + 1
        if ad.get_first(p["name"]) != want:
            r = ad.set_first(p["name"], want)
            if not r["ok"]:
                raise Abort(f"{p['name']}: first not set: {r['error']}")
        out.append(f"{p['name']} {want}")
    return "first = " + ", ".join(out)


def _keys_file(ad):
    return pathlib.Path(ad.folder()) / KEYS


def map_keys(ad, projects, now):
    """The Dispatcher's project keys (`projects[].short` of its settings file): a project of the plan listed under its registered name is
    listed under its short, the database's id, from now on. The file is backed up into the cut-over folder first and the mapping recorded
    for `restore_keys`; the file's other keys (the freeze switch among them) stay as they are. -> the step's detail."""
    f = pathlib.Path(ad.dispatcher_settings())
    data = io.read_json(f, None)
    listed = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(listed, list):
        return f"{f} lists no projects: no key to map"
    to = {p["name"]: p["short"] for p in projects if p["name"] != p["short"]}
    done = {e["short"]: to[e["short"]] for e in listed if isinstance(e, dict) and e.get("short") in to}
    new = [dict(e, short=to[e["short"]]) if isinstance(e, dict) and e.get("short") in to else e for e in listed]
    keys = [e.get("short") for e in new if isinstance(e, dict)]
    if len(keys) != len(set(keys)):
        raise Abort(f"{f}: the keys {done} would list a project twice")
    unlisted = [p["name"] for p in projects if p["short"] not in keys]
    tail = f"; not served by the Dispatcher: {', '.join(unlisted)}" if unlisted else ""
    if not done:
        return f"{f}: no project of the plan is listed under its name{tail}"
    backup = pathlib.Path(ad.folder()) / "backup" / f"dispatcher-settings-{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    io.atomic_write_text(backup, io.read_text(f))
    rec = io.read_json(_keys_file(ad), None)
    earlier = rec["map"] if isinstance(rec, dict) and isinstance(rec.get("map"), dict) else {}
    io.atomic_write_json(_keys_file(ad), {"file": str(f), "backup": str(backup), "at": _iso(now), "map": {**earlier, **done}}, indent=1)
    io.atomic_write_json(f, {**data, "projects": new}, indent=1)
    log.info("the Dispatcher's keys in %s mapped: %s (backup %s)", f, done, backup)
    return f"{', '.join(f'{a} -> {b}' for a, b in done.items())} in {f}, backup {backup}{tail}"


def restore_keys(ad, names=None):
    """The way back of `map_keys`: the keys of the mapped projects (every one, or those in `names`) in the Dispatcher's settings file back
    to their names; the file's other keys stay as they are now. The record goes when nothing mapped is left. -> the names put back."""
    kf = _keys_file(ad)
    rec = io.read_json(kf, None)
    if not isinstance(rec, dict) or not isinstance(rec.get("map"), dict):
        return []
    back = {name: short for name, short in rec["map"].items() if names is None or name in names}
    f = pathlib.Path(rec["file"])
    data = io.read_json(f, None)
    if back and isinstance(data, dict) and isinstance(data.get("projects"), list):
        name_of = {short: name for name, short in back.items()}
        data["projects"] = [dict(e, short=name_of[e["short"]]) if isinstance(e, dict) and e.get("short") in name_of else e
                            for e in data["projects"]]
        io.atomic_write_json(f, data, indent=1)
        log.info("the Dispatcher's keys in %s put back: %s", f, ", ".join(back))
    left = {n: s for n, s in rec["map"].items() if n not in back}
    if left:
        io.atomic_write_json(kf, dict(rec, map=left), indent=1)
    else:
        kf.unlink(missing_ok=True)
    return sorted(back)


def drain(ad, minutes):
    """Wait until no Worker runs; Abort after `minutes`."""
    end = ad.now() + dt.timedelta(minutes=minutes)
    while running := ad.running_workers():
        if ad.now() >= end:
            raise Abort(f"the running Workers did not finish within {minutes} min: {', '.join(running)}")
        ad.sleep(POLL_S)


# --- the run

def run(ad, body, now, data, step, live=True, drain_minutes=DRAIN_MINUTES):
    """(b)-(i) on `ad`; `live=False` (the rehearsal): no freeze, no backup. -> the report's path. Abort or rollback on failure."""
    db = pathlib.Path(body["db"])
    existed = db.exists()
    saved = None
    switched = []
    try:
        if live:
            freeze(ad, body, now)
            step("freeze", True, "the Dispatcher starts no new Worker; notices written")
            drain(ad, drain_minutes)
            step("drain", True, "no Worker runs")
        exports = {p["short"]: ad.legacy(p) for p in body["projects"]}   # the export the import reads, after the drain
        if live:
            stamp = now.strftime("%Y%m%dT%H%M%SZ")
            for pid, recs in exports.items():
                io.atomic_write_json(pathlib.Path(ad.folder()) / "backup" / f"{pid}-legacy-{stamp}.json", recs, indent=1)
            saved = LI.backup(db, now)
            step("backup", True, f"legacy exports and {saved or 'no database file yet'}")
        conn = _conn(db)
        try:
            records, counts = import_all(conn, ad, body, now, exports)
            data["imported"] = counts
            step("import", True, json.dumps(counts, sort_keys=True))
            bad = verify(conn, ad, records)
            if bad:
                raise Abort("verification: " + "; ".join(bad))
            step("verify", True)
            records, again = second_pass(conn, ad, body, records, now)
            data["second_pass"] = again
            if any(v["new"] or v["moved"] for v in again.values()):
                bad = verify(conn, ad, records)
                if bad:
                    raise Abort("verification after the second pass: " + "; ".join(bad))
            step("second pass", True, json.dumps(again, sort_keys=True))
            data["counts"] = {pid: legacy_tasks.stage_counts(r) for pid, r in records.items()}
        finally:
            conn.close()
    except (Abort, sqlite3.Error, OSError, taskdb.TooNew) as e:
        _undo(ad, db, existed, saved, live)
        step("aborted", False, f"{e}; the freeze is lifted, the new database removed; the legacy store was never changed")
        raise Abort(str(e)) from e
    try:
        step("numbering", True, numbering(ad, body["projects"]))
        for p in body["projects"]:
            r = ad.set_store(p["name"], DATABASE)
            if not r["ok"]:
                raise Abort(f"{p['name']}: task_store not set: {r['error']}")
            switched.append(p["name"])
        step("switch", True, f"task_store = database for {', '.join(switched)}")
        step("keys", True, map_keys(ad, body["projects"], now))
        for p in body["projects"]:
            ok, detail = ad.fire(str(db), p)
            if not ok:
                raise Abort(f"{p['name']}: the Dispatcher's firing does not read the database: {detail}")
        step("check", True, "the commands and a Dispatcher firing read the tasks from the database, each under its own key")
    except (Abort, sqlite3.Error, OSError) as e:
        back = rollback_stores(ad, body["projects"])
        keys = restore_keys(ad, [p["name"] for p in body["projects"]])   # an earlier cut-over's projects keep their keys
        if live:
            lift(ad)
        step("rolled back", False, f"{e}; task_store back to github for {', '.join(back) or 'none'}; the Dispatcher's keys back to "
                                   f"the names for {', '.join(keys) or 'none'}")
        raise Abort(str(e)) from e
    if live:
        lift(ad)
        step("unfreeze", True)
    return report(ad, body, data, live)


def _undo(ad, db, existed, saved, live):
    if live:
        lift(ad)
    if existed and saved:
        pathlib.Path(saved).replace(db)
    elif not existed:
        for suffix in ("", "-wal", "-shm", "-journal"):
            pathlib.Path(f"{db}{suffix}").unlink(missing_ok=True)


def rollback_stores(ad, projects):
    back = []
    for p in projects:
        if ad.get_store(p["name"]) != GITHUB:
            r = ad.set_store(p["name"], GITHUB)
            if r["ok"]:
                back.append(p["name"])
            else:
                log.error("%s: task_store not set back: %s", p["name"], r["error"])
    return back


def report(ad, body, data, live):
    lines = [f"# Cut-over {'report' if live else 'rehearsal'} {_iso(ad.now())}", "",
             f"Plan {digest(body)}, database {body['db']}.", "", "| project | " + " | ".join(legacy_tasks.L.STAGES) + " |",
             "|---|" + "---|" * len(legacy_tasks.L.STAGES)]
    for pid, c in (data.get("counts") or {}).items():
        lines.append(f"| {pid} | " + " | ".join(str(c.get(s, 0)) for s in legacy_tasks.L.STAGES) + " |")
    lines += ["", f"Imported: `{json.dumps(data.get('imported'), sort_keys=True)}`",
              f"Second pass: `{json.dumps(data.get('second_pass'), sort_keys=True)}`", "", "## Steps", ""]
    lines += [f"- {s['step']}: {'ok' if s['ok'] else 'FAILED'} {s['detail']}".rstrip() for s in data["steps"]]
    lines += ["", "## The way back", "",
              "`ckp cutover rollback --apply` sets `task_store` back to `github` for every project, puts the Dispatcher's project keys"
              " back to the names (the backup of its settings file is in the cut-over folder) and lifts any freeze; the database file is"
              " kept for inspection, and so is the setting `first`, which only the database store reads. The legacy store was never"
              " written to.", ""]
    f = pathlib.Path(ad.folder()) / f"{'report' if live else 'rehearsal'}-{_iso(ad.now()).replace(':', '')}.md"
    io.atomic_write_text(f, "\n".join(lines))
    return str(f)


def _steps():
    data = {"steps": []}

    def step(name, ok=True, detail=""):
        data["steps"].append({"step": name, "ok": ok, "detail": detail})
        (log.info if ok else log.error)("cut-over %s: %s %s", name, "ok" if ok else "failed", detail)
    return data, step


def apply(ad, plan_path, apply=False, scheduled=False, at=None, drain_minutes=DRAIN_MINUTES):
    """The cut-over of an approved plan; without `apply` only the go/no-go. `scheduled`: the run of the one-shot job at `at`."""
    now = ad.now()
    data, step = _steps()
    stores = {}
    try:
        body, d = read_plan(plan_path)
        data["digest"] = d
        stores = {p["name"]: ad.get_store(p["name"]) for p in body["projects"]}
        if scheduled:
            t = W._time(at) if at else None
            if t is None or not (t <= now < t + dt.timedelta(hours=SCHEDULED_WINDOW_H)):
                raise Abort(f"not the scheduled time: the job is for {at}, now is {_iso(now)}")
        checks = gonogo(ad, body, io.read_json(approval_file(plan_path)), now)
        data["checks"] = checks
        bad = [c for c in checks if not c["ok"]]
        if bad:
            raise Abort("no go: " + "; ".join(f"{c['name']}: {c['detail']}" for c in bad))
        step("go/no-go", True)
        if not apply:
            step("dry run: nothing changed")
            _record(ad, "apply", False, {"task_store": stores}, {"task_store": stores}, "ok")
            return _result(True, dict(data, applied=False))
        data["report"] = run(ad, body, now, data, step, True, drain_minutes)
    except Abort as e:
        if scheduled:
            io.atomic_write_json(pathlib.Path(ad.folder()) / "scheduled-run.json", {"at": _iso(now), "ok": False, "reason": str(e)}, indent=1)
        after = {p: ad.get_store(p) for p in stores}
        _record(ad, "apply", apply, {"task_store": stores}, {"task_store": after}, "failed", str(e))
        return _result(False, dict(data, applied=apply), str(e))
    if scheduled:
        io.atomic_write_json(pathlib.Path(ad.folder()) / "scheduled-run.json", {"at": _iso(now), "ok": True, "report": data["report"]}, indent=1)
    _record(ad, "apply", True, {"task_store": stores}, {"task_store": {p: ad.get_store(p) for p in stores}}, "ok", data["report"])
    return _result(True, dict(data, applied=True))


def rehearse(ad, plan_path, folder, apply=False):
    """The whole run against a copy of the live data in `folder` (a throwaway): `ad.sandbox(folder)` copies the database file and the
    settings there; the legacy store and the logs are only read. Live state is never touched."""
    data, step = _steps()
    try:
        body, d = read_plan(plan_path)
    except Abort as e:
        _record(ad, "rehearse", apply, {}, {}, "refused", str(e))
        return _result(False, None, str(e))
    data.update(digest=d, folder=str(folder))
    if not apply:
        step("dry run: the rehearsal would copy the database and the settings to the folder and run the cut-over there")
        _record(ad, "rehearse", False, {}, {}, "ok")
        return _result(True, dict(data, applied=False))
    box = ad.sandbox(folder, body["db"])
    body = dict(body, db=str(box.db()))
    try:
        data["report"] = run(box, body, box.now(), data, step, live=False)
        ok, error = True, None
    except Abort as e:
        ok, error = False, str(e)
    _record(ad, "rehearse", True, {}, {"folder": str(folder), "report": data.get("report")}, "ok" if ok else "failed", error)
    return _result(ok, dict(data, applied=True), error)


def _mapped(ad, names):
    rec = io.read_json(_keys_file(ad), None)
    keys = rec.get("map") if isinstance(rec, dict) and isinstance(rec.get("map"), dict) else {}
    return {n: s for n, s in keys.items() if names is None or n in names}


def rollback(ad, names=None, apply=False):
    projects = ad.projects(names)
    named = [p["name"] for p in projects] if names else None
    before = {p["name"]: ad.get_store(p["name"]) for p in projects}
    frozen = io.read_json(_freeze_file(ad)) is not None
    keys = _mapped(ad, named)
    if not apply:
        _record(ad, "rollback", False, {"task_store": before, "frozen": frozen, "keys": keys},
                {"task_store": before, "frozen": frozen, "keys": keys}, "ok")
        return _result(True, {"applied": False, "task_store": before, "frozen": frozen, "keys": keys,
                              "would": [p for p, v in before.items() if v != GITHUB]})
    back = rollback_stores(ad, projects)
    restored = restore_keys(ad, named)
    lifted = lift(ad) is not None
    after = {p["name"]: ad.get_store(p["name"]) for p in projects}
    ok = all(v == GITHUB for v in after.values())
    _record(ad, "rollback", True, {"task_store": before, "frozen": frozen, "keys": keys},
            {"task_store": after, "frozen": False, "keys": _mapped(ad, named)}, "ok" if ok else "failed")
    return _result(ok, {"applied": True, "set_back": back, "keys_restored": restored, "lifted": lifted, "task_store": after},
                   None if ok else "task_store could not be set back for " + ", ".join(p for p, v in after.items() if v != GITHUB))


def _record(ad, sub, applied, before, after, outcome, detail=None):
    rec = dict(t=_iso(ad.now()), source="cutover", action=f"cutover.{sub}", applied=bool(applied), before=before, after=after,
               outcome=outcome, **({"detail": detail} if detail else {}))
    try:
        ad.record(rec)
    except OSError as e:
        log.error("the action log line of cutover %s was not written: %s", sub, e)
