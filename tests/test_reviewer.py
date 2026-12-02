import asyncio
import json
from contextlib import aclosing
from types import SimpleNamespace

import pytest
from revit_bridge.mentions import mention_block
from starlette.requests import Request

from backend import roles
from backend.api import chat
from backend.log_store import get_log_store
from backend.session import get_session_store
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.reviewer_model import model, reviewer_model
from tests.test_api_v1 import WALL, spec_for
from tests.test_auto_run import BRIEF, simulated_wall_counter, wall
from tests.test_chat_modes import host
from tests.test_harness_profiles import write_harness
from tests.test_host_loop import HEADERS, events, sse
from tests.test_mentions import L2, picker
from tests.test_models_file import MIXED, keys, write_models
from tests.test_multi_step import STEPS, request
from tests.test_provider_compat import LIMIT
from tests.test_roles import DONE, FAILED
from tests.test_workflows import definition, save


PASS = {"verdict": "pass", "note": ""}
REVISE = {"verdict": "revise", "note": "Check the wall.", "fix": "Use the second location."}


def configured(env, tmp_path, *, enabled=True, **fields):
    write_harness(tmp_path, {"checked": {"base": "roles", "roles": {"reviewer": enabled}, **fields}},
                  default="checked")
    return host(env, local=True)


@pytest.fixture
def client(env, tmp_path):
    return configured(env, tmp_path)


@pytest.mark.parametrize("note", ["Looks right.", "", "n" * (roles.TEXT_MAX + 5)])
def test_pass_only_adds_the_review_frames(env, tmp_path, revit, reviewer_model, note, monkeypatch, steady_snapshot_clock):
    monkeypatch.setattr(chat, "time", SimpleNamespace(monotonic=lambda: 10.0))
    model = reviewer_model
    streams = []
    for enabled in (False, True):
        client = configured(env, tmp_path, enabled=enabled)
        model.script("planner", wall(), text_turn("Card ready."))
        if enabled:
            model.script("reviewer", json_turn({"verdict": "pass", "note": note}))
        response = client.post("/api/chat", json={"message": BRIEF}, headers=HEADERS)
        streams.append(response.text)
    assert model.roles == ["planner", "planner", "planner", "reviewer", "planner"]
    assert model.requests_of("planner")[:2] == model.requests_of("planner")[2:]
    frames = sse(streams[1])
    assert [(s["role"], s["status"]) for s in events(frames, "stage")] == [
        ("planner", "start"), ("reviewer", "start"), ("reviewer", "end"), ("planner", "end")]
    assert events(frames, "review") == ([{"verdict": "pass", "note": note[:roles.TEXT_MAX]}] if note else [])
    if note:
        assert frames[frames.index(("spec", events(frames, "spec")[0])) - 1][0] == "review"
    kept = [block for block in streams[1].split("\n\n")
            if not block.startswith("event: review\n") and '"role": "reviewer"' not in block]
    # The additional call consumes round 2. Everything else is byte-identical.
    assert "\n\n".join(kept).replace('"round": 3', '"round": 2') == streams[0]


@pytest.mark.parametrize("second", [PASS, REVISE], ids=["pass", "revise"])
def test_one_send_back_closes_calls_and_only_releases_the_second_card(client, revit, reviewer_model, second):
    model = reviewer_model
    first = spec_for("create_wall", **WALL)
    first["task"] = "First wall"
    model.script("planner", tool_turn(("propose_spec", {"spec": first}), ("list_tools", {})),
                 wall(task="Second wall"), text_turn("Ready."))
    model.script("reviewer", json_turn(REVISE), json_turn(second))
    sid, frames = request(client, message=BRIEF)
    checks = events(frames, "review")
    assert checks[0] == {"verdict": "revise", "note": REVISE["note"], "sent_back": True}
    if second == REVISE:
        assert checks[1:] == [{**checks[0], "sent_back": False}]
        assert frames.index(("review", checks[1])) + 1 == next(i for i, (k, _) in enumerate(frames) if k == "spec")
    else:
        assert len(checks) == 1
    card, = events(frames, "spec")
    assert card["spec"]["task"] == "Second wall"
    assert get_session_store().get(sid).spec == card["spec"]
    retry = model.requests_of("planner")[1]
    result, closed, note = retry["messages"][-3:]
    assert json.loads(result["content"])["accepted"] is True
    assert json.loads(closed["content"]) == {"error": "card_pending"}
    assert [result["tool_call_id"], closed["tool_call_id"]] == [
        c["id"] for c in retry["messages"][-4]["tool_calls"]]
    assert note == {"role": "user", "content": f"{roles.REVIEW_PREFIX} {json.dumps(REVISE)}"}
    assert note in get_session_store().get(sid).history
    assert "propose_spec" in [t["function"]["name"] for t in retry["tools"]]


