"""Tests of `ckp usage ingest`, ckp/core/usage_ingest.py (PC-183): runs and quota readings from fixture logs into a temporary database."""
import json

import pytest

from ckp import cli
from ckp.core import usage_ingest as U
from ckp.core import workflow as W
from ckp.store import taskdb


@pytest.fixture
def db(tmp_path):
    conn = taskdb.open_db(tmp_path / "w.db")
    conn.execute("INSERT INTO project VALUES ('PC', 'cockpit', 'owner/cockpit')")
    for _ in range(3):
        assert W.file_task(conn, "PC", "a title", "a text", "feature", 2, actor="owner", at="2026-12-01T00:00:00Z")["ok"]
    yield conn
    conn.close()


def jl(*recs):
    return "\n".join(json.dumps(r) for r in recs) + "\n"


def ev(time, task, state, **kw):
    return {"time": f"2026-12-01T{time}+00:00", "task": task, "folder": "f", "state": state, **kw}


def use(time, worker="worker1", job=None, tokens=(1, 2, 3, 4), model="m1", **kw):
    i, o, cc, cr = tokens
    return {"ts": f"2026-12-01T{time}+00:00", "worker": worker, "job": job, "model": model, "v": 1, "input_tokens": i,
            "output_tokens": o, "cache_creation_input_tokens": cc, "cache_read_input_tokens": cr, **kw}


def rl(u5, r5, u7="0.10", r7="1800000000"):
    return {"anthropic-ratelimit-unified-5h-utilization": u5, "anthropic-ratelimit-unified-5h-reset": r5,
            "anthropic-ratelimit-unified-7d-utilization": u7, "anthropic-ratelimit-unified-7d-reset": r7}


def run(conn, plog=(), usage=(), quota=(), apply=False):
    r = U.ingest(conn, [("plog", jl(*plog))], [("usage", jl(*usage))], [("quota", jl(*quota))], apply=apply)
    assert r["ok"], r
    return r["data"]


def dump(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in ("job", "quota_reading", "event")}


PLOG = [ev("10:00:00", "PC-1", "launched", worker="worker1"), ev("10:01:00", "PC-1", "wip"), ev("11:00:00", "PC-1", "unmerged")]
USAGE = [use("09:59:00"), use("10:10:00"), use("10:20:00", tokens=(10, 20, 30, 40), model="m2"), use("10:30:00", model="m2"),
         use("10:40:00", worker="worker2"), use("11:30:00")]


def test_dry_run_changes_nothing(db):
    before = dump(db)
    plan = run(db, PLOG, USAGE, [{"ts": "2026-12-01T10:00:00+00:00", "five_hour": {"used_percentage": 5, "resets_at": 1}}])
    assert dump(db) == before and plan["applied"] is False
    assert [j["job_id"] for j in plan["jobs_to_add"]] == ["PC-1/1"] and plan["readings_to_add"] == {"statusline": 1}


LEVELLED = [ev("10:00:00", "PC-1", "launched", worker="worker1", model="claude-opus-5-5", effort_level="xhigh"),
            ev("11:00:00", "PC-1", "unmerged", model="claude-opus-5-5", effort_level="xhigh")]


def test_an_unknown_model_is_listed_then_registered_with_the_job(db):
    plan = run(db, LEVELLED, USAGE)
    assert plan["models_to_register"] == ["claude-opus-5-5"] and W.models(db)["data"] == []
    run(db, LEVELLED, USAGE, apply=True)
    assert W.models(db)["data"] == [{"name": "claude-opus-5-5", "retired": 0}]
    assert run(db, LEVELLED, USAGE)["models_to_register"] == []


def test_a_run_with_its_levels_is_written_with_them_not_as_an_import(db):
    plan = run(db, LEVELLED, USAGE, apply=True)
    assert (plan["jobs_with_levels"], plan["jobs_without_levels"], plan["jobs_with_one_level"]) == (1, 0, 0)
    assert plan["jobs_to_add"][0]["imported"] is False
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["model"], j["effort_level"]) == ("claude-opus-5-5", "xhigh")


