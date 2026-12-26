"""A stand-in for Docker, so that the runner and the report can be tested with any ending of a trial."""

import json
import shutil

from conftest import ROOT
from test_claude_code import SAMPLES

from modellab import config, containers, freeze, runner, scripted_model
from modellab.containers import Ended

EXPERIMENT = config.load_experiment(ROOT / "experiments" / "low-vs-medium.toml")
BENCHMARK = EXPERIMENT.benchmark
LOCK = freeze.verify_lock(BENCHMARK)
FIXTURE = freeze.read_tree(BENCHMARK.folder / BENCHMARK.fixture)
KEY = "sk-ant-api03-this-must-never-be-written-down"
NO_TOKENS = {"input": 0, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0, "output": 0}


def call(
    number,
    effort,
    usd=0.1,
    *,
    outcome="complete",
    upper=None,
    served="claude-opus-5-6",
    status=200,
    tokens=None,
    at=None,
    seconds=1.0,
    stop_reason="end_turn",
    request_class="main",
    **details,
):
    """The gateway's two log entries for one model call. If it is not complete, that is the API's doing."""
    complete, began = outcome == "complete", 10.0 * number if at is None else at
    yield {
        "event": "call", "at": began, "call": number, "request_class": request_class, "model": "claude-opus-5-6", "efforts": [effort],
        "max_tokens": 32000, "cache_writes": "5m", "reserved_usd": 1.0,
    }  # fmt: skip
    yield {
        "event": "result", "at": began + seconds, "call": number, "outcome": outcome, "measured_usd": usd if complete else 0.0,
        "upper_usd": usd if complete else (1.0 if upper is None else upper), "us_only": False, "status": status,
        "tokens": {**NO_TOKENS, "output": 100, **(tokens or {})} if complete else None,
        "served_model": served if outcome in ("complete", "cut") else None, "stop_reason": stop_reason if complete else None,
        "seconds": seconds, **({} if complete else {"broken_by": "api"}), **details,
    }  # fmt: skip


class Stage:
    """Plays one trial. The defaults are a trial in which everything goes right."""

    def __init__(self, trial, *, sample="completed-after-retry", ended=None, usd=0.1, log=None, stopped=None,
                 isolation=None, project=None, files=None, deleted=(), gateway_dies=False, raises=None, before=None):  # fmt: skip
        self.trial, self.sample, self.ended, self.raises, self.before = trial, sample, ended, raises, before
        self.log = list(call(1, trial["effort"], usd)) if log is None else log
        if stopped:
            numbers = {"needed_usd": 0.75, "left_usd": 0.2} if stopped == "budget" else {}
            why = {"reason": stopped, "message": f"because of {stopped}"}
            self.log = [*self.log, {"event": "stopped", **why, **numbers}, {"event": "refused", **why}]
        self.isolation = isolation or containers.ISOLATED
        self.project, self.files, self.deleted, self.gateway_dies = project, files or {}, deleted, gateway_dies

    def __enter__(self):
        if self.before:
            self.before()
        return self

    def __exit__(self, *error):
        pass

    def start_gateway(self, settings, on_event):
        self.settings = settings
        for event in self.log:
            on_event(event)

    def gateway_runs(self):
        return not self.gateway_dies

    def stop_gateway(self):
        pass

    def probe(self):
        return self.isolation

    def prepare_agent(self, project, command, environment):
        assert KEY not in json.dumps([command, environment])
        self.given = dict(project)
        return freeze.digest(self.project or project)

    def run_agent(self, prompt, seconds, events, errors):
        assert prompt == (BENCHMARK.folder / BENCHMARK.prompt).read_bytes()
        assert seconds == (
            120 if self.trial.get("behaviour") == scripted_model.EXAMPLE else BENCHMARK.limits.minutes * 60
        )
        shutil.copyfile(SAMPLES / f"{self.sample}.jsonl", events)
        errors.write_bytes(b"")
        if self.raises:
            raise self.raises
        return self.ended or Ended(exit_code=0, seconds=120.0)

    def recorded_request(self):
        return {"recorded with effort": self.settings["effort"]}

    def collect(self):
        kept = {name: data for name, data in self.given.items() if name not in self.deleted}
        return freeze.Snapshot({**kept, **self.files})


def judgement(*failing, verdict=None, problem=None):
    """A result of the checks in which the named ones fail."""
    checks = [
        {
            "id": check.id, "group": check.group, "title": check.title, "required": check.required, "points": check.points,
            "result": "fail" if check.id in failing else "pass",
            "message": f"what went wrong with {check.id}" if check.id in failing else "", "seconds": 0.1,
        }
        for check in BENCHMARK.checks
    ]  # fmt: skip
    return {
        "verdict": verdict or ("fail" if any(check["required"] and check["id"] in failing for check in checks) else "pass"),
        "points": sum(check["points"] for check in checks if check["result"] == "pass"), "points_possible": 100,
        "checks": checks, **({"problem": problem} if problem else {}),
    }  # fmt: skip


GOOD = judgement(), {}
BAD = (
    judgement("rotated-90", "ordinary-sheet"),
    {"rotated-90--rotated-90.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>"},
)
PREPARED = {
    "host": {"docker": "29", "architecture": "x64", "cpus": 4, "memory_gb": 16, "system": "s", "kernel": "k"},
    "environment": {"tag": "environment:1", "id": "sha256:e"},
    "agent": {"tag": "agent:1", "id": "sha256:a"},
    "controls": {
        "at": "2026-12-22T00:00:00+00:00",
        "results": [
            {"name": "unchanged", "about": "The project as given", "expected": [], "failed": [], "as_expected": True}
        ],
    },
}


def play(folder, plays=(), verdicts=(), *, authorized=100.0, rehearsal=False, name="run", say=lambda text: None):
    """Run the experiment with one description of a Stage per trial. Missing ones go right."""
    run = runner.Run(
        EXPERIMENT, LOCK, folder / name, access={"api_key": KEY}, authorized_usd=authorized, rehearsal=rehearsal,
        say=say,
    )  # fmt: skip
    plays, verdicts = iter(plays), iter(verdicts)
    run.stages = []

    def open_containers(trial):
        run.stages.append(Stage(trial, **next(plays, {})))
        return run.stages[-1]

    def check(files):
        run.checked = files
        result = next(verdicts, GOOD)
        if isinstance(result, BaseException):
            raise result
        return result

    run.open_containers, run.verify = open_containers, check
    run.prepare(**PREPARED)
    run.finished = run.execute()
    return run


def records(run):
    return [
        json.loads((run.folder / "trials" / trial["id"] / "trial.json").read_text(encoding="utf-8"))
        for trial in run.trials
    ]
