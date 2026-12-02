"""Token Usage "Per project, by month" counts all the history the Cockpit holds for a project (PC-79, redone on the current code): Worker
requests, interactive sessions, headless sessions of the old design shown apart and the statistics cache, a Sources column, folders no
project claims named under the table, and the days of a project's session reports as links. Synthetic projects and folders only."""
import datetime as dt
import json
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import cockpit as C
import logic as L
from ckp.api import usage as api_usage

PAGE = (pathlib.Path(__file__).parent.parent / "web" / "index.html").read_text()
CARD = PAGE[PAGE.index("function projectsCard(){"):PAGE.index("/* The order of the Token Usage cards")]
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
TODAY = dt.date(2026, 11, 25)


def tr(ts, source, n=1, kind=None):
    rec = dict(ts=ts, source=source, session="s-" + source, agent=None, message=ts + source + str(kind),
               input_tokens=n, output_tokens=n, cache_creation_input_tokens=n, cache_read_input_tokens=n)
    if kind:
        rec["kind"] = kind
    return json.dumps(rec)


def px(ts, n=1):
    return json.dumps(dict(ts=ts, worker="w", input_tokens=n, output_tokens=n, cache_creation_input_tokens=n, cache_read_input_tokens=n))


def agg(day, n):
    return json.dumps(dict(day=day, model="m", tokens=n, messages=1, sessions=1, source="stats-cache"))


def proj(name, usage=None, sources=None, reports=None, start=None):
    return dict(name=name, dir=name, sources=sources, start=start, usage=usage, plog=None, reports=reports)


def nov(rep, name):
    return next(r for p in rep["projects"] if p["name"] == name for r in p["rows"] if r["month"] == "2026-11")


def test_a_project_with_only_interactive_records_shows_their_sums():
    rep = L.monthly_by_project([proj("alpha"), proj("beta", usage=px("2026-11-02T10:00:00Z", 3))],
                               ["\n".join([tr("2026-11-03T10:00:00Z", "-src-alpha", 2), tr("2026-11-05T10:00:00Z", "-src-alpha", 1)])], [], TODAY)
    a = nov(rep, "alpha")
    assert a["state"] == "data" and a["total"] == 12 and a["interactive"] == 12 and a["unattended"] == 0
    assert a["sources"] == {"interactive": 12} and a["last_day"] == "2026-11-05"


def test_a_project_with_only_worker_requests_is_unchanged():
    rep = L.monthly_by_project([proj("beta", usage=px("2026-11-02T10:00:00Z", 3))], [None], [None], TODAY)
    b = nov(rep, "beta")
    assert (b["state"], b["total"], b["unattended"], b["interactive"], b["last_day"]) == ("data", 12, 12, 0, "2026-11-02")
    assert b["sources"] == {"proxy": 12} and rep["unattributed"] == []


def test_a_project_with_nothing_shows_no_data():
    rep = L.monthly_by_project([proj("alpha"), proj("beta", usage="")], [tr("2026-11-03T10:00:00Z", "-src-alpha")], [], TODAY)
    assert nov(rep, "beta")["state"] == "no_data" and nov(rep, "alpha")["state"] == "data"


def test_the_sources_name_each_kind_and_headless_apart():
    a = "\n".join([agg("2026-11-01", 40), agg("2026-11-03", 99)])
    rep = L.monthly_by_project([proj("alpha", usage=px("2026-11-02T10:00:00Z", 1))],
                               [tr("2026-11-03T10:00:00Z", "-src-alpha", 2), tr("2026-11-04T10:00:00Z", "-src-alpha", 5, kind="headless")], [a], TODAY)
    r = nov(rep, "alpha")
    assert list(r["sources"]) == list(L.MONTHLY_SOURCES)            # the page's order: proxy, interactive, headless, aggregate
    assert r["sources"] == {"proxy": 4, "interactive": 8, "headless": 20, "aggregate": 40}   # the aggregate of a day with transcripts is ignored
    assert r["total"] == sum(r["sources"].values()) and r["last_day"] == "2026-11-04"


def test_an_unattributed_folder_is_not_counted_and_is_named():
    rep = L.monthly_by_project([proj("alpha", sources=["mine"])], [tr("2026-11-03T10:00:00Z", "mine", 1), tr("2026-11-03T11:00:00Z", "stray", 7)],
                               [], TODAY)
    assert nov(rep, "alpha")["total"] == 4 and rep["unattributed"] == ["stray"]
    assert nov(rep, "unassigned")["total"] == 28
    assert "Not attributed to any project" in CARD and "M.unattributed" in CARD


