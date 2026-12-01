import datetime as dt
import json
import sys

sys.path.insert(0, "tools")
import prune_stale as P  # noqa: E402

DAY = dt.date(2026, 12, 1)


def make(tmp_path):
    root = tmp_path / "data"
    (root / "old" / "sub").mkdir(parents=True)
    (root / "old" / "sub" / "a.txt").write_text("aaaa")
    (root / "old" / "b.json").write_text("bb")
    (root / "keep.json").write_text("k")
    return root


def run(root, paths, apply=False):
    args = ["--root", str(root)] + [x for p in paths for x in ("--path", str(p))] + (["--apply"] if apply else [])
    return P.main(args, now=DAY)


def test_dry_run_changes_nothing_and_reports(tmp_path, capsys):
    root = make(tmp_path)
    assert run(root, [root / "old", root / "keep.json"]) == 0
    out = capsys.readouterr().out
    assert "would move" in out and "2 to move" in out and "a dry run" in out
    assert (root / "old" / "b.json").exists() and not (root / ".trash").exists()


def test_apply_moves_into_a_dated_trash_and_records_before_and_after(tmp_path):
    root = make(tmp_path)
    assert run(root, [root / "old", root / "keep.json"], apply=True) == 0
    assert not (root / "old").exists() and not (root / "keep.json").exists()
    trash = root / ".trash" / "2026-12-01"
    assert (trash / "old" / "sub" / "a.txt").read_text() == "aaaa" and (trash / "keep.json").read_text() == "k"
    rec = json.loads((trash / "moved.json").read_text())
    assert {r["from"] for r in rec} == {str((root / "old").resolve()), str((root / "keep.json").resolve())}
    assert [r["bytes"] for r in rec if r["from"].endswith("old")] == [6]


def test_a_path_outside_the_roots_or_missing_or_a_root_is_refused_and_nothing_moves(tmp_path, capsys):
    root = make(tmp_path)
    other = tmp_path / "elsewhere.txt"
    other.write_text("x")
    for bad in (other, root / "nope", root):
        assert run(root, [root / "keep.json", bad], apply=True) == 1
        assert (root / "keep.json").exists() and not (root / ".trash").exists()
    assert "not inside any root" in capsys.readouterr().out


def test_a_path_already_in_the_trash_is_refused(tmp_path):
    root = make(tmp_path)
    run(root, [root / "keep.json"], apply=True)
    assert run(root, [root / ".trash" / "2026-12-01" / "keep.json"], apply=True) == 1


def test_a_symlink_is_moved_not_followed(tmp_path):
    root = make(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("p")
    (root / "link").symlink_to(outside)
    assert run(root, [root / "link"], apply=True) == 0
    assert (outside / "precious").read_text() == "p" and not (root / "link").exists()
