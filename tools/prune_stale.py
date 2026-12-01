#!/usr/bin/env python3
"""Move stale files and folders out of the way, reversibly: a dry run unless --apply.

    python3 tools/prune_stale.py --root DIR [--root DIR ...] --path P [--path P ...] [--apply]

Every --path must exist and lie inside one of the --root folders (nothing else is ever touched, no globs). With --apply each one is moved to
ROOT/.trash/YYYY-MM-DD/<its path relative to ROOT> (nothing is deleted) and the before and after of every move is written to
ROOT/.trash/YYYY-MM-DD/moved.json, so that a move can be undone by hand. The dry run prints what would move, with sizes.
Exit status: 0 done or planned, 1 a path was refused, 2 usage."""
import argparse
import datetime as dt
import json
import logging
import pathlib
import shutil
import sys

log = logging.getLogger("prune_stale")


def size(p):
    if p.is_dir() and not p.is_symlink():
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())
    return p.lstat().st_size


def plan(roots, paths):
    """-> ([(path, root, size)], [refusal sentences]): a path is refused when it is missing, is a root itself, is inside a .trash folder or
    lies in no root."""
    roots = [pathlib.Path(r).expanduser().resolve() for r in roots]
    moves, refused = [], []
    for raw in paths:
        p = pathlib.Path(raw).expanduser()
        if not (p.exists() or p.is_symlink()):
            refused.append(f"{raw}: does not exist")
            continue
        rp = p.parent.resolve() / p.name   # resolve the folder, not a final link: a link is moved, never followed
        root = next((r for r in roots if r in rp.parents), None)
        if root is None:
            refused.append(f"{raw}: not inside any root")
        elif ".trash" in rp.relative_to(root).parts:
            refused.append(f"{raw}: already in a trash folder")
        else:
            moves.append((rp, root, size(p)))
    return moves, refused


def apply(moves, today):
    """Move each to ROOT/.trash/<today>/<relative path> and write the record; -> the record."""
    record = []
    for p, root, nbytes in moves:
        dest = root / ".trash" / today / p.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_name(dest.name + f".{len(record) + 1}")
        shutil.move(str(p), str(dest))
        log.info("moved %s to %s (%d bytes)", p, dest, nbytes)
        record.append({"from": str(p), "to": str(dest), "bytes": nbytes})
    for root in {r for _, r, _ in moves}:
        mine = [x for x, (_, r, _) in zip(record, moves) if r == root]
        (root / ".trash" / today / "moved.json").write_text(json.dumps(mine, indent=1))
    return record


def main(argv=None, now=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", action="append", required=True)
    ap.add_argument("--path", action="append", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    moves, refused = plan(a.root, a.path)
    for p, _, nbytes in moves:
        print(f"{'move' if a.apply else 'would move'}  {nbytes:>12,} bytes  {p}")
    for r in refused:
        print(f"REFUSED  {r}")
    print(f"{len(moves)} to move ({sum(n for _, _, n in moves):,} bytes), {len(refused)} refused" + ("" if a.apply else "; a dry run: pass --apply"))
    if refused:
        return 1
    if a.apply and moves:
        apply(moves, (now or dt.date.today()).isoformat())
    return 0


if __name__ == "__main__":
    sys.exit(main())
