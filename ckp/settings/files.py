"""The settings files (ADR 0024): one per scope under the configuration folder, JSON objects of overrides with a `version` key.

    <config>/settings.json                      the global file
    <config>/projects/<project id>.json         one file per project
    <config>/environments/<environment>.json    one file per environment

<config> is the layout's CONFIG_DIR (ckp/store/layout.py), or <CP_HOME>/config when CP_HOME is set. A missing file holds no override.
Writes are atomic with mode 0600.
"""
import json
import os
import pathlib
import re

from ckp.store import io, layout

VERSION = 1                       # of the file format; a later migration bumps it
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
FOLDERS = {"project": "projects", "environment": "environments"}


class Unreadable(ValueError):
    """A settings file that is not a JSON object of a known version: nothing reads it as empty and nothing overwrites it."""


def config_dir(config=None):
    """The configuration folder: `config` when given, else <CP_HOME>/config when CP_HOME is set, else the layout's CONFIG_DIR."""
    if config:
        return pathlib.Path(config).expanduser()
    home = os.environ.get("CP_HOME")
    return pathlib.Path(home).expanduser() / "config" if home else layout.CONFIG_DIR


def path(scope, name=None, config=None):
    """The file of a scope; ValueError for an unknown scope, a missing name, or a name that is not a plain file name."""
    d = config_dir(config)
    if scope == "global":
        if name:
            raise ValueError("the global scope takes no name")
        return d / "settings.json"
    if scope not in FOLDERS:
        raise ValueError(f"unknown scope {scope!r}; one of global, project, environment")
    if not name or not _NAME.match(str(name)):
        raise ValueError(f"the {scope} scope needs a name of letters, digits, '.', '_' and '-' (got {name!r})")
    return d / FOLDERS[scope] / f"{name}.json"


def read(file):
    """The overrides of a file as a dict without `version`; {} when the file is missing; Unreadable when it is not usable."""
    text = io.read_text(file)
    if text is None:
        if pathlib.Path(file).exists():
            raise Unreadable(f"{file} cannot be read")
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Unreadable(f"{file} is not JSON ({e})") from None
    if not isinstance(data, dict):
        raise Unreadable(f"{file} is not a JSON object")
    v = data.pop("version", VERSION)
    if v != VERSION:
        raise Unreadable(f"{file} has version {v!r}; this code reads version {VERSION}")
    return data


def write(file, overrides):
    """Write the overrides with the current version, atomically, mode 0600."""
    io.atomic_write_text(file, json.dumps({"version": VERSION, **overrides}, indent=2, sort_keys=True) + "\n", mode=0o600)
    os.chmod(file, 0o600)   # exactly 0600, whatever the umask


def scan(config=None):
    """Every settings file in the layout -> ([(scope, name, file)], [the files and folders that are not in the layout])."""
    d = config_dir(config)
    found, stray = [], []
    if not d.is_dir():
        return found, stray
    for p in sorted(d.iterdir()):
        if p.name == "settings.json" and p.is_file():
            found.append(("global", None, p))
        elif p.name in FOLDERS.values() and p.is_dir():
            scope = next(k for k, v in FOLDERS.items() if v == p.name)
            for f in sorted(p.iterdir()):
                if f.is_file() and f.suffix == ".json" and _NAME.match(f.stem):
                    found.append((scope, f.stem, f))
                else:
                    stray.append(f)
        else:
            stray.append(p)
    return found, stray
