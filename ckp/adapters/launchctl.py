"""The launchd adapter of `ckp jobs apply` (PC-175): the one place that knows where a user's LaunchAgents live, whether a job is loaded,
and how a job is reloaded. Injected wherever a job is applied, so the logic and its tests never call launchctl (macOS-dependent)."""
import logging
import os
import pathlib
import time

from ckp.adapters import process, run as _run

log = logging.getLogger("ckp.adapters.launchctl")


class Launchctl:
    """`loaded(label) -> bool`, `reload(label, file) -> (ok, detail)` (bootout when loaded, then bootstrap; a job that was not loaded is
    loaded) and `agents_dir()`, the folder of the user's LaunchAgents."""

    def __init__(self, run=_run, uid=None, sleep=time.sleep):
        self.run, self.uid, self.sleep = run, os.getuid() if uid is None else uid, sleep

    def agents_dir(self):
        return pathlib.Path.home() / "Library" / "LaunchAgents"

    def loaded(self, label):
        """`launchctl print gui/<uid>/<label>` succeeds only for a loaded job."""
        try:
            self.run(["launchctl", "print", f"gui/{self.uid}/{label}"])
        except Exception as e:   # a job that is not loaded makes launchctl exit non-zero
            log.info("job %s is not loaded (%s)", label, getattr(e, "returncode", e))
            return False
        return True

    def reload(self, label, file):
        return process.restart_service(label, plist=file, uid=self.uid, run=self.run, sleep=self.sleep)

    def unload(self, label):
        """`launchctl bootout gui/<uid>/<label>`; a job that is not loaded counts as unloaded. -> (ok, detail)."""
        if not self.loaded(label):
            return True, f"{label} was not loaded"
        try:
            self.run(["launchctl", "bootout", f"gui/{self.uid}/{label}"])
        except Exception as e:   # noqa: BLE001 - answered, not raised
            return False, f"bootout of {label} failed: {getattr(e, 'stderr', None) or e}"
        return True, f"{label} unloaded"
