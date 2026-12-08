"""Bring-your-own-model chat: header precedence, streaming, no key at rest."""
from __future__ import annotations

import ast
import asyncio
from contextlib import ExitStack, closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch
import json

import pytest
import httpx
from revit_harness.embed import ApiError as HarnessError, Service

from backend.api import bridge, chat as chat_api
from backend.chat_service import Scopes, WebModels, WebRevit, model_request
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


def decide(client, sid, decision, card_id, headers=HEADERS):
    return client.post(f"/api/chat/{sid}/approval", headers=headers, json={"decision": decision, "card_id": card_id})


@pytest.mark.parametrize("cloud", [False, True], ids=["local-tcp", "device-relay"])
def test_open_view_approval_activates_once_and_reports(env, make_client, revit, model, cloud):
    """Mutations: omit the tool, run before approval, use a pack, lose the device/name, or drop the report."""
    from tests.test_selection_capture import native

    name = "Level 2 - East"
    activations = []

    def activate(params):
        activations.append(params)
        return {"view_id": 72, "view_name": params["name"], "view_type": "FloorPlan"}

    native(revit, {"activate_view_in_revit": activate})
    if not cloud:
        env.setenv("DEPLOY_MODE", "local")
        env.delenv("ADMIN_PASSWORD")
        env.setenv("ALLOW_BROWSER_KEYS", "on")
    with ExitStack() as stack:
        client = stack.enter_context(make_client(**({} if cloud else LOCAL)))
        device = stack.enter_context(relay_device(client, revit.handler)) if cloud else {}
        headers = {**HEADERS, **device}
        port = stack.enter_context(patch.object(WebRevit, "open_view", autospec=True, side_effect=WebRevit.open_view))
        model.turns.append(tool_turn(("open_view", {"name": name})))
        sid, frames = start(client, "Switch to view " + name, headers)
        assert "open_view" in [t["function"]["name"] for t in model.requests[0]["tools"]]
        card, = events(frames, "spec")
        assert card["spec"]["action"] == {"kind": "open_view", "name": name}
        assert card["card"] == "Activate view: " + name and card["reconcile"]["ready"]
        port.assert_not_awaited()
        assert activations == []

        reply = decide(client, sid, "approve", card["card_id"], headers)
        frames = sse(reply.text)
        receipt, = events(frames, "execution")
        assert receipt["success"] and receipt["view_id"] == 72 and receipt["view_name"] == name
        report = tokens(frames)
        assert "Active view: " + name in report and "Element IDs" not in report
        assert decide(client, sid, "approve", card["card_id"], headers).status_code == 422
        port.assert_awaited_once()
        assert port.await_args.args[1:] == (name,) and activations == [{"name": name}]
        if cloud:
            assert not any(r["method"] == "activate_view_in_revit" for r in revit.requests)
        record = bridge.get_ledger().get(receipt["evidence_id"])
        assert (record["action"], record["host"], record["scope"]) == ("open_view", "web", device.get("X-Device-Id", "local"))
        assert any(row["assistant_output"] == report for row in get_log_store().query()["items"])
        assert len(get_log_store().calls_of_session(sid)) == 1


