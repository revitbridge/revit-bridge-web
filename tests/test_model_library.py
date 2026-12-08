"""The host model library, its private atomic selections and their effect on real turns."""
import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from tests.chat_helpers import post_chat
import pytest

from backend.config import ConfigError
from revit_harness.embed import LLMError
from backend.log_store import get_log_store
from backend.models_file import ALL_ROLES, ROLES, resolve
from tests.fake_model import json_turn, text_turn
from tests.test_deploy_mode import LOCAL
from tests.test_model_settings import ADMIN, ENV_KEY, FILE_KEY, GROUP, GUEST, GUEST_KEY, URL
from tests.test_models_file import MAIN_KEY, MIXED, SMALL_KEY, keys, recorder, write_models

LIBRARY = URL + "/library/"
SELECT = URL + "/selection"
SAVED = {**GROUP, "api": "responses", "vision": True}


def select(client, role, name):
    return client.put(SELECT, json={"role": role, "entry": name}, headers=ADMIN)


def put(client, name="Studio", body=SAVED):
    return client.put(LIBRARY + name, json=body, headers=ADMIN)


def test_library_crud_and_key_binding(client):
    assert put(client).json()["library"] == [
        {"name": "Studio", "source": "saved", "base_url": GROUP["base_url"], "model": GROUP["model"],
         "api": "responses", "vision": True, "key_set": True, "key_tail": FILE_KEY[-4:], "shadowed": False, "selectable": True}]
    same = {"base_url": GROUP["base_url"] + "/", "model": "revised"}
    assert put(client, body=same).json()["library"][0]["key_set"]
    assert put(client, body={**same, "base_url": "https://changed.example/v1"}).json()["library"][0] == {
        "name": "Studio", "source": "saved", "base_url": "https://changed.example/v1", "model": "revised",
        "api": "chat", "vision": False, "key_set": False, "key_tail": None, "shadowed": False, "selectable": True}
    for role in ALL_ROLES:
        assert select(client, role, "Studio").status_code == 200
    assert select(client, "planner", None).json()["selection"]["planner"]["entry"] is None
    assert select(client, "planner", "absent").json() == {"error": "unknown_entry"}
    assert select(client, "planner", "absent").status_code == 404
    deleted = client.delete(LIBRARY + "Studio", headers=ADMIN).json()
    assert deleted["library"] == []
    assert deleted["selection"] == {r: {"entry": None, "selected_missing": False} for r in ALL_ROLES}
    assert client.delete(LIBRARY + "Studio", headers=ADMIN).status_code == 404


def test_library_limits_names_and_clear(client):
    for name in ["7starts", "_first", "-first", "has.dot", "has space", "a" * 41, "caf\u00e9"]:
        assert put(client, name).status_code == 422
    names = ["Z", "b" * 40, *(f"entry_{i}-X" for i in range(18))]
    for name in names:
        assert put(client, name).status_code == 200
    full = put(client, "Overflow")
    assert full.status_code == 409 and full.json() == {"error": "library_full"}
    assert [e["name"] for e in put(client, "Z").json()["library"]] == sorted(names)
    assert select(client, "planner", "Z").status_code == 200
    assert client.delete(URL + "?role=planner", headers=ADMIN).json()["selection"]["planner"]["entry"] == "Z"
    cleared = client.delete(URL, headers=ADMIN).json()
    assert cleared["library"] == [] and all(s["entry"] is None for s in cleared["selection"].values())


def test_twenty_full_length_credentials_fit_the_library(client, tmp_path):
    key = "\\" * 4096
    for role in ("shared", *ROLES):
        assert client.put(URL, headers=ADMIN, json={**GROUP, "role": role, "api_key": key}).status_code == 200
    for i in range(20):
        assert put(client, f"Studio{i}", {**GROUP, "api_key": key}).status_code == 200
    assert (tmp_path / "web-home" / "secrets.json").stat().st_size > 128 * 1024
    assert select(client, "planner", "Studio19").status_code == 200
    assert asyncio.run(resolve("planner", {})).api_key == key


