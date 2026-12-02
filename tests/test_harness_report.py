import pytest

from backend.log_store import get_log_store
from backend.session import get_session_store
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.test_auto_run import BRIEF, rotate_turn, simulated_wall_counter, wall
from tests.test_chat_modes import model
from tests.test_deploy_mode import LOCAL
from tests.test_harness_profiles import write_harness
from tests.test_host_loop import sse
from tests.test_provider_compat import ENTRY_OWN, HEAD, LIMIT, keys, models_text, write_models
from tests.test_roles import FAILED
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
