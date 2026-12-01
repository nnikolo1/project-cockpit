"""Host reverse proxy of 4g/4h: listens only on a Unix socket, forwards only POST /v1/messages
(and /v1/messages/count_tokens) to the model API, strips any client credential, adds the owner's
subscription token, tells the Workers apart by their own dummy token and records token usage.

    python3 -m dispatcher.proxy --socket S --token-file F --worker label=dummy [...] --usage-file U [--state D]

The token is read from the file F (outside git); it is never logged or printed. PC-170: every usage line carries `job` (the job id of
the Worker slot's current run, `<task>/<attempt>`, read from the Dispatcher's state file D at the request; null when not known), `model`
(as the response, else the request, names it; null if absent) and `v` (the record version).
"""
import argparse
import datetime as dt
import http.client
import json
import logging
import os
import socketserver
import threading
from http.server import BaseHTTPRequestHandler

log = logging.getLogger("proxy")

UPSTREAM_HOST = "api.anthropic.com"
ALLOWED = {"/v1/messages", "/v1/messages/count_tokens"}
DROP = {"host", "x-api-key", "authorization", "connection", "content-length", "accept-encoding"}
DROP_RESPONSE = {"transfer-encoding", "connection", "content-length", "content-encoding"}
OAUTH_BETA = "oauth-2025-04-20"
SOCKET_PATH_LIMIT = 104
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
REFUSAL_STATUS = 429                   # PC-167: the vendor's rate-limit or quota-exhausted answer
REFUSAL_ERROR = "rate_limit_error"     # the error type of that answer, whatever its status
RECORD_VERSION = 1                     # PC-170: `v` of every usage line; lines without it are version 0 (no job, no model)


def https_upstream(method, path, headers, body):
    """Default upstream: returns (status, [(k, v)], iterable of byte chunks)."""
    c = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=120)
    c.request(method, path, body, headers)
    r = c.getresponse()

    def chunks():
        while chunk := r.read(1024):
            yield chunk
    return r.status, r.getheaders(), chunks()


def worker_label(headers, workers):
    """The label of the Worker whose dummy token the request carries, or None."""
    cred = headers.get("x-api-key") or ""
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        cred = cred or auth[7:]
    return workers.get(cred.strip())


def extract_usage(raw):
    """Token usage from a complete response body: plain JSON or an SSE stream. {} if none."""
    text = raw.decode("utf-8", "replace")
    usage = {}
    try:
        obj = json.loads(text)
        return {k: obj["usage"][k] for k in USAGE_FIELDS if k in (obj.get("usage") or {})}
    except (ValueError, AttributeError, TypeError):
        pass
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            ev = json.loads(line[5:])
        except ValueError:
            continue
        u = (ev.get("message") or {}).get("usage") if ev.get("type") == "message_start" else \
            ev.get("usage") if ev.get("type") == "message_delta" else None
        for k in USAGE_FIELDS:
            if u and k in u:
                usage[k] = u[k]  # later (cumulative) values replace earlier ones
    return usage


def extract_model(raw):
    """The model a request or response body names: plain JSON `model`, or the `message_start` event of an SSE stream; None if absent."""
    text = raw.decode("utf-8", "replace")
    try:
        m = json.loads(text).get("model")
        return m if isinstance(m, str) else None
    except (ValueError, AttributeError):
        pass
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                ev = json.loads(line[5:])
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "message_start":
                m = (ev.get("message") or {}).get("model")
                return m if isinstance(m, str) else None
    return None


def read_job(state_path, label):
    """PC-170: the job id of the Worker slot `label`'s current run from the Dispatcher's state file (`jobs`, written before the launch);
    None when there is no file, no entry or no usable one. Re-read on every request, so a restart of either side changes nothing."""
    if not state_path or not label:
        return None
    try:
        with open(state_path) as f:
            job = (json.load(f).get("jobs") or {}).get(label)
    except (OSError, ValueError, AttributeError):
        return None
    return job if isinstance(job, str) and job else None


class Usage:
    """Per-Worker running totals; every request is also appended to a JSONL file (if given)."""

    def __init__(self, path=None):
        self.path = path
        self.totals = {}
        self._lock = threading.Lock()

    def add(self, label, usage, ratelimit=None, refused=None, job=None, model=None):
        """refused (PC-167): {"status", "error"?, "retry_after"?} when the vendor refused the request; such a line counts no tokens.
        job, model (PC-170): written as given, null when None; every line also carries `v`."""
        with self._lock:
            if not refused:
                t = self.totals.setdefault(label, dict.fromkeys(USAGE_FIELDS, 0))
                for k in USAGE_FIELDS:
                    t[k] += usage.get(k) or 0
            if self.path:
                with open(self.path, "a") as f:
                    f.write(json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "worker": label, "job": job, "model": model,
                                        "v": RECORD_VERSION, **{k: usage.get(k) or 0 for k in USAGE_FIELDS},
                                        **({"ratelimit": ratelimit} if ratelimit else {}), **({"refused": refused} if refused else {})}) + "\n")


