import pytest
import yaml

from backend.config import ConfigError
from backend.models_file import parse_models

GOOD = "models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K%s}\nroles: {planner: main}\n"


@pytest.mark.parametrize("fields, problem", [
    (", api: completions", "models.main.api: must be one of chat, responses"),
    (", api: Responses", "models.main.api: must be one of chat, responses"),
    (", max_tokens_param: max_output_tokens", "models.main.max_tokens_param: must be one of max_tokens, "
                                              "max_completion_tokens"),
    (", api: responses, max_tokens_param: max_completion_tokens", "max_tokens_param: chat api only"),
    (", reasoning_effort: minimal", "models.main.reasoning_effort: must be one of low, medium, high, xhigh"),
    (", reasoning_effort: none", "models.main.reasoning_effort: must be one of"),
    (", reasoning_effort: fixture-made-up-0123456789abcdef", "models.main.reasoning_effort: must be one of"),
    (", timeout_s: 9", "models.main.timeout_s: must be a whole number of seconds from 10 to 900"),
    (", timeout_s: 901", "models.main.timeout_s: must be a whole number"),
    (", timeout_s: '60'", "models.main.timeout_s: must be a whole number"),
    (", timeout_s: 60.5", "models.main.timeout_s: must be a whole number"),
    (", timeout_s: true", "models.main.timeout_s: must be a whole number"),
    (", vision: 'false'", "models.main.vision: must be a boolean"),
    (", top_p: 0.5", "models.main: 'top_p' is not a field of an entry (base_url, model, api_key_env, max_tokens, "
                     "temperature, api, max_tokens_param, reasoning_effort, timeout_s, vision)"),
])
def test_bad_provider_options_refuse_the_start(tmp_path, fields, problem):
    with pytest.raises(ConfigError) as exc:
        parse_models(yaml.safe_load(GOOD % fields), tmp_path / "models.yml")
    assert problem in str(exc.value)
    assert "fixture-made-up" not in str(exc.value)


def test_good_provider_options_are_read(tmp_path):
    models = parse_models(yaml.safe_load(GOOD % (", api: responses, reasoning_effort: xhigh, timeout_s: 900")),
                          tmp_path / "models.yml")
    entry = models.entries["main"]
    assert (entry.api, entry.max_tokens_param, entry.reasoning_effort, entry.timeout_s) == (
        "responses", None, "xhigh", 900)
    models = parse_models(yaml.safe_load(GOOD % (", api: chat, max_tokens_param: max_tokens, timeout_s: 10")),
                          tmp_path / "models.yml")
    entry = models.entries["main"]
    assert (entry.api, entry.max_tokens_param, entry.timeout_s) == ("chat", "max_tokens", 10)


@pytest.mark.parametrize("value", ["255", "65537", "abc", "-1", "1e4", "4096.0", "fixture-made-up-0123456789", chr(0xB2)])
def test_a_bad_llm_max_tokens_refuses_the_start_without_echoing_it(env, value):
    from backend.config import WebSettings
    with pytest.raises(ConfigError) as exc:
        WebSettings.from_env({"LLM_MAX_TOKENS": value})
    assert "LLM_MAX_TOKENS must be a whole number from 256 to 65536" in str(exc.value)
    assert value not in str(exc.value)


@pytest.mark.parametrize("value, expected", [("", None), (" ", None), ("256", 256), ("65536", 65536), (" 4096 ", 4096)])
def test_llm_max_tokens_values(value, expected):
    from backend.config import WebSettings
    assert WebSettings.from_env({"LLM_MAX_TOKENS": value}).llm_max_tokens == expected



def test_selected_responses_api_reaches_harness_and_usage(env, tmp_path, make_client, monkeypatch):
    import json
    import httpx
    from backend.log_store import get_log_store
    from tests.chat_helpers import post_chat, sse, tokens
    from tests.test_models_file import write_models
    write_models(tmp_path, GOOD % ", api: responses, max_tokens: 177, reasoning_effort: low")
    env.setenv("K", "fixture-responses")
    client = make_client()
    calls = []
    def respond(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "completed", "output": [{"type": "message",
            "content": [{"type": "output_text", "text": "Ready"}]}], "usage": {"input_tokens": 13, "output_tokens": 1}})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    reply = post_chat(client, json={"message": "Read"})
    assert tokens(sse(reply.text)) == "Ready"
    (path, body), = calls
    assert path.endswith("/responses") and body["max_output_tokens"] == 177 and body["reasoning"]["effort"] == "low"
    row, = get_log_store().calls_of_session(reply.headers["x-session-id"])
    assert (row["input"], row["output"]) == (13, 1)

def test_deployment_example_maps_both_roles():
    from pathlib import Path
    from backend.models_file import load_models
    path = Path(__file__).resolve().parents[1] / "models.example.yml"
    models = load_models(path, explicit=True)
    assert models.entry("planner") and models.entry("looker").vision
