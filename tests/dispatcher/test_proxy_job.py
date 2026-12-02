"""PC-170: every usage line of the proxy carries `job` (the job id `<task>/<attempt>` of the Worker slot's current run, null when not
known), `model` (as the response, else the request, names it) and `v` (the record version). The proxy learns the job id from the
Dispatcher's state file, which the Dispatcher writes before it launches the Worker."""
import datetime as dt
import json
import os
import tempfile
import threading

import pytest

import logic as L
from dispatcher import core, proxy
from dispatcher.plog import ProcessingLog
from tests.dispatcher.test_core import T, World
from tests.dispatcher.test_proxy import UnixConn

OK = b'{"model": "claude-from-response", "usage": {"input_tokens": 3, "output_tokens": 5}}'


@pytest.fixture
def px():
    """A proxy over a fake upstream, reading the job ids from `<d>/state.json`; yields (sock, state, dir, lines())."""
    d = tempfile.mkdtemp(dir="/tmp")
    sock, usage_file, state_file = (os.path.join(d, n) for n in ("p.sock", "u.jsonl", "state.json"))
    state = {"status": 200, "chunks": [OK], "headers": [("content-type", "application/json")]}

    def upstream(method, path, headers, body):
        return state["status"], state["headers"], iter(state["chunks"])

    workers = {f"dummy-{i}": f"worker{i}" for i in (1, 2, 3)}
    srv = proxy.make_server(sock, "REAL", workers, proxy.Usage(usage_file), upstream, state_path=state_file)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def lines():
        with open(usage_file) as f:
            return [json.loads(x) for x in f]
    yield sock, state, d, lines
    srv.shutdown()
    srv.server_close()


def ask(sock, worker, body=b'{"model": "claude-from-request"}'):
    c = UnixConn(sock)
    c.request("POST", "/v1/messages", body, {"x-api-key": f"dummy-{worker[-1]}"})
    r = c.getresponse()
    r.read()
    return r.status


def dispatcher_world(tmp_path, d, tasks):
    """A Dispatcher whose state file is the one the proxy reads and whose processing log is real."""
    w = World(tmp_path, tasks, workers=3)
    w.state = os.path.join(d, "state.json")
    w.plog = ProcessingLog(str(tmp_path / "data"))
    return w


def test_a_request_writes_job_model_and_version(px):
    sock, _, d, lines = px
    with open(os.path.join(d, "state.json"), "w") as f:
        json.dump({"workers": {}, "jobs": {"worker1": "PC-168/2"}}, f)
    assert ask(sock, "worker1") == 200
    rec = lines()[0]
    assert (rec["job"], rec["model"], rec["v"], rec["worker"], rec["output_tokens"]) == ("PC-168/2", "claude-from-response", 1, "worker1", 5)


def test_the_model_comes_from_the_request_when_the_response_names_none_and_is_null_when_neither_does(px):
    sock, state, _, lines = px
    state["chunks"] = [b'{"usage": {"input_tokens": 1}}']
    ask(sock, "worker1")
    ask(sock, "worker1", body=b"{}")
    assert [r["model"] for r in lines()] == ["claude-from-request", None]


def test_the_model_of_a_stream_comes_from_its_message_start():
    raw = (b'event: message_start\ndata: {"type": "message_start", "message": {"model": "claude-x", "usage": {"input_tokens": 2}}}\n\n'
           b'data: {"type": "message_delta", "usage": {"output_tokens": 4}}\n\n')
    assert proxy.extract_model(raw) == "claude-x"
    assert proxy.extract_model(b"garbage") is None


def test_an_unknown_slot_writes_job_null(px):
    sock, _, d, lines = px
    ask(sock, "worker1")                                  # no state file at all
    with open(os.path.join(d, "state.json"), "w") as f:
        json.dump({"workers": {}, "jobs": {"worker1": "x-1/1"}}, f)
    ask(sock, "worker2")                                  # a slot with no run
    with open(os.path.join(d, "state.json"), "w") as f:
        f.write("{not json")
    ask(sock, "worker1")                                  # an unreadable file: never a guess
    assert [(r["worker"], r["job"]) for r in lines()] == [("worker1", None), ("worker2", None), ("worker1", None)]


def test_two_workers_on_two_tasks_do_not_mix(px, tmp_path):
    sock, _, d, lines = px
    w = dispatcher_world(tmp_path, d, [T("x-1"), T("x-2")])
    assert w.fire().startswith("started worker1 on x-1")
    w.alive_pids = {4242}
    assert w.fire().startswith("started worker2 on x-2")
    for who in ("worker2", "worker1", "worker2"):
        ask(sock, who)
    assert [(r["worker"], r["job"]) for r in lines()] == [("worker2", "x-2/1"), ("worker1", "x-1/1"), ("worker2", "x-2/1")]


