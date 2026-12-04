#!/usr/bin/env python3
"""Prints the top of the Token Usage tab as the page's own code draws it, as text (acceptance by what the owner sees, F-1576).

Computes the report of one project exactly as /api/usage does (ckp.api.usage.get_usage over the data folder, read-only), runs the page's drawing
functions (`totalCard`, `usageTable` of web/index.html) in node on it and strips the tags: the stale line, the total card, the first rows of the
5-hour and day tables. Needs node. Writes nothing.

    python3 tools/usage_page_text.py --project NAME [--rows 4] [--data-dir D] [--projects-file F]
"""
import argparse
import html
import json
import logging
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
log = logging.getLogger("usage_page_text")
PAGE = ROOT / "web" / "index.html"
NEEDED = ("function esc(s)", "const USEF=", "const NOUSE=", "function recentRows", "const PTICKS", "function pctWidth", "function pctBar", "function pctScale",
          "function sourcesText", "function countCells", "function agoText", "function totalCard", "function usageTable", "function windowQuota", "function dayQuota")


def page_functions(text):
    """The page's source lines of the drawing functions the report needs (each starts a line and is one line or a brace-balanced block)."""
    lines, out, i = text.splitlines(), [], 0
    while i < len(lines):
        if lines[i].startswith(NEEDED):
            j, depth = i, 0
            while True:
                depth += lines[j].count("{") - lines[j].count("}")
                if depth <= 0:
                    break
                j += 1
            out += lines[i:j + 1]
            i = j
        i += 1
    return "\n".join(out)


def draw(rep, rows=4):
    """-> the text of the stale line, the total card and the first `rows` rows of the window and day tables, as the page draws them."""
    js = page_functions(PAGE.read_text(encoding="utf-8"))
    code = js + """
var USE=%s,R=%d;
const w=usageTable('Usage per 5-hour window',USE.windows.slice(0,R).map(r=>Object.assign({},r,{start:r.key,key:r.key+' ('+r.kind+')'})),NOUSE,windowQuota(USE.quota),'x');
const d=usageTable('Usage per day',USE.days.slice(0,R),NOUSE,dayQuota(USE.quota),'x');
process.stdout.write(((USE.stale||[]).length?'<tr>STALE DATA: '+USE.stale.map(esc).join('; ')+'</tr>':'')+totalCard(USE)+w+d);
""" % (json.dumps(rep), rows)
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr[-800:])
    t = re.sub(r"</(tr|div|h2|p)>", "\n", r.stdout)
    t = re.sub(r"</t[dh]>", " | ", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return "\n".join(x.strip() for x in t.splitlines() if x.strip())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", required=True)
    ap.add_argument("--rows", type=int, default=4)
    ap.add_argument("--data-dir", default="~/.local/share/project-cockpit")
    ap.add_argument("--projects-file", help="the registry (default: <data dir>/projects.json)")
    a = ap.parse_args(argv)
    from ckp.api import usage
    from ckp.store import registry
    home = pathlib.Path(a.data_dir).expanduser()
    recs = {r["name"]: r for r in registry.load(home)}
    if a.project not in recs:
        print(f"unknown project {a.project!r}; registered: {', '.join(recs)}", file=sys.stderr)
        return 2
    rep = usage.get_usage(dict(recs[a.project]), home, {k: dict(v) for k, v in recs.items()})
    log.info("report of %s drawn", a.project)
    print(draw(rep, a.rows))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    sys.exit(main())
