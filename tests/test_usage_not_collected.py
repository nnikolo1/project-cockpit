"""F-1576 (owner, 2026-12-04, "why are there so many zeros"): a source not collected for a window or day is "not collected yet", never a 0; a 0
is a measured zero. The viewer refreshes a stale transcript collection itself when the tab is read, once at a time."""
import datetime as dt
import json
import os
import pathlib
import shutil
import sys
import threading
import time

import pytest

from ckp.api import context, usage
from ckp.core import usage_account as A

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "tools"))
import usage_page_text  # noqa: E402

T0 = dt.datetime(2026, 12, 4, 14, 30, tzinfo=dt.timezone.utc).timestamp()      # the window opens
END = int(T0 + 5 * 3600)
NOW = T0 + 3600


def jl(*recs):
    return "".join(json.dumps(r) + "\n" for r in recs)


QUOTA = jl(dict(ts="2026-12-04T14:40:00+00:00", five_hour=dict(used_percentage=15, resets_at=END), seven_day=dict(used_percentage=30, resets_at=END + 86400)))


def rep(view):
    return dict(windows=view["windows"], days=view["days"], quota=view["quota"], stale=[],
                account=dict(now=view["now"], calibration=view["calibration"], slices=view["slices"], coverage=view["coverage"],
                             collector=A.collector_status(None, NOW - 60, NOW)))


def test_a_window_opened_after_the_last_collection_is_not_collected_not_zero():
    v = A.build(None, QUOTA, [], [], NOW, coverage=dict(ia=T0 - 3500, workers=NOW - 60))      # IA collected 58 min before the window opened
    w = v["windows"][0]
    assert w["key"] == "2026-12-04 14:30" and w["total"] == 0 and w["measured"] is False
    assert list(w["missing"]) == [A.IA] and w["none"] == [A.WORKERS]       # the Workers are covered: a measured zero
    older = A.build(None, QUOTA, [], [], NOW, coverage=dict(ia=T0 - 86400, workers=NOW - 60))      # collected yesterday: today is not collected either
    assert older["days"][0]["key"] == "2026-12-04" and older["days"][0]["measured"] is False
    assert v["coverage"]["ia"] > 55


def test_a_measured_zero_is_a_zero():
    v = A.build(None, QUOTA, [], [], NOW, coverage=dict(ia=NOW - 60, workers=NOW - 60))
    w = v["windows"][0]
    assert w["measured"] is True and w["missing"] == {} and sorted(w["none"]) == sorted([A.IA, A.WORKERS])


def test_partly_collected_row_keeps_its_numbers_and_names_the_missing_source():
    t = jl(dict(ts="2026-12-04T14:35:00+00:00", kind="interactive", source="s", session="x", agent=None, message="m", model="m", input_tokens=9,
                output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0))
    v = A.build(None, QUOTA, [t], [], NOW, coverage=dict(ia=NOW - 60, workers=None))      # the Workers' proxy was never seen
    w = v["windows"][0]
    assert w["total"] == 9 and w["measured"] is True and list(w["missing"]) == [A.WORKERS] and w["missing"][A.WORKERS] is None


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_prints_not_collected_where_it_is_not_and_a_zero_where_it_is_measured():
    stale = usage_page_text.draw(rep(A.build(None, QUOTA, [], [], NOW, coverage=dict(ia=T0 - 3500, workers=NOW - 60))), rows=1)
    row = next(x for x in stale.splitlines() if x.startswith("2026-12-04 14:30"))
    assert "not collected yet" in row and "| 0 |" not in row and "last collected 2026-12-04 13:31" in row and "none from Workers (measured)" in row
    measured = usage_page_text.draw(rep(A.build(None, QUOTA, [], [], NOW, coverage=dict(ia=NOW - 60, workers=NOW - 60))), rows=1)
    row = next(x for x in measured.splitlines() if x.startswith("2026-12-04 14:30"))
    assert "0 | 0 | 0 | 0 | 0" in row and "not collected" not in row


def test_the_newest_value_of_each_window_is_the_current_reading_even_when_the_newest_record_has_one_window_only():
    q = QUOTA + jl(dict(ts="2026-12-04T15:28:00+00:00", seven_day=dict(used_percentage=37, resets_at=END + 86400)))
    n = A.newest_reading(q)
    assert n["five_hour"] == 15 and n["seven_day"] == 37 and n["ts"].startswith("2026-12-04T15:28")


# --- the refresh on read ------------------------------------------------------------------------------------------------------------------
def setup_files(tmp_path, monkeypatch, age_s):
    d = tmp_path / "alpha"
    d.mkdir()
    f = d / "transcript-usage.jsonl"
    f.write_text("")
    os.utime(f, (time.time() - age_s,) * 2)
    monkeypatch.setattr(context, "QUEUE_ROOT", tmp_path / "queue")
    monkeypatch.setattr(usage, "REFRESH_WAIT_S", 0.05)
    return [dict(name="alpha", repo="o/alpha")]


def test_a_stale_transcript_collection_is_refreshed_once_at_a_time(tmp_path, monkeypatch):
    ps = setup_files(tmp_path, monkeypatch, 600)
    gate, calls = threading.Event(), []

    def run(projects, data_dir):
        calls.append(1)
        gate.wait(5)
    assert usage.refresh_transcripts(ps, tmp_path, run=run) is True        # starts the collector, does not wait for it beyond the limit
    assert usage.refresh_transcripts(ps, tmp_path, run=run) is False       # a second read inside the lock starts no other
    assert usage.refresh_transcripts(ps, tmp_path, run=run) is False
    gate.set()
    usage._refresh["thread"].join(5)
    assert calls == [1] and not usage._refresh["lock"].locked()
    assert usage.refresh_transcripts(ps, tmp_path, run=run) is True        # still stale on disk (the stub wrote nothing): the lock is free again
    usage._refresh["thread"].join(5)
    assert calls == [1, 1]


def test_a_fresh_transcript_collection_is_left_alone(tmp_path, monkeypatch):
    ps = setup_files(tmp_path, monkeypatch, 30)
    assert usage.refresh_transcripts(ps, tmp_path, run=lambda *a: pytest.fail("collector started for fresh files")) is False


def test_a_failing_collector_does_not_break_the_read_and_frees_the_lock(tmp_path, monkeypatch):
    ps = setup_files(tmp_path, monkeypatch, 600)

    def boom(projects, data_dir):
        raise RuntimeError("x")
    assert usage.refresh_transcripts(ps, tmp_path, run=boom) is True
    usage._refresh["thread"].join(5)
    assert not usage._refresh["lock"].locked()


def test_five_hour_windows_listed_are_the_last_seven_days_only(tmp_path):
    """The 5-hour tables list only the windows of the last 7 days (owner, 2026-12-04, F-1624); the day tables keep their span."""
    import datetime as dt
    import json
    from ckp.api import usage as api
    now = dt.datetime.now(dt.timezone.utc)
    lines = [json.dumps(dict(ts=(now - dt.timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%SZ"), model="m", input_tokens=5, output_tokens=5,
                             cache_creation_input_tokens=0, cache_read_input_tokens=0)) for n in (1, 3, 20, 40)]
    d = tmp_path / "proj"
    d.mkdir()
    (d / "transcript-usage.jsonl").write_text("\n".join(lines) + "\n")
    p = dict(name="proj", repo="o/proj")
    rep = api.get_usage(p, tmp_path, {"proj": p})
    cut = (now - dt.timedelta(days=api.WINDOW_DAYS + 1)).strftime("%Y-%m-%d")
    assert rep["windows"] and all(w["key"][:10] >= cut for w in rep["windows"])
