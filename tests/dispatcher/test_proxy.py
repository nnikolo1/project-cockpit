import http.client
import datetime
import json
import os
import socket
import tempfile
import threading

import pytest

from dispatcher import proxy


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self.path)


@pytest.fixture
def stack():
    d = tempfile.mkdtemp(dir="/tmp")
    sock = os.path.join(d, "p.sock")
    calls = []
    state = {"status": 200, "chunks": [b'{"usage": {"input_tokens": 3, "output_tokens": 5}}']}

    def upstream(method, path, headers, body):
        calls.append((method, path, headers, body))
        hdrs = state.get("headers") or [("content-type", "application/json"), ("content-length", "9")]
        return state["status"], hdrs, iter(state["chunks"])

    usage = proxy.Usage(os.path.join(d, "u.jsonl"))
    srv = proxy.make_server(sock, "REAL", {"dummy-a": "a", "dummy-b": "b"}, usage, upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield sock, calls, state, usage, d
    srv.shutdown()
    srv.server_close()


def post(sock, path, headers=None, method="POST"):
    c = UnixConn(sock)
    c.request(method, path, b"{}", headers or {})
    r = c.getresponse()
    return r.status, r.read()


def test_health_is_answered_without_the_upstream(stack):
    """PC-188: `GET /health` answers `ok <start time>`, no token needed, the upstream untouched; other methods are not health."""
    sock, calls, *_ = stack
    st, body = post(sock, "/health", method="GET")
    word, started = body.decode().split()
    assert st == 200 and word == "ok" and calls == []
    assert datetime.datetime.fromisoformat(started) <= datetime.datetime.now(datetime.timezone.utc)
    assert post(sock, "/health")[0] == 403 and calls == []


def test_forwards_with_owner_credential_only(stack):
    sock, calls, _, usage, _ = stack
    st, body = post(sock, "/v1/messages?beta=true", {"Authorization": "Bearer dummy-a", "x-api-key": "dummy-a",
                                                    "anthropic-beta": "foo"})
    assert st == 200 and b"usage" in body
    _, path, h, _ = calls[0]
    assert path == "/v1/messages?beta=true"
    assert h["Authorization"] == "Bearer REAL"
    assert not [k for k in h if k.lower() == "x-api-key"]
    assert h["anthropic-beta"] == "foo,oauth-2025-04-20"
    assert usage.totals["a"]["output_tokens"] == 5


def test_beta_not_duplicated(stack):
    sock, calls, *_ = stack
    post(sock, "/v1/messages", {"x-api-key": "dummy-a", "anthropic-beta": "oauth-2025-04-20"})
    assert calls[0][2]["anthropic-beta"] == "oauth-2025-04-20"


def test_count_tokens_allowed_but_not_counted(stack):
    sock, calls, _, usage, _ = stack
    assert post(sock, "/v1/messages/count_tokens", {"x-api-key": "dummy-b"})[0] == 200
    assert usage.totals == {}


@pytest.mark.parametrize("path,method", [("/v1/models", "POST"), ("/v1/messages", "GET"), ("/", "POST")])
def test_other_requests_refused(stack, path, method):
    sock, calls, *_ = stack
    assert post(sock, path, {"x-api-key": "dummy-a"}, method)[0] == 403
    assert calls == []


def test_unknown_or_missing_token_refused(stack):
    sock, calls, *_ = stack
    assert post(sock, "/v1/messages", {"x-api-key": "nope"})[0] == 401
    assert post(sock, "/v1/messages")[0] == 401
    assert calls == []


def test_upstream_error_status_passed_and_not_counted(stack):
    sock, _, state, usage, _ = stack
    state["status"] = 429
    assert post(sock, "/v1/messages", {"x-api-key": "dummy-a"})[0] == 429
    assert usage.totals == {}


def test_upstream_failure_gives_502():
    d = tempfile.mkdtemp(dir="/tmp")
    sock = os.path.join(d, "p.sock")

    def boom(*a):
        raise ConnectionError("x")
    srv = proxy.make_server(sock, "REAL", {"d": "a"}, proxy.Usage(), boom)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    assert post(sock, "/v1/messages", {"x-api-key": "d"})[0] == 502
    srv.shutdown()
    srv.server_close()


def test_streaming_usage_summed_per_worker(stack):
    sock, _, state, usage, d = stack
    sse = (b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":10,'
           b'"cache_read_input_tokens":4,"output_tokens":1}}}\n\n'
           b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":7}}\n\n')
    state["chunks"] = [sse[:50], sse[50:]]
    post(sock, "/v1/messages", {"x-api-key": "dummy-a"})
    post(sock, "/v1/messages", {"x-api-key": "dummy-a"})
    t = usage.totals["a"]
    assert (t["input_tokens"], t["output_tokens"], t["cache_read_input_tokens"]) == (20, 14, 8)
    lines = open(os.path.join(d, "u.jsonl")).read().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["worker"] == "a"


def test_extract_usage_garbage():
    assert proxy.extract_usage(b"not json at all") == {}
    assert proxy.extract_usage(b"data: {bad\n") == {}


def test_socket_path_limit():
    with pytest.raises(ValueError):
        proxy.make_server("/tmp/" + "x" * 100, "T", {}, proxy.Usage())


def test_usage_line_carries_a_utc_timestamp(stack):
    sock, _, _, _, d = stack
    post(sock, "/v1/messages", {"Authorization": "Bearer dummy-a"})
    rec = json.loads(open(os.path.join(d, "u.jsonl")).readline())
    ts = datetime.datetime.fromisoformat(rec["ts"])
    assert rec["worker"] == "a" and ts.utcoffset().total_seconds() == 0


def test_ratelimit_headers_recorded_and_nothing_else(stack):
    sock, _, state, _, d = stack
    state["headers"] = [("content-type", "application/json"), ("Anthropic-RateLimit-Unified-5h-Utilization", "0.42"),
                        ("x-ratelimit-remaining", "7"), ("set-cookie", "secret=1")]
    post(sock, "/v1/messages", {"x-api-key": "dummy-a"})
    rec = json.loads(open(os.path.join(d, "u.jsonl")).readline())
    assert rec["ratelimit"] == {"Anthropic-RateLimit-Unified-5h-Utilization": "0.42", "x-ratelimit-remaining": "7"}
    assert "secret" not in json.dumps(rec)


def test_no_ratelimit_headers_no_field(stack):
    sock, _, _, _, d = stack
    post(sock, "/v1/messages", {"x-api-key": "dummy-a"})
    assert "ratelimit" not in json.loads(open(os.path.join(d, "u.jsonl")).readline())
