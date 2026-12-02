import json
from types import SimpleNamespace

import pytest

from backend.api import chat
from backend.log_store import get_log_store
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.test_auto_run import rotate_turn
from tests.test_chat_modes import ADMIN, host, model
from tests.test_harness_profiles import write_harness
from tests.test_harness_report import AUTO_RUN_STATE
from tests.test_host_loop import HEADERS, events, sse, tokens
from tests.test_model_settings import GROUP
from tests.test_models_file import MIXED, keys, write_models
from tests.test_multi_step import execute, request, start
from tests.test_roles import DONE, FAILED
from tests.test_workflows import writes


@pytest.mark.parametrize("local,headers,mode,expected", [
    (True, {}, "inspect", "inspect"), (False, {}, "inspect", "roles"), (False, ADMIN, "inspect", "inspect"),
    (False, {}, "auto", "inspect"), (True, {}, None, "inspect"),
])
def test_named_mode_access_and_auto(env, revit, tmp_path, model, local, headers, mode, expected):
    fields = {"default": "inspect"} if mode in (None, "auto") else {}
    write_harness(tmp_path, {"inspect": {"base": "roles_analyst"}}, **fields)
    client = host(env, local=local)
    model.script("analyst", json_turn({"route": "query"}))
    model.script("planner", text_turn("ok"))
    response = client.post("/api/chat", json={"message": "levels?", "mode": mode}, headers={**HEADERS, **headers})
    assert response.status_code == 200, response.text
    frames = sse(response.text)
    assert model.roles == (["analyst", "planner"] if expected == "inspect" else ["planner"])
    stages = events(frames, "stage")
    assert stages[0]["mode"] == expected and all("mode" not in s for s in stages[1:])
    rows = get_log_store().calls_of_session(response.headers["X-Session-Id"])
    assert [r["mode"] for r in rows] == [expected] * len(model.requests)


def test_only_the_retry_planner_segment_uses_the_library_target(keys, tmp_path, model):
    write_harness(tmp_path, {"repair": {"base": "roles", "escalate": {"planner": "small"}}}, default="repair")
    write_models(tmp_path, MIXED)
    client = host(keys, local=True)
    model.script("planner", text_turn("first"), tool_turn(("list_tools", {})), text_turn("revised"))
    first = client.post("/api/chat", json={"message": "make a wall"})
    sid = first.headers["X-Session-Id"]
    model.script("supervisor", json_turn({"verdict": "retry", "report": "Failed.", "fix": "Try L1."}))
    report = client.post("/api/chat", json={"execution": FAILED, "session_id": sid})
    frames = sse(report.text)
    assert [r["model"] for r in model.requests_of("planner")] == ["main-model", "small-model", "small-model"]
    assert model.requests_of("planner")[1]["max_tokens"] == 512
    assert [(s["status"], s["model"]) for s in events(frames, "stage") if s["role"] == "planner"] == [
        ("start", "small-model"), ("end", "small-model")]
    assert [u["model"] for u in events(frames, "usage")] == ["small-model"] * 3
    rows = get_log_store().calls_of_session(sid)
    assert [r["model"] for r in rows] == ["main-model", "small-model", "small-model", "small-model"]


def test_done_continues_the_plan_without_escalation(env, tmp_path, model, writes, monkeypatch):
    write_harness(tmp_path, {"planned": {"base": "roles_analyst", "escalate": {"planner": "strong"}}},
                  default="planned")
    client = host(env, local=True)
    monkeypatch.setattr(chat, "resolve_entry", lambda name: pytest.fail("done must use the normal planner"))
    sid, spec = start(client, model)
    receipt = execute(client, sid, spec)
    assert receipt["success"]
    model.script("supervisor", json_turn(DONE))
    model.script("planner", text_turn("Next step."))
    _, frames = request(client, session_id=sid, execution=receipt)
    assert [(s["role"], s["model"]) for s in events(frames, "stage") if s["status"] == "start"] == [
        ("supervisor", "fake-1"), ("planner", "fake-1")]


@pytest.mark.parametrize("entry,label", [
    ("Studio", None), ("gone", "gone"), ("n" * 16, "n" * 16), ("n" * 17, "<entry not shown>"),
])
def test_json_repair_uses_saved_entry_or_warns_and_falls_back(env, tmp_path, model, caplog, entry, label):
    write_harness(tmp_path, {"inspect": {"base": "roles_analyst", "escalate": {"analyst": entry}}}, default="inspect")
    client = host(env, local=True)
    if entry != "gone":
        # Saved after startup, in the isolated store supplied by the suite.
        store = tmp_path / "web-home" / "secrets.json"
        store.parent.mkdir(exist_ok=True)
        body = GROUP if entry == "Studio" else {**GROUP, "api_key": ""}
        store.write_text(json.dumps({"library": {entry: body}}), encoding="ascii")
    model.script("analyst", text_turn("bad json"), json_turn({"route": "chat", "note": "hello"}))
    response = client.post("/api/chat", json={"message": "hi"}, headers=HEADERS)
    frames = sse(response.text)
    names = ["fake-1", GROUP["model"] if entry == "Studio" else "fake-1"]
    assert [r["model"] for r in model.requests] == names
    assert [r["model"] for r in events(frames, "usage")] == names
    assert [r["model"] for r in get_log_store().calls_of_session(response.headers["X-Session-Id"])] == names
    assert [(s["status"], s["model"]) for s in events(frames, "stage")] == [("start", "fake-1"), ("end", "fake-1")]
    warnings = [r.getMessage() for r in caplog.records if "escalation entry" in r.getMessage()]
    if label is None:
        assert warnings == []
    else:
        warning, = warnings
        assert warning == f"Harness profile inspect: analyst escalation entry {label} unavailable; using the role's normal model"
        assert GROUP["base_url"] not in warning and GROUP["api_key"] not in warning


