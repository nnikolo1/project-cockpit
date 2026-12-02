"""PC-189: rebuild the Workers' image from the repository and bring the container up on it (spec 4m), or roll back to the previous one.

`rebuild(rt, read_state, repo, ...)` is the one function behind `ckp queue image rebuild` (`rollback(...)` behind its `--rollback`).
Both are dry runs unless `apply`. They refuse while the Dispatcher's state names a running Worker or cannot be read. The rebuild makes a
temporary build context of the files the Containerfile copies plus the agent binary taken from the running container (or, when it does
not run, from the image), never downloaded, and checks that the binary runs (`--version`); it tags the current images `<name>:previous`,
builds the base image and then every project's image whose recipe exists, removes the container (the state read again just before) so
that the Dispatcher's next firing creates it on the new image (3k), and writes one line with before and after to the action log. The
proxy is not touched. Every container call goes through the Runtime (`rt`), whose tool calls are injectable. Returns a Result.
"""
import datetime as dt
import logging
import os
import shutil
import tempfile

from ckp.queue.runtime import ContainerError
from ckp.settings import service
from ckp.store import io

log = logging.getLogger("ckp.queue.image_rebuild")

CONTAINERFILE = os.path.join("dispatcher", "image", "Containerfile")
BINARY = "claude"   # the name the Containerfile copies the agent's binary from, at the context's root
PROXY = "not touched (a deployed change to the proxy goes live with `ckp queue proxy restart`)"


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


def _refusal(reason, data=None):
    log.warning("image rebuild refused: %s", reason)
    return _result(False, data, f"refused: {reason}")


def previous(ref):
    """`<name>:previous` of an image reference `<name>:<tag>`."""
    return f"{ref.rsplit(':', 1)[0]}:previous"


def context_files(repo):
    """The repository paths the Containerfile copies (its COPY sources, the binary excepted) and the Containerfile itself."""
    with open(os.path.join(repo, CONTAINERFILE)) as f:
        text = f.read()
    out = [CONTAINERFILE]
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0].upper() == "COPY":
            out += [p for p in parts[1:-1] if not p.startswith("--") and p != BINARY and p not in out]
    return out


def make_context(repo, files, binary, into):
    """Copy `files` (repository paths) and the binary (to the root, as `claude`) into the folder `into`."""
    for rel in files:
        src, dst = os.path.join(repo, rel), os.path.join(into, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(src, dst)
    shutil.copy2(binary, os.path.join(into, BINARY))
    os.chmod(os.path.join(into, BINARY), 0o755)


def projects(rt):
    """The projects with an image recipe (`<recipes_dir>/<project>/Containerfile`), sorted."""
    d = rt.cfg.recipes_dir
    names = sorted(os.listdir(d)) if os.path.isdir(d) else []
    return [p for p in names if os.path.isfile(os.path.join(d, p, "Containerfile"))]


def _workers(read_state):
    """(names of the running Workers, None) or (None, the reason the state cannot be read)."""
    try:
        workers = read_state()["workers"]
        if not isinstance(workers, dict):
            raise ValueError("`workers` is not an object")
    except Exception as e:  # noqa: BLE001 - whatever the reason, an unreadable state means: cannot tell whether a Worker runs
        return None, f"the Dispatcher's state cannot be read ({type(e).__name__}: {e})"
    return sorted(workers), None


def _checks(read_state, by, ref, apply, action_log):
    """The refusal common to the rebuild and the rollback, or None."""
    if apply or by is not None:
        if by not in service.BY:
            return _refusal(f"a rebuild is made by the owner or by the interactive agent on instruction, not by {by!r}")
        if by == "interactive" and not (isinstance(ref, str) and service._REF.match(ref)):
            return _refusal("an interactive rebuild needs --ref, the F-number of the owner's instruction (for example F-1262)")
    if apply and not action_log:
        return _refusal("no action log to record the rebuild in: register a project or pass the log's path")
    names, why = _workers(read_state)
    if why:
        return _refusal(why)
    if names:
        return _refusal(f"Workers are running: {', '.join(names)}", {"workers": names})
    return None


def _images(rt):
    return [rt.cfg.image] + [rt.image_for(p) for p in projects(rt)]


def _bring_up(rt, read_state):
    """Remove the container so that the Dispatcher's next firing starts it on the current `:latest` image; only when, read again just
    before, no Worker runs. Returns what was done, as text."""
    names, why = _workers(read_state)
    if why or names:
        return f"kept on the old image: {why or 'Workers started meanwhile: ' + ', '.join(names)}; remove it when no Worker runs"
    if rt.state() is None:
        return "none existed; the Dispatcher's next firing creates it on the new image"
    rt.remove_container()
    return "removed; the Dispatcher's next firing creates it on the new image"


def _log(action, by, ref, now, before, after, ok, error, action_log, data):
    rec = dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="queue", action=action,
               before=before, after=after, by=service.BY[by], ref=ref if by == "interactive" else None, outcome="ok" if ok else "failed",
               error=error)
    data.update(before=before, after=after, action_log=str(action_log))
    try:
        io.append_jsonl(action_log, rec)
    except OSError as e:
        log.error("%s not written to the action log %s: %s", action, action_log, e)
        data["action_log_error"] = str(e)
    return _result(ok, data, error)


