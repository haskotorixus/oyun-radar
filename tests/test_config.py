import tomllib
from pathlib import Path

import pytest

from radar import config
from radar.config import (
    DEFAULT_CONFIG_PATH,
    SOURCE_ROOT,
    home,
    home_path,
    load_config,
    require_env,
)


@pytest.fixture
def no_home_override(monkeypatch):
    monkeypatch.delenv("RADAR_HOME", raising=False)


def test_project_config_loads():
    loaded = load_config()
    assert loaded["paths"]["db"]
    assert "Just Chatting" in loaded["non_game_categories"]["names"]


def test_home_is_project_folder_in_source_checkout(no_home_override):
    assert home() == SOURCE_ROOT
    assert (SOURCE_ROOT / "pyproject.toml").exists()


def test_home_path_is_relative_to_home(no_home_override):
    assert home_path("data/radar.db") == SOURCE_ROOT / "data" / "radar.db"
    absolute = Path("C:/elsewhere/radar.db")
    assert home_path(absolute) == absolute


def test_radar_home_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    assert home() == tmp_path.resolve()
    assert home_path("logs") == tmp_path.resolve() / "logs"


def test_installed_home_is_in_local_app_data(monkeypatch, tmp_path, no_home_override):
    monkeypatch.setattr(config, "is_source_checkout", lambda: False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert home() == tmp_path / "OyunRadar"


def test_installed_home_without_local_app_data(monkeypatch, no_home_override):
    monkeypatch.setattr(config, "is_source_checkout", lambda: False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert home() == Path.home() / "AppData" / "Local" / "OyunRadar"


def test_packaged_default_config_matches_project_config():
    # The installed command ships src/radar/default_config.toml; it must stay a copy of
    # config.toml. After editing config.toml, copy it over that file.
    project = (SOURCE_ROOT / "config.toml").read_text(encoding="utf-8")
    packaged = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    assert packaged.replace("\r\n", "\n") == project.replace("\r\n", "\n")


def test_load_config_reads_home_config(monkeypatch, tmp_path):
    (tmp_path / "config.toml").write_text('[paths]\ndb = "elsewhere.db"\n', encoding="utf-8")
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    assert load_config() == {"paths": {"db": "elsewhere.db"}}


def test_load_config_falls_back_to_packaged_default(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))  # an empty home folder: no config.toml yet
    with DEFAULT_CONFIG_PATH.open("rb") as f:
        assert load_config() == tomllib.load(f)


def test_require_env_reads_home_env_file(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("RADAR_TEST_SECRET=from-home-env\n", encoding="utf-8")
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    # setenv first so monkeypatch removes the variable that load_dotenv adds after the test.
    monkeypatch.setenv("RADAR_TEST_SECRET", "")
    monkeypatch.delenv("RADAR_TEST_SECRET")
    assert require_env("RADAR_TEST_SECRET") == "from-home-env"


def test_require_env_names_missing_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))  # no .env here
    monkeypatch.delenv("RADAR_TEST_MISSING", raising=False)
    with pytest.raises(config.MissingSecretError, match="RADAR_TEST_MISSING"):
        require_env("RADAR_TEST_MISSING")