def test_a_dispatcher_restart_between_two_requests_keeps_the_job_id(px, tmp_path):
    sock, _, d, lines = px
    w = dispatcher_world(tmp_path, d, [T("x-1")])
    assert w.fire().startswith("started worker1 on x-1")
    w.alive_pids, w.tasks.tasks = {4242}, []
    w.runtime.outbox["x-1"] = (True, None, "no note")     # the Worker has started and still runs
    ask(sock, "worker1")
    w.now += 120
    w.fire()                                              # a new Dispatcher object: everything it knows comes from the files
    ask(sock, "worker1")
    assert [r["job"] for r in lines()] == ["x-1/1", "x-1/1"]


def test_the_job_is_in_the_state_file_before_the_launch(tmp_path):
    d = str(tmp_path)
    w = dispatcher_world(tmp_path, d, [T("x-1")])
    seen = []
    launch = w.runtime.launch
    w.runtime.launch = lambda user, tid, **k: (seen.append(core.load_state(w.state).get("jobs")), launch(user, tid, **k))[1]
    w.fire()
    assert seen == [{"worker1": "x-1/1"}]
    assert w.worker()["job"] == "x-1/1"


def test_a_freed_slot_has_no_job_and_a_failed_launch_leaves_none(tmp_path):
    w = dispatcher_world(tmp_path, str(tmp_path), [T("x-1")])
    w.fire()
    w.runtime.outbox["x-1"] = (True, None, "no note")
    w.alive_pids, w.tasks.tasks = set(), []
    w.now += 60
    w.fire()                                              # the run ended: the slot is free
    assert core.load_state(w.state)["jobs"] == {}
    (tmp_path / "b").mkdir()
    w2 = dispatcher_world(tmp_path / "b", str(tmp_path / "b"), [T("x-2")])

    def boom(user, tid, **k):
        raise OSError("launch failed")
    w2.runtime.launch = boom
    w2.fire()
    assert core.load_state(w2.state).get("jobs") == {}


def test_the_attempt_is_the_number_of_earlier_runs_plus_one(tmp_path):
    lg = ProcessingLog(str(tmp_path / "data"))
    assert lg.runs("x-1") == 0
    lg.event("x-1", "/a/x-1", "launched", worker="worker1")
    lg.event("x-1", "/a/x-1", "refused", "429")
    lg.event("x-2", "/a/x-2", "launched", worker="worker2")
    with open(lg.path, "a") as f:
        f.write("not json\n")
    assert (lg.runs("x-1"), lg.runs("x-2"), lg.runs("x-3")) == (1, 1, 0)
    w = dispatcher_world(tmp_path, str(tmp_path), [T("x-1")])
    w.plog = lg
    assert w.fire().startswith("started worker1 on x-1")
    assert w.worker()["job"] == "x-1/2"


def test_a_refusal_line_carries_the_fields(px):
    sock, state, d, lines = px
    with open(os.path.join(d, "state.json"), "w") as f:
        json.dump({"workers": {}, "jobs": {"worker3": "x-9/3"}}, f)
    state.update(status=429, chunks=[b'{"type": "error", "error": {"type": "rate_limit_error"}}'],
                 headers=[("retry-after", "60"), ("anthropic-ratelimit-unified-status", "rejected")])
    assert ask(sock, "worker3") == 429
    rec = lines()[0]
    assert rec["refused"]["status"] == 429 and rec["ratelimit"] == {"anthropic-ratelimit-unified-status": "rejected"}
    assert (rec["job"], rec["model"], rec["v"]) == ("x-9/3", "claude-from-request", 1)


OLD = '{"ts": "2026-11-30T10:00:00+00:00", "worker": "worker1", "input_tokens": 3, "output_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}'
NEW = ('{"ts": "2026-11-30T10:01:00+00:00", "worker": "worker1", "job": "x-1/1", "model": "m", "v": 1, "input_tokens": 1, "output_tokens": 1, '
       '"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "refused": {"status": 429}}')


def test_old_lines_without_the_fields_are_still_read(tmp_path):
    f = tmp_path / "u.jsonl"
    f.write_text(OLD + "\n")
    t0 = dt.datetime(2026, 11, 30, 10, tzinfo=dt.timezone.utc).timestamp()
    assert core.read_proxy_last(str(f)) == {"worker1": t0}
    assert core.read_refusal(str(f), "worker1", t0) is False
    f.write_text(OLD + "\n" + NEW + "\n")
    assert core.read_proxy_last(str(f)) == {"worker1": t0 + 60}
    assert core.read_refusal(str(f), "worker1", t0)["at"] == t0 + 60
    days = L.usage_report(OLD + "\n" + NEW + "\n", None, lambda folder: None)["days"]
    assert days[0]["total"] == 10                          # the version key is not counted as tokens
