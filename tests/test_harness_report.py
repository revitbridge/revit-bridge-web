import asyncio
import json
from contextlib import aclosing

import pytest
from starlette.requests import Request

from backend import roles
from backend.api import chat
from backend.log_store import get_log_store
from backend.session import get_session_store
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.test_auto_run import BRIEF, rotate_turn, simulated_wall_counter, wall
from tests.test_chat_modes import model
from tests.test_deploy_mode import LOCAL
from tests.test_harness_profiles import write_harness
from tests.test_host_loop import events, sse, tokens
from tests.test_multi_step import execute
from tests.test_provider_compat import ENTRY_OWN, HEAD, LIMIT, keys, models_text, write_models
from tests.test_roles import DONE, FAILED, OK, user_text
from tests.test_selection_capture import PNG


AUTO_RUN_STATE = {
    "en": ("The host ran this step itself. The page keeps the result (evidence {evidence}) as it received it. "
           "The report is missing. Your next message will only trigger the host's report. "
           "Send your next request after the report appears."),
    "zh": ("宿主已自行执行此步骤。页面按原样保留了执行结果（证据 {evidence}）。执行报告尚未生成。"
           "你发送下一条消息时，宿主会补上报告。该消息只用于触发报告。请等报告出现后再发送新的请求。"),
}


def test_planner_retry_request_with_and_without_vision(local_env, keys, tmp_path, make_client, model):
    write_models(tmp_path, models_text(main=", vision: true"))
    write_harness(tmp_path, {"repair": {"base": "roles", "escalate": {"planner": "small"}}})
    client = make_client(**LOCAL)
    for mode in ("roles", "repair"):
        session = get_session_store().get_or_create()
        session.captures.add("local", {"width": 1, "height": 1, "view_name": "Plan", "png_base64": PNG})
        model.script("supervisor", json_turn({"verdict": "retry", "report": "Failed.", "fix": "Try L1."}))
        model.script("planner", text_turn("Revised."))
        reply = client.post("/api/chat", json={"mode": mode, "session_id": session.session_id, "execution": FAILED})
        assert reply.status_code == 200, reply.text
        assert sse(reply.text)[-1][0] == "done"

    normal, escalated = model.requests_of("planner")
    assert normal["model"] == "main-model"
    *history, capture = normal["messages"]
    assert all(isinstance(message["content"], str) for message in history)
    assert "Try L1." in history[-1]["content"]
    assert capture == {"role": "user", "content": [
        {"type": "text", "text": r'Session capture (from the host; the designer did not write this): "Plan \u00281 x 1)"'},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}},
    ]}
    assert escalated == {**normal, "model": "small-model", "messages": history}


