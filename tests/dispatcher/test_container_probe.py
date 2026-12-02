"""PC-190: the one probe for the running Workers' container (ckp/queue/runtime.Runtime.running), in the shapes the container tool prints,
and the check of `ckp queue proxy restart` and the binary source of `ckp queue image rebuild` that use it (injected tool calls, no container)."""
import datetime as dt
import json

import pytest

from ckp.queue import image_rebuild as ir, proxy_restart as pr, runtime as rt

NAME, IMAGE = "cockpit-workers", "cockpit-worker:latest"
APPLE_TABLE = ("ID               IMAGE                                   OS     ARCH   STATE    ADDR\n"
               "buildkit         ghcr.io/apple/container-builder:0.1.0   linux  arm64  stopped\n"
               "cockpit-workers  docker.io/library/cockpit-worker:latest linux  arm64  running  192.168.64.3\n")
DOCKER_TABLE = ("CONTAINER ID   IMAGE                   COMMAND               CREATED       STATUS         PORTS   NAMES\n"
                "0123456789ab   cockpit-worker:latest   \"tail -f /dev/null\"   2 hours ago   Up 2 hours             cockpit-workers\n")


class Tool:
    """The container tool: `json` answers `list --format json`, `table` the plain `list`; `exec` answers the relay's /health."""

    def __init__(self, json_out=None, table=None, health="200\nok 2026-12-02T09:00:01+00:00\n"):
        self.json_out, self.table, self.health, self.calls = json_out, table, health, []

    def __call__(self, args, timeout):
        a = args[1:]
        self.calls.append(a)
        if a[0] == "list":
            if "--format" in a:
                return (0, self.json_out) if self.json_out is not None else (1, "unknown option --format")
            return 0, self.table or ""
        if a[0] == "exec":
            return 0, self.health
        raise AssertionError(f"unexpected call {a}")


def runtime(tmp_path, tool, **kw):
    return rt.Runtime(rt.Config(area=str(tmp_path / "area"), socket="/tmp/p.sock", **kw), run=tool)


def apple_json(status="running", name=NAME, image="docker.io/library/cockpit-worker:latest"):
    return json.dumps([{"configuration": {"id": name, "image": {"reference": image}}, "status": status, "networks": []}])


@pytest.mark.parametrize("tool", [
    Tool(apple_json()),                                                                     # the macOS tool's JSON
    Tool(apple_json("Running")),                                                            # its state in another case
    Tool(json.dumps([{"configuration": {"id": NAME}, "status": {"state": "running"}}])),    # the status as an object
    Tool(json.dumps([{"Names": ["/" + NAME], "Image": IMAGE, "State": "running"}])),        # the usual other JSON shape
    Tool("WARN: a newer version is available\n" + apple_json() + "\nWARN: again"),         # stderr joined to stdout
    Tool(None, APPLE_TABLE),                                                                # no JSON: the table, the name column
    Tool("not json", DOCKER_TABLE),                                                         # the NAMES column, status `Up ...`
], ids=["apple-json", "state-case", "status-object", "names-image-state", "warnings", "apple-table", "docker-table"])
def test_the_running_container_is_found_in_every_shape(tmp_path, tool):
    r = runtime(tmp_path, tool)
    assert r.running() == NAME and r.state() == "running"


def test_found_by_the_image_column_when_the_name_differs(tmp_path):
    for image in ("docker.io/library/cockpit-worker:latest", "cockpit-worker-alpha:latest", "cockpit-worker@sha256:abc"):
        assert runtime(tmp_path, Tool(apple_json(name="workers-1", image=image))).running() == "workers-1"
    table = APPLE_TABLE.replace("cockpit-workers ", "other-name      ")
    assert runtime(tmp_path, Tool(None, table)).running() == "other-name"


