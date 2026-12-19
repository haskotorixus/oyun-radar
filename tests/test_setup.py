import httpx
import pytest

from radar import setup
from radar.config import DEFAULT_CONFIG_PATH, load_config

# Made-up keys: the tests check they are saved but never printed.
KEYS = {
    "TWITCH_CLIENT_ID": "test-twitch-id",
    "TWITCH_CLIENT_SECRET": "test-twitch-secret",
    "KICK_CLIENT_ID": "test-kick-id",
    "KICK_CLIENT_SECRET": "test-kick-secret",
    "LLM_MODEL": "test-model",
    "LLM_API_KEY": "test-llm-key",
}
SKIP_ALL = [""] * len(KEYS)


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    for name in setup.KEY_NAMES:  # the environment would win over .env
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def answers(*values):
    """A fake hidden prompt that gives these answers in order."""
    queue = list(values)
    return lambda prompt: queue.pop(0)


def run(ask_secret, check=lambda platform, keys, config: "ok", admin=False, **kwargs):
    return setup.run_setup(ask_secret=ask_secret, ask=lambda q: "", check=check,
                           admin=lambda: admin, **kwargs)


def test_setup_from_scratch(home, capsys):
    seen = {}

    def check(platform, keys, config):
        seen.update(keys)
        return "ok"

    assert run(answers(*KEYS.values()), check) == 0
    out = capsys.readouterr().out

    assert (home / "config.toml").read_bytes() == DEFAULT_CONFIG_PATH.read_bytes()
    assert (home / "logs").is_dir() and (home / "data" / "radar.db").is_file()
    env = (home / ".env").read_text(encoding="utf-8")
    assert env.startswith(setup.ENV_HEADER)
    for name, value in KEYS.items():
        assert f"{name}={value}\n" in env
        assert value not in out  # never printed
    assert seen == KEYS  # the check uses what was saved
    assert "6 key(s) saved" in out and "radar schedule on" in out


def test_setup_again_keeps_every_key_on_enter(home, capsys):
    run(answers(*KEYS.values()))
    before = (home / ".env").read_bytes()
    capsys.readouterr()

    assert run(answers(*SKIP_ALL)) == 0
    out = capsys.readouterr().out
    assert (home / ".env").read_bytes() == before
    assert ".env not changed" in out and "kept" in out
    assert "(set; Enter keeps it)" not in out  # prompts go to the fake, not the screen


def test_setup_changes_one_key_and_keeps_the_others(home):
    run(answers(*KEYS.values()))
    run(answers("", "new-twitch-secret", "", "", "", ""))
    env = (home / ".env").read_text(encoding="utf-8")
    assert "TWITCH_CLIENT_SECRET=new-twitch-secret\n" in env
    assert "TWITCH_CLIENT_ID=test-twitch-id\n" in env
    assert env.count("TWITCH_CLIENT_SECRET") == 1


def test_setup_asks_again_for_a_value_that_is_not_a_key(home, capsys):
    run(answers("has a space", '"quoted"', "good-id", "", "", "", "", ""))
    assert "TWITCH_CLIENT_ID=good-id\n" in (home / ".env").read_text(encoding="utf-8")
    assert "does not look like a key" in capsys.readouterr().out


def test_setup_keeps_an_existing_config(home):
    (home / "config.toml").write_text(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8") + "\n# mine\n",
                                      encoding="utf-8")
    run(answers(*SKIP_ALL))
    assert (home / "config.toml").read_text(encoding="utf-8").endswith("# mine\n")


def test_setup_exit_code_1_when_a_check_fails(home, capsys):
    def check(platform, keys, config):
        return "ok" if platform.name == "Twitch" else "rejected: Kick rejected the app credentials"

    assert run(answers(*KEYS.values()), check) == 1
    assert "Kick: rejected" in capsys.readouterr().out


def test_setup_offers_the_task_in_an_administrator_terminal(home):
    turned_on = []
    run(answers(*SKIP_ALL), admin=True, turn_on_schedule=turned_on.append)
    assert turned_on == [home.resolve()]


# --- check_platform, with fake HTTP answers ------------------------------------------------


def fake_http(monkeypatch, handler):
    monkeypatch.setattr(setup, "make_client",
                        lambda config: httpx.Client(transport=httpx.MockTransport(handler)))


def test_check_twitch_ok(monkeypatch):
    def handler(request):
        if request.url.host == "id.twitch.tv":
            return httpx.Response(200, json={"access_token": "t"})
        assert request.url.path == "/helix/games/top"
        return httpx.Response(200, json={"data": []})

    fake_http(monkeypatch, handler)
    twitch_platform = setup.PLATFORMS[0]
    assert setup.check_platform(twitch_platform, KEYS, load_config()) == "ok"


def test_check_kick_rejected_says_so_without_the_secret(monkeypatch):
    fake_http(monkeypatch, lambda request: httpx.Response(401, json={}))
    kick_platform = setup.PLATFORMS[1]
    result = setup.check_platform(kick_platform, KEYS, load_config())
    assert result.startswith("rejected: Kick rejected the app credentials (HTTP 401)")
    assert KEYS["KICK_CLIENT_SECRET"] not in result


def test_check_without_a_network(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no network", request=request)

    fake_http(monkeypatch, handler)
    result = setup.check_platform(setup.PLATFORMS[0], KEYS, load_config())
    assert result.startswith("could not be checked: ConnectError")


def test_the_language_model_is_optional(home, capsys):
    def check(platform, keys, config):  # Twitch and Kick pass; the real check for the rest
        return setup.check_platform(platform, keys, config) if platform.optional else "ok"

    assert run(answers(*list(KEYS.values())[:4], "", ""), check) == 0
    assert "Language model: not set (optional)" in capsys.readouterr().out


def test_check_language_model_ok_and_unknown_model(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/v1/models/test-model":
            return httpx.Response(200, json={"id": "test-model"})
        return httpx.Response(404, json={"error": {"message": "model: other-model not found"}})

    fake_http(monkeypatch, handler)
    llm_platform = setup.PLATFORMS[2]
    assert setup.check_platform(llm_platform, KEYS, load_config()) == "ok"
    assert seen[0].headers["x-api-key"] == KEYS["LLM_API_KEY"]
    result = setup.check_platform(llm_platform, dict(KEYS, LLM_MODEL="other-model"), load_config())
    assert result == "rejected: LLM_MODEL is not a model id this key can use (HTTP 404)"


def test_check_needs_both_keys():
    keys = dict(KEYS, KICK_CLIENT_SECRET="")
    assert setup.check_platform(setup.PLATFORMS[1], keys, load_config()).startswith("not checked")
