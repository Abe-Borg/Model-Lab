"""From test results to a verdict. What was not proven right is never counted as right."""

import pytest
from conftest import ROOT

from modellab import ModelLabError, config, verify

BENCHMARK = config.load_benchmark(ROOT / "benchmarks" / "pdf-rotation")


def junit(**results):
    cases = {"test_" + check.id.replace("-", "_"): "" for check in BENCHMARK.checks} | results
    inner = "".join(
        f'<testcase name="{name}" time="0.1">{body}</testcase>' for name, body in cases.items() if body is not None
    )
    return f"<testsuites><testsuite>{inner}</testsuite></testsuites>".encode()


@pytest.mark.parametrize(
    ("results", "verdict", "points"),
    [
        ({}, "pass", 100),
        ({"test_rotated_90": '<failure message="short">the whole message</failure>'}, "fail", 90),
        ({"test_crop_beyond_media": "<failure/>"}, "pass", 95),  # not required
        ({"test_rotated_90": "<error>broke</error>"}, "error", 90),
        ({"test_rotated_90": "<skipped/>"}, "error", 90),
        ({"test_rotated_90": None}, "error", 90),  # did not run at all
        ({"test_rotated_90": None, "test_rotated_180": "<failure/>"}, "error", 85),
    ],
)
def test_verdicts(results, verdict, points):
    judgement = verify.judge(BENCHMARK, junit(**results))
    assert (judgement["verdict"], judgement["points"]) == (verdict, points)


def test_the_whole_message_is_kept():
    judgement = verify.judge(BENCHMARK, junit(test_rotated_90='<failure message="short">the whole message</failure>'))
    assert judgement["checks"][0]["message"] == "the whole message"


def test_a_check_missing_from_the_rubric_is_an_error():
    with pytest.raises(ModelLabError, match="test_surprise"):
        verify.judge(BENCHMARK, junit(test_surprise=""))


@pytest.mark.parametrize("timed_out", [True, False])
def test_checks_that_do_not_finish_are_an_error_and_not_a_fail(monkeypatch, timed_out):
    ended = verify.containers.Ended(exit_code=137, seconds=1, timed_out=timed_out)
    monkeypatch.setattr(
        verify.containers, "run_checks", lambda *a, **k: (verify.freeze.Snapshot(), "last words", ended)
    )
    judgement, _ = verify.verify(BENCHMARK, "image", {}, {})
    assert judgement["verdict"] == "error" and judgement["output"] == "last words"
    assert ("out of time" in judgement["problem"]) is timed_out
