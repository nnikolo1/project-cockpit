"""Shared test setup: the staggered refresh slots (cockpit.STAGGER_*) are off unless a test turns them on, as if the service had run long (PC-18);
and no test writes into the owner's real data folder (the action log of PC-132 is written by every action)."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import cockpit as C
from ckp.api import cache as api_cache, context as api_context


@pytest.fixture(autouse=True)
def no_stagger(monkeypatch):
    monkeypatch.setattr(api_cache, "STAGGER_JITTER_S", 0)
    monkeypatch.setattr(api_cache, "_started", 0)
    C._slots.clear()
    yield
    C._slots.clear()


@pytest.fixture(autouse=True)
def _private_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CP_HOME", str(tmp_path / "cp-home"))   # ckp's home: deploy log, heartbeat state (PC-142) never the owner's
    if "cockpit" in sys.modules:
        monkeypatch.setattr(api_context, "DATA_DIR", tmp_path / "cockpit-data")
        monkeypatch.setattr(api_context, "QUEUE_ROOT", tmp_path / "queue-root")   # not migrated unless a test makes it so (PC-67)


@pytest.fixture(autouse=True)
def _private_launch_agents(tmp_path, monkeypatch):
    """No test reads the owner's installed jobs (PC-190: the default action log follows the viewer job's projects file)."""
    from ckp.adapters.launchctl import Launchctl
    monkeypatch.setattr(Launchctl, "agents_dir", lambda self: tmp_path / "LaunchAgents")


def pytest_configure(config):
    config.addinivalue_line("markers", "ui_action(*ids): the UI actions a test exercises (server:x, page:x, form:x; /refused: its refusal); "
                                       "tools/ui_actions.py reads them, tests/test_ui_actions.py fails for an action no test names")
