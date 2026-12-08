"""Verified designer selection attached to a service turn."""
import pytest
from backend import chat_context
from backend.api import bridge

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


def test_assistant_selection_is_not_attached(local_env, make_client, picker, model):
    observed = many(picker, 1)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        bridge.device_selection().assistant = True
        model.turns.append(text_turn("Hello"))
        _, frames = start(client, "Hello", current_selection=observed)
    assert not events(frames, "context")
    assert "harness element read" not in model.last_messages()[-1]["content"]


@pytest.mark.parametrize("change", ["stamp", "generation", "assistant"])
def test_selection_changed_during_read_is_refused(local_env, make_client, picker, model, monkeypatch, change):
    observed = many(picker, 1)
    current = dict(observed)
    native(picker["fake"], {STATE: lambda _: current})
    original = chat_context.mention_candidates

    async def change_after_page(*args, **kwargs):
        page = await original(*args, **kwargs)
        if change == "stamp":
            current["stamp"] = "new"
        elif change == "generation":
            bridge.device_selection().generation += 1
        else:
            bridge.device_selection().assistant = True
        return page

    monkeypatch.setattr(chat_context, "mention_candidates", change_after_page)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        response = client.post("/api/chat", headers=HEADERS, json={"message": "Inspect", "current_selection": observed})
    assert response.status_code == 409 and response.json()["error"] == "selection_changed"
    assert not model.requests


@pytest.mark.parametrize("failure", ["state", "page", "timeout"])
def test_failed_selection_is_omitted_but_explicit_picks_reach_model(local_env, make_client, picker, model, monkeypatch, failure):
    observed = many(picker, 1)
    if failure == "state":
        native(picker["fake"], {STATE: lambda _: {}})
    else:
        async def failed_page(*args, **kwargs):
            if failure == "timeout":
                raise TimeoutError
            return {"error": "read_failed"}
        monkeypatch.setattr(chat_context, "mention_candidates", failed_page)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        model.turns.append(text_turn("Read"))
        _, frames = start(client, "Inspect", current_selection=observed, mentions=[{"kind": "level", "id": 2}])
    context, = events(frames, "context")
    assert context["selection_omitted"] is True and not context["elements"]
    prompt = str(model.last_messages())
    assert "selection could not be read and was omitted" in prompt and "level: L2" in prompt


def test_combined_distinct_element_limit(local_env, make_client, picker, model):
    observed = many(picker, 200)
    picker["elements"] = [*picker["elements"], {**picker["elements"][0], "id": 999}]
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        body = {"message": "Inspect", "current_selection": observed}
        refused = client.post("/api/chat", headers=HEADERS, json={**body, "mentions": [{"kind": "element", "id": 999}]})
        assert refused.status_code == 422 and refused.json()["error"] == "too_many_elements"
        assert not model.requests
        model.turns.append(text_turn("Read"))
        _, frames = start(client, "Inspect", current_selection=observed, mentions=[{"kind": "element", "id": 100}])
    assert events(frames, "context")[0]["counts"]["elements"] == 200


@pytest.mark.parametrize("change", [{"stamp": "obsolete"}, {"document_id": "different"}])
def test_stale_attachment_is_refused_before_provider(local_env, make_client, picker, model, change):
    observed = many(picker, 1)
    local_env.setenv("ALLOW_BROWSER_KEYS", "on")
    with make_client(**LOCAL) as client:
        response = client.post("/api/chat", headers=HEADERS, json={"message": "Read", "current_selection": {**observed, **change}})
        assert response.status_code == 409 and response.json()["error"] == "selection_changed"
        assert not model.requests
