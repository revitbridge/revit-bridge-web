import json
from types import SimpleNamespace

import pytest
from revit_bridge.mentions import mention_block

from backend import roles
from backend.api import chat
from backend.api.model_tools import TOOL_DEFINITIONS
from backend.log_store import get_log_store
from backend.plans import Plan, Step
from backend.session import get_session_store
from backend.workflow_run import WorkflowRun
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.scout_model import model, reviewer_model, scout_model
from tests.test_chat_modes import host
from tests.test_harness_profiles import write_harness
from tests.test_host_loop import HEADERS, events, sse, tokens
from tests.test_mentions import L2, picker
from tests.test_models_file import MIXED, keys, write_models
from tests.test_multi_step import request
from tests.test_provider_compat import LIMIT
from tests.test_roles import DONE, OK, user_text
from tests.test_workflows import definition


NEEDS = ["level names", "grid names"]
ROUTING = {"route": "query", "facts_needed": NEEDS, "note": "Check the model."}
FACTS = {"facts": [{"need": NEEDS[0], "answer": "L1 and L2"}], "missing": [NEEDS[1]]}
SCOUT_PREFIX = f"Scout's facts {roles.FROM_HOST}: "


def configured(env, tmp_path, switch=True, **fields):
    profile = {"base": "roles_analyst", **fields}
    if switch is not None:
        profile["roles"] = {"scout": switch}
    write_harness(tmp_path, {"research": profile}, default="research")
    return host(env, local=True)


@pytest.mark.parametrize("case,expected", [
    ("empty", ["analyst", "planner"]), ("chat", ["analyst"]), ("none", ["analyst"]),
    ("fallback", ["analyst", "analyst", "planner"]), ("off", ["analyst", "planner"]),
    ("execution", ["supervisor"]), ("workflow_step", ["analyst", "planner"]),
])
def test_skipped_scout_keeps_model_requests_and_stream_bytes(env, tmp_path, scout_model, case, expected):
    env.setattr(chat, "time", SimpleNamespace(monotonic=lambda: 10.0))
    model = scout_model
    runs = []
    for switch in (None, case != "off"):
        client = configured(env, tmp_path, switch)
        session = get_session_store().get_or_create()
        session.digests["local"] = "two levels"
        body = {"message": "What levels are there?", "session_id": session.session_id}
        if case == "execution":
            body = {"execution": OK, "session_id": session.session_id}
            model.script("supervisor", json_turn(DONE))
        else:
            routing = dict(ROUTING)
            if case == "workflow_step":
                workflow = WorkflowRun(definition(), "local", True, "Run wall_window.")
                session.plan = Plan(workflow.designer_message, [], "local", id="same-plan",
                                    steps=[Step("wall", "Build wall", "create_wall")], workflow=workflow)
            if case in ("chat", "none"):
                routing["route"] = case
            if case == "empty":
                routing["facts_needed"] = []
            if case == "fallback":
                model.script("analyst", text_turn("invalid"), text_turn("still invalid"))
            else:
                model.script("analyst", json_turn(routing))
            if "planner" in expected:
                model.script("planner", text_turn("Ready."))
        start = len(model.requests)
        response = client.post("/api/chat", json=body, headers=HEADERS)
        assert response.status_code == 200 and sse(response.text)[-1][0] == "done"
        assert model.roles[start:] == expected
        runs.append((response.content, json.dumps(model.requests[start:]).encode()))
    assert runs[0] == runs[1]


@pytest.mark.parametrize("route", ["query", "tool"])
def test_found_facts_and_private_tool_rounds(env, tmp_path, picker, scout_model, route):
    client = configured(env, tmp_path)
    session = get_session_store().get_or_create()
    session.add_message("user", "Earlier planner conversation.")
    model = scout_model
    model.script("analyst", json_turn({**ROUTING, "route": route}))
    read = tool_turn(("query", {"kind": "levels"}), content="Private scout reasoning.")
    read["tool_calls"][0]["extra"] = {"extra_content": {"google": {"thought_signature": "private"}}}
    model.script("scout", read, json_turn(FACTS))
    model.script("planner", text_turn("Ready."))
    _, frames = request(client, session_id=session.session_id, message="Check these levels.",
                        mentions=[{"kind": "level", "id": 2}])
    stages = [(e["role"], e["status"]) for e in events(frames, "stage")]
    assert stages == [(r, status) for r in ("analyst", "scout", "planner") for status in ("start", "end")]
    first, second = model.requests_of("scout")
    system = {"role": "system", "content": chat.host_instructions(role="scout", **chat.ROLE_INSTRUCTIONS)}
    expected_tools = [next(t for t in TOOL_DEFINITIONS if t["function"]["name"] == name)
                      for name in ("get_project_snapshot", "query")]
    designer = "Check these levels.\n\n" + mention_block([L2], "en")
    user = {"role": "user", "content": roles.scout_message(NEEDS, session.digests["local"], designer)}
    assert first["messages"] == [system, user]
    assert second["messages"][:2] == first["messages"]
    for body in (first, second):
        assert json.dumps(body["tools"]) == json.dumps(expected_tools)
        for other in ("analyst", "planner"):
            assert all(chat.build_role_prompt(other) not in m["content"] for m in body["messages"])
        assert "Earlier planner conversation." not in str(body) and "extra_content" not in str(body)
    assert len(session.provider_memory) == 0
    assert all(message not in session.history for message in second["messages"])
    assert all(message["role"] != "tool" and "tool_calls" not in message for message in session.history)
    planner, = model.requests_of("planner")
    routing, facts = user_text(planner).split("\n\n")[-2:]
    assert routing.startswith(roles.ROUTING_PREFIX) and facts == SCOUT_PREFIX + json.dumps(FACTS)
    assert tokens(frames) == "Ready."
    assert [(t["role"], t["name"], t["status"]) for t in events(frames, "tool")] == [
        ("scout", "query", "running"), ("scout", "query", "ok")]
    assert model.roles == ["analyst", "scout", "scout", "planner"]
    assert [u["role"] for u in events(frames, "usage")] == model.roles
    assert [r["role"] for r in get_log_store().calls_of_session(session.session_id)] == model.roles
    start, end = [i for i, (k, v) in enumerate(frames) if k == "stage" and v["role"] == "scout"]
    assert [k for k, _ in frames[start + 1:end]] == ["usage", "tool", "tool", "usage"]


