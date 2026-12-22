"""Running an experiment: everything is recorded, nothing is counted as better than it was, money is safe."""

import json
from collections import Counter

import pytest
from conftest import EXPERIMENT_FILE
from fakes import BAD, EXPERIMENT, FIXTURE, GOOD, KEY, LOCK, call, judgement, play, records
from test_claude_code import SAMPLES

from modellab import ModelLabError, config, containers, freeze, report, runner, verify
from modellab.containers import Ended

STOPPED = Ended(exit_code=1, seconds=60.0)


def test_the_plan_is_balanced_and_repeatable():
    trials = runner.plan_trials(EXPERIMENT)
    assert Counter(trial["arm"] for trial in trials) == {"low": 3, "medium": 3}
    assert all({t["arm"] for t in trials if t["block"] == block} == {"low", "medium"} for block in (1, 2, 3))
    assert [trial["arm"] for trial in trials[::2]] in (["low", "medium", "low"], ["medium", "low", "medium"])
    assert trials == runner.plan_trials(EXPERIMENT)


def test_a_run_in_which_everything_goes_right(tmp_path):
    run = play(tmp_path)
    trials = records(run)
    assert run.finished and run.record["status"] == "finished" and run.record["stopped_because"] is None
    assert [trial["state"] for trial in trials] == ["completed"] * 6
    assert all(trial["success"] and trial["verdict"] == "pass" and trial["treatment"]["confirmed"] for trial in trials)
    assert {trial["input"] for trial in trials} == {LOCK["parts"]["fixture"]}
    assert [stage.settings["effort"] for stage in run.stages] == [trial["arm"] for trial in trials]
    assert len({stage.settings["token"] for stage in run.stages}) == 6
    assert {stage.settings["upstream"] for stage in run.stages} == {"https://api.anthropic.com"}


def test_editing_the_checks_during_a_run_has_no_effect_on_it(copied, monkeypatch):
    experiment = config.load_experiment(copied / "experiments" / EXPERIMENT_FILE.name)
    lock = freeze.verify_lock(experiment.benchmark)
    run = runner.Run(experiment, lock, copied / "run")
    run.environment_image = {"tag": "environment:1"}
    path = experiment.benchmark.folder / "checks" / "test_checks.py"
    before = path.read_bytes()
    path.write_bytes(before + b"# later\n")

    given = []
    monkeypatch.setattr(verify, "verify", lambda *arguments: given.append(arguments))
    run.verify({})
    assert given[0][2]["test_checks.py"] == before
    with pytest.raises(ModelLabError, match="Different: checks"):
        runner.Run(experiment, lock, copied / "another run")


def test_the_whole_plan_is_on_record_before_the_first_trial_starts(tmp_path):
    seen = []

    def look():
        folders = sorted((tmp_path / "run" / "trials").iterdir())
        seen.append([json.loads((folder / "trial.json").read_text())["state"] for folder in folders])

    play(tmp_path, [{"before": look}])
    assert seen == [["running", *["not_started"] * 5]]


@pytest.mark.parametrize(
    ("stage", "state", "detail"),
    [
        ({"sample": "killed", "ended": Ended(143, 1200.0, timed_out=True)}, "timeout", "1200 s"),
        ({"sample": "refused-by-gateway", "ended": STOPPED, "stopped": "budget"}, "budget_stop", "because of budget"),
        ({"sample": "turn-limit", "ended": STOPPED}, "turn_limit", "turns"),
        ({"sample": "killed", "ended": Ended(137, 60.0)}, "agent_error", "no final report"),
        ({"sample": "killed", "ended": Ended(137, 60.0, out_of_memory=True)}, "agent_error", "out of memory"),
        ({"ended": Ended(0, 60.0, out_of_memory=True)}, "completed", ""),  # one of its commands ran out of memory
        ({"ended": Ended(1, 60.0)}, "agent_error", "exit code 1"),  # says it finished, but did not end well
        ({"sample": "api-error-400", "ended": STOPPED}, "api_error", "status 400"),
        ({"stopped": "metering", "ended": STOPPED}, "metering_stop", "because of metering"),
        ({"stopped": "unpriceable", "ended": STOPPED}, "metering_stop", "because of unpriceable"),
        ({"stopped": "treatment", "ended": STOPPED}, "treatment_error", "because of treatment"),
    ],
)
def test_every_kind_of_ending_is_told_apart(tmp_path, stage, state, detail):
    trial = records(play(tmp_path, [stage]))[0]
    assert trial["state"] == state and detail in trial["detail"]
    assert trial["success"] is (state == "completed")
    assert trial["verdict"] == "pass" and trial["judgement"]["points"] == 100  # its work is judged all the same