def test_plan_and_selection_restored_when_no_replacement(client, revit, reviewer_model):
    session = get_session_store().get_or_create()
    session.card_selection = ("local", object())
    previous_guard = session.card_selection
    reviewer_model.script("planner", tool_turn(("set_plan", {"steps": STEPS})), wall("wall"), text_turn("Checking."))
    reviewer_model.script("reviewer", json_turn(REVISE))
    _, frames = request(client, message=BRIEF, session_id=session.session_id)
    assert not events(frames, "spec")
    assert [e["steps"][0]["status"] for e in events(frames, "plan")] == ["pending"]
    assert session.spec is session.plan.proposed is None
    assert session.plan.interpretations == [] and session.plan.current.status == "pending"
    assert session.card_selection is previous_guard and not session.proposed_in_request
    assert "\n\nPlan " not in reviewer_model.requests_of("reviewer")[0]["messages"][1]["content"]


def test_send_back_keeps_an_earlier_card_and_resets_next_request(client, revit, reviewer_model):
    reviewer_model.script("planner", wall(task="Keep this card"), wall(task="Withhold this card"), LIMIT)
    reviewer_model.script("reviewer", json_turn(PASS), json_turn(REVISE))
    response = client.post("/api/chat", json={"message": BRIEF}, headers=HEADERS)
    frames = sse(response.text)
    accepted, = events(frames, "spec")
    assert accepted["spec"]["task"] == "Keep this card"
    assert "can still be confirmed" in events(frames, "error")[0]["detail"]
    session = get_session_store().get(response.headers["X-Session-Id"])
    assert session.spec == accepted["spec"]

    reviewer_model.script("planner", wall(), text_turn("Checking again."))
    reviewer_model.script("reviewer", json_turn(REVISE))
    _, frames = request(client, message="Change the wall.", session_id=session.session_id)
    assert events(frames, "review") == [{"verdict": "revise", "note": REVISE["note"], "sent_back": True}]
    assert not events(frames, "spec") and session.spec == accepted["spec"]


def test_reviewer_sees_the_brief_message_selections_spec_and_reconcile(client, picker, reviewer_model):
    session = get_session_store().get_or_create()
    session.add_message("user", "Earlier private conversation.")
    reviewer_model.script("planner", wall(), text_turn("Ready."))
    reviewer_model.script("reviewer", json_turn(PASS))
    _, frames = request(client, message="The picked level", mentions=[{"kind": "level", "id": 2}],
                        session_id=session.session_id)
    card, = events(frames, "spec")
    body, = reviewer_model.requests_of("reviewer")
    assert "tools" not in body
    system, user = body["messages"]
    assert system == {"role": "system", "content": chat.build_role_prompt("reviewer")}
    assert user["role"] == "user"
    assert json.loads(user["content"].split("\n", 1)[1]) == {
        "designer_request": "The picked level",
        "designer_message": "The picked level\n\n" + mention_block([L2], "en"),
        "proposed_spec": card["spec"], "reconcile": card["reconcile"]}
    assert system not in session.history and user not in session.history


def test_two_unreadable_reviews_pass_and_escalate_only_the_repair(keys, tmp_path, revit, reviewer_model, caplog):
    write_models(tmp_path, MIXED + "  reviewer: small\n")
    client = configured(keys, tmp_path, escalate={"reviewer": "main"})
    reviewer_model.script("planner", wall(), text_turn("Ready."))
    reviewer_model.script("reviewer", text_turn("invalid"), text_turn("still invalid"))
    response = client.post("/api/chat", json={"message": BRIEF})
    frames = sse(response.text)
    assert len(events(frames, "spec")) == 1 and not events(frames, "review")
    first, repair = reviewer_model.requests_of("reviewer")
    assert [first["model"], repair["model"]] == ["small-model", "main-model"]
    assert repair["messages"] == first["messages"] + [{"role": "assistant", "content": "invalid"},
                                                       {"role": "user", "content": roles.REPAIR_INSTRUCTION}]
    assert "reviewer reply not readable after the repair" in caplog.text
    sid = response.headers["X-Session-Id"]
    assert [r["model"] for r in get_log_store().calls_of_session(sid) if r["role"] == "reviewer"] == [
        "small-model", "main-model"]
    assert repair["messages"][-1] not in get_session_store().get(sid).history


