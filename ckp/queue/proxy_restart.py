"""PC-174: restart the host proxy while no Worker runs, so that a deployed change to the proxy goes live (spec 4d; the proxy runs the code
it started with, and a deploy restarts only the viewer).

`restart(probes, by=..., apply=...)` is the one function behind `ckp queue proxy restart` (and, later, the page). It is a dry run unless
`apply`. It refuses while the Dispatcher's state names a running Worker, while the proxy's socket has an open connection, and when the
state cannot be read. It finds the proxy by its socket (the process group of the process that listens on it), so a proxy the state does
not know is found too; it stops that group with the Dispatcher's `stop_proxy`, starts a new proxy with its `start_proxy`, records the new
pid in the state (the Dispatcher then manages it, 4d) and writes one line with before and after to the action log. Returns a Result.
"""
import datetime as dt
import json
import logging
import os
from dataclasses import dataclass

from ckp.queue import core
from ckp.queue.host import _cmd
from ckp.settings import service
from ckp.store import io

log = logging.getLogger("ckp.queue.proxy_restart")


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
    if n > 1:
        return _refusal(f"the proxy (pid {pid}) has {n - 1} open connection(s) on its socket", {"connections": n - 1})
    try:
        pgid = probes.group(pid)
    except OSError as e:
        return _refusal(f"the process group of the listener {pid} cannot be read ({e})")
    known = (st.get("proxy") or {}).get("pid")
    before = {"pid": pgid, "listener": pid, "started": probes.started_at(pgid), "in_state": known == pgid}
    plan = (f"stop the proxy's process group {pgid} (listener {pid}, started {before['started'] or 'at an unknown time'}"
            f"{'' if before['in_state'] else ', not in the Dispatcher state' + (f' (the state names {known})' if known else '')}), "
            "then start a new proxy with the Dispatcher's arguments")
    if not apply:
        return _result(True, {"dry_run": True, "restarted": False, "before": before, "after": None, "plan": plan})

    def logged(ok, after, error=None):
        rec = dict(t=(now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"), source="queue", action="queue.proxy.restart",
                   before=before, after=after, by=service.BY[by], ref=ref if by == "interactive" else None, outcome="ok" if ok else "failed",
                   error=error)
        data = {"dry_run": False, "restarted": ok, "before": before, "after": after, "action_log": str(action_log)}
        try:
            io.append_jsonl(action_log, rec)
        except OSError as e:
            log.error("proxy restart not written to the action log %s: %s", action_log, e)
            data["action_log_error"] = str(e)
        return _result(ok, data, error)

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
    return logged(True, {"pid": new})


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


def real_probes(sock, token_file, usage_file, state_file, image_workers, host=None):
    """The probes on the host, with the same arguments as the Dispatcher's own start_proxy and stop_proxy (core.main)."""
    from ckp.queue.host import default_probes
    host = host or default_probes()
    return Probes(read_state=lambda: read_state(state_file), holders=lambda: host.socket_holders(sock),
                  listening=lambda: core.proxy_listening(sock), group=os.getpgid, started_at=started_at,
                  stop=lambda pgid: core.stop_proxy(pgid, sock),
                  start=lambda: core.start_proxy(sock, token_file, usage_file, image_workers, host=host, state_file=state_file),
                  record=lambda pid: record_pid(state_file, pid))
