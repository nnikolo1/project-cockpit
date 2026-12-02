"""The Workers' page reader `fetch` (dispatcher/image/fetch) against the real proxy and in-container relay, with a fake upstream
(no network): text extraction, the size cut, a refused host, redirects, a non-text type, a timeout, a non-https URL."""
import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import tempfile
import threading
import time

import pytest

from dispatcher import proxy, relay

ROOT = pathlib.Path(__file__).resolve().parents[2]
_loader = importlib.machinery.SourceFileLoader("fetch_helper", str(ROOT / "dispatcher" / "image" / "fetch"))
_spec = importlib.util.spec_from_loader("fetch_helper", _loader)
fetch = importlib.util.module_from_spec(_spec)
_loader.exec_module(fetch)

PAGE = (b"<html><head><title>Demo</title><style>p{color:red}</style><script>alert('x')</script></head><body>"
        b"<h1>Hello &amp; welcome</h1><p>Read <a href='/docs/b.html'>the <b>docs</b></a> or "
        b"<a href='https://other.example/z'>elsewhere</a>.</p><noscript>enable js</noscript><a href='#top'>top</a></body></html>")


SLOT = {}   # PC-187: the fetch policy and the Dispatcher's state file of the running `site`


@pytest.fixture
def site(monkeypatch):
    """The proxy on a Unix socket, the relay of 4f on a loopback port in front of it; returns (relay URL, upstream calls, listed hosts).
    fetch names the slot worker1 (PACKAGE_RELAY_TOKEN); SLOT holds the fetch policy and the state file the proxy reads."""
    d = tempfile.mkdtemp(dir="/tmp")
    SLOT.update(policy="allowlist", state=os.path.join(d, "state.json"))
    monkeypatch.setenv("PACKAGE_RELAY_TOKEN", "dummy-f")
    sock = os.path.join(d, "p.sock")
    calls, hosts = [], set()
    answers = {
        "/a.html": (200, [("Content-Type", "text/html; charset=utf-8")], PAGE),
        "/plain.txt": (200, [("Content-Type", "text/plain")], b"x" * 1000),
        "/img.png": (200, [("Content-Type", "image/png")], b"\x89PNG"),
        "/moved": (301, [("Location", "https://docs.example/a.html")], b""),
        "/relative": (302, [("Location", "/a.html")], b""),
        "/away": (302, [("Location", "https://other.example/a.html")], b""),
        "/loop": (302, [("Location", "/loop")], b""),
        "/missing": (404, [("Content-Type", "text/plain")], b"not here"),
        "/slow": None,
    }

    def upstream(method, host, path, headers, public_only=False):
        calls.append((method, host, path))
        if path == "/slow":
            time.sleep(1.0)
        status, h, body = answers[path]
        return status, h + [("Content-Length", str(len(body)))], iter([body])

    srv = proxy.make_server(sock, "REAL", {"dummy-f": "worker1"}, proxy.Usage(), None, state_path=SLOT["state"],
                            package_hosts=lambda: hosts, package_upstream=upstream, fetch_policy=lambda: SLOT["policy"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    async def start():
        ready = loop.create_future()
        return loop.create_task(relay.serve(0, sock, ready)), await ready
    task, port = asyncio.run_coroutine_threadsafe(start(), loop).result(5)
    yield f"http://127.0.0.1:{port}", calls, hosts

    async def stop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run_coroutine_threadsafe(stop(), loop).result(5)
    loop.call_soon_threadsafe(loop.stop)
    srv.shutdown()
    srv.server_close()


def run(url, relay_url, **kw):
    return fetch.fetch(url, relay=relay_url, **kw)


def test_a_page_is_printed_as_text_with_links_kept(site):
    base, calls, hosts = site
    hosts.update({"docs.example"})
    first, text, cut, status = run("https://docs.example/a.html", base)
    assert (first, cut, status) == ("https://docs.example/a.html 200", 0, 200)
    assert "Hello & welcome" in text and "Demo" in text
    assert "the docs (https://docs.example/docs/b.html)" in text and "elsewhere (https://other.example/z)" in text
    assert "alert" not in text and "color" not in text and "enable js" not in text and "<" not in text
    assert "top" in text and "#top" not in text
    assert calls == [("GET", "docs.example", "/a.html")]


def test_the_text_is_cut_at_the_limit_and_the_rest_reported(site, capsys, monkeypatch):
    base, _, hosts = site
    hosts.add("docs.example")
    assert run("https://docs.example/plain.txt", base, limit=100)[1:3] == ("x" * 100, 900)
    monkeypatch.setenv("PACKAGE_RELAY", base)
    assert fetch.main(["--limit", "100", "https://docs.example/plain.txt"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["https://docs.example/plain.txt 200", "x" * 100, "[cut: 900 more characters not shown; raise --limit to see them]"]
    assert fetch.DEFAULT_LIMIT == 200_000


def test_a_host_not_on_the_allowlist_is_refused_in_one_line(site, capsys, monkeypatch):
    base, calls, hosts = site
    hosts.add("docs.example")
    monkeypatch.setenv("PACKAGE_RELAY", base)
    assert fetch.main(["https://evil.example/a.html"]) == fetch.EXIT_REFUSED
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "host not on the allowlist" in err and "evil.example" in err
    assert calls == []


def test_a_redirect_through_the_relay_or_on_the_same_host_is_followed(site):
    base, calls, hosts = site
    hosts.update({"docs.example", "old.example"})
    assert run("https://old.example/moved", base)[0] == "https://docs.example/a.html 200"     # the relay rewrote the Location
    assert run("https://docs.example/relative", base)[0] == "https://docs.example/a.html 200"


def test_a_redirect_to_another_host_is_refused(site):
    base, calls, hosts = site
    hosts.add("docs.example")
    with pytest.raises(fetch.Refused, match="redirects to another host: https://other.example/a.html") as e:
        run("https://docs.example/away", base)
    assert e.value.code == fetch.EXIT_REDIRECT and [c[1] for c in calls] == ["docs.example"]
    with pytest.raises(fetch.Refused, match="more than 5 redirects"):
        run("https://docs.example/loop", base)


def test_a_research_task_reads_any_https_host_and_follows_redirects_under_open_for_research(site):
    base, calls, hosts = site
    with open(SLOT["state"], "w") as f:
        json.dump({"jobs": {"worker1": "pc-9/1"}, "types": {"worker1": "research"}}, f)
    with pytest.raises(fetch.Refused, match="host not on the allowlist"):   # the default policy: the allowlist (empty) applies
        run("https://docs.example/a.html", base)
    SLOT["policy"] = "open_for_research"
    assert run("https://docs.example/a.html", base)[0] == "https://docs.example/a.html 200"
    assert run("https://docs.example/away", base)[0] == "https://other.example/a.html 200"     # the relay rewrote the Location
    assert [c[1] for c in calls] == ["docs.example", "docs.example", "other.example"]


def test_a_request_without_the_slot_token_is_refused(site, monkeypatch):
    base, calls, hosts = site
    hosts.add("docs.example")
    monkeypatch.delenv("PACKAGE_RELAY_TOKEN")
    with pytest.raises(fetch.Refused, match="unknown slot") as e:
        run("https://docs.example/a.html", base)
    assert e.value.code == fetch.EXIT_REFUSED and calls == []


def test_a_non_text_type_is_refused(site):
    base, _, hosts = site
    hosts.add("docs.example")
    with pytest.raises(fetch.Refused, match=r"not text \(image/png\)") as e:
        run("https://docs.example/img.png", base)
    assert e.value.code == fetch.EXIT_TYPE


def test_a_timeout_is_reported_and_not_retried(site):
    base, calls, hosts = site
    hosts.add("docs.example")
    with pytest.raises(fetch.Refused, match="timeout") as e:
        run("https://docs.example/slow", base, timeout=0.3)
    assert e.value.code == fetch.EXIT_TIMEOUT and len(calls) == 1


def test_an_error_status_is_shown_with_a_non_zero_exit(site, capsys, monkeypatch):
    base, _, hosts = site
    hosts.add("docs.example")
    monkeypatch.setenv("PACKAGE_RELAY", base)
    assert fetch.main(["https://docs.example/missing"]) == fetch.EXIT_STATUS
    assert capsys.readouterr().out.splitlines()[:2] == ["https://docs.example/missing 404", "not here"]


@pytest.mark.parametrize("url", ["http://docs.example/a.html", "ftp://docs.example/x", "docs.example/a.html", "file:///etc/passwd",
                                 "https://docs.example:8443/a.html", "https://user@docs.example/a.html"])
def test_a_url_other_than_plain_https_is_refused_before_any_request(site, url):
    base, calls, hosts = site
    hosts.add("docs.example")
    with pytest.raises(fetch.Refused, match="refused") as e:
        run(url, base)
    assert e.value.code == fetch.EXIT_REFUSED and calls == []


def test_an_unreachable_relay_is_one_line():
    with pytest.raises(fetch.Refused, match="cannot be reached"):
        fetch.fetch("https://docs.example/a.html", relay="http://127.0.0.1:1")


# ---------- the image ----------
def test_the_image_installs_fetch_and_its_skill_and_allows_it_while_webfetch_stays_denied():
    text = (ROOT / "dispatcher" / "image" / "Containerfile").read_text()
    s = json.loads(re.search(r"^ARG WORKER_SETTINGS='(.*)'$", text, re.M).group(1))
    assert "Bash(fetch:*)" in s["permissions"]["allow"] and "WebFetch" not in s["permissions"]["allow"]
    assert s["permissions"]["deny"] == ["WebFetch"]
    assert "COPY dispatcher/image/fetch /usr/local/bin/fetch" in text and "/usr/local/bin/fetch" in text.split("RUN chmod 755", 1)[1].split("\n")[0]
    assert "COPY dispatcher/image/skill/read-page.md /opt/skill/read-page/SKILL.md" in text and "/opt/skill/read-page " in text
    skill = (ROOT / "dispatcher" / "image" / "skill" / "read-page.md").read_text()
    assert skill.startswith("---\nname: read-page\n") and "untrusted" in skill and "note" in skill


def test_the_relay_url_reaches_the_worker():
    assert proxy.package_env("http://127.0.0.1:8089")["PACKAGE_RELAY"] == "http://127.0.0.1:8089"
