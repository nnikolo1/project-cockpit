"""PC-174: `ckp queue proxy restart`, the restart of the host proxy while no Worker runs (no network, no real process)."""
import datetime as dt
import json

import pytest

from ckp import cli
from ckp.queue import host, proxy_restart as pr

NOW = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)


class Fake:
    """The outside world of a restart: the state, the socket's holders, the process table; records every call in order."""

    def __init__(self, state=None, holders=None, stop_ok=True, start=None, listening=True, health=None):
        self.state = {"workers": {}} if state is None else state
        self.held = {4321: 1} if holders is None else holders
        self.stop_ok, self.new, self.listen = stop_ok, start, listening
        self.health = ["ok 2026-12-02T09:00:01+00:00\n"] if health is None else health   # the answers in turn; an Exception raises
        self.calls, self.recorded = [], "untouched"

    def probes(self):
        def read_state():
            if isinstance(self.state, Exception):
                raise self.state
            return self.state

        def start():
            self.calls.append("start")
            if isinstance(self.new, Exception):
                raise self.new
            return self.new or 5555

        def stop(pgid):
            self.calls.append(("stop", pgid))
            return self.stop_ok

        def record(pid):
            self.recorded = pid

        def health():
            self.calls.append("health")
            answer = self.health[min(self.calls.count("health"), len(self.health)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return pr.Probes(read_state=read_state, holders=lambda: self.held, listening=lambda: self.listen,
                         group=lambda pid: pid - 1, started_at=lambda pid: f"Tue Dec  1 08:00:00 2026 ({pid})",
                         stop=stop, start=start, record=record, health=health, relay_restart="RESTART-RELAY-CMD",
                         wait=lambda s: self.calls.append(("wait", s)))


def run(fake, tmp_path, **kw):
    kw.setdefault("by", "owner")
    return pr.restart(fake.probes(), action_log=tmp_path / "actions.jsonl", now=NOW, **kw)


def lines(tmp_path):
    f = tmp_path / "actions.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def test_dry_run_changes_nothing(tmp_path):
    f = Fake(holders={4321: 2})
    r = run(f, tmp_path)
    assert r["ok"] and r["data"]["dry_run"] and not r["data"]["restarted"]
    assert r["data"]["before"]["pid"] == 4320 and "stop the proxy's process group 4320" in r["data"]["plan"]
    assert r["data"]["before"]["connections"] == 1 and "1 open connection(s) on its socket, no Worker runs" in r["data"]["plan"]
    assert "GET /health through the relay" in r["data"]["plan"] and f"{pr.CHECK_ATTEMPTS} attempts" in r["data"]["plan"]
    assert f.calls == [] and f.recorded == "untouched" and lines(tmp_path) == []


def test_refused_while_a_worker_runs(tmp_path):
    f = Fake(state={"workers": {"worker2": {"task_id": "PC-9"}, "worker1": {"task_id": "PC-8"}}})
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "worker1 (PC-8), worker2 (PC-9)" in r["error"]
    assert f.calls == [] and lines(tmp_path) == []


def test_open_connection_with_no_worker_restarts(tmp_path):
    """PC-188: the container tool's forwarder keeps one connection open while the container runs; no Worker uses it."""
    f = Fake(holders={4321: 2}, start=6000)
    r = run(f, tmp_path, apply=True)
    assert r["ok"] and r["data"]["restarted"] and r["data"]["before"]["connections"] == 1
    assert f.calls == [("stop", 4320), "start", "health"] and r["data"]["check"]["outcome"] == "ok"


def test_open_connection_with_a_worker_refuses(tmp_path):
    f = Fake(state={"workers": {"worker1": {"task_id": "PC-8"}}}, holders={4321: 2})
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "Workers are running" in r["error"] and f.calls == []


def test_the_check_passes_after_a_retry(tmp_path):
    f = Fake(start=6000, health=[RuntimeError("connection refused"), "ok 2026-12-02T09:00:00+00:00\n"])
    r = run(f, tmp_path, apply=True)
    assert r["ok"] and r["data"]["check"] == {"outcome": "ok", "attempts": 2, "proxy_started": "2026-12-02T09:00:00+00:00"}
    assert f.calls == [("stop", 4320), "start", "health", ("wait", pr.CHECK_PAUSE), "health"]


def test_the_check_fails_after_the_retries_and_names_the_relay(tmp_path):
    f = Fake(start=6000, health=[RuntimeError("relay: cannot reach /run/proxy.sock")])
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and r["data"]["restarted"] and r["data"]["after"] == {"pid": 6000} and f.recorded == 6000
    assert "relay inside the container needs a restart: RESTART-RELAY-CMD" in r["error"] and "cannot reach" in r["error"]
    assert f.calls.count("health") == pr.CHECK_ATTEMPTS and f.calls.count(("wait", pr.CHECK_PAUSE)) == pr.CHECK_ATTEMPTS - 1
    (rec,) = lines(tmp_path)
    assert rec["outcome"] == "failed" and rec["check"]["outcome"] == "failed" and rec["after"] == {"pid": 6000}


def test_an_answer_from_before_the_restart_fails_the_check(tmp_path):
    f = Fake(start=6000, health=["ok 2026-12-01T08:00:00+00:00\n"])
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "not a proxy started at or after 2026-12-02T09:00:00+00:00" in r["error"]


def test_the_check_is_skipped_when_no_container_runs(tmp_path):
    f = Fake(start=6000, health=[None])
    r = run(f, tmp_path, apply=True)
    assert r["ok"] and r["data"]["check"]["outcome"] == "skipped" and f.calls.count("health") == 1


def test_refused_when_several_processes_hold_the_socket(tmp_path):
    f = Fake(holders={4321: 2, 777: 1})
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "777, 4321" in r["error"] and f.calls == []


def test_refused_when_the_state_is_unreadable(tmp_path):
    for bad in (OSError("no such file"), ValueError("not JSON"), {"no": "workers"}, {"workers": []}):
        f = Fake(state=bad)
        r = run(f, tmp_path, apply=True)
        assert not r["ok"] and "state cannot be read" in r["error"] and f.calls == []


def test_refused_when_the_host_cannot_tell(tmp_path):
    f = Fake(holders=None)
    f.held = None
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "cannot be read on this host" in r["error"] and f.calls == []


def test_nothing_to_restart_when_no_proxy_listens(tmp_path):
    f = Fake(holders={}, listening=False)
    r = run(f, tmp_path, apply=True)
    assert r["ok"] and not r["data"]["restarted"] and f.calls == []


def test_proxy_not_in_the_state_is_found_by_its_socket(tmp_path):
    f = Fake(state={"workers": {}, "proxy": {"pid": 99}}, holders={8001: 1})
    r = run(f, tmp_path)
    b = r["data"]["before"]
    assert (b["pid"], b["listener"], b["in_state"]) == (8000, 8001, False)
    assert "not in the Dispatcher state (the state names 99)" in r["data"]["plan"]
    r = run(f, tmp_path, apply=True)
    assert r["ok"] and f.calls[0] == ("stop", 8000)


def test_stop_then_start_and_the_new_pid(tmp_path):
    f = Fake(state={"workers": {}, "proxy": {"pid": 4320}}, start=6000)
    r = run(f, tmp_path, apply=True)
    assert r["ok"] and r["data"]["restarted"] and r["data"]["before"]["in_state"]
    assert f.calls == [("stop", 4320), "start", "health"]
    assert r["data"]["after"] == {"pid": 6000} and f.recorded == 6000


def test_failed_stop_leaves_the_old_one_and_reports_it(tmp_path):
    f = Fake(stop_ok=False)
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "did not stop" in r["error"] and r["data"]["before"]["pid"] == 4320
    assert f.calls == [("stop", 4320)] and f.recorded == "untouched"
    assert lines(tmp_path)[0]["outcome"] == "failed"


def test_failed_start_is_reported_and_the_state_cleared(tmp_path):
    f = Fake(start=RuntimeError("the proxy did not start listening"))
    r = run(f, tmp_path, apply=True)
    assert not r["ok"] and "did not start" in r["error"] and f.recorded is None
    assert lines(tmp_path)[0]["outcome"] == "failed"


def test_action_log_line_holds_before_and_after(tmp_path):
    f = Fake(start=6000)
    run(f, tmp_path, apply=True, by="interactive", ref="F-1387")
    (rec,) = lines(tmp_path)
    assert rec["action"] == "queue.proxy.restart" and rec["outcome"] == "ok" and rec["t"] == "2026-12-02T09:00:00+00:00"
    assert rec["before"]["pid"] == 4320 and rec["before"]["started"].startswith("Tue Dec  1") and rec["after"] == {"pid": 6000}
    assert rec["by"] == "interactive, on instruction" and rec["ref"] == "F-1387"
    assert rec["check"] == {"outcome": "ok", "attempts": 1, "proxy_started": "2026-12-02T09:00:01+00:00"}


def test_the_real_health_probe_and_the_relay_command():
    from ckp.queue import runtime as rt
    calls = []

    def run_(cmd, timeout):
        calls.append(cmd)
        if cmd[1] == "list":
            return 0, json.dumps([{"id": "cockpit-workers", "status": "running"}])
        return 0, "200\nok 2026-12-02T09:00:01+00:00\n"
    r = rt.Runtime(rt.Config(area="/a", socket="/s"), run=run_)
    assert pr.health(r) == "ok 2026-12-02T09:00:01+00:00\n"
    assert calls[-1][:4] == ["container", "exec", "cockpit-workers", "python3"] and "8089" in calls[-1][-1] and "/health" in calls[-1][-1]
    r = rt.Runtime(rt.Config(area="/a", socket="/s"), run=lambda cmd, t: (0, "502\n") if cmd[1] == "exec" else run_(cmd, t))
    with pytest.raises(rt.ContainerError, match="502"):
        pr.health(r)
    assert pr.health(rt.Runtime(rt.Config(area="/a", socket="/s"), run=lambda cmd, t: (0, "[]"))) is None
    cmd = rt.Runtime(rt.Config(area="/a", socket="/s")).relay_restart_command("/opt/relay.py")
    assert cmd == ("container exec cockpit-workers pkill -f /opt/relay.py; "
                   "container exec -d cockpit-workers python3 /opt/relay.py --port 8089 --socket /run/proxy.sock")


def test_apply_needs_by_and_an_interactive_ref(tmp_path):
    f = Fake()
    assert not run(f, tmp_path, apply=True, by=None)["ok"]
    assert "--ref" in run(f, tmp_path, apply=True, by="interactive")["error"]
    assert not run(f, tmp_path, apply=True, by="worker")["ok"]
    assert f.calls == []


def test_strict_state_and_record(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"workers": {}, "proxy": {"pid": 1}}))
    pr.record_pid(str(p), 42)
    assert pr.read_state(str(p))["proxy"] == {"pid": 42}
    pr.record_pid(str(p), None)
    assert "proxy" not in pr.read_state(str(p))


