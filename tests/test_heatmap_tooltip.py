"""Heatmap hover text (owner, 2026-11-28: "when I hover nothing is shown"): every day cell of a heatmap (Tokens per day, Activity) carries
its text in data-tip, and the page's own tooltip shows it at once on mouse hover and keyboard focus, instead of the browser's delayed title
tip, which a redraw resets and keyboard focus never shows."""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).parent.parent
PAGE = (ROOT / "web" / "index.html").read_text()
HEAT = PAGE[PAGE.index("function shade("):PAGE.index("function vTimeline(){")]
TIP = PAGE[PAGE.index("function heatTip(el){"):PAGE.index("const tipCell=")]
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
CELL = re.compile(r'<i class="c ([^"]+)" role="img" tabindex="(-?\d)" data-tip="([^"]*)" aria-label="([^"]*)">')   # an opening tag: grid() and the cell scans below return opening tags only


def run_node(code):
    esc = re.search(r"^function esc\(s\).*$", PAGE, re.M).group(0)
    r = subprocess.run(["node", "-e", esc + code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


def grid(html):
    """The day cells of each heatmap's grid (the legend's swatches carry no text)."""
    return [re.findall(r"<i[^>]*>", g) for g in re.findall(r'<div class="g">(.*?)</div>', html, re.S)]   # re.S: a cell's data-tip holds newlines (one line per source)


def test_cells_carry_the_text_for_the_page_tooltip_not_a_title():
    assert "title=" not in HEAT and "data-tip=" in HEAT and "aria-label=" in HEAT
    for ev in ("mouseover", "focusin", "focusout", "keydown"):
        assert "document.addEventListener('%s'" % ev in PAGE
    assert "heatTip(document.querySelector('.heat [data-tip]:hover'))" in PAGE  # a redraw keeps the tip on the cell under the pointer
    assert ".hmtip{position:fixed" in PAGE and "white-space:pre-line" in PAGE  # one line per source
    assert "heatmap(hv,(d,n)=>" in PAGE and "heatmap(dv,(d,n)=>" in PAGE  # Activity and Tokens per day both use heatmap()


@node
def test_every_day_cell_carries_its_text_and_today_is_the_one_tab_stop():
    out = run_node(HEAT + "var TODAY='2026-11-26';process.stdout.write(heatmap({'2026-11-20':3},(d,n)=>(n==null?'none ':n+' on ')+d,'',true)"
                   "+heatmap({'2026-11-20':3},(d,n)=>n+' events on '+d))")
    for cells in grid(out):
        days = [c for c in cells if c != "<i>"]  # "<i>" is a day after today
        assert len(days) == 7 * 51 + 4  # 2026-11-26 is a Thursday: 51 full weeks and four days
        parsed = [CELL.fullmatch(c) for c in days]
        assert all(parsed), [c for c, p in zip(days, parsed) if not p][:3]
        assert all(p.group(3) and p.group(3) == p.group(4) for p in parsed)
        assert [p.group(2) for p in parsed].count("0") == 1 and parsed[-1].group(2) == "0" and parsed[-1].group(3).endswith("2026-11-26")
    assert "3 events on 2026-11-20" in out and "none 2026-11-19" in out and "0 events on 2026-11-19" in out


@node
def test_tokens_per_day_text_names_the_day_total_sources_and_quota_reading():
    fn = PAGE[PAGE.index("const USEF="):PAGE.index("function vRules(){")]
    use = dict(heatmap={"2026-11-20": dict(total=1234, sources=dict(proxy=1000, transcripts=234)),
                        "2026-11-21": dict(total=50, sources={"statistics cache": 50})},
               quota=dict(days=[dict(key="2026-11-20", five_hour=42)]), sessions=None)
    stubs = "".join("%s=()=>'';" % f for f in ("latestCard", "estimateCard", "sessionCards", "quotaCard", "projectsCard", "fitCard",
                                               "usageTable", "windowQuota", "dayQuota"))
    out = run_node(HEAT + fn + stubs + "var TODAY='2026-11-26',USE=%s;process.stdout.write(vUsage())" % json.dumps(use))
    tips = {t.split(" on ")[1].split(":")[0].split("\n")[0]: t for _, _, t, _ in CELL.findall(out)}
    assert tips["2026-11-20"] == "1,234 tokens on 2026-11-20\nproxy: 1,000\ntranscripts: 234\nhighest 5-hour reading 42 %"
    assert tips["2026-11-21"] == "50 tokens on 2026-11-21\nstatistics cache (daily aggregate, no split): 50"
    assert tips["2026-11-22"] == "no data on 2026-11-22: no source covers this day"
    assert sum(len(c) for c in grid(out)) - sum(c.count("<i>") for c in grid(out)) == len(CELL.findall(out))


@node
def test_the_tooltip_shows_the_cell_text_at_once_and_hides():
    dom = """var innerWidth=800,made=null,document={getElementById:()=>made,body:{appendChild:t=>{made=t;}},
      createElement:()=>({style:{},offsetWidth:100,offsetHeight:40,setAttribute(){}})};
    var cell={dataset:{tip:'5 tokens on 2026-11-20\\nproxy: 5'},getBoundingClientRect:()=>({left:10,top:100,bottom:111,width:11})};"""
    out = run_node(dom + TIP + "heatTip(cell);var a=JSON.stringify([made.textContent,made.hidden,made.style.left,made.style.top]);"
                   "heatTip(null);process.stdout.write(JSON.stringify([JSON.parse(a),made.hidden]))")
    assert json.loads(out) == [["5 tokens on 2026-11-20\nproxy: 5", False, "4px", "54px"], True]
