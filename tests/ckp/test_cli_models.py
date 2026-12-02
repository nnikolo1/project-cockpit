"""PC-205: `ckp models list` and `ckp models set NAME [--retired 0|1] --by owner|interactive --ref F-n [--apply]`, the model lookup of the
workflow database (a temporary database; no network)."""
import json

import pytest

from ckp import cli
from ckp.core import workflow as W
from ckp.store import layout, taskdb

OPUS = "claude-opus-5-5"


def ckp(argv, capsys):
    a = cli.build_parser().parse_args(argv)
    code = a.func(a)
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def db():
    layout.workflow_db().parent.mkdir(parents=True, exist_ok=True)
    conn = taskdb.open_db(layout.workflow_db())
    yield conn
    conn.close()


def test_set_is_a_dry_run_then_registers_and_retires(db, capsys):
    code, out = ckp(["models", "set", OPUS, "--by", "owner"], capsys)
    assert code == 0 and out["data"]["applied"] is False and out["data"]["before"] is None and W.models(db)["data"] == []
    code, out = ckp(["models", "set", OPUS, "--by", "owner", "--apply"], capsys)
    assert code == 0 and W.models(db)["data"] == [{"name": OPUS, "retired": 0}]
    code, out = ckp(["models", "set", OPUS, "--retired", "1", "--by", "interactive", "--ref", "F-1600", "--apply"], capsys)
    assert code == 0 and out["data"]["before"] == {"name": OPUS, "retired": 0} and out["data"]["after"] == {"name": OPUS, "retired": 1}
    code, out = ckp(["models", "list"], capsys)
    assert code == 0 and out["data"]["models"] == [{"name": OPUS, "retired": 1}]


def test_interactive_without_ref_is_refused(db, capsys):
    code, out = ckp(["models", "set", OPUS, "--by", "interactive", "--apply"], capsys)
    assert code == 1 and "--ref" in out["error"] and W.models(db)["data"] == []


def test_a_bad_name_is_refused(db, capsys):
    code, out = ckp(["models", "set", "two words", "--by", "owner", "--apply"], capsys)
    assert code == 1 and "not a model name" in out["error"] and W.models(db)["data"] == []


def test_usage_errors():
    for argv in (["models", "set", OPUS], ["models", "set", OPUS, "--by", "worker"], ["models", "set", OPUS, "--by", "owner", "--retired", "2"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(argv)


def test_without_a_database_one_clear_error(tmp_path, capsys):
    code, out = ckp(["models", "list", "--db", str(tmp_path / "none.db")], capsys)
    assert code == 1 and "no database at" in out["error"] and not (tmp_path / "none.db").exists()
    code, out = ckp(["models", "set", OPUS, "--by", "owner", "--apply", "--db", str(tmp_path / "none.db")], capsys)
    assert code == 1 and "no database at" in out["error"]
