"""`ckp open` (PC-161): the opener gets the first-visit address with the token; the output, the log and every error never hold it."""
import json
import logging
import pathlib
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from ckp import cli  # noqa: E402
from ckp.adapters import browser  # noqa: E402
from ckp.store import env as store_env  # noqa: E402

TOKEN = "s3cr3t-TOKEN-value_xyz"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CP_HOME", str(tmp_path))
    data = tmp_path / "data"
    data.mkdir()
    (data / "token").write_text(TOKEN + "\n")
    store_env.save("alpha", {"production": {"port": 8800, "data_dir": str(data), "label": "x.viewer"}})
    return tmp_path


def call(argv, capsys, caplog, opener):
    caplog.set_level(logging.DEBUG)
    code = cli.cmd_open(cli.build_parser().parse_args(argv), opener=opener)
    printed = capsys.readouterr()
    text = printed.out + printed.err + caplog.text
    assert TOKEN not in text
    return code, json.loads(printed.out)


def test_opener_receives_the_first_visit_address(home, capsys, caplog):
    seen = []
    code, out = call(["open", "--project", "alpha"], capsys, caplog, seen.append)
    assert code == 0 and seen == [f"http://127.0.0.1:8800/?t={TOKEN}"]
    assert out["data"]["address"] == "http://127.0.0.1:8800/"


def test_record_token_file_and_host(home, capsys, caplog):
    other = home / "elsewhere"
    other.write_text(TOKEN)
    store_env.save("alpha", {"test": {"port": 8801, "data_dir": str(home / "nothing"), "label": "y", "token_file": str(other)}})
    seen = []
    code, _ = call(["open", "--project", "alpha", "--env", "test", "--host", "localhost"], capsys, caplog, seen.append)
    assert code == 0 and seen == [f"http://localhost:8801/?t={TOKEN}"]


def test_env_set_records_the_token_file(home, capsys):
    a = cli.build_parser().parse_args(["env", "set", "--project", "beta", "--env", "production", "--port", "8802", "--label", "z",
                                       "--data-dir", "/d", "--token-file", "/t"])
    assert cli.cmd_env_set(a) == 0 and store_env.load("beta")["production"]["token_file"] == "/t"
    capsys.readouterr()


@pytest.mark.parametrize("argv, word", [(["--project", "nobody"], "no environment"), (["--project", "alpha", "--env", "staging"], "no environment"),
                                        (["--project", "../x"], "unusable")])
def test_unknown_environment_is_refused(home, capsys, caplog, argv, word):
    seen = []
    code, out = call(["open", *argv], capsys, caplog, seen.append)
    assert code == 1 and word in out["error"] and not seen


def test_missing_or_empty_token_file_is_refused(home, capsys, caplog):
    seen = []
    (home / "data" / "token").write_text("  \n")
    code, out = call(["open", "--project", "alpha"], capsys, caplog, seen.append)
    assert code == 1 and "empty" in out["error"] and not seen
    (home / "data" / "token").unlink()
    code, out = call(["open", "--project", "alpha"], capsys, caplog, seen.append)
    assert code == 1 and "not readable" in out["error"] and not seen


def test_failing_opener_error_has_no_token(home, capsys, caplog):
    def run(args):
        raise subprocess.CalledProcessError(1, args, stderr=f"cannot open {args[-1]}")
    code, out = call(["open", "--project", "alpha"], capsys, caplog, lambda url: browser.open_url(url, run=run, platform="darwin"))
    assert code == 1 and "`open` failed" in out["error"] and "http://127.0.0.1:8800/" in out["error"]


def test_adapter_commands():
    seen = []
    browser.open_url("http://h/?t=x", run=seen.append, platform="darwin")
    assert seen == [["open", "http://h/?t=x"]]
    with pytest.raises(browser.OpenerError) as e:
        browser.open_url("http://h/?t=x", run=seen.append, platform="linux")
    assert "not implemented" in str(e.value) and "t=x" not in str(e.value) and len(seen) == 1
    with pytest.raises(browser.OpenerError) as e:
        browser.open_url("http://h/?t=x", run=lambda a: (_ for _ in ()).throw(OSError(f"no {a}")), platform="darwin")
    assert "t=x" not in str(e.value) and e.value.__suppress_context__
