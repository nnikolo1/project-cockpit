"""F-1576: the Token Usage tab shows ALL the account's usage, current: every vendor window with a reading is a row (also without Worker tokens),
each row says which sources it holds, the page says plainly when it lags its sources, and the quota collector's run is recorded."""
import datetime as dt
import json
import os
import pathlib
import shutil
import sys

import pytest

from ckp.core import usage_account as A
from ckp.queue import quota

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "tools"))
import usage_page_text  # noqa: E402

NOW = dt.datetime(2026, 12, 3, 21, 0, tzinfo=dt.timezone.utc).timestamp()
END_OLD = int(dt.datetime(2026, 12, 3, 15, 0, tzinfo=dt.timezone.utc).timestamp())    # window 10:00-15:00
END_NEW = int(dt.datetime(2026, 12, 3, 22, 0, tzinfo=dt.timezone.utc).timestamp())    # window 17:00-22:00, the current one


def jl(*recs):
    return "".join(json.dumps(r) + "\n" for r in recs)


def reading(ts, five, end):
    return dict(ts=ts, five_hour=dict(used_percentage=five, resets_at=end), seven_day=dict(used_percentage=30, resets_at=END_NEW + 5 * 86400))


def px(ts, n):
    return dict(ts=ts, worker="w1", input_tokens=n, output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def tr(ts, n, kind="interactive", agent=None):
    return dict(ts=ts, kind=kind, source="-x-proj", session="s", agent=agent, message=ts, model="m", input_tokens=n, output_tokens=0,
                cache_creation_input_tokens=0, cache_read_input_tokens=0)


QUOTA = jl(reading("2026-12-03T12:00:00+00:00", 20, END_OLD), reading("2026-12-03T20:50:00+00:00", 22, END_NEW))
PROXY = jl(px("2026-12-03T12:30:00+00:00", 1000))     # the Workers used tokens only in the old window


def test_a_window_with_a_reading_and_no_worker_tokens_is_a_row_with_the_reading():
    """The state of 2026-12-03: the newest reading lay in a window the Workers did not touch, and the table had no row for it."""
    v = A.build(PROXY, QUOTA, [], [], NOW)
    top = v["windows"][0]
    assert top["key"] == "2026-12-03 17:00" and top["kind"] == "vendor" and top["total"] == 0 and top["reading"] == 22 and top["sources"] == {}
    assert v["windows"][1]["key"] == "2026-12-03 10:00" and v["windows"][1]["sources"] == {A.WORKERS: 1000}
    assert v["now"]["five_hour"] == 22 and v["quota"]["days"][-1]["key"] == "2026-12-03" and v["quota"]["days"][-1]["five_hour"] == 22


def test_interactive_tokens_land_in_their_window_and_day_labelled_by_source():
    t = jl(tr("2026-12-03T18:00:00+00:00", 500), tr("2026-12-03T18:01:00+00:00", 40, agent="sub"), tr("2026-12-03T12:40:00+00:00", 7, kind="headless"))
    v = A.build(PROXY, QUOTA, [t], [], NOW)
    top = v["windows"][0]
    assert top["total"] == 540 and top["sources"] == {A.IA: 540}      # a sub-agent counts with IA
    assert v["windows"][1]["sources"] == {A.WORKERS: 1000, A.HEADLESS: 7}
    assert v["days"][0]["key"] == "2026-12-03" and v["days"][0]["sources"] == {A.WORKERS: 1000, A.IA: 540, A.HEADLESS: 7}


def test_the_uncounted_remainder_is_the_reading_less_the_counted_share():
    t = jl(tr("2026-12-03T18:00:00+00:00", 500))
    v = A.build(jl(px("2026-12-03T12:30:00+00:00", 2000)), QUOTA, [t], [], NOW)
    assert v["calibration"]["tokens_per_percent"] == 100          # 2000 tokens / 20 % (the best window)
    top = v["windows"][0]
    assert top["reading"] == 22 and top["counted_pct"] == 5 and top["uncounted_pct"] == 17 and top["uncounted_tokens"] == 1700


def test_the_statistics_cache_counts_only_the_days_without_transcripts():
    agg = jl(dict(day="2026-12-03", tokens=999, source="stats-cache"), dict(day="2026-12-01", tokens=300, source="stats-cache"))
    v = A.build(PROXY, QUOTA, [jl(tr("2026-12-03T18:00:00+00:00", 5))], [agg], NOW)
    byday = {d["key"]: d["sources"] for d in v["days"]}
    assert byday["2026-12-01"] == {A.CACHE: 300} and A.CACHE not in byday["2026-12-03"]


def test_the_page_says_when_its_newest_row_is_older_than_a_source():
    v = A.build(PROXY, QUOTA, [], [], NOW)
    assert A.lag_gaps(v, QUOTA, PROXY, []) == []
    newer = jl(reading("2026-12-03T23:30:00+00:00", 40, int(END_NEW + 5 * 3600)))     # a reading in a window the view does not hold
    assert any("quota reading" in g for g in A.lag_gaps(v, QUOTA + newer, PROXY, []))
    assert any("interactive message" in g for g in A.lag_gaps(v, QUOTA, PROXY, [jl(tr("2026-12-04T09:00:00+00:00", 1))]))


def test_the_collectors_own_freshness_is_stale_when_it_has_not_run():
    snap = json.dumps(dict(observed_at=NOW - 120, rate_limits=dict(five_hour=dict(used_percentage=31), seven_day=dict(used_percentage=34))))
    ok = A.collector_status(snap, NOW - 150, NOW)
    assert ok["stale"] == [] and ok["five_hour"] == 31 and ok["ran_age_min"] == 2.5 and ok["read_age_min"] == 2
    assert any("has not run for 60 min" in s for s in A.collector_status(snap, NOW - 3600, NOW)["stale"])
    assert any("no record" in s for s in A.collector_status(snap, None, NOW)["stale"])
    assert any("missing or unreadable" in s for s in A.collector_status(None, NOW, NOW)["stale"])
    assert any("26.0 h old" in s for s in A.collector_status(snap, NOW, NOW + 26 * 3600 - 120)["stale"])
    assert A.transcript_gap(None, NOW - 600, NOW) == [] and A.transcript_gap(None, NOW - 7200, NOW) and A.transcript_gap(None, None, NOW)


def test_the_collector_records_every_run_even_when_nothing_changed(tmp_path):
    snap, hist = tmp_path / "quota.json", tmp_path / "quota-history.jsonl"
    snap.write_text(json.dumps(dict(observed_at=1796331277, rate_limits=dict(five_hour=dict(used_percentage=26, resets_at=1796343000)))))
    assert quota.collect(str(snap), str(hist)) is True
    os.utime(hist, (1000, 1000))
    assert quota.collect(str(snap), str(hist)) is False       # no change: no new line, but the run is recorded
    assert hist.stat().st_mtime > 1e9 and len(hist.read_text().splitlines()) == 1


def test_every_input_has_a_producer_that_is_scheduled():
    from ckp.store import usage_inputs
    assert set(usage_inputs.PRODUCERS) == set(usage_inputs.FILES)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_draws_the_total_first_and_the_current_window_row():
    from ckp.api import usage  # noqa: F401  (the same module the viewer serves)
    v = A.build(PROXY, QUOTA, [jl(tr("2026-12-03T18:00:00+00:00", 500))], [], NOW)
    rep = dict(windows=v["windows"], days=v["days"], quota=v["quota"], stale=["the newest 5-hour row is older than the newest quota reading"],
               account=dict(now=v["now"], calibration=v["calibration"], slices=v["slices"], collector=A.collector_status(None, NOW - 60, NOW)))
    text = usage_page_text.draw(rep, rows=2)
    lines = text.splitlines()
    assert lines[0].startswith("STALE DATA") and lines[1] == "Total usage of the account"
    first = next(x for x in lines if x.startswith("2026-12-03 17:00"))
    assert "IA 500" in first and "quota reading 22 %" in first and "5-hour quota 22 %" in first
    assert lines.index(first) < next(i for i, x in enumerate(lines) if x.startswith("2026-12-03 10:00"))   # the current window is the top row
