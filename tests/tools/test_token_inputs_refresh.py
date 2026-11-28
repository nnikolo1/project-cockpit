"""PC-156: the scheduled refresh of the token inputs nothing else refreshes (transcript usage, statistics cache), per project."""
import json

from tools import token_inputs_refresh as R


def msg(mid, ts, n):
    return json.dumps({"timestamp": ts, "message": {"id": mid, "model": "m", "usage": {"input_tokens": n}}})


def setup(tmp_path, cache_for_alpha=True):
    tdir = tmp_path / "transcripts"
    for label, ts in (("-Users-me-src-alpha", "2026-11-28T09:00:00Z"), ("-Users-me-src-alpha--wt1", "2026-11-28T10:00:00Z"),
                      ("-Users-me-src-beta", "2026-11-27T09:00:00Z"), ("-Users-me-src-other", "2026-11-27T09:00:00Z")):
        (tdir / label).mkdir(parents=True)
        (tdir / label / "s1.jsonl").write_text(msg(label, ts, 3) + "\n")
    cache = tmp_path / "stats-cache.json"
    cache.write_text(json.dumps({"dailyActivity": [{"date": d, "messageCount": 1, "sessionCount": 1} for d in ("2026-11-20", "2026-11-28")],
                                 "dailyModelTokens": [{"date": d, "tokensByModel": {"m": 10}} for d in ("2026-11-20", "2026-11-28")]}))
    entries = [{"name": "alpha", "repo": "o/alpha", "git": str(tmp_path / "src" / "alpha"), **({"stats_cache": str(cache)} if cache_for_alpha else {})},
               {"name": "beta", "repo": "o/beta"}]
    (tmp_path / "projects.json").write_text(json.dumps({"projects": entries}))
    return ["--projects-file", str(tmp_path / "projects.json"), "--data-dir", str(tmp_path / "data"), "--transcripts-dir", str(tdir),
            "--stats-cache", str(tmp_path / "none.json")]


def recs(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_refresh_writes_each_projects_transcripts_and_the_cache_backfill(tmp_path):
    args = setup(tmp_path)
    assert R.main(args) == 0
    alpha = recs(tmp_path / "data" / "alpha" / "transcript-usage.jsonl")
    assert {r["source"] for r in alpha} == {"-Users-me-src-alpha", "-Users-me-src-alpha--wt1"}   # its worktree too, never another project's
    assert {r["source"] for r in recs(tmp_path / "data" / "beta" / "transcript-usage.jsonl")} == {"-Users-me-src-beta"}
    agg = recs(tmp_path / "data" / "alpha" / "stats-cache-usage.jsonl")
    assert [r["day"] for r in agg] == ["2026-11-20"]   # the day with transcript data is left out
    assert not (tmp_path / "data" / "beta" / "stats-cache-usage.jsonl").exists()   # no cache configured, no earlier file
    assert R.main(args) == 0 and len(recs(tmp_path / "data" / "alpha" / "transcript-usage.jsonl")) == 2   # repeatable, never doubled


def test_dry_run_writes_nothing(tmp_path):
    assert R.main(setup(tmp_path) + ["--dry-run"]) == 0
    assert not (tmp_path / "data").exists()


def test_an_existing_backfill_without_a_configured_cache_is_refreshed_from_the_default(tmp_path):
    args = setup(tmp_path, cache_for_alpha=False)
    (tmp_path / "data" / "beta").mkdir(parents=True)
    (tmp_path / "data" / "beta" / "stats-cache-usage.jsonl").write_text("")
    args[args.index("--stats-cache") + 1] = str(tmp_path / "stats-cache.json")
    assert R.main(args) == 0
    assert [r["day"] for r in recs(tmp_path / "data" / "beta" / "stats-cache-usage.jsonl")] == ["2026-11-20"]


def test_a_broken_cache_fails_and_leaves_the_file_untouched(tmp_path):
    args = setup(tmp_path)
    (tmp_path / "stats-cache.json").write_text("not json")
    assert R.main(args) == 1


def test_an_unusable_projects_file_exits_2(tmp_path):
    assert R.main(["--projects-file", str(tmp_path / "missing.json")]) == 2
