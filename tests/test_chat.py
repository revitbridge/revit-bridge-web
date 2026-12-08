"""Bring-your-own-model chat: header precedence, streaming, no key at rest."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json

import pytest

from backend.api import bridge, chat as chat_api
from backend.chat_service import Scopes, WebModels, model_request
from tests.chat_helpers import HEADERS, events, model, relay_device, sse, tokens
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import FakeRevit, SNAPSHOT_RESULT, model_handler
from tests.test_deploy_mode import LOCAL

from backend.config import WebSettings
from backend.model_endpoint import LLMError, LLMSettings
from backend.log_store import get_log_store

SERVER = WebSettings.from_env({"LLM_BASE_URL": "https://srv.example/v1", "LLM_MODEL": "srv-model", "LLM_API_KEY": "srv-key"})


def test_headers_win_over_server_defaults():
    resolved = LLMSettings.resolve({"x-llm-model": "mine", "x-llm-key": "my-key"}, SERVER)
    assert (resolved.base_url, resolved.model, resolved.api_key) == ("https://srv.example/v1", "mine", "my-key")
    assert resolved.source == "browser"
    assert "my-key" not in repr(resolved)
    assert resolved.describe()["api_key"] == "set"

    resolved = LLMSettings.resolve({}, SERVER)
    assert resolved.source == "server" and resolved.api_key == "srv-key"

    assert not LLMSettings.resolve({}, WebSettings.from_env({})).configured


def test_browser_base_url_must_be_https_unless_allowed():
    with pytest.raises(LLMError) as exc:
        LLMSettings.resolve({"x-llm-base-url": "http://169.254.169.254/v1"}, SERVER)
    assert exc.value.status == 400
    with pytest.raises(LLMError):
        LLMSettings.resolve({"x-llm-base-url": "ftp://x", "x-llm-key": "k"}, SERVER)
    # A browser endpoint brings its own key (tests/test_model_endpoint.py): the server's never goes there.
    ok = LLMSettings.resolve({"x-llm-base-url": "https://api.example/v1/", "x-llm-key": "k"}, SERVER)
    assert ok.base_url == "https://api.example/v1"
    relaxed = WebSettings.from_env({"LLM_ALLOW_HTTP": "1"})
    assert LLMSettings.resolve({"x-llm-base-url": "http://localhost:11434/v1", "x-llm-key": "k"},
                               relaxed).base_url.startswith("http://")


def test_sse_frame_classification():
    from backend.log_store import sse_error_status, sse_tokens

    chunk = 'data: "Hel"\n\ndata: "lo"\n\nevent: done\ndata: [DONE]\n\n'
    assert sse_tokens(chunk) == ["Hel", "lo"]
    assert sse_error_status(chunk) is None

    error = 'event: error\ndata: {"detail": "upstream closed"}\n\n'
    assert sse_tokens(error) == []
    assert sse_error_status(error) == "error: upstream closed"
    assert sse_error_status('event: error\ndata: "plain text"\n\n') == "error: plain text"
    assert sse_tokens('data: {"not": "a token"}\n\n') == []



@pytest.fixture
def local_chat(local_env, make_client, revit):
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        yield client


def propose(model, name):
    model.turns.append(tool_turn(("run", {"tool": "create_level", "params": {"name": name, "elevation": 6000},
                                          "task": "Create " + name})))


def start(client, text, headers=HEADERS, **body):
    reply = client.post("/api/chat", headers=headers, json={"message": text, **body})
    assert reply.status_code == 200, reply.text
    frames = sse(reply.text)
    assert [event for event, _ in frames].count("done") == 1 and frames[-1] == ("done", None)
    assert not events(frames, "error"), frames
    return reply.headers["x-session-id"], frames


def decide(client, sid, decision, headers):
    return client.post(f"/api/chat/{sid}/approval", headers=headers, json={"decision": decision})


def test_local_service_worker_inherits_request_and_logs_usage(local_chat, model, monkeypatch, caplog):
    original = WebModels.resolve
    seen = []
    caller = []
    prepare = chat_api.planner
    async def remember_caller():
        caller.append(asyncio.current_task())
        await prepare()
    monkeypatch.setattr(chat_api, "planner", remember_caller)
    async def resolve(port, role):
        request = model_request.get()
        seen.append((asyncio.current_task(), request.label, request.headers["x-llm-key"]))
        return await original(port, role)
    monkeypatch.setattr(WebModels, "resolve", resolve)
    model.turns.append(text_turn("Ready", usage={"prompt_tokens": 10, "completion_tokens": 2}))
    sid, frames = start(local_chat, "Check the model", {**HEADERS, "X-Run-Label": "local-test"})
    assert tokens(frames) == "Ready"
    assert events(frames, "usage")[0]["input"] == 10
    assert seen and all((label, key) == ("local-test", HEADERS["X-LLM-Key"]) for _, label, key in seen)
    rows = get_log_store().calls_of_session(sid)
    assert len(rows) == 1 and rows[0]["run_label"] == "local-test"
    assert HEADERS["X-LLM-Key"] not in repr((frames, rows, caplog.text))
    assert caller and all(task is not caller[0] for task, _, _ in seen)
    assert model_request.get(None) is None


def test_cloud_devices_cannot_share_threads_cards_or_execution(client, model):
    calls = {"North": [], "South": []}
    def handler(title):
        base = model_handler()
        def respond(request):
            code = request.get("params", {}).get("code", "")
            calls[title].append(code)
            if "CategoryNames" in code:
                return FakeRevit.code_result(request["id"], {**SNAPSHOT_RESULT,
                    "Document": {**SNAPSHOT_RESULT["Document"], "Title": title}})
            return base(request)
        return respond
    with relay_device(client, handler("North")) as a, relay_device(client, handler("South")) as b:
        sessions = []
        for name, device in (("North", a), ("South", b)):
            propose(model, name)
            sid, frames = start(client, f"Create level {name} at 6000 mm", {**HEADERS, **device})
            assert events(frames, "spec")[0]["reconcile"]["ready"]
            assert not events(frames, "execution")
            prompt = json.dumps(model.requests[-1]["messages"])
            project = model.requests[-1]["messages"][-1]["content"]
            assert f'"title":"{name}"' in project.replace(" ", "")
            assert ("South" if name == "North" else "North") not in prompt
            sessions.append(sid)
        north, south = sessions
        assert north != south
        model.turns.append(text_turn("No card"))
        second, _ = start(client, "Read project information", {**HEADERS, **a})
        assert decide(client, second, "approve", a).status_code == 422
        assert decide(client, north, "approve", b).status_code == 404
        assert decide(client, "unknown-thread", "approve", a).status_code == 404
        assert client.post("/api/chat", json={"message": "yes", "session_id": north}, headers=b).status_code == 404
        _, frames = start(client, "yes", {**HEADERS, **a}, session_id=north)
        assert not events(frames, "execution")
        assert all(not any("Level.Create(" in code for code in history) for history in calls.values())
        result = decide(client, north, "approve", a)
        frames = sse(result.text)
        assert result.headers["x-session-id"] == north and frames[-1][0] == "done"
        receipt, = events(frames, "execution")
        assert tokens(frames) and receipt["evidence_id"]
        record = bridge.get_ledger().get(receipt["evidence_id"])
        assert a["X-Device-Id"] in str(record) and "designer:app:web" in str(record)
        assert decide(client, north, "approve", a).status_code == 422
        assert sum("Level.Create(" in c for c in calls["North"]) == 1
        assert decide(client, south, "decline", b).is_success
        assert decide(client, south, "approve", b).status_code == 422
        assert not any("Level.Create(" in c for c in calls["South"])


@pytest.mark.parametrize("path,body", [("/api/chat", {"message": "hello"}), ("/api/chat/other/approval", {"decision": "approve"})])
def test_cloud_chat_device_credentials(client, device, path, body):
    credentials = device[0]
    for headers in ({}, {"X-Device-Id": credentials["X-Device-Id"]}, {**credentials, "X-Device-Key": "wrong"}):
        assert client.post(path, headers=headers, json=body).status_code in (401, 403)


@pytest.mark.parametrize("field", ["execution", "mode", "run", "selection_answer", "hidden_captures", "bridge"])
def test_removed_request_fields_are_refused(local_chat, model, field):
    assert local_chat.post("/api/chat", json={"message": "hello", field: False}).status_code == 422
    assert not model.requests


def test_scope_eviction_protects_an_active_lease(env):
    pool = Scopes(cap=2, idle_seconds=999)
    active = pool.acquire("a")
    idle = pool.acquire("b")
    pool.release(idle)
    new = pool.acquire("c")
    assert set(pool.entries) == {"a", "c"}
    with pytest.raises(bridge.ApiError) as err:
        pool.acquire("d")
    assert err.value.status == 503
    pool.release(new)
    pool.idle_seconds = 0
    pool.acquire("d")
    assert set(pool.entries) == {"a", "d"} and pool.entries["a"] is active

def test_active_turn_survives_scope_pressure(client, model, monkeypatch):
    pool = client.app.state.chat_scopes = Scopes(cap=1, idle_seconds=0)
    entered, resume = Event(), Event()
    original = WebModels.resolve
    async def hold(port, role):
        entered.set()
        assert await asyncio.to_thread(resume.wait, 8)
        return await original(port, role)
    monkeypatch.setattr(WebModels, "resolve", hold)
    model.turns.append(text_turn("Still here"))
    with relay_device(client) as a, relay_device(client) as b, ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(start, client, "Read", {**a, **HEADERS})
        try:
            assert entered.wait(5)
            refused = client.post("/api/chat", json={"message": "Second device"}, headers={**b, **HEADERS})
            assert refused.status_code == 503 and refused.json()["error"] == "chat_busy"
            assert set(pool.entries) == {a["X-Device-Id"]}
        finally:
            resume.set()
        assert tokens(pending.result(timeout=8)[1]) == "Still here"


def test_browser_password_in_provider_reply_is_safe(local_chat, model, caplog):
    key = HEADERS["X-LLM-Key"]
    model.turns.append(text_turn("The provider accidentally returned " + key))
    result = local_chat.post("/api/chat", json={"message": "Test"}, headers=HEADERS)
    assert events(sse(result.text), "error")
    sid = result.headers["x-session-id"]
    store = get_log_store()
    assert key not in result.text + caplog.text + repr(store.calls_of_session(sid)) + repr(store.query())


def test_questions_and_answers_are_owned_by_thread(local_chat, model):
    question = {"id": "level", "text": "Which level?", "options": [
        {"label": name, "value": name} for name in ("L1", "L2")]}
    model.turns.append(tool_turn(("ask", {"questions": [question]})))
    sid, frames = start(local_chat, "Which level?", HEADERS)
    form, = events(frames, "questions")
    answers = {"ask_id": form["ask_id"], "items": [{"id": "level", "value": "L2", "label": "L2"}]}
    model.turns.append(text_turn("Second level"))
    same, frames = start(local_chat, "L2", session_id=sid, answers=answers)
    assert same == sid and tokens(frames) == "Second level"
    assert "L2" in json.dumps(model.requests[-1]["messages"])

def test_cloud_admin_can_drive_device_and_approval_uses_the_chat_rate_limit(env, make_client, model):
    from tests.conftest import FIXTURE_ADMIN_PASSWORD
    env.setenv("CHAT_RATE_LIMIT", "1")
    with make_client() as client, relay_device(client) as device:
        admin = {"X-Device-Id": device["X-Device-Id"], "X-Admin-Token": FIXTURE_ADMIN_PASSWORD}
        propose(model, "Roof")
        sid, frames = start(client, "Create level Roof at 6000 mm", {**admin, **HEADERS})
        assert events(frames, "spec")
        assert decide(client, sid, "approve", admin).status_code == 429
        assert not events(frames, "execution")

def test_local_read_stream_contains_tool_activity_and_two_usage_rows(local_chat, model):
    model.turns.extend([tool_turn(("query", {"kind": "levels", "args": {}})), text_turn("L1 and L2")])
    sid, frames = start(local_chat, "List levels")
    assert [t["status"] for t in events(frames, "tool")] == ["running", "ok"]
    assert tokens(frames) == "L1 and L2"
    assert len(events(frames, "usage")) == len(get_log_store().calls_of_session(sid)) == 2
    assert not events(frames, "execution")


def test_rate_limiter_forgets_idle_addresses():
    """The hit table must not keep every visitor since process start (item 8)."""
    from backend.ratelimit import RateLimiter

    clock = {"now": 1_000.0}
    limiter = RateLimiter(clock=lambda: clock["now"])

    assert limiter.allow("10.0.0.1", 2) and limiter.allow("10.0.0.2", 2)
    assert limiter.keys() == {"10.0.0.1", "10.0.0.2"}

    clock["now"] += 30
    assert limiter.allow("10.0.0.1", 2)  # still inside the window: nothing pruned
    assert limiter.keys() == {"10.0.0.1", "10.0.0.2"}

    clock["now"] += 31  # 10.0.0.2's only hit is now older than the 60 s window
    assert limiter.allow("10.0.0.3", 2)
    assert limiter.keys() == {"10.0.0.1", "10.0.0.3"}

    clock["now"] += 61  # everything idle; a new visitor leaves only itself behind
    assert limiter.allow("10.0.0.4", 2)
    assert limiter.keys() == {"10.0.0.4"}

    # The limit itself still applies within a window; 0 disables it.
    assert limiter.allow("10.0.0.4", 2)
    assert limiter.allow("10.0.0.4", 2) is False
    assert limiter.allow("10.0.0.4", 0)

@pytest.mark.parametrize("label", [".", "..", "spaces here", "a" * 65, HEADERS["X-LLM-Key"]])
def test_invalid_run_label_is_refused_before_model(local_chat, model, label):
    response = local_chat.post("/api/chat", json={"message": "Read"}, headers={**HEADERS, "X-Run-Label": label})
    assert response.status_code == 422 and not model.requests
    assert HEADERS["X-LLM-Key"] not in response.text

@pytest.mark.parametrize("failed", [True, False])
def test_terminal_snapshot_and_unknown_events_are_never_exported(failed):
    async def frames():
        yield {"event": "internal", "data": {"text": "private-field"}}
        yield {"event": "turn_completed", "data": {"state": "error" if failed else "complete",
            "code": "private-code", "text": "private-report", "errors": [{"detail": "private-detail"}]}}
    async def collect():
        return "".join([chunk async for chunk in chat_api.wire(frames())])
    wire = asyncio.run(collect())
    assert "private-" not in wire
    assert [event for event, _ in sse(wire)] == (["error", "done"] if failed else ["done"])

def test_overlapping_device_workers_keep_their_model_and_label(client, model, monkeypatch):
    entered, resume = Event(), Event()
    resolve = WebModels.resolve
    async def interleave(port, role):
        request = model_request.get()
        if request.label == "north" and role == "planner":
            entered.set()
            assert await asyncio.to_thread(resume.wait, 8)
        assert model_request.get() is request
        return await resolve(port, role)
    monkeypatch.setattr(WebModels, "resolve", interleave)
    def turn(device, label):
        headers = {**device, **HEADERS, "X-LLM-Key": "fixture-" + label, "X-LLM-Model": label, "X-Run-Label": label}
        sid, frames = start(client, "Read project information", headers)
        assert tokens(frames) == label
        row, = get_log_store().calls_of_session(sid)
        assert (row["model"], row["run_label"]) == (label, label)
    model.turns.extend([text_turn("south"), text_turn("north")])
    with relay_device(client) as north, relay_device(client) as south, ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(turn, north, "north")
        try:
            assert entered.wait(5)
            turn(south, "south")
        finally:
            resume.set()
        waiting.result(timeout=8)
