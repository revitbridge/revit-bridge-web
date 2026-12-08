"""Scripted provider, SSE reader and a paired add-in for HTTP integration tests."""
from contextlib import contextmanager, nullcontext
import json
from threading import Thread

import anyio
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from backend.config import get_settings
from tests.fake_model import FakeModel
from tests.fake_revit import model_handler
from tests.test_devices import connect
from tests.test_api_v1 import B

HEADERS = {"X-LLM-Base-Url": "https://model.example/v1", "X-LLM-Model": "fake-1", "X-LLM-Key": "fake-browser-password"}


@pytest.fixture
def model(monkeypatch):
    """Route the host's httpx client to a scripted model; tests append turns to ``fake.turns``."""
    fake = FakeModel([])
    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = fake.transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    return fake


def sse(text: str) -> list[tuple[str, object]]:
    """SSE frames as (event, payload): ("", "token") for reply text, ("spec", {...}) and so on."""
    frames = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event, data = "", None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if data == "[DONE]":
            frames.append(("done", None))
        else:
            frames.append((event, json.loads(data)))
    return frames


def tokens(frames) -> str:
    return "".join(p for e, p in frames if e == "" and isinstance(p, str))


def events(frames, name):
    return [p for e, p in frames if e == name]


@contextmanager
def relay_device(client, handler=None):
    pair = client.post(B + "/devices/pair", json={}).json()
    token = client.post(B + "/devices/redeem", json={"code": pair["code"], "addin_version": "test"}).json()["device_token"]
    respond = handler or model_handler()
    with connect(client, pair["device_id"], token) as ws:
        def run():
            try:
                while True:
                    request = ws.receive_json()
                    ws.send_json(respond(request))
            except (WebSocketDisconnect, anyio.ClosedResourceError, anyio.EndOfStream, RuntimeError, KeyError):
                return
        thread = Thread(target=run, daemon=True)
        thread.start()
        try:
            yield {"X-Device-Id": pair["device_id"], "X-Device-Key": pair["browser_key"]}
        finally:
            ws.close()
    thread.join(2)


def post_chat(client, *, json, headers=None):
    if not get_settings().cloud:
        return client.post("/api/chat", json=json, headers=headers)
    with (nullcontext() if client.portal else client), relay_device(client) as device:
        return client.post("/api/chat", json=json, headers={**device, **(headers or {})})
