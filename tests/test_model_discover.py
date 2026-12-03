"""Model lookup through the settings API, against a streaming in-process provider."""
import asyncio
import gzip
import json
import logging
from pathlib import Path

import httpx
import pytest

from backend import model_discovery, ratelimit
from backend.api.errors import ApiError
from tests.test_deploy_mode import LOCAL
from tests.test_model_settings import ADMIN, URL
from tests.test_models_file import ONE_MODEL, write_models

DISCOVER = URL + "/discover"
BASE = "https://provider.example/private-path/v1"
KEY = "test-key-123456789012"
OTHER_KEY = "test-key-987654321098"


def json_reply(payload):
    return httpx.Response(200, stream=httpx.ByteStream(json.dumps(payload).encode()))


class Provider:
    def __init__(self):
        self.requests = []
        self.reply = lambda _: json_reply({"data": []})

    async def handle(self, request):
        self.requests.append(request)
        reply = self.reply(request)
        return await reply if asyncio.iscoroutine(reply) else reply

    def sent(self):
        return [(str(r.url), r.headers.get("Authorization")) for r in self.requests]


@pytest.fixture
def provider(monkeypatch):
    provider = Provider()
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(provider.handle), **kw))
    return provider


def post(client, body):
    return client.post(DISCOVER, json=body, headers=ADMIN)


def assert_private(response, caplog, *secrets):
    assert response.headers["Cache-Control"] == "no-store"
    for secret in secrets:
        assert secret not in response.text
        assert secret not in caplog.text
        assert all(secret not in repr(r.args) for r in caplog.records)


def test_saved_and_typed_keys_stay_at_their_own_endpoint(client, provider, caplog, tmp_path):
    caplog.set_level(logging.INFO)
    saved = client.put(URL + "/library/Studio", headers=ADMIN, json={"base_url": BASE, "model": "old", "api_key": KEY})
    assert saved.status_code == 200
    store = tmp_path / "web-home" / "secrets.json"
    before = store.read_bytes()
    other = "https://other.example/v1"
    for body, address, key in [
        ({"entry": "Studio"}, BASE, KEY),
        ({"base_url": other + "/", "api_key": OTHER_KEY}, other, OTHER_KEY),
        ({"base_url": other}, other, None),
    ]:
        provider.reply = lambda _: json_reply({"data": [
            {"id": key or "public", "owned_by": "unused"}, {"id": "model", "owned_by": key}]})
        response = post(client, body)
        assert response.status_code == 200
        if key:
            assert response.json()["models"] == [{"id": "model", "owned_by": None, "created": None}]
        assert_private(response, caplog, KEY, OTHER_KEY)
        assert provider.requests[-1].method == "GET"
        assert provider.sent()[-1] == (address + "/models", "Bearer " + key if key else None)
    assert len(provider.requests) == 3
    assert store.read_bytes() == before
    assert post(client, {"entry": "Studio", "base_url": other}).status_code == 422
    unknown = post(client, {"entry": "Missing"})
    assert unknown.status_code == 404 and unknown.json() == {"error": "unknown_entry"}
    assert len(provider.requests) == 3


def test_models_file_entry_reads_its_named_key_on_each_lookup(env, tmp_path, make_client, provider):
    write_models(tmp_path, ONE_MODEL)
    env.setenv("LLM_API_KEY", OTHER_KEY)
    with make_client() as client:
        for key in (KEY, OTHER_KEY):
            env.setenv("W5A_FAKE_MAIN_KEY", key)
            assert post(client, {"entry": "only"}).status_code == 200
            assert provider.sent()[-1] == ("https://main.example/v1/models", "Bearer " + key)


def test_omitted_key_matches_the_whole_endpoint(env, make_client, provider):
    group_url = BASE + "/group"
    env.setenv("LLM_BASE_URL", BASE + "/")
    env.setenv("LLM_API_KEY", KEY)
    with make_client() as client:
        for role, address in (("shared", BASE), ("planner", group_url)):
            assert client.put(URL, headers=ADMIN, json={"role": role, "base_url": address, "model": "m",
                                                        "api_key": OTHER_KEY}).status_code == 200
        for address, expected in [(BASE + "/", KEY), (group_url, OTHER_KEY), (BASE + "/other", None)]:
            assert post(client, {"base_url": address}).status_code == 200
            assert provider.sent()[-1] == (address.rstrip("/") + "/models", "Bearer " + expected if expected else None)
        assert post(client, {"base_url": BASE, "api_key": OTHER_KEY}).status_code == 200
        assert provider.sent()[-1] == (BASE + "/models", "Bearer " + OTHER_KEY)