def test_an_old_run_without_levels_is_an_import_with_nulls_whatever_model_the_usage_lines_name(db):
    plan = run(db, PLOG, USAGE, apply=True)
    assert (plan["jobs_with_levels"], plan["jobs_without_levels"], plan["jobs_with_one_level"]) == (0, 1, 0)
    assert plan["jobs_to_add"][0]["imported"] is True and plan["models_to_register"] == []
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["model"], j["effort_level"]) == (None, None) and W.models(db)["data"] == []


def test_the_levels_of_the_launch_come_first_and_the_end_fills_a_gap(db):
    plog = [ev("08:00:00", "PC-1", "launched", worker="worker1", model="m-a"), ev("08:30:00", "PC-1", "unmerged", model="m-b",
                                                                                 effort_level="high"),
            ev("09:00:00", "PC-2", "launched", worker="worker2", effort_level="low"), ev("09:30:00", "PC-2", "failed", reason="x")]
    plan = run(db, plog, [use("07:00:00"), use("12:00:00")], apply=True)
    assert (plan["jobs_with_levels"], plan["jobs_without_levels"], plan["jobs_with_one_level"]) == (1, 0, 1)
    assert [(j["model"], j["effort_level"]) for j in W.jobs(db, "PC-1")["data"]] == [("m-a", "high")]
    assert [(j["model"], j["effort_level"]) for j in W.jobs(db, "PC-2")["data"]] == [(None, "low")]   # one level only: an import


def test_an_unknown_effort_is_refused_by_the_gate(db):
    plog = [ev("10:00:00", "PC-1", "launched", worker="worker1", model="m", effort_level="turbo"), ev("11:00:00", "PC-1", "unmerged")]
    r = U.ingest(db, [("plog", jl(*plog))], [("usage", jl(*USAGE))], [("quota", "")], apply=True)
    assert not r["ok"] and "PC-1/1" in r["error"] and db.execute("SELECT count(*) FROM job").fetchone()[0] == 0


def test_run_summed_from_its_window_only(db):
    plan = run(db, PLOG, USAGE, apply=True)
    assert plan["runs_found"] == 1
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["requests"], j["input_tokens"], j["output_tokens"], j["cache_creation_tokens"], j["cache_read_tokens"]) == (3, 12, 24, 36, 48)
    assert (j["worker"], j["outcome"], j["attempt"]) == ("worker1", "unmerged", 1)
    assert (j["started_at"], j["ended_at"]) == ("2026-12-01T10:00:00Z", "2026-12-01T11:00:00Z")


def test_refused_line_counts_no_request(db):
    run(db, PLOG, [use("10:10:00"), use("10:11:00", tokens=(0, 0, 0, 0), refused={"status": 429})], apply=True)
    assert W.jobs(db, "PC-1")["data"][0]["requests"] == 1


def test_line_with_job_key_attributed_by_it(db):
    # outside the window and from another slot, yet keyed to PC-1/1; a keyed line of another job inside the window does not count
    usage = [use("12:00:00", worker="worker3", job="PC-1/1", tokens=(100, 0, 0, 0)), use("10:10:00", job="PC-2/1", tokens=(7, 0, 0, 0)),
             use("10:11:00")]
    run(db, PLOG, usage, apply=True)
    j = W.jobs(db, "PC-1")["data"][0]
    assert (j["requests"], j["input_tokens"]) == (2, 101)


def test_attempts_numbered_per_task(db):
    plog = [ev("08:00:00", "PC-1", "launched", worker="worker1"), ev("08:30:00", "PC-1", "refused", reason="429"),
            ev("08:10:00", "PC-2", "launched", worker="worker2"), ev("08:40:00", "PC-2", "failed", reason="no note"),
            ev("09:00:00", "PC-1", "launched", worker="worker2"), ev("09:30:00", "PC-1", "failed", reason="the Worker gave up"),
            ev("10:00:00", "PC-1", "launched", worker="worker1"), ev("10:30:00", "PC-1", "failed", reason="over 90 minutes")]
    usage = [use(f"{h}:15:00", worker=w) for h, w in (("08", "worker1"), ("08", "worker2"), ("09", "worker2"), ("10", "worker1"))]
    run(db, plog, usage, apply=True)
    got = [(j["job_id"], j["outcome"], j["detail"]) for j in W.jobs(db, "PC-1")["data"]]
    assert got == [("PC-1/1", "refused", "429"), ("PC-1/2", "gave_up", "the Worker gave up"), ("PC-1/3", "killed", "over 90 minutes")]
    assert [(j["job_id"], j["outcome"]) for j in W.jobs(db, "PC-2")["data"]] == [("PC-2/1", "failed")]


