"""PC-189: `ckp queue image rebuild`, the rebuild of the Workers' images and the container's restart on them (injected runtime, no container)."""
import datetime as dt
import json
import os
import pathlib

from ckp import cli
from ckp.queue import image_rebuild as ir, runtime as rt

NOW = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)
REPO = pathlib.Path(__file__).resolve().parents[2]
BASE, PROJ = "cockpit-worker:latest", "cockpit-worker-alpha:latest"


class Tool:
    """The container tool: images by tag, the container's status; records every call; `fail` names the tags whose build fails."""

    def __init__(self, area, container="running", fail=(), images=None):
        self.area, self.container, self.fail = area, container, set(fail)
        self.images = {BASE: "sha256:old-base", PROJ: "sha256:old-alpha"} if images is None else images
        self.calls, self.contexts, self.on_stop = [], {}, None

    def __call__(self, args, timeout):
        a = args[1:]
        self.calls.append(a)
        if a[:2] == ["image", "inspect"]:
            d = self.images.get(a[2])
            return (0, json.dumps([{"name": a[2], "index": {"digest": d}}])) if d else (1, "not found")
        if a[:2] == ["image", "tag"]:
            self.images[a[3]] = self.images[a[2]]
            return 0, ""
        if a[0] == "build":
            tag, ctx = a[a.index("-t") + 1], a[-1]
            if tag in self.fail:
                return 1, "build error"
            self.contexts[tag] = sorted(str(p.relative_to(ctx)) for p in pathlib.Path(ctx).rglob("*") if p.is_file())
            self.images[tag] = f"sha256:new-{tag}"
            return 0, ""
        if a[0] == "list":
            return 0, json.dumps([{"id": "cockpit-workers", "status": self.container}] if self.container else [])
        if a[0] == "exec":
            if a[2] == "cp":
                pathlib.Path(self.area, a[4][len("/area/"):]).write_bytes(b"\x7fELF binary")
                return 0, ""
            return 0, "2.1.0 (Claude Code)"
        if a[0] == "run":
            folder = a[a.index("-v") + 1].split(":")[0]
            if "cp" in a:
                pathlib.Path(folder, "claude").write_bytes(b"\x7fELF binary")
                return 0, ""
            return 0, "2.1.0 (Claude Code)"
        if a[0] == "stop":
            if self.on_stop:
                self.on_stop()
            return 0, ""
        if a[0] == "delete":
            self.container = None
            return 0, ""
        raise AssertionError(f"unexpected call {a}")

    def changes(self):
        return [c for c in self.calls if c[0] in ("build", "stop", "delete") or c[:2] == ["image", "tag"] or c[0] == "exec" and c[2] == "cp"]