@pytest.mark.parametrize("field,value", [("api", "other"), ("vision", 1), ("api_key", "fake bad key"),
                                          ("base_url", "https://host.example/v1?q=x"), ("model", "")])
def test_library_validation(client, field, value):
    response = put(client, body={**SAVED, field: value})
    assert response.status_code == 422 and response.json() == {"error": "invalid_args"}
    assert FILE_KEY not in response.text and "fake bad key" not in response.text


def test_file_gains_then_loses_a_name(make_client, keys, tmp_path):
    client = make_client()
    assert put(client, "small").status_code == 200
    assert select(client, "planner", "small").status_code == 200
    path = write_models(tmp_path, MIXED)
    client = make_client()
    conflict = put(client, "main")
    assert conflict.status_code == 409 and conflict.json() == {"error": "file_entry"}
    details = client.get(URL, headers=ADMIN).json()
    assert [(e["name"], e["source"], e["shadowed"]) for e in details["library"]] == [
        ("main", "file", False), ("small", "file", False), ("small", "saved", True)]
    assert select(client, "looker", "small").status_code == 200
    def check_file_target():
        for role in ("planner", "looker"):
            t = asyncio.run(resolve(role, GUEST))
            assert (t.base_url, t.model, t.api_key, t.options) == (
                "https://small.example/v1", "small-model", SMALL_KEY, {"max_tokens": 512, "temperature": 0, "title": "revit-bridge-web"})
    check_file_target()
    library = client.get("/config.json").json()["features"]["modelLibrary"]
    assert [(e["name"], e["source"]) for e in library] == [("main", "file"), ("small", "file")]
    deleted = client.delete(LIBRARY + "small", headers=ADMIN)
    assert deleted.status_code == 200
    for role in ("planner", "looker"):
        assert deleted.json()["selection"][role] == {"entry": "small", "selected_missing": False}
    check_file_target()
    assert select(client, "looker", "main").status_code == 200
    path.unlink()
    client = make_client()
    assert client.get(URL, headers=ADMIN).json()["selection"]["looker"] == {"entry": "main", "selected_missing": True}
    assert asyncio.run(resolve("looker", GUEST)).api_key == GUEST["x-llm-key"]
    assert client.get("/config.json").json()["features"]["modelSelection"]["looker"] == "main"


@pytest.mark.parametrize("role", ALL_ROLES)
def test_file_and_saved_selections_override_headers_and_groups(role, make_client, keys, tmp_path):
    keys.setenv("LLM_MAX_TOKENS", "8192")
    write_models(tmp_path, MIXED.replace("temperature: 0", "temperature: 0, api: responses, vision: true, "
                                          "reasoning_effort: high, timeout_s: 120"))
    client = make_client()
    assert client.put(URL, headers=ADMIN, json=GROUP).status_code == 200
    assert select(client, role, "small").status_code == 200
    t = asyncio.run(resolve(role, GUEST))
    assert (t.base_url, t.model, t.api_key, t.vision) == ("https://small.example/v1", "small-model", SMALL_KEY, True)
    assert t.options == {"api": "responses", "max_tokens": 512, "temperature": 0, "reasoning_effort": "high",
                         "timeout": 120, "title": "revit-bridge-web"}
    assert put(client).status_code == 200
    assert select(client, role, "Studio").status_code == 200
    t = asyncio.run(resolve(role, GUEST))
    assert (t.base_url, t.model, t.api_key, t.vision) == (GROUP["base_url"], GROUP["model"], FILE_KEY, True)
    assert t.options == {"api": "responses", "max_tokens": 8192, "title": "revit-bridge-web"}
    f = client.get("/config.json").json()["features"]
    assert f["models"][role] == t.model and f["modelSelection"][role] == "Studio"
    assert f["modelLibrary"][-1] == {"name": "Studio", "model": t.model, "vision": True, "source": "saved"}


