import pytest

from bench.__main__ import build_parser, print_results
from bench.metrics import summarize
from bench.runner import chat_mode


def test_cli_profile_name_and_reported_default():
    name = "fast_2"
    assert build_parser().parse_args(["run", "--label", "trial", "--mode", name]).mode == name
    assert chat_mode({"chatModeDefault": name}, [])["host"] == name


def test_print_results_shows_host_default_profile(capsys):
    print_results({"label": "trial", "repeat": 1, "mode": "synthetic", "base_url": "http://localhost",
                   "chat": chat_mode({"chatModeDefault": "fast_2"}, []), "summary": summarize([]), "runs": []})
    assert "host default fast_2;" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["Fast", "two-words", "a" * 33, ""])
def test_cli_requires_a_valid_mode_name(name):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["run", "--label", "trial", "--mode", name])