@pytest.mark.parametrize("cloud", [False, True], ids=["local-tcp", "device-relay"])
def test_view_names_are_read_on_the_right_device_before_the_card(env, make_client, revit, model, cloud):
    """Mutations: drop WebRevit.list_views, read on the local add-in in cloud mode, or let a shared name reach a card."""
    from tests.test_selection_capture import native

    reads = []
    views = [{"Id": 32, "Name": "L1", "Type": "FloorPlan", "Level": "L1"},
             {"Id": 36, "Name": "L1", "Type": "CeilingPlan", "Level": "L1"},
             {"Id": 40, "Name": "L1 - Plumbing", "Type": "FloorPlan", "Level": "L1"}]

    def dry_run(params):
        reads.append(params)
        return {"success": True, "rolled_back": True, "fingerprint": "fp",
                "result": json.dumps({"Views": views, "Total": 3, "Truncated": False, "ActiveViewId": 36})}

    native(revit, {"dry_run_code_in_revit": dry_run, "activate_view_in_revit": lambda params: pytest.fail("activated")})
    if not cloud:
        env.setenv("DEPLOY_MODE", "local")
        env.delenv("ADMIN_PASSWORD")
        env.setenv("ALLOW_BROWSER_KEYS", "on")
    with ExitStack() as stack:
        client = stack.enter_context(make_client(**({} if cloud else LOCAL)))
        device = stack.enter_context(relay_device(client, revit.handler)) if cloud else {}
        headers = {**HEADERS, **device}
        model.turns.append(tool_turn(("query", {"kind": "views", "args": {"type": "FloorPlan"}})))
        model.turns.append(tool_turn(("open_view", {"name": "L1"})))
        model.turns.append(tool_turn(("open_view", {"name": "L1 - Plumbing"})))
        sid, frames = start(client, "Switch to a plan view", headers)
        card, = events(frames, "spec")
        assert card["spec"]["action"] == {"kind": "open_view", "name": "L1 - Plumbing"}
        assert len(reads) == 1 and reads[0]["parameters"] == [] and "list views (read only)" in reads[0]["code"]
        shared = model.requests[2]["messages"][-1]["content"]
        assert "CeilingPlan" in shared and "Matching views" in shared
        if cloud:
            assert not any(r["method"] == "dry_run_code_in_revit" for r in revit.requests)
        scope = device.get("X-Device-Id", "local")
        assert [(r["action"], r["host"], r["scope"]) for r in bridge.get_ledger().recent(5, scope=scope)] == [("dry_run", "web", scope)]


def test_unreachable_open_view_keeps_the_same_card(local_chat, model, revit, monkeypatch):
    """Mutation: spend the pending view card when the pre-execution connection fails."""
    from tests.test_selection_capture import native

    name = "Entry Plan"
    native(revit, {"activate_view_in_revit": lambda p: {"view_id": 19, "view_name": p["name"], "view_type": "FloorPlan"}})
    model.turns.append(tool_turn(("open_view", {"name": name})))
    sid, frames = start(local_chat, "Switch to view " + name)
    card_id = events(frames, "spec")[0]["card_id"]

    async def disconnected(device):
        raise bridge.ApiError(503, "revit_unreachable")

    with monkeypatch.context() as offline:
        offline.setattr(bridge, "client_for_device", disconnected)
        frames = sse(decide(local_chat, sid, "approve", card_id).text)
    assert events(frames, "error")[0]["code"] == "revit_unreachable" and not events(frames, "execution")
    assert not any(r["method"] == "activate_view_in_revit" for r in revit.requests)
    receipt, = events(sse(decide(local_chat, sid, "approve", card_id).text), "execution")
    assert receipt["success"] and receipt["view_name"] == name
    assert [r["params"] for r in revit.requests if r["method"] == "activate_view_in_revit"] == [{"name": name}]


def test_host_imports_only_the_harness_embed_api():
    for path in Path("backend").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            else:
                continue
            for module in modules:
                if module.split(".")[0] == "revit_harness":
                    assert module == "revit_harness.embed", (path, node.lineno, module)


def test_backend_uses_only_public_service_methods():
    methods = {"has_thread", "has_pending_card", "thread_start", "turn_start", "approval_respond",
               "awaiting_designer", "any_awaiting_designer"}
    internals = {"threads", "find_session", "ready_card", "pending_form"}
    for path in Path("backend").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute):
                assert node.attr not in internals, (path, node.lineno, node.attr)
                receiver = node.value
                name = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", None)
                if name in {"service", "Service"}:
                    assert node.attr in methods, (path, node.lineno, node.attr)
                assert name not in {"harness", "Harness"}, (path, node.lineno, node.attr)