@pytest.mark.parametrize("planned", [False, True], ids=["single-step", "plan"])
def test_auto_run_supervisor_output_limit_notice(local_env, keys, tmp_path, make_client, model, revit, planned):
    write_models(tmp_path, models_text(small=", max_tokens: 512", roles="planner: main, supervisor: small"))
    client = make_client(**LOCAL, raise_server_exceptions=False)
    session = get_session_store().get_or_create()
    if planned:
        simulated_wall_counter(revit)
        message = BRIEF
        steps = [{"id": k, "title": k, "tool": "create_wall"} for k in ("first", "next")]
        model.script("planner", tool_turn(("set_plan", {"steps": steps})), wall("first"))
    else:
        message = "Rotate them, angle=90, element_ids=93,94"
        model.script("planner", rotate_turn(element_ids="93,94"))
    model.script("supervisor", LIMIT)
    client.post("/api/chat", json={"mode": "roles", "run": "auto", "session_id": session.session_id,
                                   "message": message})

    if planned:
        assert session.plan.auto_receipt_pending and session.pending_auto_receipt is None
        receipt = session.plan.receipt
    else:
        _, receipt = session.pending_auto_receipt
    assert receipt["success"]
    state = AUTO_RUN_STATE["en"].format(evidence=receipt["evidence_id"])
    # An output limit during the inline report reaches the interaction log as a stream error.
    row, = get_log_store().query(module="chat")["items"]
    assert row["status"] == " ".join(("error:", HEAD.format(role="supervisor", model="small-model", limit="max_tokens 512"),
                                      state, ENTRY_OWN))


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("limit", ["budget", "output"])
@pytest.mark.parametrize("replay", [False, True], ids=["inline", "replay"])
def test_auto_run_report_survives_stopped_retry(local_env, keys, tmp_path, make_client, model, revit,
                                               language, limit, replay):
    write_models(tmp_path, models_text())
    calls = 1 if replay else 2
    review = {"base": "roles"}
    if limit == "budget":
        review["budget"] = {"model_calls": calls}
    write_harness(tmp_path, {"review": review, "one": {"base": "roles", "budget": {"model_calls": 1}}})
    client = make_client(**LOCAL, raise_server_exceptions=False)
    session = get_session_store().get_or_create()
    body = {"session_id": session.session_id, "mode": "review"}
    headers = {"Accept-Language": language}
    revit.handler = model_handler(walls_before=1, walls_after=1)
    model.script("planner", wall())
    report = "The wall count did not increase."
    model.script("supervisor", json_turn({"verdict": "retry", "report": report, "fix": "Check the level."}))
    if limit == "output":
        model.script("planner", LIMIT)
    response = client.post("/api/chat", headers=headers, json={**body, "message": BRIEF, "run": "auto",
                                                               "mode": "one" if replay else "review"})
    if replay:
        first = sse(response.text)
        assert first[-1][0] == "error" and model.roles == ["planner"]
        assert session.pending_auto_receipt[1] == events(first, "execution")[0]
        response = client.post("/api/chat", headers=headers, json={**body, "message": "Resume the report."})

    row = get_log_store().query(module="chat")["items"][0]
    assert row["assistant_output"] == report + "\n\n"
    if limit == "budget":
        frames = sse(response.text)
        assert tokens(frames) == row["assistant_output"]
        assert frames[-1][0] == "error"
        notice = frames[-1][1]["detail"]
        assert f"model_calls = {calls}" in notice
    else:
        notice = row["status"]
        assert notice.startswith("error: ")
        assert ("Output limit used up: the planner" if language == "en" else "规划员（") in notice
    assert ("The supervisor's report is above" if language == "en" else "页面保留了执行结果") in notice
    assert ("report is missing" if language == "en" else "执行报告尚未生成") not in notice
    assert ("can still be confirmed" if language == "en" else "仍可确认并执行") not in notice
    assert model.roles == ["planner", "supervisor"] + (["planner"] if limit == "output" else [])
    assert session.role_task.retries == 1
    first_review, = model.requests_of("supervisor")
    old = json.loads(user_text(first_review).split("\n", 1)[1])
    assert old["execution"]["success"] is False and old["sent_back_so_far"] == 0
    assert session.pending_auto_receipt is None and session.confirmed_spec is None
    assert old["execution"]["evidence_id"] in session.reported_evidence

    message = "Show me the wall card for review."
    model.script("planner", wall())
    response = client.post("/api/chat", headers=headers, json={**body, "message": message, "run": "auto"})
    frames = sse(response.text)
    card, = events(frames, "spec")
    assert frames[-1][0] == "done" and card["run"] == "confirm" and not events(frames, "execution")
    assert user_text(model.requests_of("planner")[-1]).startswith(message)
    assert model.requests_of("supervisor") == [first_review]

    receipt = execute(client, session.session_id, card["spec"])
    model.script("supervisor", json_turn({"verdict": "ask", "report": report, "question": "Which level?"}))
    frames = sse(client.post("/api/chat", headers=headers, json={**body, "execution": receipt}).text)
    assert frames[-1][0] == "done" and events(frames, "questions")
    _, next_review = model.requests_of("supervisor")
    new = json.loads(user_text(next_review).split("\n", 1)[1])
    assert new["execution"]["evidence_id"] == receipt["evidence_id"] != old["execution"]["evidence_id"]
    assert new["sent_back_so_far"] == 0  # The designer's new attempt resets the one send-back.
    duplicate = client.post("/api/chat", json={**body, "execution": old["execution"]})
    assert duplicate.status_code == 422 and duplicate.json()["error"] == "invalid_step"


def test_completed_auto_run_consumes_its_receipt(local_env, keys, tmp_path, make_client, model, revit):
    write_models(tmp_path, models_text())
    client = make_client(**LOCAL)
    model.script("planner", rotate_turn(element_ids="93,94"))
    model.script("supervisor", json_turn(DONE))
    response = client.post("/api/chat", json={"mode": "roles", "run": "auto",
                                              "message": "Rotate them, angle=90, element_ids=93,94"})
    frames = sse(response.text)
    receipt, = events(frames, "execution")
    assert receipt["success"] and tokens(frames) == DONE["report"] and frames[-1][0] == "done"
    session = get_session_store().get(response.headers["X-Session-Id"])
    assert session.pending_auto_receipt is None and session.confirmed_spec is None
    assert session.reported_evidence == {receipt["evidence_id"]}