def test_selected_keyless_file_entry_never_borrows_another_key(env, make_client, tmp_path):
    write_models(tmp_path, MIXED)
    env.delenv("W5A_FAKE_MAIN_KEY", raising=False)
    env.setenv("LLM_API_KEY", SMALL_KEY)
    client = make_client()
    assert client.put(URL, headers=ADMIN, json={**GROUP, "base_url": "https://main.example/v1"}).status_code == 200
    assert select(client, "planner", "main").status_code == 200
    assert asyncio.run(resolve("planner", GUEST)).api_key == ""
    assert client.get(URL + "?status_only=true").json() == {"configured": False}
    assert client.get("/config.json").json()["features"]["serverModel"] is False
    env.setenv("W5A_FAKE_MAIN_KEY", MAIN_KEY)
    assert asyncio.run(resolve("planner", GUEST)).api_key == MAIN_KEY


def test_long_file_entry_name_stays_private(keys, make_client, tmp_path):
    name = "possibly-pasted-key"
    path = write_models(tmp_path, MIXED.replace("small:", name + ":").replace(": small\n", ": " + name + "\n"))
    client = make_client()
    assert select(client, "planner", name).status_code == 200
    assert asyncio.run(resolve("planner", {})).api_key == SMALL_KEY
    settings = client.get(URL, headers=ADMIN)
    row = settings.json()["library"][1]
    assert row["name"] == "<entry #2>" and row["selectable"] is False
    config = client.get("/config.json")
    assert [e["name"] for e in config.json()["features"]["modelLibrary"]] == ["main"]
    assert name not in config.text + settings.text
    path.unlink()
    assert name not in make_client().get("/config.json").text


def test_writes_check_only_store_fields(keys, make_client, tmp_path):
    write_models(tmp_path, MIXED.replace("main-model", "ollama/llama3"))
    client = make_client()
    assert put(client, body={**GROUP, "api_key": "ollama"}).status_code == 200
    assert put(client, "More").status_code == 200
    response = put(client, "New", {**GROUP, "api_key": "responses", "api": "responses"})
    assert response.status_code == 422 and response.json() == {"error": "invalid_args"}
    assert select(client, "looker", "main").status_code == 200
    target = asyncio.run(resolve("looker", GUEST))
    assert target.model == "ollama/llama3" and target.api_key == MAIN_KEY


@pytest.mark.parametrize("own_key,field", [("small-model", "model"), ("small.example", "base_url")])
def test_selected_entry_refuses_its_own_credential(keys, make_client, tmp_path, own_key, field):
    write_models(tmp_path, MIXED)
    client = make_client()
    assert select(client, "planner", "small").status_code == 200
    keys.setenv("W5A_FAKE_SMALL_KEY", own_key)
    with pytest.raises(LLMError) as exc:
        asyncio.run(resolve("planner", GUEST))
    assert exc.value.status == 400
    assert client.get(URL, headers=ADMIN).json()["models"]["planner"][field] == ""


@pytest.mark.parametrize("use_file", [False, True], ids=["llm-key", "file-key"])
def test_host_key_in_library_fields_is_refused_before_selection(keys, make_client, tmp_path, recorder, caplog, use_file):
    if use_file:
        write_models(tmp_path, MIXED)
        key = SMALL_KEY  # A different file entry from the planner.
    else:
        keys.setenv("LLM_API_KEY", ENV_KEY)
        keys.setenv("LLM_BASE_URL", "https://main.example/v1")
        keys.setenv("LLM_MODEL", "main-model")
        key = ENV_KEY
    caplog.set_level(logging.DEBUG)
    client = make_client()
    for fields in ({"model": key}, {"model": "m-" + key}, {"base_url": GROUP["base_url"] + "/" + key}):
        refused = put(client, body={**GROUP, **fields})
        assert refused.status_code == 422 and refused.json() == {"error": "invalid_args"}
    config = client.get("/config.json")
    assert key not in config.text
    assert all(e["name"] != "Studio" for e in config.json()["features"]["modelLibrary"])
    missing = select(client, "planner", "Studio")
    assert missing.status_code == 404 and missing.json() == {"error": "unknown_entry"}
    recorder.model.turns.append(text_turn("hello"))
    chat = post_chat(client, json={"message": "hello"})
    assert chat.status_code == 200 and "event: stage" in chat.text and "event: usage" in chat.text
    assert [(r["url"], r["body"]["model"]) for r in recorder.sent] == [
        ("https://main.example/v1/chat/completions", "main-model")]
    rows = get_log_store().calls_of_session(chat.headers["X-Session-Id"])
    assert [r["model"] for r in rows] == ["main-model"]
    assert key not in chat.text + str(rows) + caplog.text


