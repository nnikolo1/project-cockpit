"""PC-167: a Worker turned away by a rate limit or quota refusal does not fail its task: the task is requeued, the Dispatcher pauses,
and a task refused too often in a row fails with `refused repeatedly`."""
import ast
import datetime as dt
import inspect
import json
import os
import time

import pytest

import logic as L
from dispatcher import core, proxy
from tests.dispatcher.test_core import NOW, FakeTasks, T, World
from tests.dispatcher.test_proxy import post, stack  # noqa: F401  (the proxy fixture)
from tests.dispatcher.test_tasks import Gh, make

REFUSED = {"at": NOW, "reason": "refused by the vendor (429, rate_limit_error), seen by the proxy"}
RATE_LIMIT_LINE = "API Error: Request rejected (429) · This request would exceed your account's rate limit"


class RTasks(FakeTasks):
    def __init__(self, tasks=()):
        super().__init__(tasks)
        self.calls = []

    def set_state(self, tid, state):
        self.calls.append(("set_state", tid, state))
        super().set_state(tid, state)

    def requeue(self, tid):
        self.calls.append(("requeue", tid))


class RW(World):
    """A World whose proxy gives `verdict` for every run and whose Worker printed `output`."""

    def __init__(self, tmp_path, tasks=(), **settings):
        super().__init__(tmp_path, tasks, **settings)
        self.tasks = RTasks(tasks)
        self.verdict, self.output, self.discarded = None, "", []
        self.runtime.worker_output_tail = lambda tid, **kw: self.output
        self.runtime.discard_task = lambda tid, **kw: self.discarded.append(tid)

    def dispatcher(self):
        d = super().dispatcher()
        d.probes.refusal = lambda user, since: self.verdict
        return d

    def launch(self, tid="x-1"):
        self.tasks.tasks = [T(tid)]
        assert self.fire().startswith("started")
        self.alive_pids = {4242}
        self.tasks.tasks = []

    def end(self, verdict, tid="x-1"):
        """The Worker ends without a note; the proxy's verdict on its run is `verdict`."""
        self.verdict = verdict
        self.runtime.outbox[tid] = (True, None, "no note")
        self.alive_pids = set()
        self.now += 60
        return self.fire()


def test_a_refused_run_requeues_the_task_and_records_no_failure(tmp_path):
    w = RW(tmp_path)
    w.launch()
    w.end(dict(REFUSED, at=w.now + 60))
    assert w.plog.failures == [] and ("x-1", "failed") not in w.tasks.states
    assert ("requeue", "x-1") in w.tasks.calls and w.discarded == ["x-1"]
    assert ("x-1", "refused") in w.plog.events and core.load_state(w.state)["workers"] == {}


def test_requeue_is_the_only_state_change_of_a_refusal(tmp_path):
    w = RW(tmp_path)
    w.launch()
    w.end(REFUSED)
    assert w.tasks.calls == [("set_state", "x-1", "wip"), ("requeue", "x-1")]   # wip on `started`, then only the requeue


def test_requeue_is_called_in_one_function_only():
    def called(tree):
        return [c.func.attr for c in ast.walk(tree) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)]
    owners = [n.name for n in ast.walk(ast.parse(inspect.getsource(core))) if isinstance(n, ast.FunctionDef) and "requeue" in called(n)]
    assert owners == ["_requeue"] and called(ast.parse(inspect.getsource(core))).count("requeue") == 1
    inside = called(ast.parse(inspect.getsource(core.Dispatcher._requeue).strip()))
    assert "set_state" not in inside and "failure" not in inside


@pytest.mark.parametrize("verdict", [False, None])
def test_a_normal_failure_still_fails(tmp_path, verdict):
    w = RW(tmp_path)
    w.launch()
    w.end(verdict)            # the proxy saw an answered last request, or nothing and the output names no refusal
    assert w.plog.failures == [("x-1", "no note")] and ("x-1", "failed") in w.tasks.states
    assert not any(c[0] == "requeue" for c in w.tasks.calls)


def test_the_workers_output_decides_only_when_the_proxy_cannot_tell(tmp_path):
    w = RW(tmp_path)
    w.output = RATE_LIMIT_LINE
    w.launch()
    w.end(None)
    assert ("requeue", "x-1") in w.tasks.calls and w.plog.failures == []
    assert "Worker's output" in core.load_state(w.state)["pause"]["reason"]
    (tmp_path / "2").mkdir()
    w2 = RW(tmp_path / "2")
    w2.output = RATE_LIMIT_LINE
    w2.launch()
    w2.end(False)             # the proxy saw the last request answered: the text does not count
    assert w2.plog.failures == [("x-1", "no note")]


def test_a_killed_refused_worker_is_requeued(tmp_path):
    w = RW(tmp_path)
    w.launch()
    w.verdict = REFUSED
    w.now += 61               # no `started`: the no-start limit kills it
    w.fire()
    assert w.killed == [4242] and w.plog.failures == [] and ("requeue", "x-1") in w.tasks.calls


