import json
from types import SimpleNamespace

import httpx
import pytest
from revit_bridge.mentions import mention_block

from backend import roles
from backend.api import chat
from backend.log_store import get_log_store
from backend.plans import Plan, Step
from backend.session import get_session_store
from backend.workflow_run import WorkflowRun
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.looker_model import looker_model, model, reviewer_model, scout_model
from tests.test_chat_modes import host
from tests.test_harness_profiles import write_harness
from tests.test_host_loop import events, sse
from tests.test_mentions import L2, picker
from tests.test_model_library import select
from tests.test_models_file import MIXED, keys, write_models
from tests.test_provider_compat import LIMIT
from tests.test_roles import FAILED, user_text
from tests.test_scout import FACTS, ROUTING
from tests.test_selection_capture import PNG
from tests.test_sketch import PICTURE, STROKE, capture, plan_view
from tests.test_workflows import definition, save


def configured(env, tmp_path, *, base="roles", looker=True, scout=False, mapped=True, planner_vision=False,
               **profile):
    models = MIXED.replace("temperature: 0", "temperature: 0, vision: true")
    if planner_vision:
        models = models.replace("W5A_FAKE_MAIN_KEY }", "W5A_FAKE_MAIN_KEY, vision: true }")
    write_models(tmp_path, models + ("  looker: small\n" if mapped else ""))
    switches = {role: True for role, enabled in [("looker", looker), ("scout", scout)] if enabled}
    write_harness(tmp_path, {"pictured": {"base": base, "roles": switches, **profile}}, default="pictured")
    return host(env, local=True)


def add_capture(session, name="Plan"):
    return session.captures.add("local", {"png_base64": PNG, "width": 1, "height": 1, "view_name": name})


def send(client, session, *, headers=None, **body):
    response = client.post("/api/chat", headers=headers, json={"session_id": session.session_id, **body})
    assert response.status_code == 200, response.text
    return sse(response.text)


def fallback(capture_id, reason="vision_unavailable"):
    return [("capture_context", {"states": {capture_id: reason}}), ("image_notice", {"reason": reason})]


def test_seeing_planner_keeps_its_request_and_stream_bytes(keys, tmp_path, looker_model):
    keys.setattr(chat, "time", SimpleNamespace(monotonic=lambda: 0.0))
    runs = []
    for enabled in (False, True):
        client = configured(keys, tmp_path, base="roles_analyst", looker=enabled, planner_vision=True)
        session = get_session_store().get_or_create()
        add_capture(session)
        session.captures.entries[-1].id = "same-capture"
        looker_model.script("planner", text_turn("The plan."))
        response = client.post("/api/chat", json={"session_id": session.session_id, "message": "Describe."})
        assert sse(response.text)[0] == ("capture_context", {"states": {"same-capture": "used"}})
        runs.append((response.content, json.dumps(looker_model.requests[-1]).encode()))
    assert looker_model.roles == ["planner", "planner"] and runs[0] == runs[1]
    assert PNG.encode() in runs[1][1]


@pytest.mark.parametrize("case", ["no_vision", "no_key", "off", "context_off", "hidden", "summary", "no_captures",
                                  "execution", "replay", "workflow_step"])
