"""Running an experiment: everything is recorded, nothing is counted as better than it was, money is safe."""

import json
from collections import Counter

import pytest
from conftest import EXPERIMENT_FILE
from fakes import BAD, EXPERIMENT, FIXTURE, GOOD, KEY, LOCK, Stage, call, judgement, play, records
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


# --- What is not the agent's doing -------------------------------------------------------------------

GOOD_CALL, TIMED_OUT = [*call(1, "low")], Ended(143, 1200.0, timed_out=True)
BROKEN_CALLS = [event for number in (2, 3) for event in call(number, "low", outcome="cut", upper=0.7)]


def the_first_of(run):
    """The first trial of a run, after checking that it is listed, but neither for nor against the agent."""
    [trial, *_], data = records(run), report.summarise(*report.load(run.folder))
    [arm] = [arm for arm in data["arms"].values() if trial["id"] in arm["not_counted"]]
    assert (arm["counted"], arm["planned"]) == (arm["planned"] - len(arm["not_counted"]), 3)
    return trial


def test_a_trial_in_which_the_model_was_never_called_is_no_failure_of_the_agent(tmp_path):
    for number, ended in enumerate([Ended(1, 0.4), Ended(0, 0.4), TIMED_OUT]):
        run = play(tmp_path, [{"sample": "killed", "ended": ended, "log": []}], name=str(number))
        trial = the_first_of(run)
        assert trial["state"] == "infrastructure_error"
        assert trial["detail"] == f"Claude Code never got to call the model: exit code {ended.exit_code}"
        assert trial["id"] in run.record["stopped_because"]  # the next trial would end in the same way
        assert [trial["state"] for trial in records(run)[1:]] == ["not_started"] * 5


def test_a_limit_too_low_for_a_single_call_says_nothing_about_the_agent(tmp_path):
    run = play(tmp_path, [{"sample": "refused-by-gateway", "ended": STOPPED, "log": [], "stopped": "budget"}])
    trial = the_first_of(run)
    assert trial["state"] == "infrastructure_error" and "because of budget" in trial["detail"] and not run.finished


@pytest.mark.parametrize("ended", [TIMED_OUT, STOPPED])
def test_a_model_that_never_answered_was_not_tested(tmp_path, ended):
    run = play(tmp_path, [{"sample": "killed", "ended": ended, "log": [*call(1, "low", outcome="lost")]}])
    trial = the_first_of(run)
    assert trial["state"] == "api_error" and "the model never answered" in trial["detail"] and run.finished


def test_money_lost_in_calls_that_broke_off_is_not_the_agents(tmp_path):
    # The next call can cost $0.75 and $0.20 is left. Without the broken calls, $1.60 would be.
    stage = {"sample": "refused-by-gateway", "ended": STOPPED, "stopped": "budget", "log": GOOD_CALL + BROKEN_CALLS}
    run = play(tmp_path, [stage])
    trial = the_first_of(run)
    assert trial["state"] == "api_error"
    assert trial["detail"] == "because of budget, because 2 model calls that broke off had to be counted at up to $1.40"
    # The limit is as strict as before, and the next trial can go better.
    assert trial["spending"]["upper_usd"] == pytest.approx(0.1 + 2 * 0.7) and run.spent == pytest.approx(1.5 + 5 * 0.1)
    assert run.finished


@pytest.mark.parametrize(
    "broken",
    [
        {"upper": 0.5},  # with $0.70 left instead of $0.20, the next call would not have fitted either
        {"upper": 0.7, "broken_by": "agent"},
        {"upper": 0.7, "broken_by": "modellab"},
        {"upper": 0.0, "outcome": "rejected"},
    ],
    ids=["too little to matter", "the agent hung up", "ModelLab hung up", "errors cost nothing"],
)
def test_an_agent_that_spent_its_money_itself_is_not_excused(tmp_path, broken):
    log = [*GOOD_CALL, *call(2, "low", **{"outcome": "cut", **broken})]
    run = play(tmp_path, [{"sample": "refused-by-gateway", "ended": STOPPED, "stopped": "budget", "log": log}])
    assert records(run)[0]["state"] == "budget_stop" and report.counts(records(run)[0])


@pytest.mark.parametrize(
    ("log", "state", "detail"),
    [
        ([*call(1, "low", seconds=1100)], "timeout", "1200 s"),
        ([*GOOD_CALL, *call(2, "low", at=90, seconds=1100, outcome="cut", broken_by="agent")], "timeout", "1200 s"),
        # The call itself, and the wait until the next one
        ([*GOOD_CALL, *call(2, "low", at=100, seconds=20, outcome="cut"), *call(3, "low", at=130)],
         "timeout", "1200 s, 30 s of them lost to failed calls to the model API"),
        ([*GOOD_CALL, *call(2, "low", at=100, seconds=100, outcome="cut"), *call(3, "low", at=230)],
         "api_error", "1200 s, 130 s of them lost to failed calls to the model API"),
        ([*GOOD_CALL, *call(2, "low", at=100, seconds=5, outcome="rejected"),
          *call(3, "low", at=140, seconds=300, outcome="lost"), *call(4, "low", at=441)],
         "api_error", "1200 s, 341 s of them lost to failed calls to the model API"),
        # Two at once are not lost twice
        ([*GOOD_CALL, *call(2, "low", at=100, seconds=100, outcome="cut"), *call(3, "low", at=110, seconds=90, outcome="cut"),
          *call(4, "low", at=200)], "timeout", "1200 s, 100 s of them lost to failed calls to the model API"),
        # A side request that fails keeps nobody waiting, and neither does a call that fails while another one works
        ([*call(1, "low", at=0, seconds=500), *call(2, "low", at=1, outcome="rejected", request_class="auxiliary"),
          *call(3, "low", at=510)], "timeout", "1200 s"),
        ([*call(1, "low", at=0, seconds=500), *call(2, "low", at=1, seconds=9, outcome="cut"), *call(3, "low", at=510)],
         "timeout", "1200 s, 10 s of them lost to failed calls to the model API"),
    ],
    ids=["none", "the agent hung up", "a little", "much", "again and again", "at the same time", "on the side",
         "while others work"],
)  # fmt: skip
def test_time_lost_to_the_api_is_not_the_agents(tmp_path, log, state, detail):
    trial = records(play(tmp_path, [{"sample": "killed", "ended": TIMED_OUT, "log": log}]))[0]
    assert (trial["state"], trial["detail"]) == (state, detail)
    assert report.counts(trial) is (state == "timeout")


