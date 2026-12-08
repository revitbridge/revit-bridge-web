"""Startup validation: a deployment that cannot work refuses to start."""
from __future__ import annotations

import pytest

from backend.config import ConfigError, WebSettings

# MAX_DEVICES is read on a cloud host only, and a cloud host needs ADMIN_PASSWORD.
CLOUD = {"DEPLOY_MODE": "cloud", "ADMIN_PASSWORD": "hunter2"}


def test_startup_names_all_ignored_chat_settings_once(env, make_client, caplog):
    names = ("HARNESS_FILE", "AUTO_RUN", "AUTO_RUN_MAX_STEPS", "AUTO_RUN_EXCLUDE",
             "LLM_SINGLE_MODEL", "ROLES_ANALYST", "ROLES_PLANNER_TOOLS")
    for name in names:
        env.setenv(name, "" if name == "AUTO_RUN" else "ignored-fixture-value")
    with make_client() as client:
        for _ in range(2):
            assert client.get("/health").is_success
    warning, = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "ignored" in r.getMessage()]
    assert set(warning.split(": ")[-1].split(", ")) == set(names)
    assert "ignored-fixture-value" not in caplog.text


def test_retired_slot_variables_refuse_to_start():
    """A stale .env must fail loudly: an ignored REQUIRE_SLOT_TOKEN=1 would be a
    silently lost security expectation, an ignored MAX_SLOTS a silently wrong limit."""
    with pytest.raises(ConfigError) as exc:
        WebSettings.from_env({"MAX_SLOTS": "5"})
    assert "MAX_SLOTS" in str(exc.value) and "MAX_DEVICES" in str(exc.value)

    for name in ("MCP_BRIDGE_REQUIRE_SLOT_TOKEN", "MCP_BRIDGE_SLOT_TOKEN_1",
                 "MCP_BRIDGE_SLOT_TOKEN_FILE_1"):
        with pytest.raises(ConfigError) as exc:
            WebSettings.from_env({name: "1"})
        assert name in str(exc.value) and "devices/pair" in str(exc.value)

    assert WebSettings.from_env({**CLOUD, "MAX_DEVICES": "3"}).max_devices == 3
    assert WebSettings.from_env(CLOUD).max_devices == 20


@pytest.mark.parametrize("env, needle", [
    ({**CLOUD, "MAX_DEVICES": "many"}, "MAX_DEVICES must be an integer"),
    ({"PORT": "http"}, "PORT must be an integer"),
    ({"CHAT_RATE_LIMIT": "lots"}, "CHAT_RATE_LIMIT must be an integer"),
])
def test_bad_environment_raises_config_error(env, needle):
    with pytest.raises(ConfigError) as exc:
        WebSettings.from_env(env)
    assert needle in str(exc.value)


def test_app_exits_with_the_reason_instead_of_serving_500s(env, capsys):
    env.setenv("MCP_BRIDGE_REQUIRE_SLOT_TOKEN", "1")  # a 0.1 .env the operator forgot to clean
    from backend.main import build_app_or_exit
    with pytest.raises(SystemExit) as exc:
        build_app_or_exit()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "cannot start: MCP_BRIDGE_REQUIRE_SLOT_TOKEN is gone" in err and "devices/pair" in err
