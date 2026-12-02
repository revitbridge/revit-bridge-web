import json

import httpx
import pytest

from backend.api import chat
from backend.api.model_tools import ToolOutcome
from backend.harness.handoffs import FROM_HOST
from backend.llm import MEMORY_VALUE_MAX, ProviderMemory, ToolCall, clean_surrogates
from backend.session import get_session_store
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.looker_model import looker_model, model, reviewer_model, scout_model
from tests.test_auto_run import wall
from tests.test_host_loop import HEADERS, events, sse, tokens
from tests.test_looker import add_capture, configured as pictured
from tests.test_models_file import keys as looker_keys
from tests.test_provider_compat import (
    REASONING, app_client, call_item, keys as provider_keys, message_item, models_text, provider, reply,
)
from tests.test_reviewer import configured as reviewed
from tests.test_roles import OK, ROUTING_QUERY, client, user_text
from tests.test_scout import ROUTING, configured as scouted


# FakeModel JSON-encodes each delta, putting the escape \ud800 on the wire.
BAD = "Level \ud800"
FIXED = "Level \ufffd"


def turn(client, *, headers=HEADERS, **body):
    response = client.post("/api/chat", headers=headers, json=body)
    assert response.status_code == 200, response.content
    frames = sse(response.content.decode("utf-8", errors="strict"))
    assert not events(frames, "error") and frames[-1] == ("done", None), frames
    return response.headers["X-Session-Id"], frames


def followup(client, model, sid, *, analyst=False, headers=HEADERS, **body):
    if analyst:
        model.script("analyst", json_turn(ROUTING_QUERY))
    model.script("planner", text_turn("Still here."))
    same, frames = turn(client, session_id=sid, message="And then?", headers=headers, **body)
    assert same == sid and tokens(frames) == "Still here."


def test_clean_surrogates_preserves_unicode_and_identity():
    for text in ["", "A literal \\ud800", "A plan \U0001f4d0", json.loads(r'"\ud83d\udcd0"')]:
        assert clean_surrogates(text) is text
    assert clean_surrogates("\ud800x\udfff\U00010000") == "\ufffdx\ufffd\U00010000"


@pytest.mark.parametrize("inner_escape", [False, True])
def test_analyst_note(client, revit, model, inner_escape):
    routing = {"route": "query", "note": BAD}
    model.script("analyst", text_turn(json.dumps(routing, ensure_ascii=inner_escape)))
    model.script("planner", text_turn("Ready."))
    sid, _ = turn(client, message="Hello")
    handoff = user_text(model.requests_of("planner")[0])
    assert FIXED in handoff
    followup(client, model, sid, analyst=True)
    assert {"role": "user", "content": handoff} in model.last_messages()


def test_planner_text(client, revit, model):
    model.script("analyst", json_turn(ROUTING_QUERY))
    model.script("planner", text_turn(BAD))
    sid, frames = turn(client, message="Where?")
    assert tokens(frames) == FIXED
    followup(client, model, sid, analyst=True)
    assert {"role": "assistant", "content": FIXED} in model.last_messages()


@pytest.mark.parametrize("inner_escape", [False, True])
def test_planner_tool_argument(client, revit, model, inner_escape):
    args = json.dumps({"kind": BAD}, ensure_ascii=inner_escape)
    model.script("analyst", json_turn(ROUTING_QUERY))
    model.script("planner", {"tool_calls": [{"name": "query", "raw": args}]}, text_turn("Ready."))
    sid, frames = turn(client, message="Check levels")
    assert events(frames, "tool")[0]["args"] == {"kind": FIXED}
    followup(client, model, sid, analyst=True)


def test_supervisor_report(client, revit, model):
    model.script("supervisor", json_turn({"verdict": "done", "report": BAD}))
    sid, frames = turn(client, execution=OK)
    assert tokens(frames) == FIXED
    followup(client, model, sid, analyst=True)
    assert FIXED in user_text(model.requests_of("planner")[-1])


def test_reviewer_note(env, tmp_path, revit, reviewer_model):
    client = reviewed(env, tmp_path)
    reviewer_model.script("planner", wall(), text_turn("Card ready."))
    reviewer_model.script("reviewer", json_turn({"verdict": "pass", "note": BAD}))
    sid, frames = turn(client, message="Build a wall")
    assert events(frames, "review") == [{"verdict": "pass", "note": FIXED}]
    followup(client, reviewer_model, sid)


def test_scout_answer(env, tmp_path, revit, scout_model):
    client = scouted(env, tmp_path)
    scout_model.script("analyst", json_turn(ROUTING))
    scout_model.script("scout", json_turn({"facts": [{"need": "level names", "answer": BAD}], "missing": []}))
    scout_model.script("planner", text_turn("Found it."))
    sid, _ = turn(client, message="Find the levels")
    assert FIXED in user_text(scout_model.requests_of("planner")[0])
    followup(client, scout_model, sid, analyst=True)