@pytest.mark.parametrize("decision", ["approve", "decline"])
def test_stale_tab_cannot_decide_the_replacement_card(local_chat, model, revit, decision):
    first = {**HEADERS, "User-Agent": "designer-tab-a"}
    second = {**HEADERS, "User-Agent": "designer-tab-b"}
    propose(model, "Roof")
    sid, frames = start(local_chat, "Create level Roof at 6000 mm", first)
    card_a, = events(frames, "spec")
    propose(model, "Mezzanine")
    _, frames = start(local_chat, "Create level Mezzanine at 6000 mm", second, session_id=sid)
    card_b, = events(frames, "spec")
    assert card_a["card_id"] != card_b["card_id"]
    before = len(revit.requests)
    stale = decide(local_chat, sid, decision, card_a["card_id"], first)
    frames = sse(stale.text)
    assert stale.status_code == 200 and [name for name, _ in frames] == ["error", "done"]
    error, = events(frames, "error")
    assert error["code"] == "card_changed" and error["pending"] is True
    assert len(revit.requests) == before
    accepted = decide(local_chat, sid, "approve", card_b["card_id"], second)
    receipt, = events(sse(accepted.text), "execution")
    assert receipt["success"]
    writes = [r["params"]["code"] for r in revit.requests if "Level.Create(" in r["params"].get("code", "")]
    assert len(writes) == 1 and "Mezzanine" in writes[0]


def test_changed_pack_default_retires_card_before_execution(local_chat, model, revit):
    tool = "label_view_fixture"
    label = {"name": "label", "type": "string", "source": "designer", "required": False, "default": "Draft"}
    pack = {"name": tool, "description": "Label the view", "code": 'return "{label}";', "parameters": [label]}
    assert local_chat.post("/api/v1/bridge/solidify", json=pack).status_code == 200
    model.turns.append(tool_turn(("run", {"tool": tool, "params": {}, "task": "Label the view"})))
    sid, frames = start(local_chat, "Label the view")
    card, = events(frames, "spec")
    assert card["spec"]["omitted_defaults"] == {"label": "Draft"} and card["spec"]["card_hint"] == ""
    assert card["card"] == f'Task: Label the view\nTool: {tool} (run_tool)\nParameters: none\nPack defaults: label="Draft"'

    changed = local_chat.put(f"/api/v1/bridge/tools/{tool}", json={"parameters": [{**label, "default": "Final"}]})
    assert changed.status_code == 200
    before = len(revit.requests)
    refused = decide(local_chat, sid, "approve", card["card_id"])
    assert refused.status_code == 200
    frames = sse(refused.text)
    assert [name for name, _ in frames] == ["error", "done"]
    error, = events(frames, "error")
    assert error["code"] == "card_changed" and error["pending"] is False
    again = decide(local_chat, sid, "approve", card["card_id"])
    assert again.status_code == 422 and again.json()["error"] == "not_ready"
    assert len(revit.requests) == before


def test_spec_event_carries_the_normalized_task(local_chat, model):
    model.turns.append(tool_turn(("run", {"tool": "create_level", "params": {"name": "Roof", "elevation": 6000},
                                         "task": "Create\n  level\t" + "A" * 300})))
    sid, frames = start(local_chat, "Create level Roof at 6000 mm")
    card, = events(frames, "spec")
    expected = "Create level " + "A" * 284 + "..."
    assert card["spec"]["task"] == expected
    assert card["card"].splitlines()[0] == "Task: " + expected
    accepted = decide(local_chat, sid, "approve", card["card_id"])
    receipt, = events(sse(accepted.text), "execution")
    assert receipt["success"]


def test_approval_requires_card_id(local_chat, model, revit):
    propose(model, "Roof")
    sid, frames = start(local_chat, "Create level Roof at 6000 mm")
    before = len(revit.requests)
    reply = local_chat.post(f"/api/chat/{sid}/approval", headers=HEADERS, json={"decision": "approve"})
    assert reply.status_code == 422 and reply.json()["error"] == "invalid_args"
    assert len(revit.requests) == before
    assert decide(local_chat, sid, "decline", events(frames, "spec")[0]["card_id"]).is_success


