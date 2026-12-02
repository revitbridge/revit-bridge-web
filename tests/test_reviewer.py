import json
from types import SimpleNamespace

import pytest
from revit_bridge.mentions import mention_block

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
from tests.test_roles import DONE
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


def test_reviewer_sees_only_this_message_selections_spec_and_reconcile(client, picker, reviewer_model):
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