def test_ineligible_turns_keep_the_original_capture_preamble(keys, tmp_path, looker_model, case):
    if case == "context_off":
        keys.setenv("CAPTURE_CONTEXT", "off")
    if case == "no_key":
        keys.delenv("W5A_FAKE_SMALL_KEY")
    client = configured(keys, tmp_path, looker=case != "off", mapped=case != "no_vision")
    session = get_session_store().get_or_create()
    body = {"message": "Describe."}
    expected = []
    if case != "no_captures":
        item = add_capture(session)
        expected = fallback(item, "context_disabled" if case == "context_off" else "vision_unavailable")
        if case == "hidden":
            body["hidden_captures"] = [item]
            expected = [("capture_context", {"states": {item: "hidden"}})]
        if case == "summary":
            session.captures.entries[-1].png = None
    if case == "workflow_step":
        workflow = WorkflowRun(definition(), "local", True, "Run wall_window.")
        session.plan = Plan(workflow.designer_message, [], "local",
                            steps=[Step("wall", "Build wall", "create_wall")], workflow=workflow)
    if case == "execution":
        body = {"execution": FAILED}
    if case == "replay":
        session.pending_auto_receipt = ("local", FAILED)
    order = ["planner"]
    if case in ("execution", "replay"):
        order.insert(0, "supervisor")
        looker_model.script("supervisor", json_turn({"verdict": "retry", "report": "No wall.", "fix": "Use level L1."}))
    looker_model.script("planner", text_turn("Ready."))
    frames = send(client, session, **body)
    assert frames[-1][0] == "done" and looker_model.roles == order
    assert frames[:len(expected)] == expected
    assert [f for f in frames if f[0] in ("capture_context", "image_notice")] == expected
    assert PNG not in str(looker_model.requests)


@pytest.mark.parametrize("base", ["single", "roles_analyst"])
@pytest.mark.parametrize("case", ["message", "execution", "replay", "plan_replay"])
def test_without_looker_capture_frames_open_bridge_stream(keys, tmp_path, picker, looker_model, base, case):
    client = configured(keys, tmp_path, base=base, looker=False)
    session = get_session_store().get_or_create()
    picture = add_capture(session)
    body = {"message": "Describe."}
    if case == "message":
        body["mentions"] = [{"kind": "level", "id": 2}]
        looker_model.script("analyst", json_turn(ROUTING))
    elif case == "execution":
        body = {"execution": FAILED}
    elif case == "replay":
        session.pending_auto_receipt = ("local", FAILED)
    else:
        session.plan = Plan("Build a wall.", [], "local", steps=[Step("wall", "Build wall", "create_wall")],
                            receipt=FAILED, confirmed=True, auto_receipt_pending=True)
    looker_model.script("single", text_turn("Ready."))
    looker_model.script("planner", text_turn("Ready."))
    looker_model.script("supervisor", json_turn({"verdict": "ask", "report": "No wall.", "question": "What next?"}))

    frames = send(client, session, bridge=True, **body)
    assert frames[:2] == fallback(picture)
    assert [f for f in frames if f[0] in ("capture_context", "image_notice")] == frames[:2]
    if case == "message":
        assert frames[2][0] == "mentions"
        assert looker_model.roles == (["single"] if base == "single" else ["analyst", "planner"])
    else:
        assert frames[2] == ("execution", FAILED)
        assert looker_model.roles == (["single"] if base == "single" and case == "execution" else ["supervisor"])
    assert frames[-1][0] == "done"


def test_without_bridge_skips_session_captures(keys, tmp_path, looker_model):
    client = configured(keys, tmp_path, looker=False)
    session = get_session_store().get_or_create()
    add_capture(session)
    looker_model.script("single", text_turn("Ready."))
    frames = send(client, session, message="Hello.", bridge=False)
    assert frames[0][0] == "stage" and frames[-1][0] == "done"
    assert not events(frames, "capture_context") and not events(frames, "image_notice")
    assert looker_model.roles == ["single"]


def test_without_looker_supervisor_stop_has_no_capture_frames(keys, tmp_path, looker_model):
    client = configured(keys, tmp_path, looker=False)
    session = get_session_store().get_or_create()
    add_capture(session)
    looker_model.script("supervisor", json_turn({"verdict": "ask", "report": "No wall.", "question": "What next?"}))
    form, = events(send(client, session, execution=FAILED), "questions")
    question, = form["questions"]
    stop = next(o for o in question["options"] if o["value"] == "stop")
    frames = send(client, session, message=stop["label"],
                  answers={"ask_id": form["ask_id"], "items": [{"id": question["id"], **stop}]})
    assert frames == [("", "This task has ended."), ("done", None)]
    assert looker_model.roles == ["supervisor"]