@pytest.mark.parametrize("field", ["model", "base_url"])
def test_saved_selection_rechecks_current_file_keys(keys, make_client, tmp_path, recorder, caplog, field):
    write_models(tmp_path, MIXED)
    caplog.set_level(logging.DEBUG)
    client = make_client()
    value = GROUP[field] + "/" + ENV_KEY
    assert put(client, body={**GROUP, field: value}).status_code == 200
    assert select(client, "planner", "Studio").status_code == 200
    keys.setenv("W5A_FAKE_SMALL_KEY", ENV_KEY)

    config = client.get("/config.json")
    assert ENV_KEY not in config.text
    assert all(e["name"] != "Studio" for e in config.json()["features"]["modelLibrary"])
    settings = client.get(URL, headers=ADMIN)
    assert ENV_KEY not in settings.text
    row = next(e for e in settings.json()["library"] if e["source"] == "saved")
    assert row["name"] == "Studio" and row[field] == "" and row["selectable"] is False
    for role in ("planner",):
        assert settings.json()["models"][role][field] == ""
        with pytest.raises(LLMError) as exc:
            asyncio.run(resolve(role, GUEST))
        assert exc.value.status == 400 and ENV_KEY not in str(exc.value)
    chat = post_chat(client, json={"message": "hello"})
    assert chat.status_code == 400 and ENV_KEY not in chat.text
    assert recorder.sent == []
    assert client.delete(LIBRARY + row["name"], headers=ADMIN).status_code == 200
    assert all(e["name"] != "Studio" for e in client.get(URL, headers=ADMIN).json()["library"])
    assert ENV_KEY not in caplog.text


def test_saved_name_with_host_key_is_private_and_deletable(keys, make_client, tmp_path):
    write_models(tmp_path, MIXED)
    client = make_client()
    name = "Studio-" + ENV_KEY
    assert put(client, name).status_code == 200
    assert select(client, "planner", name).status_code == 200
    keys.setenv("W5A_FAKE_SMALL_KEY", ENV_KEY)
    refused = put(client, name)
    assert refused.status_code == 422 and refused.json() == {"error": "invalid_args"}
    config = client.get("/config.json")
    assert ENV_KEY not in config.text and config.json()["features"]["modelSelection"]["planner"] is None
    row = next(e for e in client.get(URL, headers=ADMIN).json()["library"] if e["source"] == "saved")
    assert row["name"] == name and row["selectable"] is False
    deleted = client.delete(LIBRARY + row["name"], headers=ADMIN)
    assert deleted.status_code == 200 and name not in deleted.text


def test_unmapped_file_model_masks_other_host_key_only_for_display(keys, make_client, tmp_path):
    model = "m-" + MAIN_KEY
    write_models(tmp_path, MIXED.replace(": small\n", ": main\n").replace("small-model", model))
    client = make_client()
    row = next(e for e in client.get(URL, headers=ADMIN).json()["library"] if e["name"] == "small")
    assert row["model"] == "" and row["selectable"] is True
    config = client.get("/config.json")
    assert MAIN_KEY not in config.text
    assert next(e for e in config.json()["features"]["modelLibrary"] if e["name"] == "small")["model"] == ""
    assert select(client, "planner", "small").status_code == 200
    target = asyncio.run(resolve("planner", {}))
    assert target.model == model and target.api_key == SMALL_KEY


def test_library_private_fields(env, make_client, recorder, caplog):
    env.setenv("LLM_BASE_URL", "https://regular.example/v1")
    env.setenv("LLM_MODEL", "regular")
    env.setenv("LLM_API_KEY", MAIN_KEY)
    client = make_client()
    caplog.set_level(logging.DEBUG)
    responses = [put(client, body=GROUP),
                 put(client, "other", {**GROUP, "model": FILE_KEY}),
                 put(client, "other", {**GROUP, "base_url": GROUP["base_url"] + "/" + FILE_KEY}),
                 put(client, "other", {**GROUP, "api_key": "Studio"})]
    assert [r.status_code for r in responses] == [200, 422, 422, 422]