def test_a_claim_is_not_a_success(tmp_path):
    trial = records(play(tmp_path, verdicts=[BAD]))[0]
    assert trial["agent"]["claim"] == "complete" and trial["state"] == "completed"
    assert trial["verdict"] == "fail" and trial["success"] is False


def test_touching_protected_files_is_noticed_and_has_no_effect_on_the_checks(tmp_path):
    files = {"tests/test_cli.py": b"def test(): pass\n", "sheetmark/coords.py": b"new\n", "samples/mine.pdf": b"extra"}
    run = play(tmp_path, [{"files": files, "deleted": ["samples/M-201.pdf"]}])
    trial = records(run)[0]
    assert trial["changes"]["rules_broken"] == ["samples/M-201.pdf", "tests/test_cli.py"]
    assert trial["verdict"] == "pass" and trial["success"] is False
    patch = (run.folder / "trials" / trial["id"] / "changes.patch").read_text(encoding="utf-8")
    assert "+++ b/tests/test_cli.py" in patch and "Binary file samples/M-201.pdf deleted" in patch


# --- Money -------------------------------------------------------------------------------------------


def test_a_block_only_starts_if_all_of_it_is_covered(tmp_path):
    run = play(tmp_path, [{"usd": 1.5}] * 6, authorized=9.0)  # each pair can cost $6
    states = [trial["state"] for trial in records(run)]
    assert states == ["completed", "completed", "completed", "completed", "not_started", "not_started"]
    assert not run.finished and run.record["status"] == "stopped"
    assert "$9.00 is authorized and up to $6.00 is spent" in run.record["stopped_because"]
    assert all(run.record["stopped_because"] in trial["detail"] for trial in records(run)[4:])


def test_calls_of_unknown_cost_count_in_full(tmp_path):
    lost = [{"log": [*call(1, effort, outcome="lost", upper=2.9)]} for effort in ("low", "medium")]
    run = play(tmp_path, lost, authorized=11.0)
    assert [trial["state"] for trial in records(run)][2:] == ["not_started"] * 4
    assert records(run)[0]["spending"]["measured_usd"] == 0 and records(run)[0]["spending"]["upper_usd"] == 2.9


def test_the_key_is_never_written_down(tmp_path):
    run = play(tmp_path, [{}, {"raises": ModelLabError("broken")}])
    assert run.stages[0].settings["api_key"] == KEY
    for path in run.folder.rglob("*"):
        assert path.is_dir() or KEY.encode() not in path.read_bytes(), path


def test_cost_without_the_cache_of_an_earlier_trial(tmp_path):
    warm = [*call(1, "low", tokens={"cache_read": 1_000_000}), *call(2, "low", tokens={"cache_read": 1_000_000})]
    spending = records(play(tmp_path, [{"log": warm}]))[0]["spending"]
    # The first million would have been written at $5 instead of read at $0.20; the second is the trial's own.
    assert spending["cold_start_usd"] == pytest.approx(5 + 0.2 + 2 * 100 * 20 / 1e6)


# --- When to stop ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stage", "state"),
    [
        ({"stopped": "treatment", "ended": STOPPED}, "treatment_error"),
        ({"stopped": "metering", "ended": STOPPED}, "metering_stop"),
        ({"sample": "api-error-400", "ended": STOPPED}, "api_error"),
        ({"isolation": {**containers.ISOLATED, "reaches_internet": True}}, "infrastructure_error"),
        ({"project": {**FIXTURE, "extra": b""}}, "infrastructure_error"),
        ({"gateway_dies": True}, "infrastructure_error"),
        ({"raises": containers.DockerError("gone")}, "infrastructure_error"),
        ({"raises": ZeroDivisionError("a mistake in ModelLab")}, "infrastructure_error"),
    ],
)
def test_the_run_stops_when_going_on_would_be_pointless_or_unsafe(tmp_path, stage, state):
    run = play(tmp_path, [{}, stage])
    trials = records(run)
    assert [trial["state"] for trial in trials] == ["completed", state, *["not_started"] * 4]
    assert trials[1]["id"] in run.record["stopped_because"] and not run.finished
    assert trials[1]["success"] is False


def test_a_busy_api_does_not_stop_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PASSING_API_TROUBLE", {400})  # what the recorded sample has
    run = play(tmp_path, [{"sample": "api-error-400", "ended": STOPPED}])
    assert run.finished and [trial["state"] for trial in records(run)] == ["api_error", *["completed"] * 5]


