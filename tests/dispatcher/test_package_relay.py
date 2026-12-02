"""PC-160: the package relay of the host proxy (read-only, only to the hosts of the owner's allowlist `package_hosts`, empty by default)
and the setting it reads (changed through the settings service, before and after logged)."""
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


@pytest.fixture
def relay():
    d = tempfile.mkdtemp(dir="/tmp")
    sock = os.path.join(d, "p.sock")
    calls, hosts = [], set()
    answers = {"text": ([("Content-Type", "text/html"), ("Content-Length", str(len(INDEX))), ("Set-Cookie", "x=1")], [INDEX]),
               "bin": ([("Content-Type", "application/octet-stream"), ("Content-Length", "4")], [b"\x00\x01", b"\x02\x03"])}

    def upstream(method, host, path, headers):
        calls.append((method, host, path, headers))
        h, chunks = answers["bin" if path.endswith(".whl") else "text"]
        return 200, h, iter(chunks)

    def model(*a):
        raise AssertionError("the model upstream is not used by the relay")
    srv = proxy.make_server(sock, "REAL", {"dummy-a": "a"}, proxy.Usage(), model, package_hosts=lambda: hosts, package_upstream=upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield sock, calls, hosts
    srv.shutdown()
    srv.server_close()


def ask(sock, method, path, headers=None):
    c = UnixConn(sock)
    c.request(method, path, None, dict({"Host": "127.0.0.1:8089"}, **(headers or {})))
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
    srv = proxy.make_server(sock, "REAL", {}, proxy.Usage(), None, package_hosts=lambda: hosts,
                            package_upstream=lambda m, h, p, hd: (302, [("Location", targets[p]), ("Content-Length", "0")], iter([b""])))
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
