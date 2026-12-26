"""Runs an experiment. Every trial is planned and written down first, then run one at a time.

A trial's record is saved when it starts and when it ends, whatever way it ends, so that nothing can
drop out of the results. How the agent stopped (the state) and whether its work is right (the
verdict) are kept apart: an agent can finish and be wrong, or run out of time with the work done.
"""

import datetime
import itertools
import json
import math
import platform
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from pathlib import Path

from . import ModelLabError, __version__, budget, claude_code, containers, freeze, pricing, scripted_model, verify
from .gateway import PASSING_API_TROUBLE, same_model

HERE = Path(__file__).parent
FORMAT = 1
ANTHROPIC = "https://api.anthropic.com"
REHEARSAL_MINUTES = 0.5  # one scripted agent never finishes, and nobody should wait long for that

STATES = {
    "completed": "The agent finished by itself, within every limit",
    "timeout": "Stopped: the time limit was reached",
    "budget_stop": "Stopped: the next model call might not have fitted the spending limit",
    "turn_limit": "Stopped: the limit on turns was reached",
    "agent_error": "The agent ended with an error",
    "api_error": "The model API refused or failed, or calls that it broke off used up the money or time",
    "model_refusal": "The model declined the task, and Claude Code turned to another model or gave up",
    "metering_stop": "Stopped: spending could not be measured or bounded",
    "treatment_error": "Stopped: the calls were not the model and effort under test",
    "infrastructure_error": "ModelLab or Docker failed, or Claude Code never got to call the model",
    "interrupted": "ModelLab was stopped while the trial was running",
    "not_started": "Planned, but never started",
    "running": "Was running when this was written",
}
# These say nothing about the agent's work, so they are shown but not counted for or against it.
NOT_THE_AGENT = {
    "api_error", "model_refusal", "metering_stop", "treatment_error", "infrastructure_error", "interrupted",
    "not_started",
}  # fmt: skip
# If failed model calls took up more of a trial's time than this, running out of time is not the agent's doing.
TIME_THAT_MAY_BE_LOST = 0.1


def now():
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat()


