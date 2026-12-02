"""PC-160: the package relay of the host proxy (read-only, only to the hosts of the owner's allowlist `package_hosts`, empty by default)
and the setting it reads (changed through the settings service, before and after logged)."""
import base64
import json
import os
import tempfile
import threading

import pytest

from ckp import settings
from ckp.api import settings as api_settings
from ckp.settings import definition as D
from dispatcher import proxy
from tests.dispatcher.test_proxy import UnixConn

INDEX = b'<a href="https://files.pythonhosted.org/packages/x/demo-1.0.whl">demo</a> <a href="https://elsewhere.example/y">y</a>'


SLOT = {}   # PC-187: the fetch policy and the Dispatcher's state file of the running `relay`


@pytest.fixture
def relay():
    """The proxy with the package relay; slot `a` has the token dummy-a. SLOT["policy"] is the fetch policy it reads at every request,
    SLOT["state"] the Dispatcher's state file (absent at first)."""
    d = tempfile.mkdtemp(dir="/tmp")
    sock = os.path.join(d, "p.sock")
    SLOT.update(policy="allowlist", state=os.path.join(d, "state.json"), public_only=[])
    calls, hosts = [], set()
    answers = {"text": ([("Content-Type", "text/html"), ("Content-Length", str(len(INDEX))), ("Set-Cookie", "x=1")], [INDEX]),
               "bin": ([("Content-Type", "application/octet-stream"), ("Content-Length", "4")], [b"\x00\x01", b"\x02\x03"])}

    def upstream(method, host, path, headers, public_only=False):
        calls.append((method, host, path, headers))
        SLOT["public_only"].append(public_only)
        h, chunks = answers["bin" if path.endswith(".whl") else "text"]
        return 200, h, iter(chunks)

    def model(*a):
        raise AssertionError("the model upstream is not used by the relay")
    srv = proxy.make_server(sock, "REAL", {"dummy-a": "a"}, proxy.Usage(), model, state_path=SLOT["state"], package_hosts=lambda: hosts,
                            package_upstream=upstream, fetch_policy=lambda: SLOT["policy"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield sock, calls, hosts
    srv.shutdown()
    srv.server_close()


def ask(sock, method, path, headers=None):
    """A request of slot `a` (its token as a Bearer credential, as fetch sends it) unless `headers` say otherwise."""
    c = UnixConn(sock)
    c.request(method, path, None, dict({"Host": "127.0.0.1:8089", "Authorization": "Bearer dummy-a"}, **(headers or {})))
    r = c.getresponse()
    return r.status, dict((k.lower(), v) for k, v in r.getheaders()), r.read()


def test_an_empty_list_passes_nothing(relay):
    sock, calls, _ = relay
    for path in ("/pkg/pypi.org/simple/demo/", "/pkg/files.pythonhosted.org/x.whl", "/pkg/"):
        assert ask(sock, "GET", path)[0] == 403
    assert calls == []


@pytest.mark.parametrize("host", ["evil.example", "pypi.org@evil.example", "pypi.org:8443", "pypi.org.evil.example", "localhost", "1.1.1.1"])
def test_a_host_not_on_the_list_is_refused(relay, host):
    sock, calls, hosts = relay
    hosts.add("pypi.org")
    assert ask(sock, "GET", f"/pkg/{host}/simple/")[0] == 403
    assert calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_a_method_other_than_read_is_refused(relay, method):
    sock, calls, hosts = relay
    hosts.add("pypi.org")
    assert ask(sock, method, "/pkg/pypi.org/simple/demo/")[0] == 405
    assert calls == []


def test_a_listed_host_is_read_and_its_links_come_back_through_the_relay(relay):
    sock, calls, hosts = relay
    hosts.update({"pypi.org", "files.pythonhosted.org"})
    st, h, body = ask(sock, "GET", "/pkg/PyPI.org/simple/demo/?x=1", {"x-api-key": "dummy-a", "Accept": "text/html"})
    assert st == 200
    method, host, path, sent = calls[0]
    assert (method, host, path) == ("GET", "pypi.org", "/simple/demo/?x=1")
    assert sent["Accept"] == "text/html" and not {k.lower() for k in sent} & {"x-api-key", "authorization", "cookie"}
    assert b"http://127.0.0.1:8089/pkg/files.pythonhosted.org/packages/x/demo-1.0.whl" in body
    assert b"https://elsewhere.example/y" in body          # a host not on the list is left as it is: unreachable from the Worker
    assert h["content-length"] == str(len(body)) and "set-cookie" not in h


def test_a_binary_is_streamed_unchanged_and_head_has_no_body(relay):
    sock, calls, hosts = relay
    hosts.add("files.pythonhosted.org")
    st, h, body = ask(sock, "GET", "/pkg/files.pythonhosted.org/packages/x/demo-1.0.whl")
    assert (st, body, h["content-length"]) == (200, b"\x00\x01\x02\x03", "4")
    st, h, body = ask(sock, "HEAD", "/pkg/files.pythonhosted.org/packages/x/demo-1.0.whl")
    assert (st, body) == (200, b"") and calls[-1][0] == "HEAD"


def test_the_model_path_is_unchanged(relay):
    sock, calls, hosts = relay
    hosts.add("pypi.org")
    assert ask(sock, "GET", "/v1/messages", {"x-api-key": "dummy-a"})[0] == 403
    assert ask(sock, "HEAD", "/v1/messages", {"x-api-key": "dummy-a"})[0] == 403
    assert calls == []


def test_a_redirect_to_a_listed_host_comes_back_through_the_relay_and_any_other_is_left_unreachable(relay):
    _, _, hosts = relay   # its allowlist; the fixture's upstream answers 200, so a redirecting one here
    hosts.update({"pypi.org", "files.pythonhosted.org"})
    sock = os.path.join(tempfile.mkdtemp(dir="/tmp"), "r.sock")
    targets = {"/in": "https://files.pythonhosted.org/x.whl", "/out": "https://elsewhere.example/x"}
    srv = proxy.make_server(sock, "REAL", {"dummy-a": "a"}, proxy.Usage(), None, package_hosts=lambda: hosts,
                            package_upstream=lambda m, h, p, hd, **kw: (302, [("Location", targets[p]), ("Content-Length", "0")], iter([b""])))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert ask(sock, "GET", "/pkg/pypi.org/in")[1]["location"] == "http://127.0.0.1:8089/pkg/files.pythonhosted.org/x.whl"
        assert ask(sock, "GET", "/pkg/pypi.org/out")[1]["location"] == "https://elsewhere.example/x"   # no route from a Worker
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_relays_own_refusals_are_marked_and_the_upstreams_answers_are_not(relay):
    sock, _, hosts = relay
    hosts.add("pypi.org")
    assert ask(sock, "GET", "/pkg/evil.example/x")[1]["x-package-relay"] == "host not on the allowlist"
    assert ask(sock, "POST", "/pkg/pypi.org/x")[1]["x-package-relay"] == "not a read"
    assert "x-package-relay" not in ask(sock, "GET", "/pkg/pypi.org/simple/")[1]


def test_package_env_points_pip_at_the_relay():
    assert proxy.package_env("http://127.0.0.1:8089")["PIP_INDEX_URL"] == "http://127.0.0.1:8089/pkg/pypi.org/simple/"
    env = proxy.package_env("http://127.0.0.1:8089", "dummy-a")   # PC-187: with the slot's token pip and fetch name their slot
    assert env["PIP_INDEX_URL"] == "http://worker:dummy-a@127.0.0.1:8089/pkg/pypi.org/simple/" and env["PACKAGE_RELAY_TOKEN"] == "dummy-a"
    assert env["PACKAGE_RELAY"] == "http://127.0.0.1:8089"


# ---------- PC-187: the fetch policy (the setting `fetch_policy`, the slot's task type) ----------
def state(**types):
    """The Dispatcher's state file as the proxy reads it: slot `a` runs job x-1/1 with the given `types` map."""
    with open(SLOT["state"], "w") as f:
        json.dump({"workers": {}, "jobs": {"a": "x-1/1"}, "types": types}, f)


def test_a_research_slot_reads_an_unlisted_host_only_under_open_for_research(relay):
    sock, calls, hosts = relay
    state(a="research")
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403          # allowlist (the default): the type changes nothing
    SLOT["policy"] = "open_for_research"                                   # the setting changes: the next request reads it
    st, _, body = ask(sock, "GET", "/pkg/docs.example/a.html")
    assert st == 200 and calls[-1][:3] == ("GET", "docs.example", "/a.html")
    # every https link comes back through the relay
    assert b"http://127.0.0.1:8089/pkg/files.pythonhosted.org/packages/" in body and b"http://127.0.0.1:8089/pkg/elsewhere.example/y" in body
    assert ask(sock, "HEAD", "/pkg/docs.example/a.html")[0] == 200
    SLOT["policy"] = "allowlist"                                           # and back: refused again at once
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403
    assert len(calls) == 2


@pytest.mark.parametrize("policy", proxy.FETCH_POLICIES)
@pytest.mark.parametrize("ttype", ["feature", "bug", "doc", "Research", ""])
def test_other_kinds_are_refused_an_unlisted_host_and_read_a_listed_one_under_both_values(relay, policy, ttype):
    sock, calls, hosts = relay
    hosts.add("pypi.org")
    SLOT["policy"] = policy
    state(a=ttype)
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403
    assert ask(sock, "GET", "/pkg/pypi.org/simple/")[0] == 200
    assert [c[1] for c in calls] == ["pypi.org"]


def test_an_unknown_slot_an_entry_without_a_type_and_an_unreadable_state_are_refused(relay):
    sock, calls, hosts = relay
    SLOT["policy"] = "open_for_research"
    state(a="research")
    for headers in ({"Authorization": "Bearer dummy-zz"}, {"Authorization": ""}, {"Authorization": "Basic !!"}):
        st, h, _ = ask(sock, "GET", "/pkg/docs.example/a.html", headers)
        assert (st, h["x-package-relay"]) == (401, "unknown slot")
    hosts.add("pypi.org")
    assert ask(sock, "GET", "/pkg/pypi.org/simple/", {"Authorization": ""})[0] == 401   # a listed host needs a known slot, too
    state(b="research")                                                    # no entry for slot a
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403
    with open(SLOT["state"], "w") as f:
        json.dump({"jobs": {"a": "x-1/1"}}, f)                            # no `types` at all
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403
    with open(SLOT["state"], "w") as f:
        f.write("{not json")
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403
    os.unlink(SLOT["state"])
    assert ask(sock, "GET", "/pkg/docs.example/a.html")[0] == 403
    assert calls == []


def test_only_an_unlisted_host_of_a_research_read_is_limited_to_public_addresses(relay):
    sock, calls, hosts = relay
    hosts.add("pypi.org")
    SLOT["policy"] = "open_for_research"
    state(a="research")
    ask(sock, "GET", "/pkg/pypi.org/simple/")
    ask(sock, "GET", "/pkg/docs.example/a.html")
    state(a="feature")
    ask(sock, "GET", "/pkg/pypi.org/simple/")
    assert SLOT["public_only"] == [False, True, False]


def test_a_research_read_of_a_private_address_is_refused(relay):
    _, _, hosts = relay
    sock = os.path.join(tempfile.mkdtemp(dir="/tmp"), "n.sock")

    def upstream(m, h, p, hd, public_only=False):
        raise proxy.NotPublic(f"{h} is not a public address")
    srv = proxy.make_server(sock, "REAL", {"dummy-a": "a"}, proxy.Usage(), None, state_path=SLOT["state"], package_hosts=lambda: hosts,
                            fetch_policy=lambda: "open_for_research", package_upstream=upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        state(a="research")
        st, h, _ = ask(sock, "GET", "/pkg/intranet.example/a.html")
        assert (st, h["x-package-relay"]) == (403, "not a public address")
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("ips", [["127.0.0.1"], ["10.0.0.7"], ["192.168.1.2"], ["169.254.169.254"], ["::1"], ["fe80::1%en0"],
                                 ["93.184.215.14", "127.0.0.1"], []])
def test_public_address_refuses_any_address_that_is_not_global(ips):
    resolve = lambda host, port, type: [(2, 1, 6, "", (ip, port)) for ip in ips]   # noqa: E731
    with pytest.raises(proxy.NotPublic):
        proxy.public_address("x.example", resolve)


def test_the_default_upstream_refuses_a_research_read_of_the_loopback_before_connecting():
    with pytest.raises(proxy.NotPublic):
        proxy.https_package("GET", "localhost", "/", {}, public_only=True)   # resolved from the hosts file: no network


def test_public_address_returns_the_checked_address_and_refuses_an_unknown_name():
    assert proxy.public_address("x.example", lambda h, p, type: [(2, 1, 6, "", ("93.184.215.14", p)), (10, 1, 6, "", ("2606:2800:21f:cb07::1", p, 0, 0))]) == "93.184.215.14"

    def nxdomain(h, p, type):
        raise proxy.socket.gaierror("no such name")
    with pytest.raises(proxy.NotPublic, match="does not resolve"):
        proxy.public_address("x.example", nxdomain)


def test_pips_basic_credentials_name_the_slot(relay):
    sock, calls, hosts = relay
    hosts.add("pypi.org")
    basic = "Basic " + base64.b64encode(b"worker:dummy-a").decode()
    assert ask(sock, "GET", "/pkg/pypi.org/simple/", {"Authorization": basic})[0] == 200
    assert not {k.lower() for k in calls[0][3]} & {"authorization"}


@pytest.mark.parametrize("host", ["docs.example:8443", "user@docs.example", "localhost", "http:", "docs.example..", "[::1]"])
def test_a_research_slot_still_needs_a_plain_https_host_and_a_read(relay, host):
    sock, calls, _ = relay
    SLOT["policy"] = "open_for_research"
    state(a="research")
    assert ask(sock, "GET", f"/pkg/{host}/a.html")[0] == 403
    assert ask(sock, "POST", "/pkg/docs.example/a.html")[0] == 405
    assert calls == []


def test_a_redirect_comes_back_through_the_relay_only_for_what_the_slot_may_read(relay):
    _, _, hosts = relay
    hosts.add("pypi.org")
    sock = os.path.join(tempfile.mkdtemp(dir="/tmp"), "r.sock")
    targets = {"/out": "https://elsewhere.example/x", "/plain": "http://elsewhere.example/x"}
    srv = proxy.make_server(sock, "REAL", {"dummy-a": "a"}, proxy.Usage(), None, state_path=SLOT["state"], package_hosts=lambda: hosts,
                            fetch_policy=lambda: SLOT["policy"],
                            package_upstream=lambda m, h, p, hd, **kw: (302, [("Location", targets[p]), ("Content-Length", "0")], iter([b""])))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        state(a="research")
        assert ask(sock, "GET", "/pkg/pypi.org/out")[1]["location"] == "https://elsewhere.example/x"     # allowlist: left unreachable
        SLOT["policy"] = "open_for_research"
        assert ask(sock, "GET", "/pkg/pypi.org/out")[1]["location"] == "http://127.0.0.1:8089/pkg/elsewhere.example/x"
        assert ask(sock, "GET", "/pkg/pypi.org/plain")[1]["location"] == "http://elsewhere.example/x"     # not https: never relayed
        state(a="feature")
        assert ask(sock, "GET", "/pkg/pypi.org/out")[1]["location"] == "https://elsewhere.example/x"
    finally:
        srv.shutdown()
        srv.server_close()


def test_every_request_is_logged_with_slot_job_and_host_never_the_page(relay, caplog):
    sock, _, hosts = relay
    hosts.add("pypi.org")
    state(a="research")
    SLOT["policy"] = "open_for_research"
    caplog.set_level("INFO", logger="proxy")
    ask(sock, "GET", "/pkg/pypi.org/simple/secret-page/?q=token")
    ask(sock, "GET", "/pkg/docs.example/secret-page")
    ask(sock, "GET", "/pkg/localhost/secret-page")
    ask(sock, "GET", "/pkg/pypi.org/secret-page", {"Authorization": ""})
    lines = [r.getMessage() for r in caplog.records]
    assert "package relay served 200 GET slot=a job=x-1/1 host=pypi.org (research)" in lines
    assert "package relay served 200 GET slot=a job=x-1/1 host=docs.example (research)" in lines
    assert "package relay refused GET slot=a job=x-1/1 host=localhost: host not on the allowlist" in lines
    assert "package relay refused GET slot=None job=None host=pypi.org: unknown slot" in lines
    assert not [x for x in lines if "secret-page" in x]


def test_the_dispatcher_writes_the_task_type_before_the_launch_and_frees_it_with_the_slot(tmp_path):
    from dispatcher import core
    from tests.dispatcher.test_core import T
    from tests.dispatcher.test_proxy_job import dispatcher_world
    t = T("x-1")
    t.type = "research"
    w = dispatcher_world(tmp_path, str(tmp_path), [t, T("x-2")])         # x-2 has no type: no entry, which counts as not research
    seen = []
    launch = w.runtime.launch
    w.runtime.launch = lambda user, tid, **k: (seen.append(core.load_state(w.state).get("types")), launch(user, tid, **k))[1]
    w.fire()
    assert seen == [{"worker1": "research"}] and w.worker()["type"] == "research"
    assert proxy.read_task_type(w.state, "worker1") == "research"
    w.alive_pids = {4242}
    w.fire()
    assert seen[-1] == {"worker1": "research"} and proxy.read_task_type(w.state, "worker2") is None
    w.runtime.outbox["x-1"] = (True, None, "no note")
    w.alive_pids, w.tasks.tasks = set(), []
    w.now += 60
    w.fire()                                                               # both runs ended: the slots are free
    assert core.load_state(w.state)["types"] == {}


# ---------- the setting ----------
@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("CP_HOME", str(tmp_path / "home"))
    return tmp_path / "actions.jsonl"


def test_the_allowlist_is_empty_by_default(cfg):
    assert D.BY_KEY["package_hosts"]["default"] == []
    assert proxy.setting_package_hosts() == set()


def test_a_change_is_logged_with_before_and_after_and_the_proxy_reads_it_at_once(cfg):
    r = settings.set("package_hosts", ["pypi.org", "files.pythonhosted.org"], by="owner", action_log=cfg)
    assert r["ok"], r
    rec = json.loads(cfg.read_text().splitlines()[-1])
    assert (rec["key"], rec["before"], rec["after"], rec["by"]) == ("package_hosts", [], ["pypi.org", "files.pythonhosted.org"], "owner")
    assert proxy.setting_package_hosts() == {"pypi.org", "files.pythonhosted.org"}


@pytest.mark.parametrize("value", [["pypi.org:443"], ["https://pypi.org"], ["user@pypi.org"], ["pypi.org/simple"], "pypi.org"])
def test_a_bad_entry_is_refused_and_nothing_written(cfg, value):
    assert not settings.set("package_hosts", value, by="owner", action_log=cfg)["ok"]
    assert not cfg.exists() and proxy.setting_package_hosts() == set()


def test_a_worker_cannot_change_the_allowlist(cfg):
    assert not settings.set("package_hosts", ["pypi.org"], by="worker", action_log=cfg)["ok"]
    assert proxy.setting_package_hosts() == set()


def test_an_unreadable_settings_file_passes_nothing(cfg, tmp_path):
    f = tmp_path / "home" / "config" / "settings.json"
    f.parent.mkdir(parents=True)
    f.write_text("{not json")
    assert proxy.setting_package_hosts() == set()


def test_the_page_saves_the_list_from_its_text_field(cfg, monkeypatch):
    from ckp.api import queue as api_queue
    monkeypatch.setattr(api_queue, "action_log_path", lambda p: cfg)
    r = api_settings.save_setting({"name": "p"}, {"key": "package_hosts", "value": " pypi.org, files.pythonhosted.org "})
    assert r["ok"] and r["data"]["after"] == ["pypi.org", "files.pythonhosted.org"]
    assert api_settings.save_setting({"name": "p"}, {"key": "package_hosts", "value": ""})["data"]["after"] == []
    assert len(cfg.read_text().splitlines()) == 2


# ---------- PC-187: the setting `fetch_policy` ----------
def test_the_fetch_policy_is_a_choice_of_two_values_with_the_allowlist_by_default(cfg, tmp_path):
    s = D.BY_KEY["fetch_policy"]
    assert (s["group"], s["scope"], s["type"], s["default"], s["choices"]) == ("proxy", "global", "str", "allowlist", proxy.FETCH_POLICIES)
    assert proxy.setting_fetch_policy() == "allowlist"
    f = tmp_path / "home" / "config" / "settings.json"
    f.parent.mkdir(parents=True)
    f.write_text("{not json")
    assert proxy.setting_fetch_policy() == "allowlist"                     # unreadable: the allowlist rule


@pytest.mark.parametrize("value", proxy.FETCH_POLICIES)
def test_each_value_is_set_logged_with_before_and_after_and_read_at_once(cfg, value):
    r = settings.set("fetch_policy", value, by="owner", action_log=cfg)
    assert r["ok"], r
    rec = json.loads(cfg.read_text().splitlines()[-1])
    assert (rec["key"], rec["before"], rec["after"]) == ("fetch_policy", "allowlist", value)
    assert proxy.setting_fetch_policy() == value


@pytest.mark.parametrize("value", ["open", "OPEN_FOR_RESEARCH", "", True, ["allowlist"]])
def test_another_value_is_refused_and_nothing_written(cfg, value):
    assert not settings.set("fetch_policy", value, by="owner", action_log=cfg)["ok"]
    assert not cfg.exists() and proxy.setting_fetch_policy() == "allowlist"


def test_a_worker_cannot_change_the_fetch_policy(cfg):
    assert not settings.set("fetch_policy", "open_for_research", by="worker", action_log=cfg)["ok"]
    assert proxy.setting_fetch_policy() == "allowlist"


def test_the_page_saves_and_refuses_the_fetch_policy_like_the_command_line(cfg, monkeypatch):
    from ckp.api import queue as api_queue
    monkeypatch.setattr(api_queue, "action_log_path", lambda p: cfg)
    assert [f["choices"] for f in api_settings.get_settings({"name": "p"})["fields"] if f["key"] == "fetch_policy"] == [list(proxy.FETCH_POLICIES)]
    r = api_settings.save_setting({"name": "p"}, {"key": "fetch_policy", "value": " open_for_research "})
    assert r["ok"] and (r["data"]["before"], r["data"]["after"]) == ("allowlist", "open_for_research")
    assert proxy.setting_fetch_policy() == "open_for_research"
    bad = api_settings.save_setting({"name": "p"}, {"key": "fetch_policy", "value": "everything"})
    assert not bad["ok"] and bad["error"] == settings.set("fetch_policy", "everything", by="owner", action_log=cfg)["error"]
    assert len(cfg.read_text().splitlines()) == 1 and proxy.setting_fetch_policy() == "open_for_research"
