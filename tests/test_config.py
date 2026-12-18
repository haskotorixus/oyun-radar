from radar.config import PROJECT_ROOT, load_config, project_path


def test_project_config_loads():
    config = load_config()
    assert config["paths"]["db"]
    assert "Just Chatting" in config["non_game_categories"]["names"]


def test_project_path_is_relative_to_project_root():
    assert project_path("data/radar.db") == PROJECT_ROOT / "data" / "radar.db"
    assert (PROJECT_ROOT / "pyproject.toml").exists()