@pytest.mark.parametrize("answer,reply", [("reply", "Enter wall_height"), ("cancel", "Workflow cancelled.")])
def test_without_looker_workflow_answer_starts_with_captures(keys, tmp_path, looker_model, answer, reply):
    client = configured(keys, tmp_path, looker=False)
    session = get_session_store().get_or_create()
    data = definition()
    data["inputs"] = [{"name": "wall_height", "type": "double", "description": "Height in mm", "ask": True}]
    data["steps"][0]["params"]["height"] = {"input": "wall_height"}
    save(client, data)
    looker_model.script("planner", tool_turn(("use_workflow", {"name": data["name"]})))
    form, = events(send(client, session, message="Run wall_window."), "questions")
    question, = form["questions"]
    choice = next(o for o in question["options"] if o["value"] == answer)
    picture = add_capture(session)
    frames = send(client, session, message=choice["label"],
                  answers={"ask_id": form["ask_id"], "items": [{"id": question["id"], **choice}]})
    assert frames == [*fallback(picture), ("", reply), ("done", None)]
    assert looker_model.roles == ["planner"]


def test_without_looker_preflight_422_has_no_stream(keys, tmp_path, looker_model):
    client = configured(keys, tmp_path, looker=False)
    session = get_session_store().get_or_create()
    add_capture(session)
    session.reported_evidence.add(FAILED["evidence_id"])
    response = client.post("/api/chat", json={"session_id": session.session_id, "execution": FAILED})
    assert response.status_code == 422 and response.headers["content-type"] == "application/json"
    assert response.json()["error"] == "invalid_step"
    assert session.turns == 0 and not looker_model.roles


@pytest.mark.parametrize("route,scout", [("query", True), ("tool", False)])
def test_described_pictures_and_private_handoff(keys, tmp_path, picker, looker_model, caplog, route, scout):
    client = configured(keys, tmp_path, base="roles_analyst", scout=scout, mapped=False)
    assert select(client, "looker", "small").status_code == 200
    session = get_session_store().get_or_create()
    summary, hidden, picture = [add_capture(session, name) for name in ("Summary", "Hidden", "Plan")]
    routing = {**ROUTING, "route": route}
    looker_model.script("analyst", json_turn(routing))
    if scout:
        looker_model.script("scout", json_turn(FACTS))
    looker_model.script("looker", text_turn("Walls on the left."))
    looker_model.script("planner", text_turn("Ready."))
    frames = send(client, session, message="Describe.", mentions=[{"kind": "level", "id": 2}], hidden_captures=[hidden])
    order = ["analyst", *(["scout"] if scout else []), "looker", "planner"]
    assert [(s["role"], s["status"]) for s in events(frames, "stage")] == [
        (r, status) for r in order for status in ("start", "end")]
    assert looker_model.roles == order == [u["role"] for u in events(frames, "usage")]
    assert frames[0][0] == "mentions" and frames[-1][0] == "done"
    end = next(i for i, (k, v) in enumerate(frames) if k == "stage" and (v["role"], v["status"]) == ("looker", "end"))
    assert [k for k, _ in frames[end-2:end+3]] == ["stage", "usage", "stage", "capture_context", "stage"]
    assert events(frames, "capture_context") == [{"states": {summary: "summary", hidden: "hidden", picture: "described"}}]
    assert not events(frames, "image_notice")
    request, = looker_model.requests_of("looker")
    designer = "Describe.\n\n" + mention_block([L2], "en")
    assert request["model"] == "small-model" and "tools" not in request
    assert request["messages"] == [
        {"role": "system", "content": chat.host_instructions(role="looker", **chat.ROLE_INSTRUCTIONS)},
        {"role": "user", "content": [
            {"type": "text", "text": roles.looker_text(designer)},
            {"type": "text", "text": rf'Session capture {roles.FROM_HOST}: "Plan \u00281 x 1)"'},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}}]}]
    planner, = looker_model.requests_of("planner")
    scout_line = roles.scout_line(roles.parse_scout(json.dumps(FACTS), needs=ROUTING["facts_needed"])) if scout else None
    assert user_text(planner) == roles.planner_message(designer, roles.Routing(**routing), scout=scout_line,
                                                     looker=roles.looker_line("Walls on the left."))
    assert all(isinstance(m["content"], str) for m in planner["messages"])
    assert session.history[0] == planner["messages"][-1]
    rows = get_log_store().calls_of_session(session.session_id)
    assert [r["role"] for r in rows] == order and len(session.provider_memory) == 0

    looker_model.script("analyst", json_turn({"route": "query", "note": "Follow up."}))
    looker_model.script("planner", text_turn("Still ready."))
    followup = send(client, session, message="And then?", hidden_captures=[summary, hidden, picture])
    assert followup[-1][0] == "done"
    replay = looker_model.requests_of("planner")[1]["messages"]
    assert replay[:len(planner["messages"])] == planner["messages"]
    assert session.history[0] == planner["messages"][-1]
    usage = client.get("/api/usage", params={"session_id": session.session_id})
    assert usage.status_code == 200
    for surface in (frames, followup, replay, session.history, get_log_store().query(),
                    get_log_store().calls_of_session(session.session_id), usage.text,
                    client.get("/api/v1/bridge/evidence").text, caplog.text):
        assert PNG not in str(surface)