def test_the_pause_blocks_starts_for_its_length_and_then_lifts(tmp_path):
    w = RW(tmp_path)
    w.launch()
    w.end(REFUSED)
    refused_at = w.now
    w.tasks.tasks = [T("x-2")]
    for minutes in (1, 15, 29):
        w.now = refused_at + minutes * 60
        assert w.fire().startswith("held: refused at")
    assert w.runtime.launched == [("worker1", "x-1")]
    w.now = refused_at + 30 * 60
    assert w.fire().startswith("started worker1 on x-2")
    assert "pause" not in core.load_state(w.state)


def test_the_pause_is_a_setting(tmp_path):
    w = RW(tmp_path, refusal_pause_minutes=5)
    w.launch()
    w.end(REFUSED)
    w.tasks.tasks = [T("x-2")]
    w.now += 5 * 60
    assert w.fire().startswith("started")


def test_a_second_refusal_inside_the_pause_does_not_extend_it(tmp_path):
    w = RW(tmp_path, workers=2)
    w.launch("x-1")
    w.alive_pids = {4242}
    w.tasks.tasks = [T("x-2")]
    w.now += 30
    w.fire()                  # worker2 on x-2
    w.tasks.tasks = []
    w.runtime.outbox["x-1"] = (True, None, "no note")
    w.verdict = REFUSED
    d = w.dispatcher()
    st = core.load_state(w.state)
    first = w.now
    d._end_without_note(st, "worker1", st["workers"]["worker1"], "no note")
    w.now += 10 * 60
    d._end_without_note(st, "worker2", st["workers"]["worker2"], "no note")
    assert st["pause"]["until"] == first + 30 * 60   # set by the first refusal only
    assert [c for c in w.tasks.calls if c[0] == "requeue"] == [("requeue", "x-1"), ("requeue", "x-2")]


def test_an_earlier_reset_reading_ends_the_pause_earlier(tmp_path):
    w = RW(tmp_path)
    w.launch()
    w.end(dict(REFUSED, reset=NOW + 60 + 10 * 60))
    assert core.load_state(w.state)["pause"]["until"] == NOW + 60 + 10 * 60
    (tmp_path / "2").mkdir()
    w2 = RW(tmp_path / "2")
    w2.launch()
    w2.end(dict(REFUSED, reset=NOW + 5 * 3600))   # a later reset does not lengthen it
    assert core.load_state(w2.state)["pause"]["until"] == w2.now + 30 * 60


def test_the_third_refusal_in_a_row_fails_the_task(tmp_path):
    w = RW(tmp_path)
    for _ in range(2):
        w.launch()
        w.end(REFUSED)
        w.now += 30 * 60
    assert w.plog.failures == [] and core.load_state(w.state)["refusals"] == {"x-1": 2}
    w.launch()
    w.end(REFUSED)
    assert w.plog.failures == [("x-1", "refused repeatedly")] and ("x-1", "failed") in w.tasks.states
    assert core.load_state(w.state)["refusals"] == {}


def test_refusals_count_only_in_a_row_and_the_limit_is_a_setting(tmp_path):
    w = RW(tmp_path, refusal_max_in_a_row=2)
    w.launch()
    w.end(REFUSED)
    w.now += 30 * 60
    w.launch()
    w.runtime.outbox["x-1"] = (True, {"outcome": "done", "summary": "s"}, None)
    w.alive_pids = set()
    w.fire()                  # unmerged: the run in between was not refused
    assert core.load_state(w.state)["refusals"] == {} and ("x-1", "unmerged") in w.tasks.states
    w.launch()
    w.end(REFUSED)            # the first of a new row: requeued, not failed
    assert w.plog.failures == [] and core.load_state(w.state)["refusals"] == {"x-1": 1}


def test_the_heartbeat_line(tmp_path):
    w = RW(tmp_path)
    w.launch()
    w.end(REFUSED)
    w.now += 120
    did = w.fire()
    hm = lambda t: time.strftime("%H:%M", time.localtime(t))   # noqa: E731
    expected = f"held: refused at {hm(NOW)}, pausing until {hm(NOW + 60 + 30 * 60)}"
    assert did == expected and f"| {expected} |" in w.plog.beats[-1]


# --- the settings ---
def test_the_settings_have_defaults_labels_and_page_rows():
    page = open(os.path.join(os.path.dirname(L.__file__), "web", "index.html")).read()
    assert core.DEFAULTS["refusal_pause_minutes"] == 30 and core.DEFAULTS["refusal_max_in_a_row"] == 3
    for k in ("refusal_pause_minutes", "refusal_max_in_a_row"):
        assert k in L.SETTING_LABELS and f"['{k}'," in page


@pytest.mark.parametrize("key,val,word", [("refusal_pause_minutes", 4, "at least 5"), ("refusal_pause_minutes", 721, "at most 720"),
                                          ("refusal_max_in_a_row", 0, "at least 1"), ("refusal_pause_minutes", "x", "whole number")])