def test_output_limit_never_triggers_repair_or_library_lookup(env, tmp_path, model, monkeypatch):
    write_harness(tmp_path, {"review": {"base": "roles", "escalate": {"supervisor": "absent"}}}, default="review")
    client = host(env, local=True)
    monkeypatch.setattr(chat, "resolve_entry", lambda name: pytest.fail("unexpected escalation"))
    model.script("supervisor", {"finish": "length"})
    frames = sse(client.post("/api/chat", json={"execution": FAILED}, headers=HEADERS).text)
    assert "Output limit used up" in events(frames, "error")[0]["detail"]
    assert model.roles == ["supervisor"]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_budget_stops_before_repair_and_resets_next_request(env, tmp_path, model, language):
    write_harness(tmp_path, {"review": {"base": "roles", "budget": {"model_calls": 1}}}, default="review")
    client = host(env, local=True)
    model.script("supervisor", text_turn("bad json"))
    response = client.post("/api/chat", json={"execution": FAILED}, headers={**HEADERS, "Accept-Language": language})
    frames = sse(response.text)
    sid = response.headers["X-Session-Id"]
    assert [e for e, _ in frames][-3:] == ["usage", "stage", "error"]
    notice = events(frames, "error")[0]["detail"]
    assert "model_calls = 1" in notice
    assert ("planner has not been told" if language == "en" else "\u6267\u884c\u7ed3\u679c") in notice
    assert [u["round"] for u in events(frames, "usage")] == [1]
    assert len(get_log_store().calls_of_session(sid)) == 1
    model.script("planner", text_turn("ok"))
    frames = sse(client.post("/api/chat", json={"message": "continue", "session_id": sid}, headers=HEADERS).text)
    assert frames[-1][0] == "done" and model.roles == ["supervisor", "planner"]


def test_seconds_checked_between_calls(env, tmp_path, model, monkeypatch):
    write_harness(tmp_path, {"short": {"base": "single", "budget": {"seconds": 10}}}, default="short")
    client = host(env, local=True)
    now = 100.0
    monkeypatch.setattr(chat, "time", SimpleNamespace(monotonic=lambda: now))
    def first(_body):
        nonlocal now
        now += 10
        return tool_turn(("list_tools", {}))
    model.script("single", first)
    frames = sse(client.post("/api/chat", json={"message": "list tools"}, headers=HEADERS).text)
    assert events(frames, "stage")[0]["mode"] == "short"
    assert "seconds = 10" in events(frames, "error")[0]["detail"]
    assert model.roles == ["single"]


@pytest.fixture(params=["en", "zh"])
def stopped_auto_report(env, tmp_path, model, revit, request):
    write_harness(tmp_path, {"short": {"base": "roles", "budget": {"model_calls": 1}}}, default="short")
    client = host(env, local=True)
    model.script("planner", rotate_turn(element_ids="93,94"))
    response = client.post("/api/chat", headers={**HEADERS, "Accept-Language": request.param},
                           json={"message": "Rotate them, angle=90, element_ids=93,94", "run": "auto"})
    return client, response, request.param


def test_budget_includes_auto_execution_report(stopped_auto_report, model):
    _, response, language = stopped_auto_report
    frames = sse(response.text)
    receipt, = events(frames, "execution")
    assert receipt["success"]
    assert events(frames, "stage")[-1]["role"] == "supervisor"
    assert [e for e, _ in frames][-2:] == ["stage", "error"]
    head = "Turn budget reached (model_calls = 1)." if language == "en" else "本轮已达到预算上限（model_calls = 1）。"
    gap = " " if language == "en" else ""
    assert frames[-1][1]["detail"] == f"{head}{gap}" + AUTO_RUN_STATE[language].format(evidence=receipt["evidence_id"])
    assert model.roles == ["planner"] and len(events(frames, "usage")) == 1


def test_next_message_triggers_only_the_pending_auto_report(stopped_auto_report, model):
    client, response, _ = stopped_auto_report
    stopped = sse(response.text)
    assert stopped[-1][0] == "error"
    receipt, = events(stopped, "execution")
    message = "Count the doors on level three."
    report = "The host rotated the two elements."
    model.script("supervisor", json_turn({"verdict": "done", "report": report}))
    _, replay = request(client, session_id=response.headers["X-Session-Id"], message=message)
    assert replay[0] == ("execution", receipt)
    assert tokens(replay) == report
    assert replay[-1][0] == "done"
    assert model.roles == ["planner", "supervisor"]
    assert message not in json.dumps(model.requests)