def test_not_running_is_none(tmp_path):
    assert runtime(tmp_path, Tool(apple_json("stopped"))).running() is None
    assert runtime(tmp_path, Tool("[]")).running() is None
    assert runtime(tmp_path, Tool(apple_json(name="x", image="other-image:latest"))).running() is None
    two = json.dumps([{"configuration": {"id": n, "image": {"reference": IMAGE}}, "status": "running"} for n in ("a", "b")])
    assert runtime(tmp_path, Tool(two)).running() is None          # which one is unknown: none is guessed
    stopped_named = json.loads(two) + [{"configuration": {"id": NAME, "image": {"reference": IMAGE}}, "status": "stopped"}]
    assert runtime(tmp_path, Tool(json.dumps(stopped_named))).running() is None   # the named one decides


def test_unreadable_listing_raises(tmp_path):
    with pytest.raises(rt.ContainerError):
        runtime(tmp_path, Tool("not json", "no header here")).running()


# --- the check of `ckp queue proxy restart` runs through the probe ----------------------------------------------
def restart_probes(r):
    return pr.Probes(read_state=lambda: {"workers": {}}, holders=lambda: {4321: 2}, listening=lambda: True, group=lambda pid: 4320,
                     started_at=lambda pid: "Wed Dec  2 08:00:00 2026", stop=lambda pgid: True, start=lambda: 6000,
                     record=lambda pid: None, health=lambda: pr.health(r), relay_restart="RESTART", wait=lambda s: None)


@pytest.mark.parametrize("tool", [Tool(apple_json()), Tool(None, APPLE_TABLE), Tool("x", DOCKER_TABLE)], ids=["json", "apple-table", "docker-table"])
def test_the_check_runs_after_a_restart_and_is_in_the_result(tmp_path, tool):
    now = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)
    res = pr.restart(restart_probes(runtime(tmp_path, tool)), by="owner", apply=True, action_log=tmp_path / "a.jsonl", now=now)
    assert res["ok"] and res["data"]["check"] == {"outcome": "ok", "attempts": 1, "proxy_started": "2026-12-02T09:00:01+00:00"}
    execs = [c for c in tool.calls if c[0] == "exec"]
    assert len(execs) == 1 and execs[0][1] == NAME
    assert json.loads((tmp_path / "a.jsonl").read_text())["check"]["outcome"] == "ok"


def test_the_check_execs_in_the_container_found_by_its_image(tmp_path):
    tool = Tool(apple_json(name="workers-1"))
    assert pr.health(runtime(tmp_path, tool)).startswith("ok ")
    assert [c[1] for c in tool.calls if c[0] == "exec"] == ["workers-1"]


def test_the_check_is_skipped_only_when_no_container_runs(tmp_path):
    tool = Tool(apple_json("stopped"))
    res = pr.restart(restart_probes(runtime(tmp_path, tool)), by="owner", apply=True, action_log=tmp_path / "a.jsonl")
    assert res["ok"] and res["data"]["check"]["outcome"] == "skipped" and not [c for c in tool.calls if c[0] == "exec"]


# --- `ckp queue image rebuild` uses the same probe ---------------------------------------------------------------
def test_the_rebuild_takes_the_binary_from_the_container_the_probe_finds(tmp_path):
    class Rebuild(Tool):
        def __call__(self, args, timeout):
            if args[1:3] == ["image", "inspect"]:
                return 0, json.dumps([{"index": {"digest": "sha256:x"}}])
            return super().__call__(args, timeout)
    repo = tmp_path / "repo"
    (repo / "dispatcher" / "image").mkdir(parents=True)
    (repo / "dispatcher" / "image" / "Containerfile").write_text("FROM x\nCOPY claude /usr/local/bin/claude\n")
    for tool in (Rebuild(None, APPLE_TABLE), Rebuild(apple_json())):
        res = ir.rebuild(runtime(tmp_path, tool, recipes_dir=str(tmp_path / "none")), lambda: {"workers": {}}, str(repo))
        assert res["ok"] and res["data"]["plan"]["binary_from"] == f"the running container {NAME}"
        assert res["data"]["plan"]["container"] == "running"
