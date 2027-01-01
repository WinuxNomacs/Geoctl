import argparse
import io
import json
from pathlib import Path

from geoctl import config
from geoctl.cli import main
from geoctl.output import EXIT_OK, EXIT_USAGE


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_installs_lists_each_install_as_text_and_as_json(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config.save(config.Config(path=path, installs={"prod": config.Install(name="prod", webodm_dir="/w")}))
    code, out, _ = run("--config", str(path), "installs")
    assert code == EXIT_OK and "prod: docker, /w, port 8000" in out
    code, out, _ = run("installs", "--json", "--config", str(path))
    doc = json.loads(out)
    assert code == EXIT_OK and doc["ok"] and doc["command"] == "installs"
    assert doc["data"]["installs"]["prod"]["webodm_dir"] == "/w"


def test_no_installs_says_how_to_add_one(tmp_path: Path) -> None:
    code, out, _ = run("installs", "--config", str(tmp_path / "none.toml"))
    assert code == EXIT_OK and "geoctl discover" in out


def test_a_broken_settings_file_is_an_error_in_json_too(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[installs.a]\nport = 0\n", encoding="utf-8")
    code, out, err = run("installs", "--json", "--config", str(path))
    doc = json.loads(out)
    assert code == 1 and not doc["ok"] and doc["error"]["code"] == "bad_config" and err == ""
    code, out, err = run("installs", "--config", str(path))
    assert code == 1 and out == "" and "port 0 is out of range" in err


def test_a_usage_error_answers_json_when_asked() -> None:
    code, out, _ = run("--json", "no-such-command")
    doc = json.loads(out)
    assert code == EXIT_USAGE and doc["error"]["code"] == "usage"


def test_config_path_prints_the_file_in_use(tmp_path: Path) -> None:
    code, out, _ = run("config", "path", "--config", str(tmp_path / "c.toml"))
    assert code == EXIT_OK and out.strip() == str(tmp_path / "c.toml")


def test_json_names_a_two_word_command(tmp_path: Path) -> None:
    code, out, _ = run("--json", "config", "path", "--config", str(tmp_path / "c.toml"))
    doc = json.loads(out)
    assert code == EXIT_OK and doc["command"] == "config path" and doc["data"]["exists"] is False


def test_splatnode_keeps_geoctl_s_own_options_and_passes_the_rest_on() -> None:
    from geoctl.cli import _own_options, build_parser

    args = build_parser().parse_args(
        [
            "splatnode",
            "install",
            "--trainer",
            "lichtfeld",
            "--config",
            "c.toml",
            "--install=prod",
            "--json",
            "--name",
            "second",
        ]
    )
    _own_options(args)
    assert (args.config, args.install, args.json) == ("c.toml", "prod", True)
    assert args.splat_args == ["--trainer", "lichtfeld", "--name", "second"]


def test_check_upgrade_and_rollback_of_a_native_install_go_to_the_native_backend(tmp_path: Path) -> None:
    from tests.fakes import FakeRunner

    path = tmp_path / "config.toml"
    native = config.Install(name="win", kind="windows-native", webodm_dir=str(tmp_path / "WebODM"))
    config.save(config.Config(path=path, installs={"win": native}))
    r = FakeRunner()
    for command in ("check", "upgrade", "rollback"):
        out, err = io.StringIO(), io.StringIO()
        code = main(["--config", str(path), command], runner=r, out=out, err=err)
        assert code == 3 and "Geoctl run on Windows" in err.getvalue(), command
    assert r.calls == []


def test_progress_that_cannot_be_written_does_not_end_the_command() -> None:
    from geoctl.cli import context
    from tests.fakes import FakeRunner

    class Full(io.StringIO):
        def write(self, _: str) -> int:
            raise OSError(28, "No space left on device")

    closed = io.StringIO()
    closed.close()
    for to in (Full(), closed):
        context(argparse.Namespace(), FakeRunner(), to, as_json=False).progress("restarting on the new version")
