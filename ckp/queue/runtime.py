"""The Workers' container, folders and launch (spec docs/specs/dispatcher-and-workers.md: 3p, 4a-4e, 4i-4s).

Every call to the container tool goes through one injectable function, `run(args, timeout)`, which returns
`(returncode, output)` or raises `subprocess.TimeoutExpired`; a timeout surfaces as `ContainerTimeout`, so the
Dispatcher can skip the firing and record the reason (3p). The proxy and the relay (4f-4h) are not here.
"""
import datetime as dt
import json
import logging
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass

from ckp.core import synopsis as syn
from dispatcher import note as good_bye
from ckp.queue.agent import ClaudeCode
from ckp.queue.proxy import package_env

log = logging.getLogger("dispatcher.runtime")

CALL_TIMEOUT = 60        # seconds for any single call to the container tool (3p)
START_TIMEOUT = 300      # first start of the container can pull/unpack the image
BUILD_TIMEOUT = 1800
CLAUDE_IN_IMAGE = "/usr/local/bin/claude"   # where dispatcher/image/Containerfile puts the agent's binary
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
INSTRUCTION = (  # 4r
    "Read {inbox}/task.md. Work in your own clone ({clone}). Write {outbox}/started first. "
    "At the end write {outbox}/goodbye.json (outcome, summary) and {outbox}/result.bundle "
    "(a git bundle of your branch). If {inbox}/synopsis.md exists, read it after the task: a dated synopsis of the project's "
    "latest interactive session, for context only; never copy its text into commits, issues or notes.")
EGRESS_PROBE = (  # prints BLOCKED only if the connection fails; any other outcome counts as a leak or an error
    "import socket,sys\n"
    "try:\n socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5).close(); print('OPEN')\n"
    "except OSError:\n print('BLOCKED')\n")


class ContainerError(Exception):
    """A call to the container tool failed."""


class ContainerTimeout(ContainerError):
    """A call to the container tool exceeded its time limit (3p): skip the firing, record the reason."""


@dataclass
class Config:
    area: str                           # host folder: the Workers' area, mounted at /area
    socket: str                         # host Unix socket of the proxy (< 104 bytes), mounted at /run/proxy.sock
    container: str = "container"        # path of the tool
    name: str = "cockpit-workers"
    image: str = "cockpit-worker:latest"
    memory: str = "4G"                  # 4c: 4-6 GB
    cpus: str = "2"
    image_workers: int = 6              # number of workerN users in the image (4a); keep equal to image/Containerfile
    relay_port: int = 8089              # where the relay of 4f listens inside the container
    data_folder: str = os.path.expanduser("~/Library/Application Support/com.apple.container")  # size shown in the heartbeat
    runaway_minutes: int = 40           # 3i; the in-guest backstop is twice this (4e)
    build_dns: str = "1.1.1.1"          # name resolution of the image build fails with the tool's default (first real run)
    recipes_dir: str = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "dispatcher", "image", "projects")  # <project>/Containerfile = a project's own image recipe
    synopsis_dir: str = None            # <queue root>/synopsis: the projects' session synopses (PC-70); None = none is copied


def default_run(args, timeout):
    """Run the tool; on timeout subprocess kills the child and raises TimeoutExpired."""
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def worker_user(cfg, n):
    """The unprivileged in-image user of Worker n (4a, 4j)."""
    if not 1 <= n <= cfg.image_workers:
        raise ValueError(f"worker {n} is outside 1..{cfg.image_workers} (the users defined in the image)")
    return f"worker{n}"


def clamp_workers(cfg, requested):
    """4a: the Settings value, capped at the number of workerN users in the image."""
    n = max(1, min(int(requested), cfg.image_workers))
    if n != requested:
        log.warning("worker count %s adjusted to %d (image has %d users)", requested, n, cfg.image_workers)
    return n