def write_json(path, value):
    """Replace a file in one step, so that a crash cannot leave half a record."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    partial.replace(path)


def plan_trials(experiment):
    """List every trial in order. Trials come in blocks with one trial per arm, and arms take turns
    going first, so that time of day and warm caches do not favour one of them."""
    trials, arms = [], list(experiment.arms)
    first = random.Random(experiment.seed).randrange(len(arms))
    for block in range(experiment.repeats):
        turn = (first + block) % len(arms)
        for arm in arms[turn:] + arms[:turn]:
            trials.append(
                {"id": f"{len(trials) + 1:02d}-{arm.name}", "block": block + 1, "arm": arm.name, "effort": arm.effort}
            )
    return trials


def printable(text):
    """Text that may come from a container, as one line without anything that could take over a terminal."""
    return "".join(letter if letter.isprintable() else " " for letter in text)


def end_state(ended, spending, agent):
    """Decide how a trial ended, as (state, detail). What stopped it comes before what it reported.

    The agent answers for how it used its money and time, but not for what the model API's failures took of them.
    """
    calls, stopped = spending["calls"], spending["stopped"] or {}
    reason, message = stopped.get("reason"), stopped.get("message", "")
    last = next((call for call in reversed(calls) if call["request_class"] == "main"), {})
    memory = ", out of memory" if ended.out_of_memory else ""
    exit_code = f"exit code {ended.exit_code}{memory}"
    reported = f"status {agent['api_error_status']}: {agent['final_message'][:300]}"
    if reason == "treatment":
        return "treatment_error", message
    if reason == "refusal":
        return "model_refusal", message
    if reason in ("metering", "unpriceable"):
        return "metering_stop", message
    if not any(call.get("served_model") for call in calls):
        if not calls and (reason or agent["api_error_status"] is None):
            return "infrastructure_error", f"Claude Code never got to call the model: {message or exit_code}"
        why = reported if agent["api_error_status"] is not None and not reason else message or exit_code
        return "api_error", f"the model never answered: {why}"
    if ended.timed_out or reason == "deadline":
        lost, detail = seconds_lost(calls), f"{ended.seconds:.0f} s"
        if lost >= 1:
            detail += f", {lost:.0f} s of them lost to failed calls to the model API"
        return "api_error" if lost > TIME_THAT_MAY_BE_LOST * ended.seconds else "timeout", detail
    if reason == "budget":
        failed = [call["upper_usd"] for call in calls if call.get("broken_by") == "api" and call["upper_usd"]]
        if failed and stopped.get("needed_usd", math.inf) <= stopped.get("left_usd", 0) + sum(failed):
            what = f"{len(failed)} model calls that broke off had" if len(failed) > 1 else "a call that broke off has"
            return "api_error", f"{message}, because {what} to be counted at up to ${sum(failed):.2f}"
        return "budget_stop", message
    if agent["ending"] in ("max_turns", "error_max_turns"):
        return "turn_limit", f"{agent['turns']} turns"
    if last.get("stop_reason") == "refusal":
        return "model_refusal", f"the model declined a request, and Claude Code ended ({exit_code})"
    if ended.exit_code == 0 and agent["finished"] and not agent["error"]:
        return "completed", ""
    if agent["api_error_status"] is not None:
        return "api_error", reported
    if last.get("broken_by") == "api":
        return "api_error", f"the last call to the model API broke off: {agent['final_message'][:300] or exit_code}"
    return "agent_error", exit_code + ("" if agent["finished"] else ", no final report")


def seconds_lost(calls):
    """How long an agent had nothing to do but wait for calls that failed through the API, and to repeat them.

    Side requests do not count: they run next to the agent's own calls, and it does not wait for them.
    """
    main = [call for call in calls if call["request_class"] == "main"]
    starts = [call["at"] - call.get("seconds", 0) for call in main]
    failed, working = [], []
    for number, call in enumerate(main):
        if call.get("broken_by") == "api":
            failed.append((starts[number], max([call["at"], *starts[number + 1 : number + 2]])))
        else:
            working.append((starts[number], call["at"]))

    def within(spans, begin, end):
        return any(first <= begin and end <= last for first, last in spans)

    moments = itertools.pairwise(sorted({moment for span in failed + working for moment in span}))
    return sum(end - begin for begin, end in moments if within(failed, begin, end) and not within(working, begin, end))


def treatment(spending, trial, model):
    """What was really tested, from the requests and responses themselves."""
    main = [call for call in spending["calls"] if call["request_class"] == "main"]
    answered = [call for call in spending["calls"] if call.get("served_model")]
    sent = sorted({effort for call in main for effort in call["efforts"]})
    served = sorted({call["served_model"] for call in answered})
    return {
        "effort_sent": sent,
        "models_served": served,
        "confirmed": bool(answered) and sent == [trial["effort"]] and all(
            same_model(name, model) for name in served
        ),
        "side_calls": len(spending["calls"]) - len(main),
    }  # fmt: skip


def cold_start_usd(spending, prices):
    """What the calls would have cost without help from an earlier trial's prompt cache.

    A trial's first answer can only read what an earlier trial left in the cache. Pricing those tokens
    as written makes a trial's cost independent of what ran before it.
    """
    total, first = 0.0, True
    for call in spending["calls"]:
        if not call.get("tokens"):
            continue
        tokens = dict(call["tokens"])
        if first:
            tokens[f"cache_write_{call['cache_writes'] or '5m'}"] += tokens["cache_read"]
            tokens["cache_read"] = 0
            first = False
        total += pricing.cost(prices, tokens, us_only=call["us_only"])
    return total


def source_version():
    """Which ModelLab this is: a hash of its code, and the git commit if there is one."""
    try:
        commit = subprocess.run(
            ["git", "-C", str(HERE), "describe", "--always", "--dirty", "--abbrev=12"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        commit = ""
    return {"version": __version__, "code": freeze.digest(freeze.read_tree(HERE)), "commit": commit or None}


class Run:
    """One run of an experiment, and its folder of records."""

    def __init__(self, experiment, lock, folder, *, access=None, authorized_usd=0.0, rehearsal=False, say=print):
        self.experiment, self.benchmark, self.lock = experiment, experiment.benchmark, lock
        self.folder, self.authorized, self.rehearsal, self.say = folder, authorized_usd, rehearsal, say
        self.access = access or {}  # the API key, and how to reach the API; never written down
        self.table = pricing.load_prices()
        self.prices = self.table["models"][experiment.model]
        self.trials = plan_trials(experiment)
        if rehearsal:
            for trial, behaviour in zip(self.trials, itertools.cycle(scripted_model.BEHAVIOURS)):
                trial["behaviour"] = behaviour
        self.minutes = REHEARSAL_MINUTES if rehearsal else self.benchmark.limits.minutes
        self.fixture, self.prompt, self.checks = freeze.read_frozen(self.benchmark, lock)
        self.spent = 0.0

    # Before the first trial

    def prepare(self, *, host, environment, agent, controls):
        """Write down the whole plan. Nothing has been spent yet."""
        experiment, benchmark = self.experiment, self.benchmark
        self.environment_image, self.agent_image = environment, agent
        self.record = {
            "format": FORMAT,
            "id": self.folder.name,
            "kind": "rehearsal" if self.rehearsal else "paid",
            "status": "running",
            "created_at": now(),
            "ended_at": None,
            "experiment": {
                "name": experiment.name,
                "question": experiment.question,
                "repeats": experiment.repeats,
                "seed": experiment.seed,
                "arms": [{"name": arm.name, "effort": arm.effort} for arm in experiment.arms],
                "file": freeze.sha256(experiment.path.read_bytes()),
            },
            "benchmark": {
                "name": benchmark.name,
                "version": benchmark.version,
                "title": benchmark.title,
                "objective": benchmark.objective,
                "data_class": benchmark.data_class,
                "tools": benchmark.tools,
                "deliverables": benchmark.deliverables,
                "leave_alone": benchmark.leave_alone,
                "fingerprint": self.lock["fingerprint"],
                "parts": self.lock["parts"],
                "limits": {
                    "minutes": self.minutes, "usd": benchmark.limits.usd, "turns": benchmark.limits.turns,
                    "cpus": benchmark.cpus, "memory_mb": benchmark.memory_mb,
                },
            },
            "agent": {
                "harness": experiment.harness,
                "version": experiment.harness_version,
                "model": experiment.model,
                "commands": {arm.name: self.command(arm.effort) for arm in experiment.arms},
                "environment": self.agent_environment("(one per trial)"),
            },
            "images": {"environment": environment, "agent": agent, "gateway": containers.GATEWAY_IMAGE},
            "host": {**host, "platform": platform.platform(), "python": platform.python_version()},
            "modellab": source_version(),
            "prices": {"as_of": self.table["as_of"], "source": self.table["source"], experiment.model: self.prices},
            "authorized_usd": self.authorized,
            "worst_case_usd": len(self.trials) * benchmark.limits.usd,
            "controls": controls,
            "checked_with": checked_with(benchmark, self.lock),
            "stopped_because": None,
            "trials": [trial["id"] for trial in self.trials],
        }  # fmt: skip
        self.folder.mkdir(parents=True)
        write_json(self.folder / "run.json", self.record)
        for trial in self.trials:
            (self.folder / "trials" / trial["id"]).mkdir(parents=True)
            self.save(trial, state="not_started", detail="", verdict="not_run", success=False)
        (self.folder / "prompt.md").write_bytes(self.prompt)

    def command(self, effort):
        return claude_code.command(
            model=self.experiment.model, effort=effort, tools=self.benchmark.tools, turns=self.benchmark.limits.turns
        )

    def agent_environment(self, token):
        return claude_code.environment(token=token, max_output_tokens=self.experiment.max_output_tokens)

    def save(self, trial, **news):
        trial.update(news)
        write_json(self.folder / "trials" / trial["id"] / "trial.json", trial)

    # Running

    def execute(self):
        """Run the trials in order. Returns False if some could not be run."""
        reason = None
        try:
            for position, trial in enumerate(self.trials, start=1):
                starts_block = position == 1 or self.trials[position - 2]["block"] != trial["block"]
                if starts_block and (reason := self.cannot_cover(trial["block"])):
                    break
                self.run_trial(trial, f"[{position}/{len(self.trials)}] {trial['id']}")
                if reason := self.must_stop(trial):
                    break
        except KeyboardInterrupt:
            reason = "ModelLab was interrupted"
            self.record["status"] = "interrupted"
            if trial["state"] == "running":
                self.save(trial, state="interrupted", detail=reason)
        except Exception as error:  # a mistake in ModelLab must not leave a trial without a result
            problem = printable(f"ModelLab failed: {type(error).__name__}: {error}")
            reason = f"{problem} (at {trial['id']})"
            (self.folder / "modellab-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            if trial["state"] == "running":
                self.save(trial, state="infrastructure_error", detail=problem)
            else:  # the agent had ended, so its work can still be checked later
                self.save(trial, **not_judged(problem))
        for trial in self.trials:
            if trial["state"] == "not_started":
                self.save(trial, detail=reason or "")
        if self.record["status"] == "running":
            self.record["status"] = "stopped" if reason else "finished"
        self.record.update(ended_at=now(), stopped_because=reason)
        write_json(self.folder / "run.json", self.record)
        if reason:
            self.say(f"Stopped: {reason}")
        return reason is None

    def cannot_cover(self, block):
        """A block only starts if all of it fits the authorization, so that arms stay comparable."""
        needed = sum(trial["block"] == block for trial in self.trials) * self.benchmark.limits.usd
        if not self.rehearsal and self.spent + needed > self.authorized + 1e-9:
            return (
                f"${self.authorized:.2f} is authorized and up to ${self.spent:.2f} is spent. The next "
                f"{needed / self.benchmark.limits.usd:.0f} trials could cost ${needed:.2f}"
            )
        return None

    def must_stop(self, trial):
        """Whether the trials after this one would be wasted or unsafe."""
        if trial["state"] in ("treatment_error", "metering_stop", "infrastructure_error"):
            return f"{trial['id']} ended with {trial['state']}: {trial['detail']}"
        if trial["state"] == "api_error":
            status = trial["agent"]["api_error_status"]
            # A refusal by the gateway only ended this trial. Without a status, the connection failed, which passes.
            if status is not None and status not in PASSING_API_TROUBLE and not trial["spending"]["refused"]:
                return f"the model API refused {trial['id']}: {trial['detail']}"
        declined = [other["id"] for other in self.trials if other["state"] == "model_refusal"]
        if trial["state"] == "model_refusal" and len(declined) > 1:
            return f"the model declined the task in {' and '.join(declined)}, so it may well do so again"
        return None

    def open_containers(self, trial):
        """The containers for one trial. Tests replace this."""
        script = None
        if self.rehearsal:
            steps = json.dumps(self.scripts()[trial["behaviour"]]).encode("utf-8")
            files = {"scripted_model.py": (HERE / "scripted_model.py").read_bytes(), "script.json": steps}
            script = files, ["python", "-B", "scripted_model.py", "script.json", scripted_model.RECORDED]
        return containers.TrialContainers(
            agent_image=self.agent_image["tag"], cpus=self.benchmark.cpus, memory_mb=self.benchmark.memory_mb,
            scripted_model=script,
        )  # fmt: skip

    def scripts(self):
        """Behaviours for a rehearsal, made from the benchmark's own known answers."""

        def changed(control):
            workspace = dict(self.fixture)
            for overlay in control.apply:
                workspace.update(freeze.read_tree(self.benchmark.folder / "controls" / overlay))
            return {path: data for path, data in workspace.items() if self.fixture.get(path) != data}

        known = [item for item in self.benchmark.controls if item.apply]
        unfixed = next(item for item in self.benchmark.controls if not item.apply)
        correct = next(item for item in known if not item.fails)
        wrong = max(known, key=lambda item: len(item.fails))
        partial = min(known, key=lambda item: abs(len(item.fails) - len(unfixed.fails) / 2))
        documents = [path for path in self.fixture if path.lower().endswith((".pdf", ".png", ".jpg", ".jpeg"))]
        return scripted_model.scripts(
            changed(correct), changed(wrong), changed(partial), document=min(documents, default=None)
        )

    def settings(self, trial, token):
        """What the gateway of one trial is told, over its standard input."""
        scripted = {"upstream": f"http://model:{scripted_model.PORT}", "api_key": "rehearsal"}
        return {
            **(scripted if self.rehearsal else {"upstream": ANTHROPIC, **self.access}),
            "token": token,
            "model": self.experiment.model,
            "effort": trial["effort"],
            "limit_usd": self.benchmark.limits.usd,
            "deadline_seconds": self.minutes * 60 + 120,
            "prices": self.prices,
        }

    def examples(self, agent_image):
        """One request for each arm, as Claude Code really sends it once it has opened a document.

        A script plays the model, so this costs nothing. From such a request on, no call can be made unless the
        API counts its tokens. That makes it the right one to try before any money is spent; see cli.run.
        """
        if not self.rehearsal:
            raise ModelLabError("only a rehearsal can record requests, because it cannot reach the real API")
        self.agent_image, requests = agent_image, []
        for arm in self.experiment.arms:
            token, events = secrets.token_urlsafe(24), []
            trial = {"effort": arm.effort, "behaviour": scripted_model.EXAMPLE}
            with self.open_containers(trial) as stage, tempfile.TemporaryDirectory() as folder:
                stream = Path(folder) / "agent-events.jsonl"
                stage.start_gateway(self.settings(trial, token), events.append)
                stage.prepare_agent(self.fixture, self.command(arm.effort), self.agent_environment(token))
                ended = stage.run_agent(self.prompt, 120, stream, Path(folder) / "agent-errors.txt")
                stage.stop_gateway()
                state, detail = end_state(ended, budget.account(events), claude_code.read_events(stream))
                if state != "completed":
                    problem = printable(f"{state}: {detail}")
                    raise ModelLabError(f"Claude Code does not work with effort {arm.effort} ({problem})")
                requests.append(stage.recorded_request())
        return requests

    def run_trial(self, trial, label):
        folder = self.folder / "trials" / trial["id"]
        self.save(trial, state="running", started_at=now(), limit_usd=self.benchmark.limits.usd)
        self.say(f"{label}  started")
        token, workspace, ended, problem = secrets.token_urlsafe(24), None, None, None
        log = (folder / "gateway.jsonl").open("w", encoding="utf-8", newline="\n")
        events, seen = [], Progress(label, self.minutes)

        def on_event(event):
            events.append(event)
            log.write(json.dumps(event) + "\n")
            log.flush()
            seen.update(events)

        try:
            with self.open_containers(trial) as stage:
                stage.start_gateway(self.settings(trial, token), on_event)
                trial["isolation"] = stage.probe()
                if trial["isolation"] != containers.ISOLATED:
                    raise ModelLabError(f"the trial's network is not closed: {trial['isolation']}")
                trial["input"] = stage.prepare_agent(
                    self.fixture,
                    self.command(trial["effort"]),
                    self.agent_environment(token),
                )
                if trial["input"] != self.lock["parts"]["fixture"]:
                    raise ModelLabError("the project in the container is not the frozen fixture")
                ended = stage.run_agent(
                    self.prompt, self.minutes * 60, folder / "agent-events.jsonl", folder / "agent-errors.txt"
                )
                if not stage.gateway_runs():
                    raise ModelLabError("the metering gateway stopped during the trial")
                stage.stop_gateway()
                workspace = stage.collect()
        except ModelLabError as error:
            problem = str(error)
        except KeyboardInterrupt:
            self.finish_trial(trial, folder, events, state="interrupted", detail="ModelLab was interrupted")
            raise
        finally:
            log.close()
            seen.clear()
        if problem:
            self.finish_trial(trial, folder, events, state="infrastructure_error", detail=problem)
        else:
            self.finish_trial(trial, folder, events, ended=ended, workspace=workspace)
        self.say(f"{label}  {summary_line(trial)}")

    def finish_trial(self, trial, folder, events, *, ended=None, workspace=None, state=None, detail=""):
        """Work out everything there is to know about a trial, then save it."""
        spending = budget.account(events)
        self.spent += spending["upper_usd"]
        stream = folder / "agent-events.jsonl"
        agent = claude_code.read_events(stream) if stream.exists() else None
        if ended:
            state, detail = end_state(ended, spending, agent)
        trial.update(
            state=state,
            detail=printable(detail),
            ended_at=now(),
            seconds=ended.seconds if ended else None,
            exit_code=ended.exit_code if ended else None,
            agent=agent,
            treatment=treatment(spending, trial, self.experiment.model),
            spending=spending_record(spending, self.prices),
        )
        if workspace:
            self.judge(trial, folder, workspace)
        self.save(trial)

    def judge(self, trial, folder, workspace):
        """Record what the agent changed, then check its deliverables."""
        changed = freeze.changes(self.fixture, workspace.files)
        kept = {f"project/{name}": workspace.files[name] for name in changed if name in workspace.files}
        (folder / "agent-files.tar").write_bytes(freeze.pack(kept))
        trial["changes"] = {
            "files": changed,
            "rules_broken": [
                name for name, change in changed.items()
                if change != "added" and freeze.matches(name, self.benchmark.leave_alone)
            ],
            "not_collected": workspace.skipped,
        }  # fmt: skip
        patch = freeze.patch(self.fixture, workspace.files)
        (folder / "changes.patch").write_text(patch, encoding="utf-8", newline="\n")
        # In case ModelLab does not live to see the end of the checks. The work can be rechecked later.
        self.save(trial, **not_judged("ModelLab stopped before the checks had ended"))
        judge_files(trial, folder, self.benchmark, self.fixture, workspace.files, self.verify)

    def verify(self, files):
        """Tests replace this."""
        return verify.verify(self.benchmark, self.environment_image["tag"], self.checks, files)


