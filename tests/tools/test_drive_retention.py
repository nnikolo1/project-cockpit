"""The Drive retention script (tools/drive_retention.gs; owner, 2026-12-01: backups older than 10 days are removed from Drive): its pure
selection function, run through node when it is installed, without Drive."""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
GS = (ROOT / "tools" / "drive_retention.gs").read_text()
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
TODAY = "2026-12-01"


def select(names, today=TODAY, *extra):
    """The names selectForBin picks from files named `names` (creation time: their order)."""
    files = [dict(name=n, created=i) for i, n in enumerate(names)]
    args = ", ".join([json.dumps(files), json.dumps(today), *map(json.dumps, extra)])
    r = subprocess.run(["node", "-e", GS + f"\nprocess.stdout.write(JSON.stringify(selectForBin({args}).map(f => f.name)))"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def days(*ds, name="demo"):
    return [f"{name}-{d}.tar.gz" for d in ds]


def test_the_script_keeps_an_age_and_three_newest_and_holds_no_secret():
    assert "const MAX_AGE_DAYS = 10;" in GS and "const MIN_KEEP = 3;" in GS and "const KEEP" not in GS
    assert "function selectForBin(" in GS and "function installDailyTrigger()" in GS and "project_cockpits" in GS
    assert not any(w in GS.lower() for w in ("apikey", "api_key", "password", "token", "@gmail", "http"))


@node
def test_archives_older_than_ten_days_are_selected_younger_ones_and_other_files_are_not():
    names = days("2026-12-01", "2026-11-30", "2026-11-29", "2026-11-21", "2026-11-20", "2026-11-19", "2026-10-01")
    names += ["notes.txt", "demo-2026-01-01.zip", "demo-2026-01-01.tar.gz.bak", "demo-2026-13-45.tar.gz"]
    # 2026-11-21 is 10 days old (not more): kept; 2026-11-20 is 11 days old: selected
    assert sorted(select(names)) == days("2026-10-01", "2026-11-19", "2026-11-20")


@node
def test_a_suffixed_archive_of_an_old_day_is_selected_too():
    assert sorted(select(days("2026-12-01", "2026-11-30", "2026-11-29") + ["demo-2026-11-01-2.tar.gz", "demo-2026-11-01.tar.gz"])) == \
        ["demo-2026-11-01-2.tar.gz", "demo-2026-11-01.tar.gz"]


@node
def test_the_newest_three_are_protected_when_the_backup_paused():
    old = days("2026-10-05", "2026-10-04", "2026-10-03", "2026-10-02", "2026-10-01")
    assert sorted(select(old)) == days("2026-10-01", "2026-10-02")
    assert sorted(select(old, TODAY, 10, 0)) == sorted(old)   # MIN_KEEP set to 0 at installation: no guard


@node
def test_an_empty_or_short_folder_selects_nothing():
    assert select([]) == []
    assert select(days("2026-01-01", "2026-01-02")) == []
    assert select(days("2026-01-01", "2026-01-02", "2026-01-03")) == []
    assert select(["readme.md", "other.tar.gz"]) == []
