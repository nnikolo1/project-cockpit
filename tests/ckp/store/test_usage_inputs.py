"""PC-156: the token-usage inputs are read where they are written now (the project's folder and the one queue's root), and every input
older than 24 hours is reported as stale, whichever project or file."""
import datetime as dt
import json
import os

import pytest

from ckp.core import health
from ckp.store import usage_inputs as U


def lines(*recs):
    return "".join(json.dumps(r) + "\n" for r in recs)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def queue_setup(root):
    write(root / "processing" / "processing.jsonl", lines(
        dict(time="2026-11-28T10:00:00+00:00", task="a-1", project="alpha", folder=str(root / "area/alpha/a-1"), state="launched", worker="w1"),
        dict(time="2026-11-28T11:00:00+00:00", task="a-1", project="alpha", folder=str(root / "area/alpha/a-1"), state="unmerged"),
        dict(time="2026-11-28T10:00:00+00:00", task="b-1", project="beta", folder=str(root / "area/beta/b-1"), state="launched", worker="w2"),
        dict(time="2026-11-28T12:00:00+00:00", task="a-2", folder=str(root / "area/alpha/a-2"), state="launched", worker="w1")))   # no project: by folder
    write(root / "proxy-usage.jsonl", lines(
        dict(ts="2026-11-28T10:30:00+00:00", worker="w1", input_tokens=5),     # alpha's a-1
        dict(ts="2026-11-28T10:30:00+00:00", worker="w2", input_tokens=7),     # beta's b-1 (still running)
        dict(ts="2026-11-28T11:30:00+00:00", worker="w1", input_tokens=100),   # between a-1 and a-2: nobody's
        dict(ts="2026-11-28T13:00:00+00:00", worker="w1", input_tokens=3)))    # alpha's a-2, still running
    write(root / "quota-history.jsonl", lines(dict(ts="2026-11-28T10:00:00+00:00", five_hour={"utilization": 10})))
    write(root / "area" / "alpha" / "a-1" / "outbox" / "goodbye.json", json.dumps({"tokens": 42}))


def test_load_unites_the_project_folder_and_the_queue_root_per_project(tmp_path):
    data, root = tmp_path / "data", tmp_path / "queue"
    queue_setup(root)
    write(data / "alpha" / "quota-history.jsonl", lines(dict(ts="2026-11-24T10:00:00+00:00", five_hour={"utilization": 3})))
    write(data / "alpha" / "proxy-usage.jsonl", lines(dict(ts="2026-11-24T09:00:00+00:00", worker="w9", input_tokens=1)))
    write(data / "alpha" / "transcript-usage.jsonl", lines(dict(ts="2026-11-28T09:00:00+00:00", message="m")))
    a = U.load("alpha", data, root)
    assert [json.loads(x)["input_tokens"] for x in a["proxy"].splitlines()] == [1, 5, 3]   # history first, then only alpha's Workers in alpha's spans
    assert [json.loads(x)["ts"][:10] for x in a["quota"].splitlines()] == ["2026-11-24", "2026-11-28"]   # the account's quota, for every project
    assert {json.loads(x)["task"] for x in a["plog"].splitlines()} == {"a-1", "a-2"}
    assert a["transcript"] and a["aggregate"] is None
    assert U.goodbye_tokens(a["areas"], "/anywhere/a-1") == 42
    b = U.load("beta", data, root)
    assert [json.loads(x)["input_tokens"] for x in b["proxy"].splitlines()] == [7]
    assert b["quota"] and b["transcript"] is None


def test_without_a_queue_root_the_project_folder_alone_is_read(tmp_path):
    write(tmp_path / "data" / "p" / "proxy-usage.jsonl", lines(dict(ts="2026-11-24T09:00:00+00:00", worker="w", input_tokens=1)))
    got = U.load("p", tmp_path / "data", tmp_path / "none")
    assert got["proxy"].count("\n") == 1 and got["quota"] is None and got["plog"] is None


def test_a_line_in_both_places_counts_once():
    t = lines(dict(ts="2026-11-28T10:00:00+00:00", five_hour={"utilization": 1}))
    assert U.combine("p", dict(quota=t), dict(quota=t))["quota"] == t


def test_the_usage_api_reads_the_queue_root(tmp_path, monkeypatch):
    from ckp.api import context as api_context, usage as api_usage
    monkeypatch.setattr(api_context, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(api_context, "QUEUE_ROOT", tmp_path / "queue")
    queue_setup(tmp_path / "queue")
    rep = api_usage.get_usage(dict(name="alpha", repo="o/alpha"), projects={"alpha": dict(name="alpha", repo="o/alpha")})
    assert rep["days"][0]["key"] == "2026-11-28" and rep["days"][0]["input_tokens"] == 115   # the account's days (F-1576): every proxy line, whichever project's task
    assert [(t["task"], t["proxy"], t["note"]) for t in rep["tasks"]][0] == ("a-1", 5, 42)   # the note from the queue's area
    assert rep["quota"] is not None


# ---- the generalized staleness test of the standing policy: any input, any project, older than 24 hours is stale ----
NOW = dt.datetime(2026, 11, 28, 12, tzinfo=dt.timezone.utc)
OLD = "2026-11-24T10:00:00+00:00"


def gaps(project, data, root):
    ages = U.inputs_age_h(U.mtimes(project, data, root), NOW.timestamp())
    return health.input_staleness(project, dict(U.load(project, data, root), ages=ages), NOW, 24)


@pytest.mark.parametrize("project", ["alpha", "another-project"])
@pytest.mark.parametrize("key,place", [(k, i) for k, ps in U.paths("x", "/d", "/q").items() for i in range(len(ps))])
def test_any_input_older_than_24_hours_is_stale_whichever_project_or_file(tmp_path, project, key, place):
    data, root = tmp_path / "data", tmp_path / "queue"
    path = U.paths(project, data, root)[key][place]
    write(path, lines(dict(ts=OLD, time=OLD, task="t", project=project, state="launched")))
    old = NOW.timestamp() - 25 * 3600
    os.utime(path, (old, old))
    assert U.inputs_age_h(U.mtimes(project, data, root), NOW.timestamp())[key] == 25.0
    got = gaps(project, data, root)
    if key in health.NOT_STALE_WHEN_IDLE:   # the proxy writes only while Workers run
        assert got == []
    else:
        assert len(got) == 1 and got[0]["project"] == project and got[0]["kind"] == "stale" and got[0]["age_h"] == 25.0
    fresh = NOW.timestamp() - 3600   # refreshed an hour ago: fresh, even though its newest record is old (a day without sessions)
    os.utime(path, (fresh, fresh))
    assert gaps(project, data, root) == []


def test_every_input_the_tab_reads_is_covered_by_the_staleness_check():
    assert set(U.FILES) == {k for k, _ in health.USAGE_INPUTS}