def test_a_folder_listed_by_two_projects_counts_for_both_with_a_note():
    rep = L.monthly_by_project([proj("alpha", sources=["both"]), proj("beta", sources=["both"])], [tr("2026-11-03T10:00:00Z", "both", 1)], [], TODAY)
    for n in ("alpha", "beta"):
        assert nov(rep, n)["total"] == 4 and nov(rep, n)["shared"] == ["both"]
    assert L.source_projects("both", [proj("alpha", sources=["both"]), proj("beta", sources=["both"])]) == ["alpha", "beta"]
    assert L.source_project("nobody", [proj("alpha")]) == L.UNASSIGNED and L.source_projects("nobody", [proj("alpha")]) == []
    assert "shared folder" in CARD


def test_session_reports_give_day_links_without_numbers(tmp_path):
    folder = tmp_path / "clone" / "docs" / "reports"
    folder.mkdir(parents=True)
    (folder / "session-report-2026.11.05.md").write_text("Tokens: 999999 spent today.\n")
    (folder / "session-report-2026.13.40.md").write_text("bad day\n")
    (folder / "notes.md").write_text("no day\n")
    links = api_usage._reports(dict(repo="o/r", git=str(tmp_path / "clone"), session_reports="docs/reports"))
    assert links == {"2026-11-05": "https://github.com/o/r/blob/HEAD/docs/reports/session-report-2026.11.05.md"}
    assert api_usage._reports(dict(repo="o/r", git=str(tmp_path / "none"), session_reports="docs/reports")) == {}
    assert api_usage._reports(dict(repo="o/r", git=str(tmp_path / "clone"))) == {}
    rep = L.monthly_by_project([proj("alpha", reports=links)], [tr("2026-11-05T10:00:00Z", "alpha", 1)], [], TODAY)
    r = nov(rep, "alpha")
    assert r["last_day_report"] == links["2026-11-05"] and r["total"] == 4   # the report adds a link, never a number
    assert "999999" not in json.dumps(rep)


def test_the_session_reports_setting_is_validated():
    ps, _ = C.projects_from_file({"projects": [{"name": "a", "repo": "o/a", "session_reports": "docs/session_reports/"}]})
    assert ps[0]["session_reports"] == "docs/session_reports"
    for bad in ("/abs", "../up", "", 5, ["x"]):
        with pytest.raises(ValueError):
            C.projects_from_file({"projects": [{"name": "a", "repo": "o/a", "session_reports": bad}]})


def test_the_heatmap_names_the_report_of_the_day_and_links_it():
    assert "session report: " in PAGE and "d=>RP[d]||null" in PAGE and "const RP=USE.reports||{}" in PAGE
    assert "data-href" in PAGE and "closest('.heat [data-href]')" in PAGE


def test_the_collector_reads_a_shared_folder_for_both_projects():
    sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "tools"))
    import token_inputs_refresh as T
    ps = [dict(name="alpha", transcript_sources=["both"]), dict(name="beta", transcript_sources=["both"]), dict(name="gamma")]
    steps = {s["name"]: [lb for lb, _ in s["sources"]] for s in T.plan(ps, "/nonexistent", ["both", "stray", "x-gamma"], "/t", None)}
    assert steps == {"alpha": ["both"], "beta": ["both"], "gamma": ["x-gamma"]}


@node
def test_the_card_shows_the_sources_the_note_and_the_report_link():
    rep = L.monthly_by_project([proj("alpha", reports={"2026-11-05": "https://github.com/o/r/blob/HEAD/d/r-2026.11.05.md"}), proj("beta")],
                               [tr("2026-11-05T10:00:00Z", "alpha", 1), tr("2026-11-05T11:00:00Z", "stray", 1)], [], TODAY)
    code = "\n".join([re.search(r"^function esc\(s\).*$", PAGE, re.M).group(0), re.search(r"^const USEF=.*$", PAGE, re.M).group(0), CARD,
                      "var USE=%s;process.stdout.write(projectsCard())" % json.dumps(dict(monthly=rep))])
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "<th>Sources</th>" in out and "interactive sessions 4" in out
    assert '<a href="https://github.com/o/r/blob/HEAD/d/r-2026.11.05.md"' in out
    assert "Not attributed to any project" in out and "stray" in out and "no data" in out
