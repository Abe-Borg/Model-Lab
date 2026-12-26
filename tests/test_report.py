"""The comparison says what happened: nothing dropped, nothing overstated, nothing taken on trust."""

import json
import re

import pytest
from fakes import BAD, GOOD, call, judgement, play, records

from modellab import ModelLabError, containers, report, runner
from modellab.containers import Ended

KILLED = {"sample": "killed", "ended": Ended(143, 1200.0, timed_out=True)}


def results(run):
    text = report.write(run.folder)
    page = (run.folder / "report.html").read_text(encoding="utf-8")
    return text, page, json.loads((run.folder / "results.json").read_text(encoding="utf-8"))


@pytest.fixture
def mixed(tmp_path):
    """Arms take turns: 01 low good, 02 medium wrong, 03 medium timeout, 04 low good, 05 low API error, 06 never."""
    refused = {"sample": "api-error-400", "ended": Ended(1, 5.0), "log": []}
    run = play(tmp_path, [{}, {"usd": 0.3}, {**KILLED, "usd": 0.2}, {"usd": 0.12}, refused], [GOOD, BAD, GOOD])
    assert [trial["arm"] for trial in run.trials] == ["low", "medium", "medium", "low", "low", "medium"]
    return run


def test_every_planned_trial_is_listed_with_how_it_ended(mixed):
    text, page, data = results(mixed)
    assert [trial["state"] for trial in data["trials"]] == [
        "completed", "completed", "timeout", "completed", "api_error", "not_started",
    ]  # fmt: skip
    for trial in mixed.trials:
        assert trial["id"] in text and f'id="{trial["id"]}"' in page
        assert runner.STATES[trial["state"]] in page
    assert "05-low is not counted: api error." in text and "06-medium is not counted: not started." in text
    assert "The run stopped early" in text


def test_rates_only_use_trials_that_say_something_about_the_agent(mixed):
    arms = results(mixed)[2]["summary"]["arms"]
    low, medium = arms["low"], arms["medium"]
    assert (low["planned"], low["counted"], low["successes"]) == (3, 2, 2)
    # The timed-out trial counts, and is no success although its work passed every check.
    assert (medium["planned"], medium["counted"], medium["successes"], medium["correct"]) == (3, 2, 0, 1)
    assert medium["with_regressions"] == 1 and medium["false_claims"] == 1
    assert low["not_counted"] == {"05-low": "api_error"} and medium["not_counted"] == {"06-medium": "not_started"}


def test_a_trial_without_proof_of_its_model_and_effort_counts_neither_way(tmp_path):
    log = [*call(1, "medium")]  # in a trial of the arm "low"
    text, _, data = results(play(tmp_path, [{"log": log}]))
    assert data["trials"][0]["treatment"]["confirmed"] is False
    assert data["summary"]["arms"]["low"]["not_counted"] == {"01-low": "model and effort not confirmed"}
    assert "01-low is not counted: model and effort not confirmed." in text


def test_the_numbers_come_with_their_uncertainty(mixed):
    text, _, data = results(mixed)
    low = data["summary"]["arms"]["low"]
    assert low["success_interval"] == [0.342, 1.0]
    assert low["usd"] == {"median": pytest.approx(0.11), "min": 0.1, "max": 0.12}
    assert "low succeeded in 2 of 2 trials, medium in 0 of 2. A difference like this could easily be chance" in text
    assert "The ranges do not overlap" in text


def test_statistics():
    assert report.interval(3, 3) == [0.438, 1.0] and report.interval(0, 0) is None
    assert report.interval(0, 3) == [0.0, 0.562] and report.interval(5, 10) == [0.237, 0.763]
    assert report.chance(3, 3, 0, 3) == pytest.approx(0.1) and report.chance(2, 3, 2, 3) == 1
    assert report.chance(8, 10, 1, 10) == pytest.approx(0.005477, abs=1e-6)


def test_no_difference_is_not_sold_as_a_proof_of_equality(tmp_path):
    text, _, _ = results(play(tmp_path))
    assert "That shows no difference. With so few trials, a true success rate of 44% is still possible." in text


def test_an_arm_without_results_allows_no_comparison(tmp_path):
    text, _, data = results(play(tmp_path, [{"raises": containers.DockerError("gone")}]))
    assert data["summary"]["arms"]["low"]["counted"] == 0
    assert "No comparison is possible: no trial of low, medium counts." in text


def test_spending_that_is_not_certain_is_shown_as_a_range(tmp_path):
    log = [*call(1, "low", 0.5), *call(2, "low", outcome="cut", upper=0.8)]
    text, page, data = results(play(tmp_path, [{"log": log}]))
    assert "$0.500 (at most $1.30)" in text and "$0.500 (at most $1.30)" in page
    assert data["summary"]["upper_usd"] == pytest.approx(1.3 + 0.5)