def test_macos_socket_holders():
    out = "p100\nn/other.sock\np200\nn/q/proxy.sock\nn/q/proxy.sock\nn->0x1\np300\nn/q/proxy.sock\n"
    probes = host.MacOSHostProbes(lambda *a: out if a[0] == "lsof" else None)
    assert probes.socket_holders("/q/proxy.sock") == {200: 2, 300: 1}
    assert host.MacOSHostProbes(lambda *a: None).socket_holders("/q/proxy.sock") is None
    assert host.UnknownHostProbes().socket_holders("/q/proxy.sock") is None


def test_cli_dry_run_by_default(tmp_path, capsys):
    f = Fake()
    a = cli.build_parser().parse_args(["queue", "proxy", "restart", "--token-file", "t", "--data-root", str(tmp_path)])
    code = cli.cmd_queue_proxy_restart(a, probes=f.probes())
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["data"]["dry_run"] and f.calls == []


def test_cli_apply(tmp_path, capsys):
    f = Fake(start=6000, health=["ok 2999-01-01T00:00:00+00:00"])   # the command runs on the real clock
    a = cli.build_parser().parse_args(["queue", "proxy", "restart", "--token-file", "t", "--apply", "--by", "owner",
                                       "--action-log", str(tmp_path / "actions.jsonl")])
    code = cli.cmd_queue_proxy_restart(a, probes=f.probes())
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["data"]["after"] == {"pid": 6000} and lines(tmp_path)[0]["by"] == "owner"


def test_cli_refusal_exit_status(tmp_path, capsys):
    a = cli.build_parser().parse_args(["queue", "proxy", "restart", "--token-file", "t", "--data-root", str(tmp_path)])
    assert cli.cmd_queue_proxy_restart(a, probes=Fake(state=OSError("gone")).probes()) == 1
