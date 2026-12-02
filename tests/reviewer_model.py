"""Opt-in role detection for tests that script the reviewer."""
import pytest

from tests.fake_model import ROLE_OPENINGS
from tests.test_roles import model


@pytest.fixture
def reviewer_model(model, monkeypatch):
    monkeypatch.setitem(ROLE_OPENINGS, "You are the reviewer", "reviewer")
    return model
