"""F-1576: the Token Usage page is current against what the queue wrote, or says plainly that it is not (the stop of 2026-12-03: the log of the
cut-over named the project by its short, the page matched the name only, and every input file was fresh)."""
import datetime as dt
import json

from ckp.core import health
from ckp.store import usage_inputs as U
from tools import policy_harness as H

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)


def lines(*recs):
    return "".join(json.dumps(r) + "\n" for r in recs)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def cutover_setup(data, root):
    """The log after the cut-over: its records name the project by its short (`AL`), the older ones by its name."""
    write(data / "projects.json", json.dumps([dict(name="alpha", repo="o/alpha", short="AL")]))
    write(root / "processing" / "processing.jsonl", lines(
        dict(time="2026-12-03T10:00:00+00:00", task="AL-7", project="AL", folder=str(root / "area/AL/AL-7"), state="launched", worker="w1"),
        dict(time="2026-12-03T10:30:00+00:00", task="AL-7", project="AL", folder=str(root / "area/AL/AL-7"), state="unmerged")))
    write(root / "proxy-usage.jsonl", lines(dict(ts="2026-12-03T10:10:00+00:00", worker="w1", input_tokens=9)))


def test_records_naming_the_project_by_its_short_are_counted(tmp_path):
    data, root = tmp_path / "data", tmp_path / "queue"
    cutover_setup(data, root)
    got = U.load("alpha", data, root)
    assert [json.loads(x)["input_tokens"] for x in got["proxy"].splitlines()] == [9] and "AL-7" in got["plog"]
    assert U.attribution_gaps(root, data, NOW) == []


def test_a_project_key_nobody_registered_is_found(tmp_path):
    data, root = tmp_path / "data", tmp_path / "queue"
    cutover_setup(data, root)
    write(data / "projects.json", json.dumps([dict(name="alpha", repo="o/alpha", short="ZZ")]))   # the log's `AL` now matches nothing
    gaps = U.attribution_gaps(root, data, NOW)
    assert any("not in the registry: AL" in g for g in gaps) and any("belong to no task" in g for g in gaps)


def test_a_proxy_line_inside_no_task_is_found_only_inside_the_window(tmp_path):
    data, root = tmp_path / "data", tmp_path / "queue"
    cutover_setup(data, root)
    write(root / "proxy-usage.jsonl", lines(dict(ts="2026-12-03T10:10:00+00:00", worker="w1", input_tokens=9),
                                           dict(ts="2026-12-03T11:00:00+00:00", worker="w1", input_tokens=1),    # after the task: nobody's
                                           dict(ts="2026-11-01T11:00:00+00:00", worker="w1", input_tokens=1)))   # long ago: out of the window
    gaps = U.attribution_gaps(root, data, NOW)
    assert len(gaps) == 1 and gaps[0].startswith("1 proxy line(s)")


def test_every_input_has_a_producer_job():
    """tests/dispatcher/test_launchd.py asserts that the renderer writes the job of each producer named here."""
    assert set(U.PRODUCERS) == set(U.FILES)


def test_the_gap_reaches_the_gap_list_and_the_policy_harness():
    usage = dict(attribution=["1 proxy line(s) of the last 24 hours belong to no task"])
    gaps = health.metadata_gaps("p", NOW, None, {}, None, usage, dict(config=None, files=None))
    assert any(g["kind"] == "token_usage" for g in gaps)
    assert H.usage_attributed(dict(usage=usage), NOW) and not H.usage_attributed(dict(usage={}), NOW)


def test_the_page_says_when_it_is_stale(tmp_path, monkeypatch):
    from ckp.api import context, usage
    data, root = tmp_path / "data", tmp_path / "queue"
    cutover_setup(data, root)
    monkeypatch.setattr(context, "QUEUE_ROOT", root)
    p = dict(name="alpha", repo="o/alpha")
    assert usage.get_usage(p, data, {"alpha": p}, NOW.date())["stale"] == []
    write(data / "projects.json", json.dumps([dict(name="alpha", repo="o/alpha", short="ZZ")]))
    assert any("not in the registry" in s for s in usage.get_usage(p, data, {"alpha": p}, NOW.date())["stale"])