@pytest.mark.parametrize("bad", [{"library": []}, {"library": {"x": {"model": "missing-url"}}},
                                 {"library": {"7wrong": GROUP}}, {"selection": None},
                                 {"selection": {"shared": "x"}}, {"selection": {"planner": ["x"]}},
                                 {"selection": {"looker": "space name"}}])
def test_malformed_store_is_unavailable(client, tmp_path, bad):
    path = tmp_path / "web-home" / "secrets.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(bad))
    assert client.get(URL, headers=ADMIN).status_code == put(client).status_code == 503
    assert json.loads(path.read_text()) == bad


def test_cloud_and_local_access(make_client, local_env):
    local = make_client(**LOCAL)
    assert local.put(LIBRARY + "Studio", json=SAVED).status_code == 200
    assert local.put(SELECT, json={"role": "planner", "entry": "Studio"}).status_code == 200
    remote = make_client(**{**LOCAL, "client": ("192.0.2.4", 1234)})

    def denied(client):
        for method, route, body in [("GET", URL, None), ("PUT", LIBRARY + "X", SAVED),
                                    ("DELETE", LIBRARY + "Studio", None), ("PUT", SELECT, {"role": "planner", "entry": None})]:
            resp = client.request(method, route, json=body)
            assert resp.status_code == 403 and FILE_KEY not in resp.text
            assert resp.headers["cache-control"] == "no-store"
    denied(remote)
    assert local.delete(LIBRARY + "Studio", headers={"Origin": "https://foreign.example"}).status_code == 403
    local_env.setenv("DEPLOY_MODE", "cloud")
    local_env.setenv("ADMIN_PASSWORD", ADMIN["X-Admin-Token"])
    cloud = make_client()
    denied(cloud)
    assert cloud.get(URL + "?status_only=true").json() == {"configured": True}


def test_interleaved_library_and_selection_updates(client):
    assert put(client).status_code == 200
    barrier = Barrier(2)
    def write(operation):
        barrier.wait(timeout=5)
        return operation().status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(write, [lambda: put(client, "Second"), lambda: select(client, "planner", "Studio")])) == [200, 200]
    details = client.get(URL, headers=ADMIN).json()
    assert details["selection"]["planner"]["entry"] == "Studio"
    assert [e["name"] for e in details["library"]] == ["Second", "Studio"]


# -- unchanged default path ----------------------------------------------------

DEFAULT_HEADERS = ({}, {"x-llm-model": "guest-model", "x-llm-key": GUEST_KEY}, GUEST, {"x-llm-key": GUEST_KEY})
ENV_TARGET = ("https://env.example/v1", "ollama/llama3", ENV_KEY, {})
GROUP_TARGET = (GROUP["base_url"], GROUP["model"], FILE_KEY, {})
GUEST_TARGET = (GUEST["x-llm-base-url"], "guest-model", GUEST_KEY, {})
COMPLETE_ENV = dict(zip(("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"), ENV_TARGET[:3]))


def check_defaults(client, expected):
    features = client.get("/config.json").json()["features"]
    assert features["serverModel"] is all(expected["planner"][0][:3])
    for role in ROLES:
        assert features["models"][role] == expected[role][0][1]
        for headers, want in zip(DEFAULT_HEADERS, expected[role], strict=True):
            t = asyncio.run(resolve(role, headers))
            assert (t.base_url, t.model, t.api_key) == want[:3]
            assert t.options == {**want[3], "title": "revit-bridge-web"}