def test_empty_thread_exists_before_its_first_turn(local_chat, model):
    pool = local_chat.app.state.chat_scopes
    scope = pool.acquire(None)
    sid = local_chat.portal.call(scope.service.thread_start)["thread_id"]
    pool.release(scope)
    refused = decide(local_chat, sid, "approve", "no-card")
    assert refused.status_code == 422 and refused.json()["error"] == "not_ready"
    model.turns.append(text_turn("Hello"))
    assert start(local_chat, "First turn", session_id=sid)[0] == sid


def test_sessions_full_reaches_the_browser_before_streaming(local_chat, model):
    pool = local_chat.app.state.chat_scopes
    scope = pool.acquire(None)
    try:
        with ExitStack() as active_turns:
            # Each held turn makes its session ineligible for harness eviction.
            for _ in range(300):
                sid = local_chat.portal.call(scope.service.thread_start)["thread_id"]
                active_turns.enter_context(scope.service.harness.find_session(sid).bridge_turn)
            reply = local_chat.post("/api/chat", headers={**HEADERS, "Accept-Language": "zh"}, json={"message": "Hi"})
    finally:
        pool.release(scope)
    assert reply.status_code == 503 and reply.json() == {"error": "sessions_full", "message": "主机繁忙, 请稍后重试."}
    assert not model.requests


def test_local_service_worker_inherits_request_and_logs_usage(local_chat, model, monkeypatch, caplog):
    original = WebModels.resolve
    seen = []
    caller = []
    after_response = []
    dispatch = local_chat.app.middleware_stack

    async def observe_cleanup(scope, receive, send):
        await dispatch(scope, receive, send)
        after_response.append((asyncio.current_task(), model_request.get(None)))

    monkeypatch.setattr(local_chat.app, "middleware_stack", observe_cleanup)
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
    assert after_response == [(caller[0], None)]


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
            sessions.append((sid, events(frames, "spec")[0]["card_id"]))
        (north, north_card), (south, south_card) = sessions
        assert north != south
        model.turns.append(text_turn("No card"))
        second, _ = start(client, "Read project information", {**HEADERS, **a})
        assert decide(client, second, "approve", north_card, a).status_code == 422
        assert decide(client, north, "approve", north_card, b).status_code == 404
        assert decide(client, "unknown-thread", "approve", north_card, a).status_code == 404
        assert client.post("/api/chat", json={"message": "yes", "session_id": north}, headers=b).status_code == 404
        _, frames = start(client, "yes", {**HEADERS, **a}, session_id=north)
        assert not events(frames, "execution")
        assert all(not any("Level.Create(" in code for code in history) for history in calls.values())
        result = decide(client, north, "approve", north_card, a)
        frames = sse(result.text)
        assert result.headers["x-session-id"] == north and frames[-1][0] == "done"
        receipt, = events(frames, "execution")
        report = tokens(frames)
        assert receipt["evidence_id"] and receipt["validation"]["checks"]
        for check in receipt["validation"]["checks"]:
            assert report.count(check["name"] + ":") == 1
        record = bridge.get_ledger().get(receipt["evidence_id"])
        assert a["X-Device-Id"] in str(record) and "designer:app:web" in str(record)
        assert decide(client, north, "approve", north_card, a).status_code == 422
        assert sum("Level.Create(" in c for c in calls["North"]) == 1
        assert decide(client, south, "decline", south_card, b).is_success
        assert decide(client, south, "approve", south_card, b).status_code == 422
        assert not any("Level.Create(" in c for c in calls["South"])


@pytest.mark.parametrize("path,body", [("/api/chat", {"message": "hello"}), ("/api/chat/other/approval", {"decision": "approve", "card_id": "other-card"})])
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