@pytest.mark.parametrize("shape", ["data", "list", "models"])
def test_shapes_and_cleaning(client, provider, shape):
    field = "name" if shape == "models" else "id"
    rows = [{field: "models/Beta" if shape == "models" else "Beta", "created": 0},
            {field: " newest ", "created": 10, "owned_by": "x" * 101},
            {field: "newest", "created": 100}, {field: " apple", "created": "bad"},
            {field: "Z\ud800", "created": True, "owned_by": "\udfff"}, {field: "  "},
            {field: 13}, {field: "a" * 201}, {field: "A" * 200, "owned_by": 123}, {}, None]
    body = rows if shape == "list" else {shape: rows}
    provider.reply = lambda _: json_reply(body)
    response = post(client, {"base_url": BASE})
    assert response.status_code == 200
    assert response.json() == {"truncated": False, "models": [
        {"id": "newest", "created": 10, "owned_by": "x" * 100},
        {"id": "Beta", "created": 0, "owned_by": None},
        {"id": "A" * 200, "created": None, "owned_by": None},
        {"id": "apple", "created": None, "owned_by": None},
        {"id": "Z\ufffd", "created": None, "owned_by": "\ufffd"}]}


@pytest.mark.parametrize("size", [500, 501])
def test_cap_after_deduplication_and_sorting(client, provider, size):
    rows = [{"id": str(i), "created": i} for i in range(size)]
    provider.reply = lambda _: json_reply(rows + rows)
    reply = post(client, {"base_url": BASE}).json()
    assert reply["truncated"] is (size > 500)
    assert [row["created"] for row in reply["models"]] == list(reversed(range(size)))[:500]


@pytest.mark.parametrize("status,reason", [
    (401, "unauthorized"), (403, "unauthorized"), (404, "not_found"), (405, "not_found"),
    (429, "invalid_reply"), (500, "invalid_reply"), (302, "redirect"), (304, "redirect"),
    (200, "invalid_reply"), (200, "unreachable"), (200, "timeout"),
])
def test_failure_is_safe_and_never_retried(client, provider, caplog, monkeypatch, status, reason):
    async def reply(request):
        if reason == "timeout":
            await asyncio.sleep(1)
        if reason == "unreachable":
            raise httpx.ConnectError(KEY)
        return httpx.Response(status, stream=httpx.ByteStream(("<html>" + KEY).encode()), headers={
            "Location": "https://redirect.example/target?q=" + KEY, "X-Diagnostic": KEY})

    provider.reply = reply
    if reason == "timeout":
        monkeypatch.setattr(model_discovery, "TIMEOUT", 0.02)
    response = post(client, {"base_url": BASE, "api_key": KEY})
    assert response.status_code == 502
    assert response.json() == {"error": "models_unavailable", "reason": reason}
    assert provider.sent() == [(BASE + "/models", "Bearer " + KEY)]
    assert_private(response, caplog, KEY, "redirect.example", "private-path", "<html>")
    warnings = [r for r in caplog.records if r.name == model_discovery.__name__]
    assert [(r.levelname, r.args, r.exc_info) for r in warnings] == [("WARNING", (reason, "provider.example"), None)]


def test_no_provider_exception_chain(provider, caplog):
    def fail(request):
        raise httpx.ReadError("private detail " + KEY)
    provider.reply = fail
    with pytest.raises(ApiError) as exc:
        asyncio.run(model_discovery.discover(BASE, KEY))
    assert exc.value.__cause__ is None and exc.value.__context__ is None
    assert KEY not in str(exc.value) + repr(exc.value.payload) + caplog.text


def test_reflected_numeric_key_and_normalized_hostname(client, provider, caplog):
    numeric = "123456789012"
    provider.reply = lambda _: json_reply({"data": [{"id": "m", "created": int(numeric)}]})
    response = post(client, {"base_url": BASE, "api_key": numeric})
    assert response.json()["models"] == [{"id": "m", "created": None, "owned_by": None}]
    assert_private(response, caplog, numeric)
    provider.reply = lambda _: httpx.Response(401)
    response = post(client, {"base_url": "https://" + KEY.upper() + ".example", "api_key": KEY})
    assert response.status_code == 502
    assert_private(response, caplog, KEY)


@pytest.mark.parametrize("payload", [None, {"error": KEY}, {"data": {}}, {"models": "bad"}])
def test_invalid_json_shape(client, provider, caplog, payload):
    provider.reply = lambda _: json_reply(payload)
    response = post(client, {"base_url": BASE, "api_key": KEY})
    assert response.status_code == 502 and response.json() == {"error": "models_unavailable", "reason": "invalid_reply"}
    assert_private(response, caplog, KEY)


@pytest.mark.parametrize("created,expected", [
    (-1, None), (0, 0), (253_402_300_799, 253_402_300_799), (253_402_300_800, None), (2**53 + 1, None),
])
def test_creation_timestamp_range(client, provider, created, expected):
    provider.reply = lambda _: json_reply([{"id": "m", "created": created}])
    response = post(client, {"base_url": BASE})
    assert response.status_code == 200
    assert response.json()["models"] == [{"id": "m", "created": expected, "owned_by": None}]