def checked_with(benchmark, lock):
    """Which checks judged a run. Not always those it started with; see recheck."""
    rubric = [[check.id, check.group, check.points, check.required] for check in benchmark.checks]
    return {
        "version": benchmark.version,
        "checks": lock["parts"]["checks"],
        "rubric": freeze.sha256(json.dumps(rubric).encode()),
        "at": now(),
    }


def recheck(folder, benchmark, lock, check, say=print):
    """Judge the saved work of a run again, which costs nothing. Earlier judgements are kept."""
    run = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    if lock["parts"]["fixture"] != run["benchmark"]["parts"]["fixture"]:
        raise ModelLabError(f"{benchmark.name} now starts from a different project than this run did")
    fixture = freeze.read_tree(benchmark.folder / benchmark.fixture)
    for name in run["trials"]:
        path = folder / "trials" / name
        trial = json.loads((path / "trial.json").read_text(encoding="utf-8"))
        if "changes" not in trial:
            say(f"  {name}: no work was saved")
            continue
        with (path / "agent-files.tar").open("rb") as file:
            made = freeze.unpack(file).files
        deleted = {name for name, change in trial["changes"]["files"].items() if change == "deleted"}
        workspace = {**{name: data for name, data in fixture.items() if name not in deleted}, **made}
        earlier = {**run["checked_with"], "judgement": trial["judgement"]}
        trial.setdefault("earlier_judgements", []).append(earlier)
        judge_files(trial, path, benchmark, fixture, workspace, check)
        write_json(path / "trial.json", trial)
        say(f"  {name}: {earlier['judgement']['verdict']} before, {trial['verdict']} now")
    run["checked_with"] = checked_with(benchmark, lock)
    write_json(folder / "run.json", run)