@pytest.mark.parametrize("pending", ["spec", "questions"])
@pytest.mark.parametrize("idle_seconds", [7200, 0])
def test_idle_scope_awaiting_designer_is_evicted_last(local_chat, model, pending, idle_seconds):
    pool = local_chat.app.state.chat_scopes = Scopes(cap=2)
    model.turns.append(text_turn("Hi"))
    start(local_chat, "Hello")
    if pending == "spec":
        propose(model, "Roof")
        message = "Create level Roof at 6000 mm"
    else:
        model.turns.append(tool_turn(("ask", {"questions": [{"id": "level", "text": "Which level?",
            "options": [{"label": name, "value": name} for name in ("L1", "L2")]}]})))
        message = "Choose a level"
    _, frames = start(local_chat, message)
    assert events(frames, pending)
    pool.release(pool.acquire("idle"))
    pool.idle_seconds = idle_seconds
    pool.acquire("active")
    assert set(pool.entries) == {None, "active"}
    pool.acquire("new")
    assert set(pool.entries) == {"new", "active"}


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


@pytest.mark.parametrize("header", ["X-LLM-Model", "X-LLM-Base-Url"])
def test_browser_key_in_model_headers_is_refused(local_chat, model, header):
    key = HEADERS["X-LLM-Key"]
    headers = {**HEADERS, header: HEADERS[header] + "/" + key}
    resp = local_chat.post("/api/chat", json={"message": "Read"}, headers=headers)
    assert (resp.status_code, resp.json()) == (400, {"error": "invalid_args",
        "message": "Model names and endpoints must not contain the API key."})
    assert key not in resp.text and not model.requests
    store = get_log_store()
    assert store.query()["items"] == []
    with closing(store._conn()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 0


@pytest.mark.parametrize("agent", ["fixture-browser", "browser/" + HEADERS["X-LLM-Key"]])
def test_interaction_redacts_user_input_and_records_agent(local_chat, model, agent):
    key = HEADERS["X-LLM-Key"]
    model.turns.append(text_turn("Acknowledged"))
    sid, frames = start(local_chat, "Message containing " + key, {**HEADERS, "User-Agent": agent})
    store = get_log_store()
    row, = store.query()["items"]
    assert row["user_input"] == "[redacted]"
    assert row["user_agent"] == ("[redacted]" if key in agent else agent)
    assert key not in repr((frames, row, store.calls_of_session(sid)))


def test_chat_reports_model_errors_as_an_sse_event(local_chat, model):
    model.transport = httpx.MockTransport(lambda _: httpx.Response(401, text="private provider diagnostic"))
    resp = local_chat.post("/api/chat", json={"message": "Read"}, headers=HEADERS)
    frames = sse(resp.text)
    assert resp.status_code == 200 and [name for name, _ in frames] == ["stage", "stage", "error", "done"]
    detail = "Model endpoint returned HTTP 401"
    assert events(frames, "error") == [{"detail": detail, "code": "turn_error"}]
    store = get_log_store()
    row, = store.query()["items"]
    assert row["status"] == "error: " + detail and row["assistant_output"] == ""
    assert store.stats()["total"] == store.stats()["errors"] == 1


def test_idle_scope_keeps_pending_card_for_two_hours(local_chat, model, monkeypatch):
    from backend import chat_service
    monkeypatch.setattr(chat_service, "monotonic", lambda: 0)
    propose(model, "Roof")
    sid, frames = start(local_chat, "Create level Roof at 6000 mm")
    assert events(frames, "spec")[0]["reconcile"]["ready"]
    monkeypatch.setattr(chat_service, "monotonic", lambda: 7199)
    assert decide(local_chat, sid, "decline", events(frames, "spec")[0]["card_id"]).status_code == 200


@pytest.mark.parametrize("elapsed", [7199, 7200])
def test_plain_conversation_scope_expires_at_two_hours(local_chat, model, monkeypatch, elapsed):
    from backend import chat_service
    monkeypatch.setattr(chat_service, "monotonic", lambda: 0)
    model.turns.append(text_turn("Hello"))
    sid, frames = start(local_chat, "Hi")
    assert tokens(frames) == "Hello" and not events(frames, "spec")

    monkeypatch.setattr(chat_service, "monotonic", lambda: elapsed)
    model.turns.append(text_turn("Welcome back"))
    reply = local_chat.post("/api/chat", headers=HEADERS, json={"message": "Continue", "session_id": sid})
    if elapsed == 7199:
        assert reply.status_code == 200 and reply.headers["x-session-id"] == sid
        assert tokens(sse(reply.text)) == "Welcome back"
    else:
        assert reply.status_code == 404 and reply.json()["error"] == "unknown_session"


@pytest.mark.parametrize("approval", [False, True])
def test_expired_session_returns_unknown_session(local_chat, model, approval):
    model.turns.append(text_turn("Hello"))
    sid, _ = start(local_chat, "Hi")
    local_chat.app.state.chat_scopes.entries.clear()
    resp = (decide(local_chat, sid, "approve", "expired-card") if approval else
            local_chat.post("/api/chat", headers=HEADERS, json={"message": "Continue", "session_id": sid}))
    assert resp.status_code == 404 and resp.json()["error"] == "unknown_session"


@pytest.mark.parametrize("source,field", [("error", "code"), ("error", "error"), ("exception", "error"),
                                         ("turn_completed", "code"), ("turn_completed", "refusal")])
@pytest.mark.parametrize("code", ["card_changed", "a" * 64, "a" * 65, "bad-code", "BAD", [], "ok\n"])
def test_wire_projects_only_a_short_machine_code(source, field, code):
    async def frames():
        if source == "exception":
            raise HarnessError(409, code, "private-message")
        yield {"event": source, "data": {field: code, "state": "error", "detail": "Event detail",
                                         "text": "private-report", "extra": "private-extra"}}

    async def collect():
        return sse("".join([chunk async for chunk in chat_api.wire(frames())]))

    expected = {"detail": "Event detail" if source == "error" else "The turn could not be completed."}
    if code in ("card_changed", "a" * 64):
        expected["code"] = code
    assert asyncio.run(collect()) == [("error", expected), ("done", None)]


@pytest.mark.parametrize("event,detail,code", [
    ({"detail": "Provider failure"}, "Provider failure", "turn_error"),
    ({"detail": "Invalid card", "error": "invalid_spec"}, "Invalid card", "invalid_spec"),
    ({"detail": "invalid_spec", "error": "invalid_spec"}, "The turn could not be completed.", "invalid_spec"),
])
def test_error_and_terminal_snapshot_produce_one_failure(event, detail, code):
    async def frames():
        yield {"event": "error", "data": event}
        yield {"event": "turn_completed", "data": {"state": "error", "code": "turn_error", "text": "private-report"}}

    async def collect():
        return sse("".join([chunk async for chunk in chat_api.wire(frames())]))

    assert asyncio.run(collect()) == [("error", {"detail": detail, "code": code}), ("done", None)]


def test_selection_omission_reaches_page_if_harness_fails_before_context():
    async def frames():
        yield {"event": "turn_completed", "data": {"state": "error", "code": "revit_unreachable"}}

    async def collect():
        return sse("".join([chunk async for chunk in chat_api.wire(frames(), selection_omitted=True)]))

    assert asyncio.run(collect()) == [("context", {"selection_omitted": True}),
        ("error", {"detail": "The turn could not be completed.", "code": "revit_unreachable"}), ("done", None)]


def test_unexpected_stream_exception_is_logged_and_generic(local_chat, model, monkeypatch, caplog):
    message = "Private request text"
    key = HEADERS["X-LLM-Key"]

    async def broken(*args, **kwargs):
        raise RuntimeError(message + key)
        yield  # make this a stream

    monkeypatch.setattr(Service, "turn_start", broken)
    resp = local_chat.post("/api/chat", headers=HEADERS, json={"message": message})
    assert sse(resp.text) == [("error", {"detail": "The turn could not be completed."}), ("done", None)]
    assert any(r.name == chat_api.__name__ and r.exc_info for r in caplog.records)
    assert message not in caplog.text and key not in caplog.text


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
        assert decide(client, sid, "approve", events(frames, "spec")[0]["card_id"], admin).status_code == 429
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
