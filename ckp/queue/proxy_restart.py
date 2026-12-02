"""PC-174: restart the host proxy while no Worker runs, so that a deployed change to the proxy goes live (spec 4d; the proxy runs the code
it started with, and a deploy restarts only the viewer).

`restart(probes, by=..., apply=...)` is the one function behind `ckp queue proxy restart` (and, later, the page). It is a dry run unless
`apply`. It refuses while the Dispatcher's state names a running Worker, while several processes hold the proxy's socket, and when the
state cannot be read. PC-188: an open connection on the proxy's own socket does not refuse it when no Worker runs: the Workers' only path
is that connection (the container tool's forwarder of the mounted socket keeps one open while the container runs), and no Worker uses it;
the number seen is reported. It finds the proxy by its socket (the process group of the process that listens on it), so a proxy the state does
not know is found too; it stops that group with the Dispatcher's `stop_proxy`, starts a new proxy with its `start_proxy`, records the new
pid in the state (the Dispatcher then manages it, 4d), then checks the path end to end (PC-188): from inside the container a
`GET /health` to the relay's loopback address must reach the new proxy (its start time not before the restart), within a few attempts;
otherwise the result is an error that names the command restarting the relay (the container itself is never restarted here). It writes
one line with before, after and the check to the action log. Returns a Result.
"""
import datetime as dt
import json
import logging
import os
import time
from dataclasses import dataclass

from ckp.queue import core
from ckp.queue.host import _cmd
from ckp.settings import service
from ckp.store import io

log = logging.getLogger("ckp.queue.proxy_restart")

CHECK_ATTEMPTS = 5      # PC-188: the requests through the relay after the restart, ...
CHECK_PAUSE = 2         # ... seconds apart


def _result(ok, data=None, error=None):
    return {"ok": ok, "error": error, "data": data}


@dataclass
class Probes:
    """What `restart` reads and does outside; tests inject fakes, `real_probes` builds the host's."""
    read_state: object          # () -> the Dispatcher's state dict; raises when it cannot be read
    holders: object             # () -> {pid: open descriptors on the socket} (see HostProbes.socket_holders); None if it cannot tell
    listening: object          # () -> bool, the socket accepts a connection
    group: object               # (pid) -> its process group id
    started_at: object          # (pid) -> the process's start time as text, or None
    stop: object                # (pgid) -> bool, True when the group is gone and the socket no longer listens (core.stop_proxy)
    start: object               # () -> pid of the new proxy (core.start_proxy); raises when it does not listen
    record: object              # (pid or None) -> None: the proxy's pid in the Dispatcher's state
    health: object              # () -> the body of GET /health through the relay inside the container (raises when it fails), or None
                                #       when no container runs (no path to check)
    relay_restart: str          # the command that restarts the relay inside the container, named when the check fails
    wait: object = time.sleep   # (seconds) -> None, between the check's attempts


def _refusal(reason, data=None):
    log.warning("proxy restart refused: %s", reason)
    return _result(False, data, f"refused: {reason}")


def restart(probes, *, by=None, ref=None, apply=False, action_log=None, now=None):
    """Restart the proxy (a dry run unless `apply`). `by`: "owner" or "interactive" (with `ref`, the F-number of the owner's
    instruction), required when `apply`; `action_log`: the file the applied restart is logged to."""
    if apply or by is not None:
        if by not in service.BY:
            return _refusal(f"a restart is made by the owner or by the interactive agent on instruction, not by {by!r}")
        if by == "interactive" and not (isinstance(ref, str) and service._REF.match(ref)):
            return _refusal("an interactive restart needs --ref, the F-number of the owner's instruction (for example F-1262)")
    if apply and not action_log:
        return _refusal("no action log to record the restart in: register a project or pass the log's path")
    try:
        st = probes.read_state()
        workers = st["workers"]
        if not isinstance(workers, dict):
            raise ValueError("`workers` is not an object")
    except Exception as e:  # noqa: BLE001 - whatever the reason, an unreadable state means: cannot tell whether a Worker runs
        return _refusal(f"the Dispatcher's state cannot be read ({type(e).__name__}: {e})")
    if workers:
        names = ", ".join(f"{u} ({w.get('task_id', '?') if isinstance(w, dict) else '?'})" for u, w in sorted(workers.items()))
        return _refusal(f"Workers are running: {names}", {"workers": sorted(workers)})
    held = probes.holders()
    if held is None:
        return _refusal("the processes holding the proxy's socket cannot be read on this host")
    if not held:
        if probes.listening():
            return _refusal("the socket listens but no process holding it was found")
        return _result(True, {"dry_run": not apply, "restarted": False, "before": None, "after": None,
                              "plan": "no proxy listens on the socket; nothing to restart (the Dispatcher starts it when it is needed)"})
    if len(held) > 1:
        return _refusal(f"several processes hold the proxy's socket (pids {', '.join(map(str, sorted(held)))}): "
                        "connections are open or more than one proxy runs", {"holders": held})
    (pid, n), = held.items()
    connections = n - 1   # no Worker runs: an open connection is the forwarder's idle one, not a Worker's (PC-188)
    try:
        pgid = probes.group(pid)
    except OSError as e:
        return _refusal(f"the process group of the listener {pid} cannot be read ({e})")
    known = (st.get("proxy") or {}).get("pid")
    before = {"pid": pgid, "listener": pid, "started": probes.started_at(pgid), "in_state": known == pgid, "connections": connections}
    plan = (f"stop the proxy's process group {pgid} (listener {pid}, started {before['started'] or 'at an unknown time'}"
            f"{'' if before['in_state'] else ', not in the Dispatcher state' + (f' (the state names {known})' if known else '')}; "
            f"{connections} open connection(s) on its socket, no Worker runs), then start a new proxy with the Dispatcher's arguments, "
            "then check from inside the container that GET /health through the relay reaches the new proxy "
            f"({CHECK_ATTEMPTS} attempts, {CHECK_PAUSE}s apart; skipped when no container runs)")
    if not apply:
        return _result(True, {"dry_run": True, "restarted": False, "before": before, "after": None, "plan": plan})

    def logged(ok, after, error=None, check=None, restarted=None):
        rec = dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="queue", action="queue.proxy.restart",
                   before=before, after=after, check=check, by=service.BY[by], ref=ref if by == "interactive" else None,
                   outcome="ok" if ok else "failed", error=error)
        data = {"dry_run": False, "restarted": ok if restarted is None else restarted, "before": before, "after": after, "check": check,
                "action_log": str(action_log)}
        try:
            io.append_jsonl(action_log, rec)
        except OSError as e:
            log.error("proxy restart not written to the action log %s: %s", action_log, e)
            data["action_log_error"] = str(e)
        return _result(ok, data, error)

    since = (now or dt.datetime.now(dt.timezone.utc)).replace(microsecond=0).isoformat()
    if not probes.stop(pgid):
        log.error("proxy (process group %s) did not stop; it is left as it is", pgid)
        return logged(False, None, f"the proxy (process group {pgid}) did not stop; it is left running")
    try:
        new = probes.start()
    except Exception as e:  # noqa: BLE001 - core.Skip or an OSError: the old one is gone, report it
        _record(probes, None)
        log.error("proxy stopped (pid %s) but no new one started: %s", pgid, e)
        return logged(False, None, f"the proxy (process group {pgid}) stopped but a new one did not start ({e}); "
                                   "the Dispatcher starts it at its next firing when it is needed")
    _record(probes, new)
    log.info("proxy restarted: pid %s -> %s", pgid, new)
    check = _check(probes, since)
    if check["outcome"] == "failed":
        log.error("proxy restarted (pid %s) but not reached through the relay: %s", new, check["last"])
        return logged(False, {"pid": new}, f"the proxy restarted (pid {new}) but a request from inside the container to the relay did not "
                                           f"reach it after {check['attempts']} attempts ({check['last']}): the relay inside the container "
                                           f"needs a restart: {probes.relay_restart}", check, restarted=True)
    return logged(True, {"pid": new}, check=check)


