import pytest

from bench.__main__ import build_parser
from bench.runner import chat_mode


def test_cli_profile_name_and_reported_default():
    name = "fast_2"
    assert build_parser().parse_args(["run", "--label", "trial", "--mode", name]).mode == name
    assert chat_mode({"chatModeDefault": name}, [])["host"] == name


@pytest.mark.parametrize("name", ["Fast", "two-words", "a" * 33, ""])
def test_cli_requires_a_valid_mode_name(name):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["run", "--label", "trial", "--mode", name])