@pytest.mark.parametrize("failure", ["resolve", "http-500"])
def test_reviewer_model_failure_releases_card(client, revit, reviewer_model, monkeypatch, caplog, failure):
    if failure == "resolve":
        resolve = chat.resolve_model

        async def fail_reviewer(role, headers):
            if role == roles.REVIEWER:
                raise chat.LLMError("private endpoint detail")
            return await resolve(role, headers)

        monkeypatch.setattr(chat, "resolve_model", fail_reviewer)
    # The fake endpoint returns HTTP 500 for a role with no scripted reply.
    reviewer_model.script("planner", wall(), text_turn("Ready."))
    sid, frames = request(client, message=BRIEF)
    card, = events(frames, "spec")
    assert get_session_store().get(sid).spec == card["spec"]
    assert frames[-1][0] == "done" and not events(frames, "review")
    assert [s["status"] for s in events(frames, "stage") if s["role"] == "reviewer"] == (
        [] if failure == "resolve" else ["start", "end"])
    assert len(reviewer_model.requests_of("reviewer")) == (0 if failure == "resolve" else 1)
    assert len([r for r in get_log_store().calls_of_session(sid) if r["role"] == "reviewer"]) <= 1
    assert [r.getMessage() for r in caplog.records if r.name == "backend.chat" and r.levelname == "WARNING"] == [
        "Harness profile checked: reviewer unavailable (LLMError)"]


def test_first_revise_on_the_last_tool_round_releases_card(client, revit, reviewer_model):
    rounds = chat.REGISTRY[roles.PLANNER].max_rounds
    reads = [tool_turn(("list_tools", {})) for _ in range(rounds - 1)]
    reviewer_model.script("planner", *reads, wall(), text_turn("Ready."))
    reviewer_model.script("reviewer", json_turn(REVISE))
    _, frames = request(client, message=BRIEF)
    review, = events(frames, "review")
    assert review == {"verdict": "revise", "note": REVISE["note"], "sent_back": False}
    assert frames[frames.index(("review", review)) + 1][0] == "spec"
    last = reviewer_model.requests_of("planner")[-1]
    assert "tools" not in last and roles.REVIEW_PREFIX not in str(last["messages"])


def test_review_after_supervisor_retry_gets_original_brief(client, revit, reviewer_model):
    reviewer_model.script("planner", wall(), text_turn("First card."), wall(), text_turn("Revised card."))
    reviewer_model.script("supervisor", json_turn({"verdict": "retry", "report": "Failed.", "fix": "Try again."}))
    reviewer_model.script("reviewer", json_turn(PASS), json_turn(PASS))
    sid, _ = request(client, message=BRIEF)
    _, frames = request(client, session_id=sid, execution=FAILED)
    card, = events(frames, "spec")
    first, retry = [json.loads(r["messages"][1]["content"].split("\n", 1)[1])
                    for r in reviewer_model.requests_of("reviewer")]
    assert first["designer_message"] == BRIEF and "designer_request" not in first
    assert retry == {"designer_request": BRIEF, "designer_message": "", "proposed_spec": card["spec"],
                     "reconcile": card["reconcile"]}


def test_review_after_form_answer_gets_brief_and_verified_answers(client, revit, reviewer_model):
    question = {"id": "level", "text": "Which level?", "options": [
        {"value": "L1", "label": "Level one"}, {"value": "L2", "label": "Level two"}]}
    reviewer_model.script("planner", tool_turn(("ask_designer", {"questions": [question]})),
                          wall(), text_turn("Ready."))
    reviewer_model.script("reviewer", json_turn(PASS))
    sid, frames = request(client, message=BRIEF)
    asked, = events(frames, "questions")
    answer = {"ask_id": asked["ask_id"], "items": [{"id": "level", **question["options"][0]}]}
    _, frames = request(client, session_id=sid, message="Level one", answers=answer)
    assert len(events(frames, "spec")) == 1
    review, = reviewer_model.requests_of("reviewer")
    data = json.loads(review["messages"][1]["content"].split("\n", 1)[1])
    assert data["designer_request"] == BRIEF
    words, answers = data["designer_message"].split(roles.ANSWERS_PREFIX)
    assert words.strip() == "Level one" and json.loads(answers)["ask_id"] == asked["ask_id"]
    assert json.loads(answers)["items"][0]["value"] == "L1"