@pytest.mark.parametrize("state,reason,want", [
    ("unmerged", None, "unmerged"), ("refused", "x", "refused"), ("failed", "refused repeatedly", "refused"),
    ("failed", "no start", "killed"), ("failed", "no activity", "killed"), ("failed", "over 5 minutes", "killed"),
    ("failed", "the Worker gave up", "gave_up"), ("failed", "no commit in the bundle", "failed"), ("wip with no Worker -> failed", None, None)])
def test_outcome_mapping(state, reason, want):
    assert U.outcome(state, reason) == want


def test_idempotent(db):
    quota = [{"ts": "2026-12-01T10:00:00+00:00", "five_hour": {"used_percentage": 5, "resets_at": 1}, "seven_day": {"used_percentage": 9, "resets_at": 2}}]
    usage = USAGE + [use("10:50:00", ratelimit=rl("0.30", "1700000000"))]
    plog = PLOG + [ev("10:05:00", "PC-2", "launched", worker="worker2", model="m", effort_level="high"), ev("10:45:00", "PC-2", "unmerged")]
    first = run(db, plog, usage, quota, apply=True)
    assert first["readings_to_add"] == {"statusline": 2, "proxy": 2}
    assert (first["jobs_with_levels"], first["jobs_without_levels"]) == (1, 1)
    before = dump(db)
    again = run(db, plog, usage, quota, apply=True)
    assert dump(db) == before
    assert again["jobs_to_add"] == [] and again["jobs_present"] == ["PC-2/1", "PC-1/1"]   # in the order of their ends
    assert (again["jobs_with_levels"], again["jobs_without_levels"], again["jobs_with_one_level"]) == (0, 0, 0)
    assert again["readings_to_add"] == {} and again["readings_present"] == 4


def test_orphan_skipped_and_listed(db):
    plog = PLOG + [ev("10:00:00", "PC-99", "launched", worker="worker2"), ev("10:50:00", "PC-99", "unmerged")]
    plan = run(db, plog, USAGE, apply=True)
    assert plan["orphans"] == ["PC-99/1"]
    assert [j["job_id"] for j in plan["jobs_to_add"]] == ["PC-1/1"]
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 1


def test_unknown_end_listed_not_written(db):
    plog = [ev("10:00:00", "PC-1", "launched", worker="worker1"), ev("10:30:00", "PC-1", "wip with no Worker -> failed"),
            ev("10:00:00", "PC-2", "launched", worker="worker2"), ev("10:10:00", "PC-2", "launched", worker="worker2"),
            ev("10:20:00", "PC-3", "launched", worker="worker3")]
    plan = run(db, plog, USAGE, apply=True)
    assert [(r["job_id"], r["why"]) for r in plan["runs_not_written"]] == [
        ("PC-2/1", "launched again before an end"), ("PC-1/1", "unknown end 'wip with no Worker -> failed'"),
        ("PC-2/2", "still open (no end yet)"), ("PC-3/1", "still open (no end yet)")]
    assert plan["runs_found"] == 4 and db.execute("SELECT count(*) FROM job").fetchone()[0] == 0


def test_header_change_readings_and_units(db):
    usage = [use("10:00:00", ratelimit=rl("0.304", "1700000000")), use("10:01:00", ratelimit=rl("0.296", "1700000000")),
             use("10:02:00"), use("10:03:00", ratelimit=rl("0.31", "1700000000")), use("10:04:00", ratelimit=rl("0.31", "1700018000")),
             use("10:05:00", ratelimit={"anthropic-ratelimit-unified-status": "rejected"})]
    run(db, [], usage, apply=True)
    got = [(q["at"][11:16], q["window"], q["percent"], q["resets_at"]) for q in W.quota_readings(db, source="proxy")["data"]]
    assert got == [("10:00", "five_hour", 30, 1700000000), ("10:00", "seven_day", 10, 1800000000),
                   ("10:03", "five_hour", 31, 1700000000), ("10:04", "five_hour", 31, 1700018000)]


