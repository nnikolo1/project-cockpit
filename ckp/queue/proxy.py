"""Host reverse proxy of 4g/4h: listens only on a Unix socket, forwards only POST /v1/messages
(and /v1/messages/count_tokens) to the model API, strips any client credential, adds the owner's
subscription token, tells the Workers apart by their own dummy token and records token usage.

    python3 -m dispatcher.proxy --socket S --token-file F --worker label=dummy [...] --usage-file U [--state D]

The token is read from the file F (outside git); it is never logged or printed. PC-170: every usage line carries `job` (the job id of
the Worker slot's current run, `<task>/<attempt>`, read from the Dispatcher's state file D at the request; null when not known), `model`
(as the response, else the request, names it; null if absent) and `v` (the record version).

PC-160, the package relay: `GET|HEAD /pkg/<host>/<path>` is fetched read-only from https://<host>/<path> when <host> is on the owner's
allowlist, the setting `package_hosts` (empty by default, re-read at every request, so an empty or unreadable list passes nothing); any
other method or host is refused. Links to listed hosts in a text answer (an index page) and a redirect's `Location` to a listed host are
rewritten to come back through the relay; a `Location` to another host is passed unchanged, so it leads nowhere from a Worker. The
relay's own refusals carry the header `X-Package-Relay` (the reason), which tells them from the upstream's; the Workers' `fetch`
(dispatcher/image/fetch) reads pages through it.

PC-187, the relay's reach: every relay request names its Worker slot by the slot's dummy token (`Authorization: Bearer`, `x-api-key`, or
the password of Basic credentials, as pip sends those of its index URL); a request without a known slot is refused. The setting
`fetch_policy` (re-read at every request; unreadable: `allowlist`) with the value `open_for_research` lets a slot whose current task is of
type `research` (the Dispatcher's state map `types`, re-read at every request; no entry or no readable state: not research) read any
https host, its links and redirects coming back through the relay; every other case keeps the allowlist. Every request the relay serves
is logged with the slot, the job id and the host (never the page), a refused one with the reason.
What comes back is untrusted data. Web search needs no relay: the model service's own search runs inside /v1/messages.

PC-188: `GET /health` is answered by the proxy itself, without the upstream: `ok <start time>` (ISO 8601, UTC, seconds), so that a
request through the relay inside the container shows that it reaches this proxy (`ckp queue proxy restart` checks it after a restart).
"""
import argparse
import base64
import datetime as dt
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import socketserver
import ssl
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
PACKAGE_PREFIX = "/pkg/"                # PC-160: the package relay's path, /pkg/<host>/<path>
READ_METHODS = {"GET", "HEAD"}
HOST_NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")   # a DNS name: no port, user or path
RELAY_HOST = re.compile(r"[A-Za-z0-9.:\[\]-]+")    # the Host header the Worker sent, the base of rewritten links
PACKAGE_PASS = {"content-type", "content-length", "etag", "last-modified", "cache-control", "location"}
REWRITE_TYPES = ("text/", "application/json", "application/vnd.pypi.simple")
REWRITE_LIMIT = 32 * 1024 * 1024       # a text answer (index page) larger than this is refused (502) rather than held in memory
FETCH_POLICIES = ("allowlist", "open_for_research")   # PC-187: the setting `fetch_policy`; the first is the default and the fallback
RESEARCH = "research"                  # the task type that `open_for_research` opens the relay to
ANY_HTTPS_LINK = re.compile(rb"https://([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+)/")
RECORD_VERSION = 1                    # PC-170: `v` of every usage line; lines without it are version 0 (no job, no model)
HEALTH_PATH = "/health"                 # PC-188: answered by the proxy itself, `ok <start time>`


def https_upstream(method, path, headers, body):
    """Default upstream: returns (status, [(k, v)], iterable of byte chunks)."""
    c = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=120)
    c.request(method, path, body, headers)
    r = c.getresponse()

    def chunks():
        while chunk := r.read(1024):
            yield chunk
    return r.status, r.getheaders(), chunks()


class NotPublic(OSError):
    """PC-187: the host of a research read resolves to no address or to one that is not globally routable (loopback, private, ...)."""


def public_address(host, resolve=socket.getaddrinfo):
    """PC-187: the address a research read connects to: the first of the host's addresses when all of them are global; else NotPublic.
    The caller connects to that very address, so a second resolution cannot change it."""
    try:
        ips = [a[4][0] for a in resolve(host, 443, type=socket.SOCK_STREAM)]
    except socket.gaierror as e:
        raise NotPublic(f"{host} does not resolve") from e
    if not ips or not all(ipaddress.ip_address(ip.split("%", 1)[0]).is_global for ip in ips):
        raise NotPublic(f"{host} is not a public address")
    return ips[0]


