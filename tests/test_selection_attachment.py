"""Verified designer selection attached to a service turn."""
import pytest

from tests.chat_helpers import HEADERS, events, model
from tests.fake_model import text_turn
from tests.test_chat import start
from tests.test_deploy_mode import LOCAL
from tests.test_mentions import picker
from tests.test_selection_capture import STATE, native

SELECTED = {"count": 1, "stamp": "selected", "document_id": "fake-document"}


def many(picker, count=21):
    rows = [{"id": 100 + i, "name": "Target", "category": "OST_Walls" if i else "OST_Doors",
             "level": "L1"} for i in range(count)]
    picker.update(elements=rows, selection=rows)
    state = {**SELECTED, "count": count}
    native(picker["fake"], {STATE: lambda _: dict(state)})
    return state



def test_verified_pages_use_the_observed_count(local_env, make_client, picker, model):
    observed = many(picker, 21)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        model.turns.append(text_turn("Read"))
        _, frames = start(client, "Read the selection", current_selection={**observed, "count": 1})
        context, = events(frames, "context")
        assert {row["id"] for row in context["elements"]} == set(range(100, 121))


@pytest.mark.parametrize("change", [{"stamp": "obsolete"}, {"document_id": "different"}])
def test_stale_attachment_is_refused_before_provider(local_env, make_client, picker, model, change):
    observed = many(picker, 1)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        response = client.post("/api/chat", headers=HEADERS, json={"message": "Read", "current_selection": {**observed, **change}})
        assert response.status_code == 409 and response.json()["error"] == "selection_changed"
        assert not model.requests