def test_looker_description(looker_keys, tmp_path, looker_model):
    client = pictured(looker_keys, tmp_path)
    session = get_session_store().get_or_create()
    picture = add_capture(session)
    looker_model.script("looker", text_turn(BAD))
    looker_model.script("planner", text_turn("Seen."))
    sid, _ = turn(client, session_id=session.session_id, message="Describe it", headers={})
    assert FIXED in user_text(looker_model.requests_of("planner")[0])
    followup(client, looker_model, sid, headers={}, hidden_captures=[picture])


def test_designer_message_is_rejected_before_history(client, revit, model):
    session = get_session_store().get_or_create()
    response = client.post("/api/chat", headers={**HEADERS, "Content-Type": "application/json"},
                           content=json.dumps({"session_id": session.session_id, "message": BAD}))
    assert response.status_code == 422 and response.json()["detail"][0]["type"] == "string_unicode"
    assert not model.requests and not session.history
    followup(client, model, session.session_id, analyst=True)


def test_package_name_in_tool_result(client, revit, model, monkeypatch):
    async def read(*args):
        return ToolOutcome({"level": BAD}, read_tool="query")
    monkeypatch.setattr(chat, "call_tool", read)
    model.script("analyst", json_turn(ROUTING_QUERY))
    model.script("planner", tool_turn(("query", {"kind": "levels"})), text_turn("Read it."))
    sid, frames = turn(client, message="Read levels")
    assert events(frames, "tool")[-1]["read"]["result"] == {"level": FIXED}
    followup(client, model, sid, analyst=True)
    stored = [m["content"] for m in model.last_messages() if m["role"] == "tool"]
    assert [json.loads(text) for text in stored] == [{"level": FIXED}]


def test_marked_tool_result_keeps_the_replacement_in_quoted_json(client, revit, model, monkeypatch):
    async def listing(*args):
        return ToolOutcome([{"description": FROM_HOST, "label": BAD}])
    monkeypatch.setattr(chat, "call_tool", listing)
    model.script("analyst", json_turn({"route": "tool", "note": "Find a tool."}))
    model.script("planner", tool_turn(("list_tools", {})), text_turn("Found it."))
    sid, _ = turn(client, message="List tools")
    followup(client, model, sid, analyst=True)
    stored, = [m["content"] for m in model.last_messages() if m["role"] == "tool"]
    assert FROM_HOST not in stored and json.loads(stored)[0]["label"] == FIXED


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_request_encoding_failure_closes_stage(provider_keys, tmp_path, provider, api):
    client = app_client(provider_keys, tmp_path, models_text(main=f", api: {api}"))
    session = get_session_store().get_or_create()
    session.add_message("user", BAD)
    response = client.post("/api/chat", json={"message": "Hello", "session_id": session.session_id})
    frames = sse(response.content.decode("utf-8"))
    assert [s["status"] for s in events(frames, "stage")] == ["start", "end"]
    assert frames[-1] == ("error", {"detail": "Cannot encode model request"})
    assert not provider.sent


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_call_fields_and_provider_replay(provider_keys, tmp_path, provider, api):
    client = app_client(provider_keys, tmp_path, models_text(main=f", api: {api}"))
    raw = json.dumps({"level": BAD}, ensure_ascii=False)
    if api == "responses":
        item = {**call_item("tool\ud800", {}, "id\ud800"), "arguments": raw}
        output = reply({**REASONING, "encrypted_content": BAD}, message_item(BAD), item)
        provider.replies += [httpx.Response(200, content=json.dumps(output)), reply(message_item("Ready."))]
    else:
        provider.chat.script("single", {"content": BAD, "tool_calls": [
            {"name": "tool\ud800", "id": "id\ud800", "raw": raw, "extra": {"signature": [BAD]}}]}, text_turn("Ready."))
    _, frames = turn(client, message="Hello", headers={})
    assert tokens(frames) == FIXED + "Ready."
    assert events(frames, "tool")[0]["name"] == "tool\ufffd"
    assert events(frames, "tool")[0]["args"] == {"level": FIXED}
    body = provider.sent[-1]["body"]
    if api == "responses":
        calls = [i for i in body["input"] if i.get("type") == "function_call"]
        assert calls == [{"type": "function_call", "call_id": "id\ufffd", "name": "tool\ufffd",
                          "arguments": json.dumps({"level": FIXED}, ensure_ascii=False)}]
        assert not any(i.get("type") == "reasoning" for i in body["input"])
    else:
        call, = next(m["tool_calls"] for m in body["messages"] if m.get("tool_calls"))
        assert call["id"] == "id\ufffd" and "signature" not in call


def test_unencodable_memory_is_unusable_even_with_a_larger_size_limit():
    memory = ProviderMemory(value_max=MEMORY_VALUE_MAX * 2)
    call = ToolCall("id", "query", "{}")
    memory.remember("provider", call, [{"nested": {BAD: "value"}}])
    assert memory.recall("provider", call.as_message_part()) is None
    memory.remember("provider", call, {"signature": "later"})
    assert memory.recall("provider", call.as_message_part()) is None