@pytest.mark.parametrize("environment,groups,default,looker", [
    pytest.param(COMPLETE_ENV, [], ENV_TARGET, ENV_TARGET, id="llm-only"),
    pytest.param(COMPLETE_ENV, [{**GROUP, "role": "looker", "api_key": "ollama"}],
                 ENV_TARGET, ENV_TARGET, id="B-complete-llm-with-looker-key"),
    pytest.param({"LLM_MODEL": "env-model", "LLM_API_KEY": ENV_KEY}, [GROUP],
                 (GROUP["base_url"], "env-model", FILE_KEY, {}), (GROUP["base_url"], "env-model", FILE_KEY, {}),
                 id="partial-llm-with-shared-group"),
    pytest.param({}, [GROUP, {**GROUP, "role": "looker", "model": "review"}], GROUP_TARGET,
                 (GROUP["base_url"], "review", FILE_KEY, {}), id="groups-only"),
])
def test_defaults_without_models_file(env, make_client, environment, groups, default, looker):
    for name, value in environment.items():
        env.setenv(name, value)
    client = make_client()
    for group in groups:
        assert client.put(URL, headers=ADMIN, json=group).status_code == 200
    check_defaults(client, {"planner": [default] * 4, "looker": [looker] * 4})


@pytest.mark.parametrize("with_groups", [False, True], ids=["file-only", "file-with-groups"])
def test_defaults_with_models_file(keys, make_client, tmp_path, with_groups):
    write_models(tmp_path, MIXED)
    client = make_client()
    main = ("https://main.example/v1", "main-model", MAIN_KEY, {})
    small = ("https://small.example/v1", "small-model", SMALL_KEY, {"max_tokens": 512, "temperature": 0})
    if with_groups:
        assert client.put(URL, headers=ADMIN, json=GROUP).status_code == 200
        aligned = {"role": "looker", "base_url": small[0], "model": small[1], "api_key": FILE_KEY}
        assert client.put(URL, headers=ADMIN, json=aligned).status_code == 200
        check_defaults(client, {"planner": [GROUP_TARGET] * 4, "looker": [small] * 4})
    else:
        planner = [main, (main[0], "guest-model", MAIN_KEY, {}), GUEST_TARGET, main]
        check_defaults(client, {"planner": planner, "looker": [small] * 4})


@pytest.mark.parametrize("proxy_key", [MAIN_KEY, ""], ids=["A-other-file-key", "unset-file-key"])
def test_defaults_with_another_files_key_in_the_model_and_endpoint(env, make_client, tmp_path, caplog, proxy_key):
    env.setenv("LOCAL_KEY", "ollama")
    if proxy_key:
        env.setenv("PROXY_KEY", proxy_key)
    else:
        env.delenv("PROXY_KEY", raising=False)
    write_models(tmp_path, """\
models:
  local: {base_url: http://localhost/v1, model: llama3, api_key_env: LOCAL_KEY}
  proxy: {base_url: https://ollama.example/v1, model: ollama/llama3, api_key_env: PROXY_KEY, api: responses}
roles: {planner: proxy}
""")
    caplog.set_level(logging.INFO, logger="backend.models")
    client = make_client()
    url, model = "https://ollama.example/v1", "ollama/llama3"
    own = (url, model, proxy_key, {"api": "responses"})
    targets = [own, (url, "guest-model", proxy_key or GUEST_KEY, {}), GUEST_TARGET,
               (url, model, proxy_key or GUEST_KEY, {"api": "responses"})]
    check_defaults(client, dict.fromkeys(ROLES, targets))
    details = client.get(URL, headers=ADMIN).json()["models"]
    assert (details["planner"]["base_url"], details["planner"]["model"]) == (url, model)
    assert "ollama/llama3" in caplog.text

def test_old_selections_are_ignored_when_reading_a_store(client):
    from backend.model_settings import MODEL_FILE
    assert client.put(LIBRARY + "Studio", headers=ADMIN, json=SAVED).is_success
    assert select(client, "planner", "Studio").is_success
    with MODEL_FILE.edit() as data:
        data["selection"].update(analyst="Old", reviewer="Old")
    details = client.get(URL, headers=ADMIN).json()
    assert set(details["selection"]) == {"planner", "looker"}
    assert details["selection"]["planner"]["entry"] == "Studio"
    assert set(details["models"]) == {"planner", "looker"}
    assert select(client, "reviewer", "Studio").status_code == 422