def test_ctrl_c_is_recorded_and_nothing_disappears(tmp_path):
    run = play(tmp_path, [{}, {"raises": KeyboardInterrupt(), "sample": "killed"}])
    trials = records(run)
    assert [trial["state"] for trial in trials] == ["completed", "interrupted", *["not_started"] * 4]
    assert trials[1]["spending"]["measured_usd"] == 0.1 and trials[1]["agent"]["tool_calls"]["Write"] == 4
    assert run.record["status"] == "interrupted"


@pytest.mark.parametrize(
    ("trouble", "status"), [(KeyboardInterrupt(), "interrupted"), (KeyError("a mistake"), "stopped")]
)
def test_the_work_is_safe_when_the_checks_are_cut_short(tmp_path, trouble, status):
    run = play(tmp_path, [{"files": {"sheetmark/coords.py": b"new\n"}}], [trouble])
    trials = records(run)
    assert [trial["state"] for trial in trials] == ["completed", *["not_started"] * 5]
    assert (trials[0]["verdict"], trials[0]["success"], run.record["status"]) == ("error", False, status)
    assert trials[0]["spending"]["measured_usd"] == 0.1
    runner.recheck(run.folder, EXPERIMENT.benchmark, LOCK, lambda files: GOOD, say=lambda text: None)
    assert records(run)[0]["verdict"] == "pass" and records(run)[0]["success"]


ESCAPE = "a\x1b[2Jb\r\n[1/6] 01-low  completed"  # clears the screen, then invents a result


@pytest.mark.parametrize(
    "stage",
    [
        {"final_message": ESCAPE},
        {"log": [*call(1, "low"), {"event": "stopped", "reason": "treatment", "message": ESCAPE}], "ended": STOPPED},
        {"log": [*call(1, "low"), {"event": "stopped", "reason": "budget", "message": ESCAPE}], "ended": STOPPED},
        {"raises": containers.DockerError(ESCAPE)},
        {"raises": ZeroDivisionError(ESCAPE)},
    ],
    ids=["the agent", "a refused request", "the budget", "Docker", "a mistake in ModelLab"],
)
def test_nothing_from_a_container_can_control_the_terminal(tmp_path, stage):
    if message := stage.get("final_message"):
        *lines, last = (SAMPLES / "api-error-400.jsonl").read_text(encoding="utf-8").splitlines()
        lines.append(json.dumps({**json.loads(last), "result": message}))
        (tmp_path / "sample.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        stage = {"sample": tmp_path / "sample", "ended": STOPPED}
    said = []
    run = play(tmp_path, [stage], say=said.append)
    printed = "\n".join([*said, report.write(run.folder)])
    assert "a [2Jb  [1/6] 01-low  completed" in printed
    assert "\n[1/6] 01-low  completed" not in printed
    assert all(letter.isprintable() for letter in printed.replace("\n", ""))


# --- Checking again ----------------------------------------------------------------------------------


def test_checks_that_broke_down_are_not_a_fail_and_can_be_repeated(tmp_path):
    files = {"sheetmark/coords.py": b"new\n", "sheetmark/extra.py": b"more\n"}
    broken = containers.DockerError("no space left")
    run = play(tmp_path, [{"files": files, "deleted": ["sheetmark/markups.py"]}], [broken])
    trial = records(run)[0]
    assert (trial["verdict"], trial["success"]) == ("error", False) and trial["judgement"]["problem"] == "no space left"

    seen = []

    def check(candidate):
        seen.append(candidate)
        return GOOD

    runner.recheck(run.folder, EXPERIMENT.benchmark, LOCK, check, say=lambda text: None)
    trial = records(run)[0]
    assert trial["success"] and trial["earlier_judgements"][0]["judgement"]["problem"] == "no space left"
    expected = {name: data for name, data in FIXTURE.items() if name != "sheetmark/markups.py"} | files
    assert seen[0] == expected and len(seen) == 6


def test_work_cannot_be_rechecked_against_another_project(tmp_path):
    run = play(tmp_path)
    other = {**LOCK, "parts": {**LOCK["parts"], "fixture": "sha256:0"}}
    with pytest.raises(ModelLabError, match="different project"):
        runner.recheck(run.folder, EXPERIMENT.benchmark, other, lambda files: GOOD)


def test_artifact_names_from_the_container_are_not_trusted(tmp_path):
    names = {"../../../etc/passwd": b"1", "a/b.svg": b"2", "C:\\x.pdf": b"3", "Größe\n.svg": b"4"}
    run = play(tmp_path, verdicts=[(judgement(), names)])
    folder = run.folder / "trials" / run.trials[0]["id"] / "artifacts"
    assert len(list(folder.iterdir())) == 4 and all(path.name.isascii() for path in folder.iterdir())
    assert freeze.read_tree(folder).keys() == {path.name for path in folder.iterdir()}