def _check(probes, since):
    """PC-188: GET /health through the relay inside the container until the proxy started at or after `since` (ISO, UTC) answers."""
    last = None
    for i in range(CHECK_ATTEMPTS):
        if i:
            probes.wait(CHECK_PAUSE)
        try:
            body = probes.health()
        except Exception as e:  # noqa: BLE001 - whatever fails, the path is not through yet
            last = f"{type(e).__name__}: {e}"
            continue
        if body is None:
            return {"outcome": "skipped", "attempts": i + 1, "reason": "no container runs; the Dispatcher starts it and its relay when needed"}
        word, _, started = body.strip().partition(" ")
        if word == "ok" and started >= since:
            return {"outcome": "ok", "attempts": i + 1, "proxy_started": started}
        last = f"answered {body.strip()[:100]!r}, not a proxy started at or after {since}"
    return {"outcome": "failed", "attempts": CHECK_ATTEMPTS, "last": last}


def _record(probes, pid):
    try:
        probes.record(pid)
    except Exception as e:  # noqa: BLE001 - the restart stands; the Dispatcher still finds the proxy by its socket being up
        log.warning("the proxy's pid %s was not recorded in the Dispatcher's state: %s", pid, e)


# --- the host's probes --------------------------------------------------------------------------------------
def read_state(path):
    """The Dispatcher's state, strictly: unlike core.load_state, a missing or broken file raises (cannot tell whether a Worker runs)."""
    with open(path) as f:
        st = json.load(f)
    if not isinstance(st, dict) or not isinstance(st.get("workers"), dict):
        raise ValueError(f"{path} holds no `workers` object")
    return st


def record_pid(path, pid):
    """Put the new proxy's pid in the state (or drop the entry when None), so that the Dispatcher stops it when it is not needed (4d)."""
    st = read_state(path)
    if pid is None:
        st.pop("proxy", None)
    else:
        st["proxy"] = {"pid": pid}
    core.save_state(path, st)


def started_at(pid):
    return _cmd("ps", "-o", "lstart=", "-p", str(pid)) or None


def health(runtime):
    """PC-188: the proxy's /health through the relay inside the container; None when the container does not run. PC-190: the container
    is found by `Runtime.running`, the probe the image rebuild uses too (its name, else the one running container of the Workers' image)."""
    cid = runtime.running()
    if cid is None:
        return None
    return runtime.relay_get("/health", container=cid)


def real_probes(sock, token_file, usage_file, state_file, image_workers, runtime, relay_path, host=None):
    """The probes on the host, with the same arguments as the Dispatcher's own start_proxy and stop_proxy (core.main); `runtime` (a
    ckp.queue.runtime.Runtime) reaches the container for the check through the relay at `relay_path`."""
    from ckp.queue.host import default_probes
    host = host or default_probes()
    return Probes(read_state=lambda: read_state(state_file), holders=lambda: host.socket_holders(sock),
                  listening=lambda: core.proxy_listening(sock), group=os.getpgid, started_at=started_at,
                  stop=lambda pgid: core.stop_proxy(pgid, sock),
                  start=lambda: core.start_proxy(sock, token_file, usage_file, image_workers, host=host, state_file=state_file),
                  record=lambda pid: record_pid(state_file, pid), health=lambda: health(runtime),
                  relay_restart=runtime.relay_restart_command(relay_path))