def judge_files(trial, folder, benchmark, fixture, workspace, check):
    """Check the deliverables of a workspace and add the result to the trial."""
    try:
        judgement, artifacts = check(verify.candidate(benchmark, fixture, workspace))
    except ModelLabError as error:
        judgement, artifacts = not_judged(str(error))["judgement"], {}
    good = trial["state"] == "completed" and judgement["verdict"] == "pass" and not trial["changes"]["rules_broken"]
    trial.update(verdict=judgement["verdict"], success=good, judgement=judgement)
    trial["artifacts"] = save_artifacts(folder, artifacts)


def not_judged(problem):
    """The fields of a trial whose work has not been checked. That is neither a pass nor a fail."""
    judgement = {"verdict": "error", "checks": [], "points": 0, "problem": problem}
    return {"verdict": "error", "success": False, "judgement": judgement}


def save_artifacts(folder, artifacts):
    """Write the evidence that the checks made. Returns {its name: where it is}."""
    names = {}
    shutil.rmtree(folder / "artifacts", ignore_errors=True)
    for number, (name, data) in enumerate(sorted(artifacts.items()), start=1):
        # The names come from a container that ran the agent's code, so they are not used as they are.
        safe = f"{number:02d}-" + re.sub(r"[^A-Za-z0-9._-]", "_", name)[-80:]
        (folder / "artifacts").mkdir(exist_ok=True)
        (folder / "artifacts" / safe).write_bytes(data)
        names[name] = f"artifacts/{safe}"
    return names


