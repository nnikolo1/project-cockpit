"""The project registry: <home>/projects.json, one list of project records (contract docs/contracts/registry-interfaces.md, part A)."""
import logging
import pathlib

from ckp.store import io, layout

log = logging.getLogger(__name__)


def _file(home=None):
    return (pathlib.Path(home).expanduser() if home else layout.home()) / "projects.json"


def load(home=None):
    """The list of project records; a missing or broken file, or anything that is not a list of objects, gives what is usable."""
    d = io.read_json(_file(home), [])
    return [r for r in d if isinstance(r, dict)] if isinstance(d, list) else []


def save(records, home=None):
    io.atomic_write_json(_file(home), list(records), indent=2)
    log.info("saved %d project record(s)", len(records))


def short_of(record):
    """A project's task-id prefix, its id in the workflow database: its `short`, else its repository's name."""
    return record.get("short") or str(record.get("repo") or "").split("/")[-1] or None


def find(key, home=None):
    """The registered project named `key`, else the one whose short is `key`; None (PC-211: the commands and the settings take either)."""
    records = load(home)
    return (next((r for r in records if r.get("name") == key), None)
            or next((r for r in records if key and short_of(r) == key), None))


def setting_name(key, home=None):
    """The name a project's settings are held under, its registered name (found by name or by short); `key` itself when unregistered."""
    r = find(key, home)
    return r["name"] if r and r.get("name") else key