def ratelimit_headers(headers):
    """Only the response headers whose name contains 'ratelimit' (case-insensitive), as {name: value}; nothing else is recorded."""
    return {k: v for k, v in headers if "ratelimit" in k.lower()}


def refusal(status, headers, raw):
    """PC-167: {"status", "error"?, "retry_after"?} when the upstream answer is a refusal (a 429, or an error of type rate_limit_error), else None."""
    error = None
    try:
        e = json.loads(raw.decode("utf-8", "replace")).get("error")
        error = e.get("type") if isinstance(e, dict) else None
    except (ValueError, AttributeError):
        pass
    if status != REFUSAL_STATUS and error != REFUSAL_ERROR:
        return None
    retry = next((v for k, v in headers if k.lower() == "retry-after"), None)
    return {"status": status, **({"error": error} if error else {}), **({"retry_after": retry} if retry else {})}


def make_handler(token, workers, usage, upstream, state_path=None):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _reply(self, status, label=None):
            log.info("%s %s %s worker=%s", status, self.command, self.path.split("?", 1)[0], label)
            self.send_response(status)
            self.send_header("content-length", "0")
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True

        def handle_any(self):
            path = self.path.split("?", 1)[0]
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            label = worker_label(self.headers, workers)
            if self.command != "POST" or path not in ALLOWED:
                return self._reply(403, label)
            if label is None:
                return self._reply(401)
            job = read_job(state_path, label)   # the run the slot serves when the request arrives
            h = {k: v for k, v in self.headers.items() if k.lower() not in DROP}
            h["Authorization"] = "Bearer " + token
            betas = [b for b in h.get("anthropic-beta", "").split(",") if b]
            if OAUTH_BETA not in betas:
                betas.append(OAUTH_BETA)
            h["anthropic-beta"] = ",".join(betas)
            try:
                status, resp_headers, chunks = upstream("POST", self.path, h, body)
            except OSError as e:
                log.warning("upstream failed path=%s worker=%s: %s", path, label, type(e).__name__)
                return self._reply(502, label)
            log.info("%s POST %s worker=%s", status, path, label)
            self.send_response(status)
            for k, v in resp_headers:
                if k.lower() not in DROP_RESPONSE:
                    self.send_header(k, v)
            self.send_header("connection", "close")
            self.end_headers()
            seen = bytearray()
            for chunk in chunks:
                seen += chunk
                self.wfile.write(chunk)
                self.wfile.flush()
            self.close_connection = True
            model = extract_model(bytes(seen)) or extract_model(body)
            if status == 200 and path == "/v1/messages":
                u = extract_usage(bytes(seen))
                if u:
                    usage.add(label, u, ratelimit_headers(resp_headers), job=job, model=model)
            elif status != 200 and (r := refusal(status, resp_headers, bytes(seen))):
                log.warning("refused POST %s worker=%s job=%s: %s", path, label, job, r)
                usage.add(label, {}, ratelimit_headers(resp_headers), refused=r, job=job, model=model)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = handle_any

    return H


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        r, _ = super().get_request()
        return r, ("unix", 0)


def make_server(socket_path, token, workers, usage, upstream=https_upstream, state_path=None):
    if len(socket_path.encode()) >= SOCKET_PATH_LIMIT:
        raise ValueError("socket path must be shorter than %d bytes" % SOCKET_PATH_LIMIT)
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    srv = Server(socket_path, make_handler(token, workers, usage, upstream, state_path))
    os.chmod(socket_path, 0o600)
    return srv


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--socket", required=True)
    p.add_argument("--token-file", required=True)
    p.add_argument("--worker", action="append", default=[], metavar="LABEL=DUMMY_TOKEN")
    p.add_argument("--usage-file")
    p.add_argument("--state", help="the Dispatcher's state file: the job id of each Worker slot's run (PC-170); without it `job` is null")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s proxy %(message)s")
    with open(a.token_file) as f:
        token = f.read().strip()
    workers = {d: l for l, _, d in (w.partition("=") for w in a.worker)}
    srv = make_server(a.socket, token, workers, Usage(a.usage_file), state_path=a.state)
    log.info("listening on %s for %d workers", a.socket, len(workers))
    srv.serve_forever()


if __name__ == "__main__":
    main()
