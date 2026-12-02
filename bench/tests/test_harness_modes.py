import pytest

from bench.__main__ import build_parser, print_results
from bench.metrics import compare_runs, summarize
from bench.runner import chat_mode, validate_event
from bench.tests.test_bench import FakeHost, frame, response, spec, task, usage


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


REVIEW_FRAMES = """event: stage
data: {"role": "reviewer", "model": "reader", "status": "start"}

event: usage
data: {"role": "reviewer", "model": "reader", "round": 2, "input": 70, "output": 8, "cache_read": 4, "cache_write": 0, "ms": 3}

event: stage
data: {"role": "reviewer", "model": "reader", "status": "end"}

event: review
data: {"verdict": "pass", "note": "Matches the brief."}

"""


def test_recorded_review_counts_in_usage_and_compare():
    results = []
    for mode, review in [("roles", ""), ("checked", REVIEW_FRAMES)]:
        stage = {"role": "planner", "model": "fixture-model", "status": "start", "mode": mode}
        proposal = (frame("stage", stage) + frame("usage", usage()) + review
                    + response(("spec", spec()), ("stage", {**stage, "status": "end"})))
        host = FakeHost([proposal, response(("usage", usage("supervisor")), ("", "Done."))])
        run = host.run([task()], mode=mode)
        results.append({"summary": summarize([run])})
    row, = run["tasks"]
    assert row["correct"] and row["error"] is None and "review" not in [e["type"] for e in row["events"]]
    counts = {"calls": 1, "input": 70, "output": 8, "cache_read": 4, "cache_write": 0, "ms": 3, "tool_calls": 0}
    assert row["by_role"]["reviewer"] == run["by_role"]["reviewer"] == counts
    assert results[1]["summary"]["by_role"]["reviewer"]["input"]["median"] == 70
    diff, = compare_runs(*results)
    assert diff["tokens"]["calls"]["delta"] == 1
    assert diff["tokens"]["input"]["delta"] == 70 and diff["tokens"]["output"]["delta"] == 8


@pytest.mark.parametrize("role", ["reviewer", "scout", "looker"])
def test_additional_roles_on_all_trace_events(role):
    for kind in ("stage", "usage", "tool"):
        validate_event({"type": kind, "role": role, "id": "1.1.1", "status": "ok"})
