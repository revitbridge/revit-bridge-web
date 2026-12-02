from types import SimpleNamespace

import pytest

from backend.api import chat
from backend.session import get_session_store
from tests.fake_model import json_turn
from tests.reviewer_model import model, reviewer_model
from tests.test_auto_run import BRIEF, wall
from tests.test_host_loop import HEADERS, events, sse
from tests.test_reviewer import REVISE, configured


@pytest.mark.parametrize("budget", [{"model_calls": 2}, {"seconds": 10}])
def test_first_revise_releases_card_when_another_planner_call_is_over_budget(env, tmp_path, revit, reviewer_model, budget):
    client = configured(env, tmp_path, budget=budget)
    now = 100
    env.setattr(chat, "time", SimpleNamespace(monotonic=lambda: now))

    def revise(_):
        nonlocal now
        now += 10
        return json_turn(REVISE)

    reviewer_model.script("planner", wall())
    reviewer_model.script("reviewer", revise)
    response = client.post("/api/chat", json={"message": BRIEF}, headers=HEADERS)
    frames = sse(response.text)
    review, = events(frames, "review")
    card, = events(frames, "spec")
    assert review == {"verdict": "revise", "note": REVISE["note"], "sent_back": False}
    assert frames[frames.index(("review", review)) + 1] == ("spec", card)
    assert reviewer_model.roles == ["planner", "reviewer"]
    assert "budget reached" in events(frames, "error")[0]["detail"]
    assert get_session_store().get(response.headers["X-Session-Id"]).spec == card["spec"]