def test_four_tool_rounds_refuse_every_unoffered_call(env, tmp_path, revit, scout_model, monkeypatch):
    client = configured(env, tmp_path)
    async def unexpected(*args):
        pytest.fail("The unoffered tool reached call_tool")
    monkeypatch.setattr(chat, "call_tool", unexpected)
    scout_model.script("analyst", json_turn(ROUTING))
    denied = [tool_turn(("propose_spec", {})) for _ in range(4)]
    denied[-1]["tool_calls"][0]["raw"] = "broken"
    scout_model.script("scout", *denied, json_turn(FACTS))
    scout_model.script("planner", text_turn("Ready."))
    _, frames = request(client, message="Read the model.")
    calls = scout_model.requests_of("scout")
    assert len(calls) == 5 and "tools" not in calls[-1]
    for call in calls[1:]:
        assert call["messages"][0] == calls[0]["messages"][0]
        assert json.loads(call["messages"][-1]["content"])["error"] == "tool_not_offered"
    assert all(json.dumps(call["tools"]) == json.dumps(calls[0]["tools"]) for call in calls[:-1])
    assert [e["status"] for e in events(frames, "tool")] == ["running", "error"] * 4
    assert not events(frames, "spec") and SCOUT_PREFIX in user_text(scout_model.requests_of("planner")[0])


@pytest.mark.parametrize("case", ["all_missing", "missing_model", "unreadable", "provider_error", "resolution_error"])
def test_no_facts_planner_keeps_ordinary_message(keys, tmp_path, revit, scout_model, caplog, case):
    # The analyst and planner still have configured targets when the scout's entry lacks a key.
    mapping = MIXED
    if case == "missing_model":
        mapping = MIXED.replace("analyst: small", "analyst: main") + "  scout: small\n"
        keys.delenv("W5A_FAKE_SMALL_KEY")
    write_models(tmp_path, mapping)
    client = configured(keys, tmp_path, escalate={"scout": "main"})
    scout_model.script("analyst", json_turn(ROUTING))
    scout_model.script("planner", text_turn("Ready."))
    if case == "unreadable":
        scout_model.script("scout", text_turn("invalid"), text_turn("still invalid"))
    elif case == "all_missing":
        scout_model.script("scout", json_turn({"facts": [], "missing": NEEDS}))
    elif case == "resolution_error":
        resolve = chat.resolve_model
        async def fail_scout(role, headers):
            if role == "scout":
                raise chat.LLMError("private detail")
            return await resolve(role, headers)
        keys.setattr(chat, "resolve_model", fail_scout)
    # An exhausted script returns HTTP 500.
    response = client.post("/api/chat", json={"message": "Find levels."})
    frames = sse(response.text)
    assert tokens(frames) == "Ready." and frames[-1][0] == "done"
    sent = scout_model.requests_of("scout")
    expected = {"all_missing": 1, "missing_model": 0, "unreadable": 2, "provider_error": 1, "resolution_error": 0}
    assert len(sent) == expected[case]
    assert [v["status"] for v in events(frames, "stage") if v["role"] == "scout"] == (["start", "end"] if sent else [])
    warnings = [r.getMessage() for r in caplog.records if r.name == "backend.chat" and r.levelname == "WARNING"]
    assert len(warnings) == (0 if case == "all_missing" else 1)
    assert all("scout" in warning and "private detail" not in warning for warning in warnings)
    if case == "unreadable":
        normal, repair = sent
        assert [normal["model"], repair["model"]] == ["small-model", "main-model"]
        assert "tools" not in repair and repair["messages"] == normal["messages"] + [
            {"role": "assistant", "content": "invalid"}, {"role": "user", "content": roles.REPAIR_INSTRUCTION}]
        assert repair["messages"][-1] not in get_session_store().get(response.headers["X-Session-Id"]).history
    assert user_text(scout_model.requests_of("planner")[0]) == roles.planner_message("Find levels.", roles.Routing(**ROUTING))


@pytest.mark.parametrize("case,language,label", [
    ("budget", "en", "model_calls = 2"), ("output", "en", "scout"), ("output", "zh", "\u4fa6\u5bdf\u5458"),
])
def test_limits_close_scout_and_end_turn(env, tmp_path, revit, scout_model, case, language, label):
    client = configured(env, tmp_path, budget={"model_calls": 2})
    scout_model.script("analyst", json_turn(ROUTING))
    scout_model.script("scout", LIMIT if case == "output" else tool_turn(("query", {"kind": "levels"})))
    response = client.post("/api/chat", json={"message": "Find levels."}, headers={**HEADERS, "Accept-Language": language})
    frames = sse(response.text)
    assert scout_model.roles == ["analyst", "scout"]
    assert [(e["role"], e["round"]) for e in events(frames, "usage")] == [("analyst", 1), ("scout", 2)]
    assert frames[-2][0] == "stage" and (frames[-2][1]["role"], frames[-2][1]["status"]) == ("scout", "end")
    assert frames[-1][0] == "error" and label in frames[-1][1]["detail"]