def test_planner_escalates_the_next_call_after_send_back(keys, tmp_path, revit, reviewer_model):
    write_models(tmp_path, MIXED)
    client = configured(keys, tmp_path, escalate={"planner": "small"})
    reviewer_model.script("planner", wall(), wall(), text_turn("Ready."))
    reviewer_model.script("reviewer", json_turn(REVISE), json_turn(PASS))
    frames = sse(client.post("/api/chat", json={"message": BRIEF}).text)
    assert [u["model"] for u in events(frames, "usage") if u["role"] == "planner"] == [
        "main-model", "small-model", "main-model"]
    assert [r["model"] for r in reviewer_model.requests_of("reviewer")] == ["main-model", "main-model"]


def test_not_ready_card_skips_review(client, revit, reviewer_model):
    draft = spec_for("create_wall", **{**WALL, "level_name": "absent"})
    reviewer_model.script("planner", tool_turn(("propose_spec", {"spec": draft})), text_turn("Check the level."))
    _, frames = request(client, message=BRIEF)
    assert events(frames, "spec")[0]["reconcile"]["ready"] is False
    assert reviewer_model.roles == ["planner", "planner"]


def test_saved_workflow_card_skips_review(client, revit, reviewer_model):
    save(client, definition())
    reviewer_model.script("planner", tool_turn(("use_workflow", {"name": "wall_window", "inputs": {}})))
    _, frames = request(client, message="Run wall_window.")
    assert events(frames, "spec")[0]["reconcile"]["ready"]
    assert reviewer_model.roles == ["planner"]


def test_missing_reviewer_logs_once_and_releases_both_cards(keys, tmp_path, revit, reviewer_model, caplog):
    keys.delenv("W5A_FAKE_SMALL_KEY")
    write_models(tmp_path, MIXED + "  reviewer: small\n")
    client = configured(keys, tmp_path)
    reviewer_model.script("planner", wall(), wall(), text_turn("Ready."))
    frames = sse(client.post("/api/chat", json={"message": BRIEF}).text)
    assert len(events(frames, "spec")) == 2 and not events(frames, "review")
    assert reviewer_model.roles == ["planner"] * 3
    assert caplog.text.count("reviewer has no configured model") == 1


def test_auto_run_only_executes_released_card(client, revit, reviewer_model):
    writes = simulated_wall_counter(revit)
    def second(_):
        assert not writes
        return wall(task="Second wall")
    reviewer_model.script("planner", wall(task="First wall"), second)
    reviewer_model.script("reviewer", json_turn(REVISE), json_turn(PASS))
    reviewer_model.script("supervisor", json_turn(DONE))
    _, frames = request(client, message=BRIEF, run="auto")
    card, = events(frames, "spec")
    assert card["run"] == "auto" and card["spec"]["task"] == "Second wall"
    assert len(writes) == 1 and events(frames, "execution")[0]["success"]


def test_review_counts_against_the_turn_budget(env, tmp_path, revit, reviewer_model):
    client = configured(env, tmp_path, budget={"model_calls": 2})
    reviewer_model.script("planner", wall())
    reviewer_model.script("reviewer", json_turn(PASS))
    frames = sse(client.post("/api/chat", json={"message": BRIEF}, headers=HEADERS).text)
    assert reviewer_model.roles == ["planner", "reviewer"]
    assert [u["round"] for u in events(frames, "usage")] == [1, 2]
    assert len(events(frames, "spec")) == 1 and "model_calls = 2" in events(frames, "error")[0]["detail"]


def assert_withheld_history(session):
    assistant, *results = session.history[1:]
    assert assistant["role"] == "assistant"
    assert [c["function"]["name"] for c in assistant["tool_calls"]] == ["propose_spec", "list_tools"]
    assert [m["tool_call_id"] for m in results if m["role"] == "tool"] == [c["id"] for c in assistant["tool_calls"]]
    assert [json.loads(m["content"]) for m in results] == [
        {"accepted": False, "error": "card_withheld", "message":
         "This card was not shown to the designer: its review did not finish. Propose it again if it is still wanted."},
        {"error": "card_pending"}]