@pytest.mark.parametrize("stop_at", ["stage-end", "report"])
def test_disconnect_at_supervisor_report_boundary(local_env, keys, tmp_path, make_client, model, revit, stop_at):
    write_models(tmp_path, models_text())
    client = make_client(**LOCAL)
    model.script("planner", rotate_turn(element_ids="93,94"))
    model.script("supervisor", json_turn(DONE))

    async def disconnect():
        async def receive():
            await asyncio.Event().wait()

        incoming = Request({"type": "http", "method": "POST", "path": "/api/chat", "headers": [],
                            "client": ("127.0.0.1", 45000)}, receive)
        request = chat.ChatRequest(mode="roles", run="auto", message="Rotate them, angle=90, element_ids=93,94")
        response = await chat.chat(request, incoming, None)
        async with aclosing(response.body_iterator) as stream:
            async for frame in stream:
                (event, data), = sse(frame)
                if event == "execution":
                    receipt = data
                if (stop_at == "stage-end" and event == "stage"
                        and (data["role"], data["status"]) == ("supervisor", "end")):
                    break
                if stop_at == "report" and event == "" and data == DONE["report"]:
                    break
            else:
                pytest.fail(f"Stream ended before {stop_at}")
        return response.headers["X-Session-Id"], receipt

    sid, receipt = asyncio.run(disconnect())
    message = "What is on level three?"
    if stop_at == "stage-end":
        model.script("supervisor", json_turn(DONE))
    else:
        model.script("planner", text_turn("Three walls."))
    frames = sse(client.post("/api/chat", json={"session_id": sid, "mode": "roles", "message": message}).text)
    assert frames[-1][0] == "done"
    if stop_at == "stage-end":
        assert events(frames, "execution") == [receipt] and tokens(frames) == DONE["report"]
    else:
        assert not events(frames, "execution") and model.roles == ["planner", "supervisor", "planner"]
        assert user_text(model.requests_of("planner")[-1]).startswith(message)


@pytest.mark.parametrize("verdict,receipt", [
    (DONE, OK),
    ({"verdict": "ask", "report": "Failed.", "question": "Which level?"}, FAILED),
    ({"verdict": "retry", "report": "Failed.", "fix": "Use L1."}, FAILED),
], ids=["done", "ask", "retry"])
def test_next_planner_request_after_disconnect_at_report(local_env, keys, tmp_path, make_client, model,
                                                         verdict, receipt):
    write_models(tmp_path, models_text())
    client = make_client(**LOCAL)
    session = get_session_store().get_or_create()
    session.pending_auto_receipt = ("local", receipt)
    model.script("supervisor", json_turn(verdict))
    kind = verdict["verdict"]

    async def cut_at_report():
        incoming = Request({"type": "http", "method": "POST", "path": "/api/chat", "headers": [],
                            "client": ("127.0.0.1", 45000)})
        request = chat.ChatRequest(mode="roles", message="Resume.", session_id=session.session_id)
        response = await chat.chat(request, incoming, None)
        async with aclosing(response.body_iterator) as stream:
            async for frame in stream:
                (event, data), = sse(frame)
                if event == "":
                    assert data == verdict["report"] + ("\n\n" if kind == "retry" else "")
                    break
            else:
                pytest.fail("Supervisor report missing")

    asyncio.run(cut_at_report())
    assert session.pending_auto_receipt is None and receipt["evidence_id"] in session.reported_evidence
    if kind == "retry":
        assert session.role_task.retries == 1
    elif kind == "ask":
        assert session.role_task.last == verdict["report"] + "\n\n" + verdict["question"]
    else:
        assert session.role_task is None

    model.script("planner", text_turn("Understood."))
    message = "Show the wall on L1."
    response = client.post("/api/chat", json={"mode": "roles", "message": message, "session_id": session.session_id})
    assert sse(response.text)[-1][0] == "done" and model.roles == ["supervisor", "planner"]
    planner, = model.requests_of("planner")
    assert user_text(planner).startswith(message)
    prefix = roles.RETRY_PREFIX if kind == "retry" else roles.VERDICT_PREFIX
    notes = [line.removeprefix(prefix).strip() for m in planner["messages"] if m["role"] == "user"
             for line in m["content"].splitlines() if line.startswith(prefix)]
    note, = map(json.loads, notes)
    assert note == ({**verdict, "retry": 1, "retries_left": roles.MAX_RETRIES - 1} if kind == "retry" else verdict)