def test_looker_sees_new_sketch_after_existing_picture(keys, tmp_path, plan_view, looker_model):
    client = configured(keys, tmp_path)
    session = get_session_store().get_or_create()
    first = add_capture(session)
    shot = capture(client)
    looker_model.script("looker", text_turn("Two views."))
    looker_model.script("planner", text_turn("Ready."))
    frames = send(client, session, message="Draw here.",
                  sketch={"capture_id": shot["capture_id"], "strokes": [STROKE], "image": PICTURE})
    sketch = session.captures.entries[-1]
    assert events(frames, "capture_context") == [{"states": {first: "described", sketch.id: "described"}}]
    parts = user_text(looker_model.requests_of("looker")[0])
    assert [p["image_url"]["url"] for p in parts if p["type"] == "image_url"] == [
        "data:image/png;base64," + data for data in (PNG, PICTURE)]
    assert json.loads(parts[-2]["text"].split(": ", 1)[1]) == sketch.summary
    assert "Designer's sketch" in user_text(looker_model.requests_of("planner")[0])


@pytest.mark.parametrize("route", ["chat", "none", "error"])
def test_analyst_ends_turn_before_looker(keys, tmp_path, looker_model, route):
    client = configured(keys, tmp_path, base="roles_analyst")
    session = get_session_store().get_or_create()
    session.digests["local"] = "Two levels."
    picture = add_capture(session)
    if route != "error":
        looker_model.script("analyst", json_turn({"route": route, "note": "Hello."}))
    frames = send(client, session, message="Hello.")
    assert looker_model.roles == ["analyst"] and frames[0][0] == "stage"
    assert frames[-3:-1] == fallback(picture)
    assert frames[-1][0] == ("error" if route == "error" else "done")