class _PinnedHTTPS(http.client.HTTPSConnection):
    """An https connection to a checked address, with the host's name for the certificate check and the Host header."""

    def __init__(self, host, ip, timeout):
        super().__init__(host, timeout=timeout)
        self.ip, self.context = ip, ssl.create_default_context()

    def connect(self):
        self.sock = self.context.wrap_socket(socket.create_connection((self.ip, self.port), self.timeout), server_hostname=self.host)


def https_package(method, host, path, headers, public_only=False):
    """Default package upstream: a read of https://<host><path>; returns (status, [(k, v)], iterable of byte chunks). public_only
    (PC-187, a research read of any host): only to a global address (NotPublic otherwise), connected to the address that was checked."""
    c = _PinnedHTTPS(host, public_address(host), 60) if public_only else http.client.HTTPSConnection(host, timeout=60)
    c.request(method, path, headers=headers)
    r = c.getresponse()

    def chunks():
        while chunk := r.read(65536):
            yield chunk
    return r.status, r.getheaders(), chunks()


def setting_package_hosts():
    """The owner's allowlist, the setting `package_hosts`, read now; an empty set when it cannot be read (fail closed)."""
    try:
        from ckp.settings import service   # late: the proxy needs the settings only for the relay
        r = service.get("package_hosts")
        return {h.lower() for h in r["data"]["value"]} if r["ok"] else set()
    except Exception:   # noqa: BLE001 - whatever goes wrong, nothing passes
        log.exception("package_hosts unreadable: the package relay passes nothing")
        return set()


def setting_fetch_policy():
    """PC-187: the setting `fetch_policy`, read now; `allowlist` when it cannot be read or is not a known value (fail closed)."""
    try:
        from ckp.settings import service   # late, as for package_hosts
        r = service.get("fetch_policy")
        return r["data"]["value"] if r["ok"] and r["data"]["value"] in FETCH_POLICIES else FETCH_POLICIES[0]
    except Exception:   # noqa: BLE001 - whatever goes wrong, the allowlist rule applies
        log.exception("fetch_policy unreadable: the package relay keeps the allowlist")
        return FETCH_POLICIES[0]


