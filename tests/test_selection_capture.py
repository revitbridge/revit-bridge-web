"""Designer interaction through the HTTP chat/bridge routes, a fake add-in and a fake model."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time

import pytest
from fastapi import Request
from revit_bridge import list_host_functions
from revit_bridge.capabilities import ToolStore

from backend.api import bridge
from backend.log_store import get_log_store
from backend.models_file import reset_models
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.fake_revit import FakeRevit
from tests.test_api_v1 import B, confirm, spec_for
from tests.chat_helpers import HEADERS, events, model, sse, tokens
from tests.test_mentions import picker
from tests.test_models_file import ONE_MODEL

WATCH = f"{B}/watch-selection"
WATCH_ARGS = {"session_id": "tab", "watch_id": "watch", "mode": "single", "timeout_s": 4}
STATE = "get_selection_state_in_revit"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jCowAAAAASUVORK5CYII="


def native(fake, commands):
    original = fake.handler

    def handler(req):
        name = req["method"]
        if name == "get_bridge_capabilities":
            return FakeRevit.ok(req["id"], {"protocol": "1", "methods": ["send_code_to_revit", *commands]})
        if name in commands:
            return FakeRevit.ok(req["id"], commands[name](req["params"]))
        return original(req)
    fake.handler = handler


def select_one(picker, changed=False):
    row = {"id": 93, "name": "Wall", "category": "OST_Walls", "shown": "Walls", "level": "L1"}
    picker.update(elements=[row], selection=[row])
    def state(args):
        initial = args.get("focus")
        return {"count": 0 if initial else 1, "stamp": "start" if initial else "selected",
                "document_id": "other" if changed and not initial else "fake-document"}
    native(picker["fake"], {STATE: state})


def test_watch_unsupported(client, picker):
    assert client.post(WATCH, json=WATCH_ARGS).json()["error"] == "unsupported_addin"


def test_watch_terminal_states(client, picker):
    select_one(picker, changed=True)
    assert client.post(WATCH, json={**WATCH_ARGS, "timeout_s": .06}).json() == {"timed_out": True}
    assert client.post(WATCH, json=WATCH_ARGS).json() == {"document_changed": True}


@pytest.mark.parametrize("mode", ["multiple", "box"])
def test_settled_watch_applies_category(client, picker, mode):
    select_one(picker)
    page = client.post(WATCH, json={**WATCH_ARGS, "mode": mode, "category": "OST_Doors"}).json()
    assert page["filtered_out"] == 1 and page["items"] == [] and page["total"] == 0


def test_unreachable_watch(client):
    response = client.post(WATCH, json=WATCH_ARGS)
    assert response.status_code == 503 and response.json()["error"] == "revit_unreachable"


def test_duplicate_and_cancel_stop_polling(client, revit):
    polled = threading.Event()
    def unchanged(args):
        if not args.get("focus"):
            polled.set()
        return {"count": 0, "stamp": "empty", "document_id": "doc"}
    native(revit, {STATE: unchanged})
    with ThreadPoolExecutor(1) as worker:
        watching = worker.submit(client.post, WATCH, json=WATCH_ARGS)
        assert polled.wait(3)
        assert client.post(WATCH, json={**WATCH_ARGS, "watch_id": "other"}).status_code == 409
        other = client.post(WATCH, json={**WATCH_ARGS, "session_id": "other", "timeout_s": .06})
        assert other.status_code == 409 and "device" in other.json()["message"]
        client.delete(f"{WATCH}/other/watch")
        client.delete(f"{WATCH}/tab/other")
        assert not watching.done()
        assert client.delete(f"{WATCH}/tab/watch").status_code == 200
        assert watching.result(2).json() == {"cancelled": True}
    count = len(revit.requests)
    time.sleep(.45)
    assert len(revit.requests) == count
    focus = [r["params"].get("focus", False) for r in revit.requests if r["method"] == STATE]
    assert len(focus) >= 2 and focus == [True, *([False] * (len(focus) - 1))]


def test_rate_limited_watch_never_polls(make_client, env, revit):
    env.setenv("CHAT_RATE_LIMIT", "1")
    with make_client() as client:
        assert client.post(f"{B}/spec/confirm", json={"spec": {"task": "x"}}).status_code == 422
        response = client.post(WATCH, json=WATCH_ARGS)
        assert response.status_code == 429 and response.json()["error"] == "rate_limited"
        assert not revit.requests


def test_disconnect_cancels_package_coroutine(client, revit):
    called = threading.Event()
    def unchanged(args):
        called.set()
        return {"count": 0, "stamp": "empty", "document_id": "doc"}
    native(revit, {STATE: unchanged})
    async def disconnect():
        assert await asyncio.to_thread(called.wait, 2)
        return {"type": "http.disconnect"}
    async def run():
        req = Request({"type": "http", "app": client.app}, disconnect)
        assert await bridge.watch_selection(bridge.WatchRequest(**WATCH_ARGS), req) == {"cancelled": True}
        count = len(revit.requests)
        await asyncio.sleep(.45)
        assert count == len(revit.requests) and not client.app.state.selection_watches
    asyncio.run(run())


def test_watch_discards_cross_session_assistant_write(client, revit, monkeypatch):
    native(revit, {STATE: lambda _: {"count": 1, "stamp": "host", "document_id": "doc"}})

    async def observe(executor, mode, category, timeout_s):
        await bridge.device_selection().mark_write(executor.client)
        return {"items": [{"id": 22}]}

    monkeypatch.setattr(bridge.RevitQueryExecutor, "watch_selection", observe)
    response = client.post(WATCH, json={**WATCH_ARGS, "session_id": "first"})
    assert response.status_code == 409 and response.json()["error"] == "selection_changed"
    assert client.get(B + "/selection-state").json()["assistant_set"]


def test_other_tabs_cannot_poll_during_a_stream_or_watch(client, revit):
    native(revit, {STATE: lambda _: {"count": 0, "stamp": "empty", "document_id": "doc"}})
    state = bridge.device_selection()
    state.streams = 1
    assert client.get(B + "/selection-state").status_code == 409
    state.streams = 0
    client.app.state.selection_watches["local"] = ("tab", "watch", None)
    assert client.get(B + "/selection-state").status_code == 409
    assert not revit.requests


def test_confirmed_selector_marks_device_before_a_chat_receipt(local_env, make_client, picker, model):
    from tests.test_deploy_mode import LOCAL
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    client = make_client(**LOCAL)
    select_one(picker)
    params = {"element_ids": "93"}
    token = confirm(client, spec_for("select_elements", **params))
    result = client.post(f"{B}/tools/select_elements/run", json={"params": params, "token": token})
    assert result.json()["success"], result.text
    current = client.get(B + "/selection-state").json()
    assert current["assistant_set"] is True
    model.turns.append(text_turn("Ready"))
    response = client.post("/api/chat", headers=HEADERS, json={"message": "Look here", "current_selection": current})
    assert response.is_success and not events(sse(response.text), "context") and model.requests


def test_tabs_share_backoff_after_a_failed_state_read(client, revit):
    native(revit, {STATE: lambda _: {"invalid": True}})
    for _ in range(2):
        response = client.get(B + "/selection-state")
        assert response.status_code == 503 and response.json()["error"] == "selection_unavailable"
    assert [r["method"] for r in revit.requests] == [STATE]

def test_large_selection_supplies_observed_count_without_partial_ids(local_env, make_client, picker, model):
    from tests.test_chat import start
    from tests.test_deploy_mode import LOCAL
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    native(picker["fake"], {STATE: lambda _: {"count": 350, "stamp": "large", "document_id": "fake-document"}})
    with make_client(**LOCAL) as client:
        state = client.get(B + "/selection-state").json()
        model.turns.append(text_turn("Ready"))
        _, frames = start(client, "Hello", current_selection=state)
        metadata, = events(frames, "context")
        assert not metadata["elements"] and "350 elements" in str(model.requests[-1]["messages"])