def setup(tmp_path, **kw):
    """A repository with the image's files and one stray file, a project recipe, and the Runtime on a fake tool."""
    repo = tmp_path / "repo"
    for rel in ("dispatcher/relay.py", "dispatcher/note.py", "dispatcher/image/fetch", "dispatcher/image/skill/SKILL.md", "dispatcher/stray.py"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(rel)
    (repo / ir.CONTAINERFILE).write_text("FROM x\nCOPY claude /usr/local/bin/claude\nCOPY dispatcher/relay.py /opt/relay.py\n"
                                          "COPY dispatcher/note.py dispatcher/image/fetch /opt/\nCOPY dispatcher/image/skill /opt/skill\n")
    recipes = tmp_path / "recipes"
    (recipes / "alpha").mkdir(parents=True)
    (recipes / "alpha" / "Containerfile").write_text("FROM cockpit-worker:latest\n")
    (recipes / "nothing").mkdir()   # no recipe: not built
    area = tmp_path / "area"
    area.mkdir()
    tool = Tool(str(area), **kw)
    r = rt.Runtime(rt.Config(area=str(area), socket="/s", recipes_dir=str(recipes)), run=tool)
    return r, tool, repo


def state(workers=None):
    return lambda: {"workers": workers or {}}


def lines(tmp_path):
    f = tmp_path / "actions.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def go(r, repo, tmp_path, read_state=None, **kw):
    kw.setdefault("by", "owner")
    return ir.rebuild(r, read_state or state(), str(repo), action_log=tmp_path / "actions.jsonl", now=NOW, **kw)


def test_dry_run_changes_nothing(tmp_path):
    r, tool, repo = setup(tmp_path)
    res = go(r, repo, tmp_path)
    assert res["ok"] and res["data"]["dry_run"] and not res["data"]["rebuilt"]
    assert res["data"]["plan"]["build"] == [BASE, PROJ] and res["data"]["plan"]["previous"] == ["cockpit-worker:previous", "cockpit-worker-alpha:previous"]
    assert "proxy" in res["data"]["plan"] and tool.changes() == [] and lines(tmp_path) == [] and os.listdir(tool.area) == []


def test_a_running_worker_refuses(tmp_path):
    r, tool, repo = setup(tmp_path)
    res = go(r, repo, tmp_path, read_state=state({"worker1": {"task_id": "PC-1"}}), apply=True)
    assert not res["ok"] and "worker1" in res["error"] and tool.calls == [] and lines(tmp_path) == []


def test_an_unreadable_state_refuses(tmp_path):
    r, tool, repo = setup(tmp_path)

    def broken():
        raise OSError("gone")
    for rs in (broken, lambda: {"workers": []}):
        res = go(r, repo, tmp_path, read_state=rs, apply=True)
        assert not res["ok"] and "cannot be read" in res["error"] and tool.calls == []


def test_apply_needs_by_and_ref(tmp_path):
    r, tool, repo = setup(tmp_path)
    assert "not by None" in ir.rebuild(r, state(), str(repo), apply=True, action_log=tmp_path / "a")["error"]
    assert "--ref" in go(r, repo, tmp_path, by="interactive", apply=True)["error"]
    assert tool.calls == []


def test_context_holds_the_files_and_the_binary_only(tmp_path):
    r, tool, repo = setup(tmp_path)
    res = go(r, repo, tmp_path, apply=True)
    assert res["ok"], res
    assert tool.contexts[BASE] == sorted(["claude", ir.CONTAINERFILE, "dispatcher/relay.py", "dispatcher/note.py", "dispatcher/image/fetch",
                                          "dispatcher/image/skill/SKILL.md"])
    assert res["data"]["claude"] == "2.1.0 (Claude Code)"


def test_the_real_containerfile_names_existing_files():
    files = ir.context_files(str(REPO))
    assert ir.CONTAINERFILE in files and "dispatcher/relay.py" in files and "claude" not in files
    assert all((REPO / f).exists() for f in files)


def test_build_order_and_previous_tags_then_container_removed(tmp_path):
    r, tool, repo = setup(tmp_path)
    res = go(r, repo, tmp_path, apply=True)
    steps = [c[:4] if c[0] == "image" else c[:1] for c in tool.changes()]
    assert steps == [["exec"], ["image", "tag", BASE, "cockpit-worker:previous"], ["image", "tag", PROJ, "cockpit-worker-alpha:previous"],
                     ["build"], ["build"], ["stop"], ["delete"]]
    builds = [c[c.index("-t") + 1] for c in tool.calls if c[0] == "build"]
    assert builds == [BASE, PROJ] and all(c[1:3] == ["--dns", "1.1.1.1"] for c in tool.calls if c[0] == "build")
    assert tool.images["cockpit-worker:previous"] == "sha256:old-base" and tool.images[BASE] == f"sha256:new-{BASE}"
    assert res["data"]["container"].startswith("removed") and tool.container is None
    assert res["data"]["proxy"].startswith("not touched")
    assert os.listdir(tool.area) == []   # the binary's pick-up folder is gone


def test_binary_from_the_image_when_the_container_does_not_run(tmp_path):
    r, tool, repo = setup(tmp_path, container="stopped")
    res = go(r, repo, tmp_path, apply=True)
    runs = [c for c in tool.calls if c[0] == "run"]
    assert res["ok"] and len(runs) == 2 and all("--network" in c and BASE in c for c in runs)
    assert "claude" in tool.contexts[BASE]


def test_a_failed_build_leaves_the_old_tags_and_the_container(tmp_path):
    r, tool, repo = setup(tmp_path, fail={PROJ})
    res = go(r, repo, tmp_path, apply=True)
    assert not res["ok"] and "untouched" in res["error"]
    assert tool.images[BASE] == "sha256:old-base" and tool.images[PROJ] == "sha256:old-alpha"
    assert tool.container == "running" and not [c for c in tool.calls if c[0] in ("stop", "delete")]
    assert lines(tmp_path)[0]["outcome"] == "failed" and os.listdir(tool.area) == []


def test_the_container_is_removed_only_when_still_idle(tmp_path):
    r, tool, repo = setup(tmp_path)
    reads = iter([{"workers": {}}, {"workers": {"worker2": {"task_id": "PC-9"}}}])
    res = go(r, repo, tmp_path, read_state=lambda: next(reads), apply=True)
    assert not res["ok"] and res["data"]["rebuilt"] and res["data"]["container"].startswith("kept")
    assert tool.container == "running" and not [c for c in tool.calls if c[0] in ("stop", "delete")]


def test_the_action_log_line(tmp_path):
    r, tool, repo = setup(tmp_path)
    go(r, repo, tmp_path, apply=True, by="interactive", ref="F-1400")
    (rec,) = lines(tmp_path)
    assert rec["action"] == "queue.image.rebuild" and rec["outcome"] == "ok" and rec["ref"] == "F-1400" and rec["by"].startswith("interactive")
    assert rec["before"] == {"images": {BASE: "sha256:old-base", PROJ: "sha256:old-alpha"}, "claude": "2.1.0 (Claude Code)"}
    assert rec["after"]["images"] == {BASE: f"sha256:new-{BASE}", PROJ: f"sha256:new-{PROJ}"} and rec["after"]["claude"] == "2.1.0 (Claude Code)"


def test_rollback(tmp_path):
    r, tool, repo = setup(tmp_path)
    go(r, repo, tmp_path, apply=True)
    tool.container = "running"
    dry = ir.rollback(r, state(), by="owner")
    assert dry["ok"] and dry["data"]["dry_run"] and tool.images[BASE] == f"sha256:new-{BASE}"
    res = ir.rollback(r, state(), by="owner", apply=True, action_log=tmp_path / "actions.jsonl", now=NOW)
    assert res["ok"] and tool.images[BASE] == "sha256:old-base" and tool.images[PROJ] == "sha256:old-alpha" and tool.container is None
    assert lines(tmp_path)[-1]["action"] == "queue.image.rollback"


def test_rollback_without_previous_refuses(tmp_path):
    r, tool, repo = setup(tmp_path)
    res = ir.rollback(r, state(), by="owner", apply=True, action_log=tmp_path / "a")
    assert not res["ok"] and "no cockpit-worker:previous" in res["error"]
    assert ir.rollback(r, state({"worker1": {}}), by="owner")["error"].startswith("refused: Workers")


def test_cli_dry_run_and_rollback(tmp_path, capsys):
    r, tool, repo = setup(tmp_path)
    (tmp_path / "dispatcher-state.json").write_text('{"workers": {}}')
    a = cli.build_parser().parse_args(["queue", "image", "rebuild", "--data-root", str(tmp_path), "--repo-dir", str(repo)])
    assert cli.cmd_queue_image_rebuild(a, rt=r) == 0 and json.loads(capsys.readouterr().out)["data"]["dry_run"]
    a = cli.build_parser().parse_args(["queue", "image", "rebuild", "--rollback", "--data-root", str(tmp_path)])
    assert cli.cmd_queue_image_rebuild(a, rt=r) == 1 and "previous" in json.loads(capsys.readouterr().out)["error"]
    a = cli.build_parser().parse_args(["queue", "image", "rebuild", "--data-root", str(tmp_path / "none")])
    assert cli.cmd_queue_image_rebuild(a, rt=r) == 1 and "cannot be read" in json.loads(capsys.readouterr().out)["error"]
    assert tool.changes() == []