@pytest.mark.parametrize("case", ["empty", "http500", "image_echo", "transport", "unsolicited_tool"])
def test_looker_failure_releases_original_notice(keys, tmp_path, looker_model, caplog, case):
    client = configured(keys, tmp_path)
    session = get_session_store().get_or_create()
    picture = add_capture(session)
    if case == "transport":
        def failed(_request):
            raise httpx.ConnectError("private transport detail")
        looker_model.script("looker", failed)
    elif case == "unsolicited_tool":
        call = tool_turn(("query", {"kind": "levels"}))
        call["tool_calls"][0]["extra"] = {"extra_content": {"signature": "private provider memory"}}
        looker_model.script("looker", call)
    elif case != "http500":
        looker_model.script("looker", text_turn(" \n" if case == "empty" else PNG))
    looker_model.script("planner", text_turn("Ready."))
    frames = send(client, session, message="What is drawn?")
    accepted = case not in ("http500", "transport")
    end = 2 if accepted else 1
    assert [k for k, _ in frames[:end+1]] == (["stage", "usage", "stage"] if accepted else ["stage", "stage"])
    assert frames[end+1:end+3] == fallback(picture) and frames[-1][0] == "done"
    assert looker_model.roles == ["looker", "planner"]
    usage_roles = ["looker", "planner"] if accepted else ["planner"]
    rows = get_log_store().calls_of_session(session.session_id)
    assert [r["role"] for r in rows] == [u["role"] for u in events(frames, "usage")] == usage_roles
    assert user_text(looker_model.requests_of("planner")[0]) == roles.planner_message("What is drawn?", roles.FALLBACK_ROUTING)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and r.name == "backend.chat"]
    expected = ("Harness profile pictured: looker returned an empty description" if case in ("empty", "unsolicited_tool")
                else "Harness profile pictured: looker unavailable (LLMError)")
    assert warnings == [expected]
    if case == "transport":
        assert any(r.name == "backend.llm" and r.levelname == "WARNING"
                   and r.getMessage() == "model request failed (small-model): ConnectError" for r in caplog.records)
        assert "private transport detail" not in caplog.text
    assert not events(frames, "tool") and len(session.provider_memory) == 0
    for surface in (frames, session.history, caplog.text, get_log_store().query(),
                    get_log_store().calls_of_session(session.session_id)):
        assert PNG not in str(surface)


def test_looker_retries_the_usage_option_like_other_roles(keys, tmp_path, looker_model):
    client = configured(keys, tmp_path)
    session = get_session_store().get_or_create()
    picture = add_capture(session)
    looker_model.refuse_usage_option = True
    looker_model.script("looker", text_turn("A wall."))
    looker_model.script("planner", text_turn("Ready."))
    frames = send(client, session, message="Describe.")
    assert looker_model.roles == ["looker", "planner"]
    assert looker_model.refused == [{**req, "stream_options": {"include_usage": True}} for req in looker_model.requests]
    assert all("stream_options" not in req for req in looker_model.requests)
    assert [u["role"] for u in events(frames, "usage")] == looker_model.roles
    assert events(frames, "capture_context") == [{"states": {picture: "described"}}] and frames[-1][0] == "done"


@pytest.mark.parametrize("case", ["output", "call_budget", "before_looker"])
def test_limits_count_looker_dispatch_and_close_stage(keys, tmp_path, looker_model, case):
    client = configured(keys, tmp_path, base="roles_analyst" if case == "before_looker" else "roles",
                        budget={"model_calls": 1})
    session = get_session_store().get_or_create()
    session.digests["local"] = "Two levels."
    item = add_capture(session)
    looker_model.script("analyst", json_turn(ROUTING))
    looker_model.script("looker", LIMIT if case == "output" else text_turn("A wall."))
    frames = send(client, session, headers={"Accept-Language": "zh"}, message="Describe.")
    calls = ["analyst" if case == "before_looker" else "looker"]
    assert looker_model.roles == calls == [u["role"] for u in events(frames, "usage")]
    assert frames[-1][0] == "error"
    assert frames[-1][1]["detail"].startswith("看图员（small-model）" if case == "output" else "本轮已达到预算上限（model_calls = 1）")
    if case == "call_budget":
        assert events(frames, "capture_context") == [{"states": {item: "described"}}]
        assert frames[-2][1]["role"] == "planner" and frames[-2][1]["status"] == "end"
    else:
        assert frames[-3:-1] == fallback(item)
        assert frames[-4][1]["role"] == "looker" and frames[-4][1]["status"] == "end"