def test_an_agent_that_gave_up_on_the_api_did_not_fail(tmp_path):
    stage = {"sample": "killed", "ended": STOPPED, "log": [*GOOD_CALL, *call(2, "low", outcome="cut")]}
    run = play(tmp_path, [stage])
    trial = the_first_of(run)
    assert trial["state"] == "api_error" and "the last call to the model API broke off" in trial["detail"]
    assert run.finished
    # If the API works again before the agent ends, the end is the agent's own doing.
    stage["log"] = [*stage["log"], *call(3, "low")]
    assert records(play(tmp_path, [stage], name="again"))[0]["state"] == "agent_error"


DECLINED = {"sample": "refused-by-gateway", "ended": STOPPED, "stopped": "refusal"}


@pytest.mark.parametrize("stage", [DECLINED, {"log": [*call(1, "low", stop_reason="refusal")]}])
def test_a_model_that_declines_the_task_has_not_failed_at_it(tmp_path, stage):
    run = play(tmp_path, [stage])
    assert the_first_of(run)["state"] == "model_refusal"
    assert (
        run.finished and [trial["state"] for trial in records(run)[1:]] == ["completed"] * 5
    )  # it may not do so again


def test_a_refusal_that_was_overcome_changes_nothing(tmp_path):
    log = [*call(1, "low", stop_reason="refusal"), *call(2, "low")]
    assert records(play(tmp_path, [{"log": log}]))[0]["success"]


def test_the_run_stops_when_the_model_declines_again(tmp_path):
    run = play(tmp_path, [{}, DECLINED, {}, DECLINED])
    assert [trial["state"] for trial in records(run)] == [
        "completed", "model_refusal", "completed", "model_refusal", "not_started", "not_started",
    ]  # fmt: skip
    first, second = (trial["id"] for trial in records(run) if trial["state"] == "model_refusal")
    assert f"the model declined the task in {first} and {second}" in run.record["stopped_because"]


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


def test_a_refusal_by_the_gateway_is_told_from_one_by_the_api(tmp_path):
    """Both reach Claude Code as a status 402. When the API itself wants money, no further trial can work."""
    lines = (SAMPLES / "refused-by-gateway.jsonl").read_text(encoding="utf-8")
    assert json.loads(lines.splitlines()[-1])["api_error_status"] == 402
    stage = {"sample": "refused-by-gateway", "ended": STOPPED, "log": [*GOOD_CALL, *BROKEN_CALLS]}
    run = play(tmp_path, [stage])
    assert records(run)[0]["state"] == "api_error" and not run.finished
    run = play(tmp_path, [{**stage, "stopped": "budget"}], name="ours")
    assert records(run)[0]["state"] == "api_error" and run.finished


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


# --- Before the first trial --------------------------------------------------------------------------


def recording(tmp_path, *plays):
    """What a run would try the API with, from trials that end as described."""
    run = runner.Run(EXPERIMENT, LOCK, tmp_path / "run", access={"api_key": KEY}, rehearsal=True)
    plays, run.stages = iter(plays), []

    def open_containers(trial):
        run.stages.append(Stage(trial, **next(plays, {})))
        return run.stages[-1]

    run.open_containers = open_containers
    return run, lambda: run.examples({"tag": "agent:1"})


def test_requests_are_recorded_for_each_arm_without_the_key_and_without_a_trace(tmp_path):
    run, examples = recording(tmp_path)
    assert examples() == [{"recorded with effort": "low"}, {"recorded with effort": "medium"}]
    for stage in run.stages:
        assert stage.settings["upstream"] == "http://model:8081" and KEY not in json.dumps(stage.settings)
        assert stage.settings["limit_usd"] == EXPERIMENT.benchmark.limits.usd and stage.given == FIXTURE
    assert list(tmp_path.iterdir()) == []


def test_only_a_rehearsal_records_requests(tmp_path):
    with pytest.raises(ModelLabError, match="only a rehearsal"):
        runner.Run(EXPERIMENT, LOCK, tmp_path / "run", access={"api_key": KEY}).examples({"tag": "agent:1"})


@pytest.mark.parametrize(
    ("stage", "problem"),
    [
        ({"sample": "killed", "ended": Ended(1, 0.4), "log": []}, "never got to call the model: exit code 1"),
        ({"stopped": "treatment", "ended": STOPPED}, "treatment_error: because of treatment"),
        ({"stopped": "unpriceable", "ended": STOPPED}, "metering_stop: because of unpriceable"),
    ],
)
def test_an_agent_that_does_not_work_is_noticed_before_money_is_spent(tmp_path, stage, problem):
    run, examples = recording(tmp_path, {}, stage)
    with pytest.raises(ModelLabError, match="does not work with effort medium") as trouble:
        examples()
    assert problem in str(trouble.value)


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