def test_work_that_could_not_be_checked_counts_neither_way(tmp_path):
    _, page, data = results(play(tmp_path, verdicts=[containers.DockerError("no space left")]))
    low = data["summary"]["arms"]["low"]
    assert low["counted"] == 2 and low["not_counted"] == {"01-low": "not verified"}
    assert "The work could not be checked: no space left" in page


def test_text_from_the_agent_cannot_act_in_the_page(tmp_path):
    attack = "</pre><script>alert(1)</script><img src=x onerror=alert(1)>"
    wrong = judgement("rotated-90")
    wrong["checks"][0]["message"] = attack
    run = play(tmp_path, [{"files": {f"sheetmark/{attack.replace('/', '')}.py": attack.encode()}}], [(wrong, {})])
    path = run.folder / "trials" / "01-low" / "trial.json"
    trial = json.loads(path.read_text(encoding="utf-8"))
    trial["agent"]["final_message"] = attack
    path.write_text(json.dumps(trial), encoding="utf-8")
    page = results(run)[1]
    assert "&lt;script&gt;" in page and "<script" not in page and "<img src=x" not in page
    assert "default-src 'none'; img-src data:; style-src 'unsafe-inline'" in page
    assert not re.search(r"""\s(src|href)=["']?(https?:|//)""", page)  # nothing is loaded from anywhere


def test_failed_checks_come_with_their_message_and_picture(tmp_path):
    page = results(play(tmp_path, verdicts=[BAD]))[1]
    assert "what went wrong with rotated-90" in page and 'src="data:image/svg+xml;base64,' in page


def test_a_rehearsal_cannot_be_mistaken_for_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "REHEARSAL_MINUTES", 20)
    text, page, data = results(play(tmp_path, rehearsal=True))
    assert data["run"]["kind"] == "rehearsal" and text.startswith("REHEARSAL") and "Rehearsal. " in page
    assert "succeeded in" not in text and "succeeded in" not in page  # no conclusions


def test_a_run_that_was_killed_still_gives_an_honest_report(tmp_path):
    run = play(tmp_path)
    path = run.folder / "trials" / "02-medium"
    trial = json.loads((path / "trial.json").read_text(encoding="utf-8"))
    kept = {key: trial[key] for key in ("id", "block", "arm", "effort", "detail", "started_at")}
    (path / "trial.json").write_text(json.dumps({**kept, "state": "running", "verdict": "not_run", "success": False}))
    (path / "gateway.jsonl").write_text("\n".join(map(json.dumps, call(1, "medium", 0.4))) + '\n{"event": "ca')
    text, page, data = results(run)
    assert data["trials"][1]["spending"]["measured_usd"] == 0.4  # taken from the gateway's own log
    assert data["summary"]["arms"]["medium"]["not_counted"] == {"02-medium": "running"}
    assert "Was running when this was written" in page


def test_other_runs_are_shown_and_marked_when_not_comparable(tmp_path):
    first, second, third = (play(tmp_path, name=name) for name in ("1", "2", "3"))
    record = json.loads((first.folder / "run.json").read_text(encoding="utf-8"))
    record["benchmark"]["parts"]["prompt"], record["benchmark"]["version"] = "sha256:other", 7
    (first.folder / "run.json").write_text(json.dumps(record), encoding="utf-8")
    report.write(first.folder)
    report.write(second.folder)
    (tmp_path / "damaged").mkdir()
    (tmp_path / "damaged" / "results.json").write_text("{", encoding="utf-8")
    report.write(third.folder)
    rows = report.history(third.folder, third.record)
    assert [(record["id"], same) for record, _, same in rows] == [
        ("1", False), ("1", False), ("2", True), ("2", True), ("3", True), ("3", True),
    ]  # fmt: skip
    assert "differs (version 7)" in results(third)[1]


def test_only_run_folders_can_be_reported(tmp_path):
    with pytest.raises(ModelLabError, match="does not hold the records of a run"):
        report.write(tmp_path)


def test_a_repeated_check_shows_up_in_the_report(tmp_path):
    run = play(tmp_path, verdicts=[BAD])
    runner.recheck(run.folder, run.benchmark, run.lock, lambda files: GOOD, say=lambda text: None)
    data = results(run)[2]
    assert data["trials"][0]["success"] and data["trials"][0]["earlier_judgements"][0]["judgement"]["verdict"] == "fail"
    assert records(run)[0]["verdict"] == "pass"