def package_env(base_url, token=None):
    """The environment that points a Worker's package managers (pip is the one in the image) and its page reader `fetch` at the relay;
    with the slot's dummy token (PC-187) both name their slot: pip by the credentials of its index URL, `fetch` by PACKAGE_RELAY_TOKEN."""
    scheme, sep, rest = base_url.partition("://")
    index = f"{scheme}{sep}worker:{token}@{rest}" if token else base_url
    env = {"PIP_INDEX_URL": f"{index}{PACKAGE_PREFIX}pypi.org/simple/", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PACKAGE_RELAY": base_url}
    return dict(env, PACKAGE_RELAY_TOKEN=token) if token else env


def rewrite_links(data, hosts, base):
    """`https://<host>/` of every listed host becomes `<base><host>/`, so that a link in an index page comes back through the relay;
    hosts None (PC-187, a research slot under `open_for_research`): every https host."""
    if hosts is None:
        return ANY_HTTPS_LINK.sub(lambda m: base.encode() + m.group(1).lower() + b"/", data)
    for h in sorted(hosts):
        data = data.replace(f"https://{h}/".encode(), f"{base}{h}/".encode())
    return data


def worker_label(headers, workers):
    """The label of the Worker whose dummy token the request carries, or None."""
    cred = headers.get("x-api-key") or ""
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        cred = cred or auth[7:]
    return workers.get(cred.strip())


def relay_slot(headers, workers):
    """PC-187: the Worker slot a relay request names by its dummy token (as worker_label, or the password of Basic credentials), or None."""
    label = worker_label(headers, workers)
    auth = headers.get("authorization") or ""
    if label is None and auth.lower().startswith("basic "):
        try:
            label = workers.get(base64.b64decode(auth[6:].strip(), validate=True).decode().partition(":")[2])
        except ValueError:   # binascii.Error and UnicodeDecodeError are ValueErrors
            return None
    return label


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


def read_slot(state_path, label, key):
    """The entry of the Worker slot `label` in the map `key` of the Dispatcher's state file (written before the launch): a non-empty
    string, else None (no file, no entry, no usable one). Re-read on every request, so a restart of either side changes nothing."""
    if not state_path or not label:
        return None
    try:
        with open(state_path) as f:
            v = (json.load(f).get(key) or {}).get(label)
    except (OSError, ValueError, AttributeError):
        return None
    return v if isinstance(v, str) and v else None


def read_job(state_path, label):
    """PC-170: the job id of the slot's current run (`jobs`), or None."""
    return read_slot(state_path, label, "jobs")


def read_task_type(state_path, label):
    """PC-187: the type of the slot's current task (`types`), or None, which counts as not research."""
    return read_slot(state_path, label, "types")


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


def make_handler(token, workers, usage, upstream, state_path=None, package_hosts=setting_package_hosts, package_upstream=https_package,
                 fetch_policy=setting_fetch_policy):
    started = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _reply(self, status, label=None, relay=None):
            if not relay:   # the relay logs its own refusals, without the page
                log.info("%s %s %s worker=%s", status, self.command, self.path.split("?", 1)[0], label)
            self.send_response(status)
            if relay:
                self.send_header("x-package-relay", relay)   # the relay's own refusal, not the upstream's answer
            self.send_header("content-length", "0")
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True

        def package(self):
            """PC-160, PC-187: a read through the relay; refused: no known slot (401), another method (405), a host it may not read (403)."""
            host, _, rest = self.path[len(PACKAGE_PREFIX):].partition("/")
            host = host.lower()
            label = relay_slot(self.headers, workers)
            job = read_job(state_path, label)

            def refuse(status, reason):
                log.warning("package relay refused %s slot=%s job=%s host=%s: %s", self.command, label, job, host[:100], reason)
                return self._reply(status, label, relay=reason)
            if label is None:
                return refuse(401, "unknown slot")
            if self.command not in READ_METHODS:
                return refuse(405, "not a read")
            listed = package_hosts()
            research = read_task_type(state_path, label) == RESEARCH and fetch_policy() == "open_for_research"
            hosts = None if research else listed   # None: every https host (rewrite_links)
            if not HOST_NAME.fullmatch(host) or not (research or host in listed):
                return refuse(403, "host not on the allowlist")
            sent = self.headers.get("host") or ""
            base = f"http://{sent if RELAY_HOST.fullmatch(sent) else '127.0.0.1'}{PACKAGE_PREFIX}"
            h = {"User-Agent": "cockpit-package-relay", "Accept": self.headers.get("accept") or "*/*", "Accept-Encoding": "identity"}
            try:   # an unlisted host of a research read: global addresses only, never the owner's loopback or network
                status, resp_headers, chunks = package_upstream(self.command, host, "/" + rest, h,
                                                                **({"public_only": True} if host not in listed else {}))
            except NotPublic:
                return refuse(403, "not a public address")
            except OSError as e:
                log.warning("package relay upstream of %s failed: %s", host, type(e).__name__)
                return refuse(502, "upstream failed")
            ctype = next((v for k, v in resp_headers if k.lower() == "content-type"), "")
            body = None
            if self.command == "GET" and ctype.lower().startswith(REWRITE_TYPES):
                body = bytearray()
                for chunk in chunks:
                    body += chunk
                    if len(body) > REWRITE_LIMIT:
                        return refuse(502, "text answer too large")
                body = rewrite_links(bytes(body), hosts, base)
            log.info("package relay served %s %s slot=%s job=%s host=%s%s", status, self.command, label, job, host,
                     " (research)" if research else "")
            self.send_response(status)
            for k, v in resp_headers:
                k = k.lower()
                if k in PACKAGE_PASS and not (k == "content-length" and body is not None):
                    self.send_header(k, rewrite_links(v.encode(), hosts, base).decode() if k == "location" else v)
            if body is not None:
                self.send_header("content-length", str(len(body)))
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True
            if self.command == "HEAD":
                return
            for chunk in [body] if body is not None else chunks:
                self.wfile.write(chunk)
            self.wfile.flush()

        def health(self):
            body = f"ok {started}\n".encode()
            self.send_response(200)
            self.send_header("content-type", "text/plain")
            self.send_header("content-length", str(len(body)))
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(body)

        def handle_any(self):
            if self.path.startswith(PACKAGE_PREFIX):
                return self.package()
            path = self.path.split("?", 1)[0]
            if self.command == "GET" and path == HEALTH_PATH:
                return self.health()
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

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = handle_any

    return H


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        r, _ = super().get_request()
        return r, ("unix", 0)


def make_server(socket_path, token, workers, usage, upstream=https_upstream, state_path=None, package_hosts=setting_package_hosts,
                package_upstream=https_package, fetch_policy=setting_fetch_policy):
    if len(socket_path.encode()) >= SOCKET_PATH_LIMIT:
        raise ValueError("socket path must be shorter than %d bytes" % SOCKET_PATH_LIMIT)
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    srv = Server(socket_path, make_handler(token, workers, usage, upstream, state_path, package_hosts, package_upstream, fetch_policy))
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