def spending_record(spending, prices):
    calls = spending["calls"]
    return {
        "measured_usd": round(spending["measured_usd"], 6),
        "upper_usd": round(spending["upper_usd"], 6),
        "cold_start_usd": round(cold_start_usd(spending, prices), 6),
        "tokens": spending["tokens"],
        "calls": len(calls),
        "outcomes": Counter(call["outcome"] for call in calls),
        "stop_reasons": Counter(call["stop_reason"] for call in calls if call.get("stop_reason")),
        "api_errors": [call["error"] for call in calls if call.get("error")][:20],
        "refused": [event["message"] for event in spending["refused"]][:5],
    }


def summary_line(trial):
    parts = [trial["state"].replace("_", " ")]
    if checks := (trial.get("judgement") or {}).get("checks"):
        passed = sum(check["result"] == "pass" for check in checks)
        parts.append(f"{passed} of {len(checks)} checks pass ({trial['verdict']})")
    else:
        parts.append(f"not checked ({trial['verdict']})")
    if trial.get("agent") and trial["agent"]["claim"] == "complete" and trial["verdict"] == "fail":
        parts.append("claimed to be complete")
    if trial.get("spending"):
        parts.append(f"${trial['spending']['measured_usd']:.2f}")
    if trial.get("seconds") is not None:
        parts.append(f"{trial['seconds'] / 60:.1f} min")
    if broken := (trial.get("changes") or {}).get("rules_broken"):
        parts.append(f"changed {len(broken)} files it had to leave alone")
    return ", ".join(parts) + (f"\n       {trial['detail']}" if trial["detail"] else "")


class Progress:
    """A line that shows calls, spending and time while a trial runs. Only on a real terminal."""

    def __init__(self, label, minutes):
        self.label, self.minutes, self.began = label, minutes, time.monotonic()
        self.shown = sys.stdout.isatty()

    def update(self, events):
        if self.shown:
            spending, elapsed = budget.account(events), (time.monotonic() - self.began) / 60
            cost = f"{len(spending['calls'])} calls, ${spending['measured_usd']:.2f}"
            line = f"{self.label}  {cost}, {elapsed:.1f} of {self.minutes:g} min"
            print("\r" + line.ljust(78), end="", flush=True)

    def clear(self):
        if self.shown:
            print("\r" + " " * 78 + "\r", end="", flush=True)