def dummy_token(user):
    """The per-Worker dummy token (4i, 4g): not a secret, it only tells the proxy the Workers apart."""
    return f"dummy-{user}"


def check_task_id(task_id):
    if not isinstance(task_id, str) or not TASK_ID.match(task_id):
        raise ValueError(f"unusable task id {task_id!r}")
    return task_id


# The Worker's own view of the shared task mount: a private user and mount namespace in which /area holds only this task's folder.
# The mount itself ignores file modes and ownership between the Workers' users (tested), so the namespace is what separates them;
# the Worker (an unprivileged user) cannot leave it.
PRIVATE_AREA = ('own="/tmp/own-$1"; mkdir -p "$own" && mount --bind "/area/$1" "$own" && mount -t tmpfs none /area && '
                'mkdir "/area/$1" && mount --bind "$own" "/area/$1" && shift && exec "$@"')


# The same for a task folder one level down, <area>/<project>/<task-id> (one queue for several projects): $1 the task id, $2 the project.
PRIVATE_AREA_PROJECT = ('own="/tmp/own-$1"; mkdir -p "$own" && mount --bind "/area/$2/$1" "$own" && mount -t tmpfs none /area && '
                        'mkdir -p "/area/$2/$1" && mount --bind "$own" "/area/$2/$1" && shift 2 && exec "$@"')


def check_project(project):
    """The project key (the repository short name) names a folder: the same rule as a task id."""
    if not isinstance(project, str) or not TASK_ID.match(project):
        raise ValueError(f"unusable project {project!r}")
    return project


# --- reading the container tool's list (PC-190) ---------------------------------------------------------------------
def _json_list(out):
    """The JSON list in the tool's answer (stdout and stderr are joined: a warning may stand before or after it), or None."""
    text = (out or "").strip() or "[]"
    start = text.find("[")
    if start < 0:
        return None
    try:
        items, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    return items if isinstance(items, list) else None


def _text(v, *keys):
    """A string value: `v` itself, else the first of `keys` in the dict `v` that holds one (one level down too)."""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return next((t for t in (_text(x, *keys) for x in v) if t), None)
    if isinstance(v, dict):
        for k in keys:
            if (t := _text(v.get(k), *keys)) is not None:
                return t
    return None


def _norm_state(s):
    s = (s or "unknown").strip().lower()
    return "running" if s == "running" or s.startswith("up ") or s == "up" else s


def _from_json(it):
    """{id, image, state} of one item of `list --format json`: the shape of the macOS tool (configuration.id, configuration.image.reference,
    status) and the usual others (id, name, names, image, state, status as text or as an object)."""
    if not isinstance(it, dict):
        return None
    conf = it.get("configuration") if isinstance(it.get("configuration"), dict) else {}
    cid = _text(conf.get("id")) or _text(it, "id", "ID", "Id", "name", "Name", "names", "Names")
    if not cid:
        return None
    image = _text(conf.get("image"), "reference", "name") or _text(it.get("image") or it.get("Image"), "reference", "name") or ""
    state = _text(it.get("status") or it.get("Status") or it.get("state") or it.get("State"), "state", "status", "State", "Status")
    return {"id": cid.lstrip("/"), "image": image, "state": _norm_state(state)}


def _table(text):
    """{id, image, state} of each row of the plain `list` table (columns at the header's positions), or None without such a header."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return None
    header = lines[0]
    cols = [(m.group(0).upper(), m.start()) for m in re.finditer(r"\S+(?: \S+)*", header)]
    names = [n for n, _ in cols]
    idc = next((n for n in ("NAMES", "NAME", "ID", "CONTAINER ID") if n in names), None)
    stc = next((n for n in ("STATE", "STATUS") if n in names), None)
    if not idc or not stc:
        return None
    bounds = {n: (s, cols[i + 1][1] if i + 1 < len(cols) else None) for i, (n, s) in enumerate(cols)}
    cell = lambda ln, n: ln[bounds[n][0]:bounds[n][1]].strip() if n in bounds else ""  # noqa: E731
    return [{"id": cell(ln, idc), "image": cell(ln, "IMAGE"), "state": _norm_state(cell(ln, stc))} for ln in lines[1:] if cell(ln, idc)]


def _image_name(ref):
    """The image's name without tag, digest and registry or namespace prefix: `docker.io/library/cockpit-worker:latest` -> cockpit-worker."""
    ref = (ref or "").split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    return last.split(":", 1)[0]