def rebuild(rt, read_state, repo, *, by=None, ref=None, apply=False, action_log=None, now=None):
    """Rebuild the base image and the projects' images from `repo` (a dry run unless `apply`). `by`: "owner" or "interactive" (with
    `ref`), required when `apply`; `action_log`: the file the applied rebuild is logged to."""
    if refused := _checks(read_state, by, ref, apply, action_log):
        return refused
    try:
        files = context_files(repo)
    except OSError as e:
        return _refusal(f"no Containerfile in {repo} ({e})")
    missing = [f for f in files if not os.path.exists(os.path.join(repo, f))]
    if missing:
        return _refusal(f"the Containerfile copies files the repository lacks: {', '.join(missing)}")
    refs = _images(rt)
    try:
        ids = {r: rt.image_id(r) for r in refs}
        container = rt.state()
        running = rt.running()   # PC-190: the probe the proxy restart's check uses
    except ContainerError as e:
        return _refusal(f"the images or the container cannot be read ({e})")
    plan = {"context": files + [BINARY], "binary_from": f"the running container {running}" if running else f"the image {rt.cfg.image}",
            "build": refs, "previous": [previous(r) for r in refs if ids[r]], "container": container, "proxy": PROXY}
    if not apply:
        return _result(True, {"dry_run": True, "rebuilt": False, "before": {"images": ids}, "plan": plan})

    before, data = {"images": ids, "claude": None}, {"dry_run": False, "rebuilt": False, "plan": plan, "proxy": PROXY}
    done = lambda ok, after, error=None: _log("queue.image.rebuild", by, ref, now, before, after, ok, error, action_log, data)  # noqa: E731
    ctx, pick = tempfile.mkdtemp(prefix="ckp-image-"), None
    try:
        try:
            os.makedirs(rt.cfg.area, exist_ok=True)
            pick = tempfile.mkdtemp(prefix=".image-rebuild-", dir=rt.cfg.area)
            os.chmod(pick, 0o777)  # the area's bind mount shows it root-owned in the guest
            version = rt.copy_claude_out(pick)
            make_context(repo, files, os.path.join(pick, BINARY), ctx)
        except (ContainerError, OSError, ValueError) as e:
            return done(False, None, f"the build context could not be made ({e}); nothing was built")
        before["claude"] = data["claude"] = version
        tagged, built = [], []
        try:
            for r in refs:
                if ids[r]:
                    rt.tag_image(r, previous(r))
                    tagged.append(r)
            rt.build_image(ctx)
            built.append(refs[0])
            for p in projects(rt):
                built.append(rt.build_project_image(p))
        except ContainerError as e:
            for r in built:   # the `:latest` tags go back to the old images; the container is left as it is
                if r in tagged:
                    rt.tag_image(previous(r), r)
            log.error("image build failed: %s", e)
            return done(False, None, f"{e}; the `:latest` tags point to the old images again and the container is untouched")
        after = {"images": {r: rt.image_id(r) for r in refs}, "claude": version}
        data["rebuilt"] = True
        after["container"] = data["container"] = _bring_up(rt, read_state)
        ok = after["container"].startswith(("removed", "none"))
        log.info("images rebuilt: %s; container %s", after["images"], after["container"])
        return done(ok, after, None if ok else "the images are built, but the container still runs the old image (Workers run)")
    except ContainerError as e:
        return done(False, None, f"{e} (after the build)")
    finally:
        shutil.rmtree(ctx, ignore_errors=True)
        if pick:
            shutil.rmtree(pick, ignore_errors=True)


def rollback(rt, read_state, *, by=None, ref=None, apply=False, action_log=None, now=None):
    """Point every `:latest` tag that has a `:previous` image back at it and bring the container up on it (a dry run unless `apply`)."""
    if refused := _checks(read_state, by, ref, apply, action_log):
        return refused
    refs = _images(rt)
    try:
        ids = {r: rt.image_id(r) for r in refs}
        prev = {r: rt.image_id(previous(r)) for r in refs}
        container = rt.state()
    except ContainerError as e:
        return _refusal(f"the images or the container cannot be read ({e})")
    back = [r for r in refs if prev[r]]
    if not prev[rt.cfg.image]:
        return _refusal(f"there is no {previous(rt.cfg.image)} image to roll back to")
    plan = {"retag": {previous(r): r for r in back}, "container": container, "proxy": PROXY}
    if not apply:
        return _result(True, {"dry_run": True, "rolled_back": False, "before": {"images": ids}, "plan": plan})
    data = {"dry_run": False, "rolled_back": False, "plan": plan, "proxy": PROXY}
    try:
        for r in back:
            rt.tag_image(previous(r), r)
        data["rolled_back"] = True
        after = {"images": {r: rt.image_id(r) for r in refs}}
        after["container"] = data["container"] = _bring_up(rt, read_state)
    except ContainerError as e:
        return _log("queue.image.rollback", by, ref, now, {"images": ids}, None, False, str(e), action_log, data)
    ok = after["container"].startswith(("removed", "none"))
    return _log("queue.image.rollback", by, ref, now, {"images": ids}, after, ok,
                None if ok else "the tags are back, but the container still runs the newer image (Workers run)", action_log, data)