@pytest.mark.parametrize("language,notice", [
    ("en", "The planner proposed a card, but its review did not finish, so the card was not shown."),
    ("zh", "规划员已提议任务卡，但审阅未完成，因此未显示该卡。"),
])
def test_budget_during_review_closes_tool_history(env, tmp_path, revit, reviewer_model, language, notice):
    client = configured(env, tmp_path, budget={"model_calls": 1})
    reviewer_model.script("planner", tool_turn(("propose_spec", {"spec": spec_for("create_wall", **WALL)}),
                                              ("list_tools", {})))
    response = client.post("/api/chat", headers={**HEADERS, "Accept-Language": language}, json={"message": BRIEF})
    frames = sse(response.text)
    assert notice in events(frames, "error")[0]["detail"]
    assert not events(frames, "spec") and not events(frames, "review")
    running, closed = events(frames, "tool")
    assert (running["status"], closed["status"]) == ("running", "ok") and '"accepted": true' in closed["preview"]
    session = get_session_store().get(response.headers["X-Session-Id"])
    assert session.spec is None
    assert_withheld_history(session)


@pytest.mark.parametrize("boundary", ["tool", "stage"])
def test_disconnect_during_review_closes_tool_history_before_next_request(client, revit, reviewer_model, boundary):
    reviewer_model.script("planner", tool_turn(("propose_spec", {"spec": spec_for("create_wall", **WALL)}),
                                              ("list_tools", {})))

    async def disconnect():
        incoming = Request({"type": "http", "method": "POST", "path": "/api/chat",
                            "headers": [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()],
                            "client": ("127.0.0.1", 45000)})
        response = await chat.chat(chat.ChatRequest(message=BRIEF), incoming, None)
        async with aclosing(response.body_iterator) as stream:
            async for frame in stream:
                (kind, data), = sse(frame)
                if kind == boundary and (data["role"] == "reviewer" or data.get("status") == "ok"):
                    break
            else:
                pytest.fail(f"Missing {boundary} frame")
        session = get_session_store().get(response.headers["X-Session-Id"])
        assert not session.bridge_turn.locked() and session.spec is None
        assert_withheld_history(session)

    asyncio.run(disconnect())


@pytest.mark.parametrize("language,notice", [
    ("en", "The plan step changed while its card was being reviewed."),
    ("zh", "审阅任务卡期间，计划步骤已更改。"),
])
def test_plan_step_guard_withholds_the_reviewed_card(client, revit, reviewer_model, language, notice):
    session = get_session_store().get_or_create()

    def change_step(_):
        session.plan.current.status = "skipped"
        return json_turn(PASS)

    reviewer_model.script("planner", tool_turn(("set_plan", {"steps": STEPS})), wall("wall"))
    reviewer_model.script("reviewer", change_step)
    response = client.post("/api/chat", headers={**HEADERS, "Accept-Language": language},
                           json={"session_id": session.session_id, "message": BRIEF})
    frames = sse(response.text)
    assert events(frames, "error") == [{"detail": notice}] and not events(frames, "spec")
    assert session.plan.current.id == "window" and session.spec is None
    assert json.loads(session.history[-1]["content"])["error"] == "card_withheld"


@pytest.mark.parametrize("language,label", [("en", "reviewer"), ("zh", "\u5ba1\u7a3f\u5458")])
def test_reviewer_limit_ends_both_stages_and_keeps_previous_card(client, revit, reviewer_model, language, label):
    session = get_session_store().get_or_create()
    session.spec = previous = {"task": "Earlier card"}
    reviewer_model.script("planner", wall())
    reviewer_model.script("reviewer", LIMIT)
    frames = sse(client.post("/api/chat", json={"message": BRIEF, "session_id": session.session_id},
                             headers={**HEADERS, "Accept-Language": language}).text)
    assert reviewer_model.roles == ["planner", "reviewer"]
    assert [(s["role"], s["status"]) for s in events(frames, "stage")[-2:]] == [
        ("reviewer", "end"), ("planner", "end")]
    assert label in events(frames, "error")[0]["detail"]
    assert not events(frames, "spec") and session.spec is previous