def test_the_settings_validate(key, val, word):
    with pytest.raises(ValueError, match=word):
        L.validate_settings({**core.DEFAULTS, key: val}, core.DEFAULTS, 6)
    ok = L.validate_settings({**core.DEFAULTS, "refusal_pause_minutes": "720", "refusal_max_in_a_row": "1"}, core.DEFAULTS, 6)
    assert (ok["refusal_pause_minutes"], ok["refusal_max_in_a_row"]) == (720, 1)


def test_the_dispatcher_reads_the_settings_file(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"refusal_pause_minutes": 60, "refusal_max_in_a_row": "x"}))
    s = core.load_settings(str(p))
    assert s["refusal_pause_minutes"] == 60 and s["refusal_max_in_a_row"] == 3


# --- the proxy's reading ---
def line(worker, t, refused=None, ratelimit=None):
    ts = dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")
    return json.dumps({"ts": ts, "worker": worker, "input_tokens": 1, **({"refused": refused} if refused else {}),
                       **({"ratelimit": ratelimit} if ratelimit else {})}) + "\n"


def test_read_refusal_takes_the_last_request_of_the_run(tmp_path):
    f = tmp_path / "u.jsonl"
    t0 = 1_800_000_000
    assert core.read_refusal(str(f), "worker1", t0) is None                       # no file: cannot tell
    f.write_text(line("worker1", t0 - 100, {"status": 429}) + line("worker2", t0 + 5, {"status": 429}))
    assert core.read_refusal(str(f), "worker1", t0) is None                       # nothing of this run
    f.write_text(f.read_text() + line("worker1", t0 + 10) + "garbage\n" + line("worker1", t0 + 20, {"status": 429, "error": "rate_limit_error",
                                                                                                    "retry_after": "600"}))
    r = core.read_refusal(str(f), "worker1", t0)
    assert r["at"] == t0 + 20 and r["reset"] == t0 + 620 and "429, rate_limit_error" in r["reason"] and "proxy" in r["reason"]
    f.write_text(f.read_text() + line("worker1", t0 + 30))
    assert core.read_refusal(str(f), "worker1", t0) is False                      # answered after the refusal


def test_the_reset_comes_from_the_rate_limit_headers():
    assert core.refusal_reset(100, {"status": 429}, {"anthropic-ratelimit-unified-reset": "1800000000"}) == 1_800_000_000
    assert core.refusal_reset(100, {"status": 429}, {"anthropic-ratelimit-tokens-reset": "2027-01-01T00:00:00Z"}) == \
        dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc).timestamp()
    assert core.refusal_reset(100, {"status": 429}, {"anthropic-ratelimit-unified-5h-utilization": "1.0"}) is None


def test_the_proxy_records_a_429_as_refused_and_counts_no_tokens(stack):  # noqa: F811
    sock, _, state, usage, d = stack
    state.update(status=429, chunks=[b'{"type":"error","error":{"type":"rate_limit_error","message":"limit"}}'],
                 headers=[("content-type", "application/json"), ("retry-after", "120"), ("anthropic-ratelimit-unified-status", "rejected")])
    assert post(sock, "/v1/messages", {"x-api-key": "dummy-a"})[0] == 429
    rec = json.loads(open(os.path.join(d, "u.jsonl")).readline())
    assert rec["worker"] == "a" and rec["refused"] == {"status": 429, "error": "rate_limit_error", "retry_after": "120"}
    assert rec["ratelimit"] == {"anthropic-ratelimit-unified-status": "rejected"} and rec["input_tokens"] == 0 and usage.totals == {}


def test_the_proxy_records_a_quota_answer_of_another_status_and_nothing_else(stack):  # noqa: F811
    sock, _, state, _, d = stack
    state.update(status=500, chunks=[b'{"error":{"type":"api_error"}}'])
    post(sock, "/v1/messages", {"x-api-key": "dummy-a"})
    assert not os.path.exists(os.path.join(d, "u.jsonl"))
    state.update(status=400, chunks=[b'{"error":{"type":"rate_limit_error"}}'])
    post(sock, "/v1/messages", {"x-api-key": "dummy-a"})
    assert json.loads(open(os.path.join(d, "u.jsonl")).readline())["refused"] == {"status": 400, "error": "rate_limit_error"}
    assert proxy.refusal(200, [], b"{}") is None


# --- the seam's inside: the task's labels ---
def test_requeue_removes_the_transient_state_label_only():
    gh = Gh(labels=["wip", "released", "P1"])
    make(gh).requeue("cockpit-5")
    assert gh.calls[-1] == ["issue", "edit", "5", "-R", "own/project-cockpit", "--remove-label", "wip"]
    gh = Gh(labels=["released"])
    make(gh).requeue("cockpit-5")
    assert all(c[:2] != ["issue", "edit"] for c in gh.calls)


@pytest.mark.parametrize("final", ["merged", "failed"])
def test_requeue_never_moves_a_final_task(final):
    gh = Gh(labels=["wip", final])
    with pytest.raises(ValueError, match="owner or an interactive agent"):
        make(gh).requeue("cockpit-5")
    assert all(c[:2] != ["issue", "edit"] for c in gh.calls)