class Runtime:
    def __init__(self, cfg, run=default_run, spawn=subprocess.Popen):
        self.cfg, self._run, self._spawn = cfg, run, spawn

    # --- the container tool ------------------------------------------------------------------------------
    def call(self, *args, timeout=CALL_TIMEOUT):
        cmd = [self.cfg.container, *args]
        log.debug("container call: %s", " ".join(cmd))
        try:
            rc, out = self._run(cmd, timeout)
        except subprocess.TimeoutExpired:
            log.error("container call timed out after %ss: %s", timeout, " ".join(cmd))
            raise ContainerTimeout(f"`container {args[0]}` exceeded {timeout}s")
        except OSError as e:
            raise ContainerError(f"cannot run the container tool: {e}")
        return rc, out

    def exec(self, user, *cmd, env=None, workdir=None, timeout=CALL_TIMEOUT):
        opts = ["--user", user]
        if workdir:
            opts += ["--workdir", workdir]
        for k, v in (env or {}).items():
            opts += ["--env", f"{k}={v}"]
        return self.call("exec", *opts, self.cfg.name, *cmd, timeout=timeout)

    # --- the container (4b, 4c, 3k) ----------------------------------------------------------------------
    def containers(self):
        """PC-190: every container the tool lists, as dicts {id, image, state} (`state` lower case; 'running' for a running one), read
        from `list --all --format json` and, when that answer is no JSON list, from the table of `list --all` (ID or NAMES, IMAGE, STATE
        or STATUS columns). Raises ContainerError when neither can be read."""
        rc, out = self.call("list", "--all", "--format", "json")
        items = None if rc else _json_list(out)
        if items is not None:
            return [c for c in map(_from_json, items) if c]
        log.warning("container list --format json gave no JSON list (exit status %s: %s); reading the table", rc, (out or "")[:200])
        rc2, table = self.call("list", "--all")
        rows = None if rc2 else _table(table)
        if rows is None:
            raise ContainerError(f"container list returned unusable output: {(out or table or '')[:200]}")
        return rows

    def state(self):
        """'running', another status string, or None when the container does not exist."""
        return next((c["state"] for c in self.containers() if c["id"] == self.cfg.name), None)

    def running(self):
        """PC-190: the id of the running Workers' container, or None when none runs: the container named `cfg.name` when it runs, else
        the one running container of the Workers' image (`cfg.image` or a project's image of it, any registry prefix). The one probe
        behind the check of `ckp queue proxy restart` and the binary source of `ckp queue image rebuild`."""
        cs = self.containers()
        named = [c for c in cs if c["id"] == self.cfg.name]
        if named:
            return self.cfg.name if named[0]["state"] == "running" else None
        base = _image_name(self.cfg.image)
        ours = [c for c in cs if c["state"] == "running" and (_image_name(c["image"]) == base or _image_name(c["image"]).startswith(base + "-"))]
        if len(ours) == 1:
            log.warning("no container named %s; the running container %s of the image %s is used", self.cfg.name, ours[0]["id"], ours[0]["image"])
            return ours[0]["id"]
        return None

    def run_args(self):
        c = self.cfg
        return ["run", "-d", "--name", c.name, "--init", "--network", "none", "--memory", c.memory,
                "--cpus", c.cpus, "-v", f"{c.area}:/area", "-v", f"{c.socket}:/run/proxy.sock",
                c.image, "tail", "-f", "/dev/null"]

    def ensure_container(self):
        """Start the one long-lived container if it is not running; raises ContainerError if it cannot."""
        st = self.state()
        if st == "running":
            return
        if st is None:
            log.info("creating container %s from %s", self.cfg.name, self.cfg.image)
            rc, out = self.call(*self.run_args(), timeout=START_TIMEOUT)
        else:
            log.info("starting container %s (was %s)", self.cfg.name, st)
            rc, out = self.call("start", self.cfg.name, timeout=START_TIMEOUT)
        if rc:
            raise ContainerError(f"container did not start: {out}")

    def stats(self):
        """Raw JSON text of the container's resource use (3g), or None if the tool cannot report it."""
        try:
            rc, out = self.call("stats", "--format", "json", "--no-stream", self.cfg.name)
        except ContainerError:
            return None
        return out if rc == 0 else None

    def memory(self):
        """(bytes used, bytes limit) of the container from its stats (PC-95), or None if the tool cannot report them."""
        raw = self.stats() or ""
        m = [re.search(r'"%s"\s*:\s*(\d+)' % k, raw) for k in ("memoryUsageBytes", "memoryLimitBytes")]
        return (int(m[0].group(1)), int(m[1].group(1))) if all(m) and int(m[1].group(1)) else None

    def build_image(self, context):
        """Build the image; `context` has the repository layout (dispatcher/image/Containerfile, relay.py, note.py, ...) plus the `claude` binary at its root."""
        rc, out = self.call("build", "--dns", self.cfg.build_dns, "-t", self.cfg.image, "-f",
                            os.path.join(context, "dispatcher", "image", "Containerfile"), context,
                            timeout=BUILD_TIMEOUT)
        if rc:
            raise ContainerError(f"image build failed: {out[-500:]}")

    def image_for(self, project):
        """The image tag for a project's container: `<image name>-<project>:latest` when the project has a recipe
        (`<recipes_dir>/<project>/Containerfile`), else the base image `cfg.image` (contract: queue-interfaces.md)."""
        if project and os.path.isfile(os.path.join(self.cfg.recipes_dir, str(project), "Containerfile")):
            return f"{self.cfg.image.rsplit(':', 1)[0]}-{project}:latest"
        return self.cfg.image

    def build_project_image(self, project):
        """Build the project's image from its recipe folder (the build context); the recipe starts FROM the base image.
        Workers have no network at run time, so the project's dependencies are installed here."""
        tag = self.image_for(project)
        if tag == self.cfg.image:
            raise ContainerError(f"no image recipe for project {project!r} in {self.cfg.recipes_dir}")
        ctx = os.path.join(self.cfg.recipes_dir, str(project))
        rc, out = self.call("build", "--dns", self.cfg.build_dns, "-t", tag, "-f", os.path.join(ctx, "Containerfile"), ctx,
                            timeout=BUILD_TIMEOUT)
        if rc:
            raise ContainerError(f"project image build failed: {out[-500:]}")
        return tag

    # --- the image's rebuild (PC-189, ckp/queue/image_rebuild.py) --------------------------------------
    def image_id(self, ref):
        """The digest of the image `ref`, or None when there is no such image; raises when the tool's answer has none."""
        rc, out = self.call("image", "inspect", ref)
        if rc:
            return None
        m = re.search(r'"digest"\s*:\s*"([^"]+)"', out)
        if not m:
            raise ContainerError(f"image inspect of {ref} gave no digest: {out[:200]}")
        return m.group(1)

    def tag_image(self, source, target):
        rc, out = self.call("image", "tag", source, target)
        if rc:
            raise ContainerError(f"image tag {source} -> {target} failed: {out[-300:]}")

    def remove_container(self):
        """Stop and delete the Workers' container; the Dispatcher's next firing creates it from `cfg.image` (3k)."""
        self.call("stop", self.cfg.name, timeout=START_TIMEOUT)  # a container that is stopped already answers with an error: the delete decides
        rc, out = self.call("delete", self.cfg.name)
        if rc:
            raise ContainerError(f"container delete failed: {out[-300:]}")

    def copy_claude_out(self, folder):
        """Copy the image's agent binary (CLAUDE_IN_IMAGE) to `folder`/claude, a host folder directly inside the area, and return its
        `--version` output, run where it was copied: from the running container with `exec`, else from `cfg.image` with a throwaway
        container without network. Never downloads."""
        if os.path.dirname(os.path.abspath(folder)) != os.path.abspath(self.cfg.area):
            raise ValueError(f"{folder} is not directly inside the area {self.cfg.area}")
        if cid := self.running():
            guest = f"/area/{os.path.basename(folder)}"
            steps = [("exec", cid, "cp", CLAUDE_IN_IMAGE, f"{guest}/claude"), ("exec", cid, f"{guest}/claude", "--version")]
        else:
            base = ("run", "--rm", "--network", "none", "-v", f"{folder}:/out", self.cfg.image)
            steps = [base + ("cp", CLAUDE_IN_IMAGE, "/out/claude"), base + ("/out/claude", "--version")]
        for args in steps:
            rc, out = self.call(*args, timeout=START_TIMEOUT)
            if rc:
                raise ContainerError(f"`container {' '.join(args[:2])} ... {' '.join(args[-2:])}` failed: {out[-300:]}")
        if not out.strip():
            raise ContainerError("the copied binary printed no version")
        return out.strip()

    # --- egress check (4s) -------------------------------------------------------------------------------
    def egress_blocked(self, user, host="1.1.1.1", port=443):
        """True only if the probe, run as the Worker's user, positively reports the connection failed."""
        rc, out = self.exec(user, "python3", "-c", EGRESS_PROBE, host, str(port), timeout=30)
        blocked = rc == 0 and out.strip().endswith("BLOCKED")
        log.log(logging.INFO if blocked else logging.ERROR, "egress check as %s to %s:%s: rc=%s %s",
                user, host, port, rc, out[:200])
        return blocked

    # --- the per-task folder (4q, 3d) --------------------------------------------------------------------
    def task_dir(self, task_id, project=None):
        """<area>/<task-id>, or <area>/<project>/<task-id> when the queue serves several projects."""
        if project is None:
            return os.path.join(self.cfg.area, check_task_id(task_id))
        return os.path.join(self.cfg.area, check_project(project), check_task_id(task_id))

    def guest_dir(self, task_id, project=None):
        """The task folder as the Worker sees it inside the container."""
        return f"/area/{task_id}" if project is None else f"/area/{check_project(project)}/{task_id}"

    def prepare_task(self, task_id, repo, task_text, project=None):
        """Create <area>/[<project>/]<task-id>/{inbox,outbox}, write inbox/main.bundle (current main of `repo`, the project's clone) and task.md."""
        base = self.task_dir(task_id, project)
        inbox, outbox = os.path.join(base, "inbox"), os.path.join(base, "outbox")
        os.makedirs(os.path.dirname(base), exist_ok=True)
        os.mkdir(base)  # FileExistsError if the folder is taken: ids never overwrite each other; from here on it is ours
        try:
            os.mkdir(inbox)
            os.mkdir(outbox)
            os.chmod(outbox, 0o777)  # bind mounts show up root-owned in the guest; workerN must be able to write
            p = subprocess.run(["git", "-C", repo, "bundle", "create", os.path.join(inbox, "main.bundle"), "main"],
                               capture_output=True, text=True, timeout=CALL_TIMEOUT)
            if p.returncode:
                raise ContainerError(f"git bundle of main failed: {p.stderr.strip()}")
            with open(os.path.join(inbox, "task.md"), "w") as f:
                f.write(task_text)
            self.copy_synopsis(task_id, inbox, project)
        except BaseException:
            log.warning("preparing %s failed; removing the folder made by this call", base)
            shutil.rmtree(base, ignore_errors=True)
            raise
        log.info("task folder ready: %s", base)
        return base

    def copy_synopsis(self, task_id, inbox, project=None, today=None):
        """Copy <synopsis_dir>/<project>.md to inbox/synopsis.md, marked STALE when old or undated; no synopsis, no file (PC-70)."""
        if not self.cfg.synopsis_dir:
            return
        if project is None:
            from dispatcher.tasks import project_of   # the one place that parses the project key; only needed on the single-project path
            project = project_of(task_id)
        try:
            with open(os.path.join(self.cfg.synopsis_dir, f"{check_project(project)}.md"), errors="replace") as f:
                text = f.read()
        except (OSError, ValueError):
            log.info("no synopsis for project %s", project)
            return
        with open(os.path.join(inbox, "synopsis.md"), "w") as f:
            f.write(syn.inbox_text(text, today or dt.date.today()))

    def discard_task(self, task_id, project=None):
        """Remove the task folder of a launch that did not start a Worker, so that the task can be selected again (3m)."""
        shutil.rmtree(self.task_dir(task_id, project), ignore_errors=True)
        log.warning("task folder of %s removed: its launch did not start a Worker", task_id)

    def read_outbox(self, task_id, project=None):
        """(started, note, reason): `note` is the parsed good-bye note, or None with `reason` 'no note' or
        'unusable note' (5b)."""
        out = os.path.join(self.task_dir(task_id, project), "outbox")
        started = os.path.exists(os.path.join(out, "started"))
        path = os.path.join(out, "goodbye.json")
        if not os.path.exists(path):
            return started, None, "no note"
        try:
            with open(path) as f:
                note = json.load(f)
            ok = not good_bye.validate(note)
        except (OSError, ValueError):
            ok = False
        if not ok:
            log.warning("unusable good-bye note: %s", path)
            return started, None, "unusable note"
        return started, note, None

    def bundle_path(self, task_id, project=None):
        return os.path.join(self.task_dir(task_id, project), "outbox", "result.bundle")

    # --- launching a Worker (4e, 4i, 4k, 4l, 4r) ---------------------------------------------------------
    def clone_main(self, user, task_id, project=None):
        """Clone main.bundle into <task-id>/clone on the container's own disk, no hardlinks (4k, 4l)."""
        check_task_id(task_id)
        home = f"/home/{user}/{task_id}"
        self.exec(user, "sh", "-c", f"chmod 700 /home/{user} && mkdir -p -m 700 /home/{user}/.tmp", timeout=30)  # the clones of one Worker are private to it (the container's own disk enforces modes)
        self.exec(user, "rm", "-rf", home, timeout=60)  # a clone left by an earlier aborted launch of this task would block the new one
        rc, out = self.exec(user, "git", "clone", "--no-hardlinks", f"{self.guest_dir(task_id, project)}/inbox/main.bundle",
                            f"{home}/clone", timeout=120)
        if rc:
            raise ContainerError(f"clone for {task_id} failed: {out[-300:]}")
        return f"{home}/clone"

    def launch(self, user, task_id, agent=None, project=None):
        """Start the Worker; returns the host-side process handle (killing it ends the guest process, which
        the Dispatcher uses for 3i/3j). The in-guest `timeout` is the backstop of 4e."""
        agent = agent or ClaudeCode()
        clone = self.clone_main(user, task_id, project)
        base = self.guest_dir(task_id, project)
        relay = f"http://127.0.0.1:{self.cfg.relay_port}"
        env = dict(agent.env(user, relay, dummy_token(user)), **package_env(relay, dummy_token(user)),   # PC-160/187: pip and fetch read through the relay, naming their slot
                   HOME=f"/home/{user}", TMPDIR=f"/home/{user}/.tmp", WORKER_TASK_ID=task_id, WORKER_OUTBOX=f"{base}/outbox")  # 4t: for the Stop hook
        prompt = INSTRUCTION.format(inbox=f"{base}/inbox", outbox=f"{base}/outbox", clone=clone)
        backstop = 2 * self.cfg.runaway_minutes * 60
        cmd = [self.cfg.container, "exec", "--user", user, "--workdir", clone]
        for k, v in env.items():
            cmd += ["--env", f"{k}={v}"]
        cmd += [self.cfg.name, "timeout", str(backstop), "unshare", "-Urm", "sh", "-c"]
        cmd += [PRIVATE_AREA, "sh", task_id] if project is None else [PRIVATE_AREA_PROJECT, "sh", task_id, project]
        cmd += agent.command(prompt)
        log.info("launching %s for task %s in %s", user, task_id, clone)
        os.makedirs(self.task_dir(task_id, project), exist_ok=True)
        out = os.open(os.path.join(self.task_dir(task_id, project), "worker.log"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:  # the Worker's own output (error messages of the agent) is kept: without it a Worker that ends without a note is a mystery
            # its own session: launchd ends every process of the Dispatcher's job when a firing exits (a firing lasts seconds, a Worker hours)
            return self._spawn(cmd, stdout=out, stderr=out, start_new_session=True)
        finally:
            os.close(out)

    def worker_output_tail(self, task_id, n=600, project=None):
        """The last n characters of the Worker's output (worker.log in its task folder), '' if there is none."""
        try:
            with open(os.path.join(self.task_dir(task_id, project), "worker.log"), errors="replace") as f:
                return f.read()[-n:].strip()
        except OSError:
            return ""

    # --- the Worker's host-side process (3i/3j): whether it has ended, and kill ---------------------------
    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:  # a child of this process that has ended is a zombie until reaped
            return os.waitpid(pid, os.WNOHANG) == (0, 0)
        except ChildProcessError:
            return True

    def kill(self, pid):
        os.kill(pid, signal.SIGKILL)

    def ensure_relay(self, relay_path):
        """3k: start the relay inside the container if its port does not answer."""
        port = self.cfg.relay_port
        probe = ("import socket;socket.create_connection(('127.0.0.1',%d),timeout=2).close()" % port)
        rc, _ = self.call("exec", self.cfg.name, "python3", "-c", probe)
        if rc == 0:
            return
        log.info("starting the relay in the container on port %d", port)
        rc, out = self.call("exec", "-d", self.cfg.name, *self._relay_cmd(relay_path))
        if rc:
            raise ContainerError(f"relay did not start: {out}")

    def _relay_cmd(self, relay_path):
        return ["python3", relay_path, "--port", str(self.cfg.relay_port), "--socket", "/run/proxy.sock"]

    def relay_restart_command(self, relay_path):
        """PC-188: the commands that restart the relay inside the container (stop it; start it as ensure_relay does)."""
        c = self.cfg
        return (f"{c.container} exec {c.name} pkill -f {relay_path}; "
                f"{c.container} exec -d {c.name} {' '.join(self._relay_cmd(relay_path))}")

    def relay_get(self, path, timeout=5, container=None):
        """PC-188: GET `path` from inside the container (`container`, default `cfg.name`) at the relay's loopback address, the Workers'
        only path to the proxy; the body of a 200 answer. Raises ContainerError when the request does not get one."""
        code = ("import http.client as h;c=h.HTTPConnection('127.0.0.1',%d,timeout=%d);c.request('GET',%r);r=c.getresponse();"
                "print(r.status);print(r.read().decode(errors='replace'))" % (self.cfg.relay_port, timeout, path))
        rc, out = self.call("exec", container or self.cfg.name, "python3", "-c", code, timeout=timeout + 10)
        status, _, body = (out or "").partition("\n")
        if rc or status.strip() != "200":
            raise ContainerError(f"GET {path} through the relay: {(out or '').strip()[-200:] or f'exit status {rc}'}")
        return body