@pytest.mark.parametrize("encoding", ["gzip", "gzip, gzip", "identity, gzip", ""])
def test_encoded_reply_rejected_before_body_is_read(client, provider, encoding):
    reply = httpx.Response(200, headers={"Content-Encoding": encoding},
                           stream=httpx.ByteStream(gzip.compress(b'{"data":[]}')))
    provider.reply = lambda _: reply
    response = post(client, {"base_url": BASE})
    assert response.status_code == 502
    assert response.json() == {"error": "models_unavailable", "reason": "invalid_reply"}
    assert not reply.is_stream_consumed
    assert reply.is_closed


@pytest.mark.parametrize("encoding", [None, "identity", "  IdEnTiTy  "])
def test_identity_reply(client, provider, encoding):
    reply = json_reply([{"id": "m"}])
    if encoding is not None:
        reply.headers["Content-Encoding"] = encoding
    provider.reply = lambda _: reply
    response = post(client, {"base_url": BASE})
    assert provider.requests[0].headers["Accept-Encoding"] == "identity"
    assert response.status_code == 200
    assert response.json()["models"] == [{"id": "m", "created": None, "owned_by": None}]


def test_large_reply_stops_reading_and_closes(client, provider):
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for _ in range(3):
                yield b"x" * (1024 * 1024)
            pytest.fail("Read past the size limit")

        async def aclose(self):
            self.closed = True

    stream = Stream()
    provider.reply = lambda _: httpx.Response(200, stream=stream)
    response = post(client, {"base_url": BASE})
    assert response.status_code == 502 and response.json() == {"error": "models_unavailable", "reason": "too_large"}
    assert stream.closed


@pytest.mark.parametrize("allow_http", ["0", "1"])
@pytest.mark.parametrize("address", [
    "https://public.example/v1/", "http://public.example/v1", "https://10.0.0.2/v1", "http://10.0.0.2",
    "http://127.0.0.1:8080", "http://[::1]:8080", "ftp://public.example", "https://user@public.example",
    "https://public.example?q=private", "https://public.example/#fragment", "bad-url", BASE + "a" * 2048,
])
def test_url_policy_matches_library_save(env, make_client, provider, address, allow_http):
    env.setenv("LLM_ALLOW_HTTP", allow_http)
    with make_client() as client:
        saved = client.put(URL + "/library/Check", headers=ADMIN, json={"base_url": address, "model": "m"})
        found = post(client, {"base_url": address})
        assert found.status_code == saved.status_code
        if saved.status_code == 200:
            assert len(provider.requests) == 1
        else:
            assert found.status_code == 422 and found.json() == saved.json() == {"error": "invalid_args"}
            assert not provider.requests


@pytest.mark.parametrize("body", [{}, {"api_key": KEY}, {"entry": "A", "api_key": KEY},
                                  {"base_url": BASE, "entry": "A", "api_key": KEY},
                                  {"base_url": BASE, "api_key": [KEY]}, {"base_url": BASE, "extra": KEY}])
def test_validation_has_no_echo(client, provider, caplog, body):
    for response in (post(client, body), client.post(DISCOVER, headers={**ADMIN, "Content-Type": "application/json"},
                                                     content='{"api_key":"' + KEY + '",')):
        assert response.status_code == 422 and response.json() == {"error": "invalid_args"}
        assert_private(response, caplog, KEY, "api_key")
    assert not provider.requests


def test_cloud_requires_admin(client, provider):
    assert client.post(DISCOVER, json={"base_url": BASE}).status_code == 403
    assert not provider.requests


def test_local_guard(local_env, make_client, provider):
    with make_client(**LOCAL) as client:
        assert client.post(DISCOVER, json={"base_url": BASE}).status_code == 200
        assert client.post(DISCOVER, headers={"Origin": "https://other.example"}, json={"base_url": BASE}).status_code == 403
    assert len(provider.requests) == 1


def test_limit_is_per_client_and_expires(make_client, provider, monkeypatch):
    now = 10.0
    monkeypatch.setattr(ratelimit.discover_limiter, "_clock", lambda: now)
    with make_client(client=("1.1.1.1", 123)) as first, make_client(client=("2.2.2.2", 123)) as second:
        for _ in range(10):
            assert post(first, {"base_url": BASE}).status_code == 200
        limited = post(first, {"base_url": BASE})
        assert limited.status_code == 429 and limited.json() == {"error": "rate_limited"}
        assert post(second, {"base_url": BASE}).status_code == 200
        now += 60
        assert post(first, {"base_url": BASE}).status_code == 200
    assert len(provider.requests) == 12


def test_exported_discover_contract(client):
    exported = json.loads(Path("docs/api-v1.json").read_text(encoding="utf-8"))
    assert exported["paths"][DISCOVER] == client.app.openapi()["paths"][DISCOVER]
    assert set(exported["paths"][DISCOVER]["post"]["responses"]) >= {"200", "404", "422", "429", "502"}
