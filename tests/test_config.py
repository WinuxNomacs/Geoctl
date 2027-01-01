from pathlib import Path

import pytest

from geoctl import config
from geoctl.output import GeoctlError


def test_settings_live_in_each_os_own_folder() -> None:
    home = Path("/home/u")
    assert config.default_path({}, "linux", home) == home / ".config/geoctl/config.toml"
    assert config.default_path({"XDG_CONFIG_HOME": "/x"}, "linux", home) == Path("/x/geoctl/config.toml")
    assert config.default_path({}, "darwin", home) == home / "Library/Application Support/geoctl/config.toml"
    assert config.default_path({"APPDATA": "C:/Users/u/AppData/Roaming"}, "win32", home) == Path(
        "C:/Users/u/AppData/Roaming/geoctl/config.toml"
    )


def test_geoctl_config_names_another_file() -> None:
    assert config.default_path({"GEOCTL_CONFIG": "/elsewhere/g.toml"}, "linux", Path("/h")) == Path("/elsewhere/g.toml")


def test_a_missing_file_means_no_installs(tmp_path: Path) -> None:
    assert config.load(tmp_path / "none.toml").installs == {}


def test_saved_settings_load_back_the_same(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "config.toml"
    cfg = config.Config(
        path=path,
        installs={
            "prod": config.Install(name="prod", webodm_dir="/site/apps/webodm", port=8001, gpu="gpu"),
            "win": config.Install(name="win", kind="windows-native", webodm_dir='C:\\webodm "quoted" é'),
        },
    )
    config.save(cfg)
    assert config.load(path).installs == cfg.installs
    assert not path.with_name("config.toml.tmp").exists()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[installs.a]\nwebodm_dir = 3\n", "should be a str"),
        ('[installs.a]\ncolour = "red"\n', "unknown keys colour"),
        ('[installs.a]\nname = "b"\n', "unknown keys name"),
        ('[installs.a]\ngpu = "maybe"\n', "gpu 'maybe'"),
        ('[installs.a]\nkind = "kubernetes"\n', "kind 'kubernetes'"),
        ("[installs.a]\nport = 70000\n", "out of range"),
        ('[installs."a b"]\n', "install name"),
        ("[installs.a\n", "config.toml"),
        ('[installs.a]\nbackup_dir = "backups"\n', "backup_dir 'backups' is not a full path"),
        ('[installs.a]\nmedia_dir = "../media"\n', "not a full path"),
    ],
)
def test_a_wrong_setting_is_named_in_the_error(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(GeoctlError) as info:
        config.load(path)
    assert message in info.value.message
    assert info.value.code == "bad_config"


def test_one_install_is_chosen_without_a_name_and_several_need_one(tmp_path: Path) -> None:
    one = config.Config(path=tmp_path, installs={"a": config.Install(name="a")})
    assert one.get(None).name == "a"
    two = config.Config(path=tmp_path, installs={"a": config.Install(name="a"), "b": config.Install(name="b")})
    with pytest.raises(GeoctlError) as info:
        two.get(None)
    assert info.value.code == "which_install"
    with pytest.raises(GeoctlError) as info:
        two.get("c")
    assert info.value.code == "no_install"
    with pytest.raises(GeoctlError) as info:
        config.Config(path=tmp_path).get(None)
    assert info.value.code == "no_install"


def test_the_file_shows_only_what_differs_from_the_defaults(tmp_path: Path) -> None:
    cfg = config.Config(path=tmp_path / "c.toml", installs={"a": config.Install(name="a", webodm_dir="/w", port=8001)})
    text = config.dumps(cfg)
    assert 'webodm_dir = "/w"' in text and "port = 8001" in text and 'kind = "docker"' in text
    assert "backup_keep" not in text and "gpu" not in text


def test_two_installs_may_not_share_a_backup_or_log_folder(tmp_path: Path) -> None:
    """Each would delete the other's old dumps, and overwrite its secret key and its last upgrade's record."""
    path = tmp_path / "config.toml"
    for key in ("backup_dir", "log_dir"):
        path.write_text(f'[installs.a]\n{key} = "/x/y"\n[installs.b]\n{key} = "/x/y/"\n', encoding="utf-8")
        with pytest.raises(GeoctlError, match=f"a and b share the {key}"):
            config.load(path)


def test_a_docker_install_s_data_may_be_in_a_volume_and_nothing_else_may(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[installs.a]\nmedia_dir = "appmedia"\n', encoding="utf-8")
    assert config.load(path).installs["a"].media_dir == "appmedia"
    path.write_text('[installs.a]\nkind = "macos-native"\nmedia_dir = "appmedia"\n', encoding="utf-8")
    with pytest.raises(GeoctlError, match="not a full path"):
        config.load(path)


def test_an_install_that_is_only_found_and_not_managed_is_told_how_it_becomes_one(tmp_path: Path) -> None:
    cfg = config.Config(path=tmp_path / "c.toml", installs={"prod": config.Install(name="prod")})
    with pytest.raises(GeoctlError, match="there: prod;.*managed after adopt"):
        cfg.get("/Applications/WebODM.app")
