"""Provider metering as exposed by the host, from streamed HTTP through the usage API."""
import pytest

from tests.chat_helpers import HEADERS, events, model
from tests.fake_model import USAGE_SHAPES, text_turn
from tests.test_chat import local_chat, start


@pytest.mark.parametrize("shape", USAGE_SHAPES)
def test_provider_counts_reach_events_and_usage(local_chat, model, shape):
    usage, expected = USAGE_SHAPES[shape]
    model.turns.append(text_turn("Read", usage=usage))
    sid, frames = start(local_chat, "Read project information", {**HEADERS, "X-Run-Label": "usage"})
    event, = events(frames, "usage")
    row, = local_chat.get("/api/usage", params={"session_id": sid}).json()["items"]
    for record in (row, event):
        assert tuple(record[k] for k in ("input", "output", "cache_read", "cache_write")) == expected
    assert row["run_label"] == "usage"