def test_rotated_usage_log_starts_from_the_stored_reading(db):
    run(db, [], [use("10:00:00", ratelimit=rl("0.30", "1700000000"))], apply=True)
    plan = run(db, [], [use("11:00:00", ratelimit=rl("0.30", "1700000000"))])   # the old file rotated away; nothing changed
    assert plan["readings_to_add"] == {}


def test_statusline_readings(db):
    quota = [{"ts": "2026-12-01T10:00:00+00:00", "five_hour": {"used_percentage": 12, "resets_at": 1700000000},
              "seven_day": {"used_percentage": 40, "resets_at": 1700500000}, "source": "snapshot"},
             {"ts": "2026-12-01T10:05:00+00:00", "five_hour": {"used_percentage": 13, "resets_at": 1700000000}}]
    run(db, quota=quota, apply=True)
    got = [(q["at"], q["window"], q["percent"]) for q in W.quota_readings(db, source="statusline")["data"]]
    assert got == [("2026-12-01T10:00:00Z", "five_hour", 12), ("2026-12-01T10:00:00Z", "seven_day", 40), ("2026-12-01T10:05:00Z", "five_hour", 13)]


def test_log_with_a_gap(db):
    """The usage log begins after the first run (rotated or lost): that run is listed as not covered and not written with false zeros;
    a run inside the covered range with no line of its own is written with zero counts and listed."""
    plog = [ev("08:00:00", "PC-1", "launched", worker="worker1"), ev("08:30:00", "PC-1", "failed", reason="no note"),
            ev("10:00:00", "PC-2", "launched", worker="worker2"), ev("10:30:00", "PC-2", "failed", reason="no start"),
            ev("10:40:00", "PC-3", "launched", worker="worker1"), ev("11:00:00", "PC-3", "unmerged")]
    usage = [use("09:00:00"), use("10:50:00"), use("12:00:00")]
    plan = run(db, plog, usage, apply=True)
    assert plan["runs_not_covered_by_usage"] == ["PC-1/1"] and plan["runs_without_usage"] == ["PC-2/1"]
    assert W.jobs(db, "PC-1")["data"] == []
    assert W.jobs(db, "PC-2")["data"][0]["requests"] == 0 and W.jobs(db, "PC-3")["data"][0]["requests"] == 1
    assert plan["ranges"]["usage"]["usage"] == {"first": "2026-12-01T09:00:00Z", "last": "2026-12-01T12:00:00Z", "lines": 3}


def test_ranges_and_missing_file(db):
    r = U.ingest(db, [("p", jl(*PLOG))], [("u", None)], [("q", "not json\n")])
    assert r["ok"]
    rg = r["data"]["ranges"]
    assert rg["processing"]["p"] == {"first": "2026-12-01T10:00:00Z", "last": "2026-12-01T11:00:00Z", "lines": 3}
    assert rg["usage"]["u"]["missing"] is True and rg["quota"]["q"]["lines"] == 0
    assert r["data"]["runs_not_covered_by_usage"] == ["PC-1/1"]


def test_cli_dry_run_then_apply(db, tmp_path, capsys):
    root = tmp_path / "q"
    (root / "processing").mkdir(parents=True)
    (root / "processing" / "processing.jsonl").write_text(jl(*PLOG))
    (root / "proxy-usage.jsonl").write_text(jl(*USAGE))
    path = str(tmp_path / "w.db")
    assert cli.main(["usage", "ingest", "--db", path, "--data-root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["applied"] is False
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 0
    assert cli.main(["usage", "ingest", "--db", path, "--data-root", str(root), "--apply"]) == 0
    assert db.execute("SELECT count(*) FROM job").fetchone()[0] == 1


def test_cli_refuses_a_missing_database(tmp_path, capsys):
    assert cli.main(["usage", "ingest", "--db", str(tmp_path / "none.db"), "--data-root", str(tmp_path)]) == 1
    assert not (tmp_path / "none.db").exists()
