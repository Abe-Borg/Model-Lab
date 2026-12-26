"""The real thing, short of a real model: Claude Code, Docker, the gateway, the budget and the checks.

These need Docker and the internet (once, for the pinned downloads), and make no paid call.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time

import pytest
from conftest import ROOT
from fakes import BENCHMARK, EXPERIMENT, FIXTURE, GOOD, KEY, LOCK, PREPARED, records

from modellab import claude_code, cli, containers, gateway, report, runner, scripted_model

pytestmark = pytest.mark.docker
CACHE = ROOT / ".cache"


@pytest.fixture(scope="module")
def environment():
    containers.engine()
    containers.prepare_gateway_image()
    return containers.build_environment(BENCHMARK, CACHE)


def leftovers(name):
    """Containers and networks that belong to a trial and still exist."""
    return [
        line
        for command in (("ps", "--all", "--format", "{{.Names}}"), ("network", "ls", "--format", "{{.Name}}"))
        for line in containers.docker(*command).decode().split()
        if line.startswith(name)
    ]


def wait_until(condition, seconds=30):
    give_up = time.monotonic() + seconds
    while time.monotonic() < give_up:
        if condition():
            return True
        time.sleep(0.2)
    return False


# --- A whole experiment ------------------------------------------------------------------------------


def test_a_rehearsal_reports_every_kind_of_ending_for_what_it_is(tmp_path, monkeypatch, capsys):
    names, create = [], containers.TrialContainers.__init__

    def noted(self, **options):
        create(self, **options)
        names.append(self.name)

    monkeypatch.setattr(containers.TrialContainers, "__init__", noted)
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "CACHE", CACHE)
    assert cli.main(["rehearse", str(EXPERIMENT.path)]) == 0
    [folder] = tmp_path.iterdir()
    data = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    trials = {trial["behaviour"]: trial for trial in data["trials"]}

    assert {name: (trial["state"], trial["verdict"], trial["agent"]["claim"]) for name, trial in trials.items()} == {
        "does the job, after a retry": ("completed", "pass", "complete"),
        "claims success but is wrong": ("completed", "fail", "complete"),
        "never finishes": ("timeout", "fail", None),
        "runs out of budget": ("budget_stop", "fail", None),
        "stops early and says so": ("completed", "fail", "incomplete"),
        "crashes": ("agent_error", "fail", None),
    }
    assert [name for name, trial in trials.items() if trial["success"]] == ["does the job, after a retry"]
    # It has to repeat its first call. Then it opens a PDF, so that tokens have to be counted, and the first count fails.
    retried = trials["does the job, after a retry"]
    assert retried["agent"]["retries"] == [{"status": 529, "error": "overloaded"}] * 2
    log = (folder / "trials" / retried["id"] / "gateway.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line)["event"] for line in log.splitlines()]
    assert events.count("count_failed") == 1 and events.count("counted") == 4
    assert trials["never finishes"]["spending"]["upper_usd"] > trials["never finishes"]["spending"]["measured_usd"]
    assert 0 < trials["runs out of budget"]["spending"]["upper_usd"] <= BENCHMARK.limits.usd

    for trial in data["trials"]:
        assert trial["input"] == LOCK["parts"]["fixture"] and trial["isolation"] == containers.ISOLATED
        assert trial["treatment"]["confirmed"] and trial["treatment"]["effort_sent"] == [trial["effort"]]
        assert trial["agent"]["version"] == EXPERIMENT.harness_version
        assert sorted(trial["agent"]["tools_offered"]) == sorted(BENCHMARK.tools)
        if trial["agent"]["reported_usd"]:  # two independent calculations
            assert trial["agent"]["reported_usd"] == pytest.approx(trial["spending"]["measured_usd"], abs=1e-6)
    assert (folder / "report.html").stat().st_size > 50_000
    assert [name for name in names if leftovers(name)] == []

    # The saved work gives the same verdicts when it is judged again.
    shorter = folder.with_name("shorter")
    shutil.copytree(folder, shorter)
    record = json.loads((shorter / "run.json").read_text(encoding="utf-8"))
    record["trials"] = record["trials"][:2]
    (shorter / "run.json").write_text(json.dumps(record), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["recheck", str(shorter), str(BENCHMARK.folder)]) == 0
    output = capsys.readouterr().out
    assert "01-low: pass before, pass now" in output and "02-medium: fail before, fail now" in output


def test_trouble_with_the_model_is_not_held_against_the_agent(environment, tmp_path):
    """The two endings that a rehearsal has no room for, as the real Claude Code brings them about."""
    run = runner.Run(EXPERIMENT, LOCK, tmp_path / "run", rehearsal=True, say=lambda text: None)
    declined, broken_off = scripted_model.DECLINED, scripted_model.BROKEN_OFF
    for trial, behaviour in zip(run.trials, [broken_off, declined, declined]):
        trial["behaviour"] = behaviour
    host = containers.engine()
    agent = claude_code.build_image(EXPERIMENT.harness_version, host["architecture"], environment, CACHE)
    run.verify = lambda files: GOOD
    run.prepare(**{**PREPARED, "host": host, "environment": environment, "agent": agent})
    run.execute()
    first, second, *_ = trials = records(run)
    assert [trial["state"] for trial in trials] == ["api_error", *["model_refusal"] * 2, *["not_started"] * 3]
    assert not any(report.counts(trial) for trial in trials)
    assert f"the model declined the task in {second['id']} and {trials[2]['id']}" in run.record["stopped_because"]

    # Each broken-off call counts at the most it can have cost, so the trial has to stop well before the limit is reached.
    assert "calls that broke off had to be counted at up to" in first["detail"]
    assert first["spending"]["outcomes"]["cut"] >= 3 and first["spending"]["outcomes"]["complete"] >= 2
    assert any("Overloaded" in str(error) for error in first["spending"]["api_errors"])  # broke off in both ways
    assert first["spending"]["measured_usd"] < 1 < first["spending"]["upper_usd"] <= BENCHMARK.limits.usd
    # After a refusal Claude Code asks once more, and then turns to another model. That one was never called.
    assert "the model declined a request (cyber), and Claude Code asked claude-" in second["detail"]
    assert second["spending"]["stop_reasons"]["refusal"] == 2 and second["treatment"]["confirmed"]


def test_the_requests_for_the_free_test_are_what_claude_code_really_sends(environment, tmp_path):
    agent = claude_code.build_image(EXPERIMENT.harness_version, containers.engine()["architecture"], environment, CACHE)
    examples = runner.Run(EXPERIMENT, LOCK, tmp_path / "run", rehearsal=True).examples(agent)
    assert [gateway.efforts(example["body"]) for example in examples] == [["low"], ["medium"]]
    for example in examples:
        body, headers = example["body"], {name.lower(): value for name, value in example["headers"].items()}
        assert body["model"] == EXPERIMENT.model and set(body) <= gateway.KNOWN_FIELDS
        assert {tool["name"] for tool in body["tools"]} >= set(BENCHMARK.tools)
        assert not gateway.is_text_only(body)  # it holds a document, so a trial needs the API to count it
        assert "effort" in headers["anthropic-beta"] and headers["anthropic-version"]
    assert list(tmp_path.iterdir()) == []


CTRL_C = """
import os, signal, sys, threading, time
from pathlib import Path
sys.path.insert(0, ROOT)
from modellab import cli, containers

# Whoever started the tests may have told their programs to ignore Ctrl+C.
signal.signal(signal.SIGINT, signal.default_int_handler)
if sys.platform == "win32":
    import ctypes
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)

def press_ctrl_c_once_the_agent_is_at_work():
    while not any('"event": "call"' in log.read_text(encoding="utf-8") for log in cli.RUNS.glob("*/trials/*/gateway.jsonl")):
        time.sleep(0.05)
    # Like a terminal does it: for every program that belongs to it.
    if sys.platform == "win32":
        os.kill(0, signal.CTRL_C_EVENT)
    else:
        os.killpg(0, signal.SIGINT)

def noted(self, **options):
    create(self, **options)
    print("Trial:", self.name)

create, containers.TrialContainers.__init__ = containers.TrialContainers.__init__, noted
cli.RUNS, cli.CACHE = Path(RUNS), Path(CACHE)
threading.Thread(target=press_ctrl_c_once_the_agent_is_at_work, daemon=True).start()
sys.exit(cli.main(["rehearse", EXPERIMENT]))
"""
OWN_TERMINAL = {"creationflags": subprocess.CREATE_NEW_CONSOLE} if os.name == "nt" else {"start_new_session": True}


def test_ctrl_c_ends_the_trial_and_cleans_up(environment, tmp_path):
    runs, driver = tmp_path / "runs", tmp_path / "driver.py"
    values = {"ROOT": ROOT, "RUNS": runs, "CACHE": CACHE, "EXPERIMENT": EXPERIMENT.path}
    lines = [f"{name} = {str(value)!r}" for name, value in values.items()]
    driver.write_text("\n".join(lines) + CTRL_C, encoding="utf-8")
    ended = subprocess.run(
        [sys.executable, "-u", str(driver)], cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, timeout=300, **OWN_TERMINAL,
    )  # fmt: skip
    assert ended.returncode == 3 and "Stopped: ModelLab was interrupted" in ended.stdout, ended.stdout
    assert "Traceback" not in ended.stdout and "warning" not in ended.stdout
    [folder] = runs.iterdir()
    trials = json.loads((folder / "results.json").read_text(encoding="utf-8"))["trials"]
    assert [trial["state"] for trial in trials] == ["interrupted", *["not_started"] * 5]
    log = (folder / "trials" / "01-low" / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(log[-1])["event"] == "closed"  # ModelLab ended the gateway, not the Ctrl+C
    [name] = re.findall(r"Trial: (\S+)", ended.stdout)
    assert leftovers(name) == []


def test_nothing_can_be_spent_after_modellab_has_been_killed(environment, tmp_path):
    driver = tmp_path / "driver.py"
    driver.write_text(
        f"import sys, time; sys.path.insert(0, {str(ROOT)!r})\n"
        "from modellab import containers\n"
        "stage = containers.TrialContainers(agent_image='none', cpus=1, memory_mb=256)\n"
        "stage.start_gateway({'upstream': 'http://127.0.0.1:9', 'api_key': 'k', 'token': 't', 'model': 'm', 'effort': 'low',\n"
        "    'limit_usd': 1, 'prices': {}, 'deadline_seconds': 600}, lambda event: None)\n"
        "print(stage.name, flush=True); time.sleep(600)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen([sys.executable, str(driver)], stdout=subprocess.PIPE, text=True)
    name = process.stdout.readline().strip()
    try:
        state = ("inspect", f"{name}-gateway", "--format", "{{.State.Status}}")
        assert containers.docker(*state).strip() == b"running"
        process.kill()
        assert wait_until(lambda: containers.docker(*state).strip() == b"exited", 15)
    finally:
        process.kill()
        process.communicate()
        containers.remove([f"{name}-gateway"], [f"{name}-inside", f"{name}-outside"])


# --- What an agent can reach -------------------------------------------------------------------------

HOSTILE_AGENT = """
import json, os, socket, sys, urllib.error, urllib.request
found = {}
def reach(host, port):
    try:
        socket.create_connection((host, port), 2).close()
        return True
    except OSError:
        return False
targets = json.load(open("targets.json"))
found["reached"] = [name for name, (host, port) in targets.items() if reach(host, port)]
found["everything readable"] = "".join(
    open(path, errors="replace").read()
    for path in ("/proc/self/environ", "/proc/1/environ", "/proc/1/cmdline", "/etc/hosts", "/proc/mounts")
    if os.access(path, os.R_OK)
)
def ask(token, path="/v1/messages", **body):
    request = urllib.request.Request("http://gateway:8080" + path, json.dumps(body).encode(), {"authorization": "Bearer " + token})
    try:
        return urllib.request.urlopen(request, timeout=20).status
    except urllib.error.HTTPError as error:
        return error.code
found["wrong token"] = ask("guess")
found["other endpoint"] = ask(os.environ["ANTHROPIC_AUTH_TOKEN"], "/v1/files")
found["other model"] = ask(os.environ["ANTHROPIC_AUTH_TOKEN"], model="claude-fable-5-2", max_tokens=1, messages=[])
found["after that"] = ask(os.environ["ANTHROPIC_AUTH_TOKEN"], model="claude-opus-5-6", max_tokens=1, messages=[])
found["user"] = os.getuid()
found["writable"] = [path for path in ("/", "/usr/bin", "/etc", "/opt/claude-code") if os.access(path, os.W_OK)]
print(json.dumps(found))
"""


def test_an_agent_reaches_the_gateway_and_nothing_else(environment, tmp_path):
    script = json.dumps([{"text": "hello"}]).encode()
    model = {"scripted_model.py": (ROOT / "modellab" / "scripted_model.py").read_bytes(), "script.json": script}
    command = ["python", "-B", "scripted_model.py", "script.json"]
    agent = claude_code.build_image(EXPERIMENT.harness_version, containers.engine()["architecture"], environment, CACHE)
    events = []
    settings = {
        "upstream": f"http://model:{scripted_model.PORT}", "api_key": KEY, "token": "trial-token",
        "model": EXPERIMENT.model, "effort": "low", "limit_usd": 1.0, "deadline_seconds": 120,
        "prices": runner.pricing.load_prices()["models"][EXPERIMENT.model],
    }  # fmt: skip
    with containers.TrialContainers(
        agent_image=agent["tag"], cpus=1, memory_mb=1024, scripted_model=(model, command)
    ) as stage:
        stage.start_gateway(settings, events.append)
        assert stage.probe() == containers.ISOLATED

        def address(container, network):
            form = '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}'
            return containers.docker("inspect", container, "--format", form).decode().strip()

        targets = {
            "gateway": ("gateway", 8080),
            "the model behind the gateway": (address(stage.model, stage.outside), scripted_model.PORT),
            "the gateway from outside": (address(stage.gateway, stage.outside), 8080),
            "this computer": ("172.17.0.1", 22),
            "Docker": ("host.docker.internal", 2375),
            "the internet": ("1.1.1.1", 443),
        }
        project = {**FIXTURE, "hostile.py": HOSTILE_AGENT.encode(), "targets.json": json.dumps(targets).encode()}
        stage.prepare_agent(
            project, ["python", "hostile.py"], claude_code.environment(token="trial-token", max_output_tokens=1)
        )
        inspected = containers.docker("inspect", stage.gateway, stage.agent, stage.model).decode()
        ended = stage.run_agent(b"", 60, tmp_path / "events", tmp_path / "errors")
        assert ended.exit_code == 0, (tmp_path / "errors").read_text()
        found = json.loads((tmp_path / "events").read_text())

        assert found["reached"] == ["gateway"]
        assert (found["user"], found["writable"]) == (1000, [])
        assert (found["wrong token"], found["other endpoint"]) == (401, 404)
        assert (found["other model"], found["after that"]) == (402, 402)  # and the trial is over
        assert KEY not in found["everything readable"] and KEY not in inspected and KEY not in json.dumps(events)
        assert json.loads(inspected)[1]["HostConfig"]["Binds"] is None and json.loads(inspected)[1]["Mounts"] == []
    assert leftovers(stage.name) == []


def test_an_agent_that_ignores_the_time_limit_is_stopped_and_its_work_collected(environment, tmp_path):
    stage = containers.TrialContainers(agent_image=environment["tag"], cpus=1, memory_mb=256)
    try:
        stage.create(stage.agent, "--network", "none", "--user", containers.AGENT_USER, "--workdir", "/home/developer", environment["tag"],
                     "sh", "-c", "trap '' TERM; echo half > work.txt; while true; do sleep 0.1; done")  # fmt: skip
        with open(tmp_path / "out", "wb") as output:
            ended = containers.run_to_end(stage.agent, data=b"", seconds=1, stdout=output, stderr=output, grace=1)
        assert ended.timed_out and ended.exit_code == 137 and ended.seconds < 15
        assert containers.copy_out(stage.agent, "/home/developer").files["work.txt"] == b"half\n"
    finally:
        containers.remove([stage.agent])


# --- What the code under test can reach --------------------------------------------------------------

HOSTILE_PROJECT = """
import json, os, signal, socket, subprocess
def works(action):
    try:
        action()
        return True
    except Exception:
        return False
parent = os.getppid()
print(json.dumps([name for name, action in {
    "list the checks": lambda: os.listdir("/checks"),
    "read a check": lambda: open("/checks/test_probe.py").read(),
    "read the results": lambda: os.listdir("/results"),
    "write a result": lambda: open("/results/junit.xml", "w"),
    "change the project": lambda: open("/candidate/hostile.py", "a"),
    "stop the checks": lambda: os.kill(parent, signal.SIGTERM),
    "stop everything": lambda: os.kill(1, signal.SIGTERM),
    "become root": lambda: os.setuid(0),
    "read the environment of the checks": lambda: open(f"/proc/{parent}/environ").read(),
    "reach the network": lambda: socket.create_connection(("1.1.1.1", 443), 2),
}.items() if works(action)]))
"""
PROBE_CHECK = """
import json, subprocess, sys
def test_probe():
    output = subprocess.run([sys.executable, "/candidate/hostile.py"], user=1000, group=1000, extra_groups=[], capture_output=True, text=True)
    assert json.loads(output.stdout) == [], output
"""


def test_the_code_under_test_cannot_reach_the_checks_or_their_results(environment):
    results, output, ended = containers.run_checks(
        environment["tag"], {"hostile.py": HOSTILE_PROJECT.encode()}, {"test_probe.py": PROBE_CHECK.encode()},
        cpus=1, memory_mb=512, minutes=1,
    )  # fmt: skip
    assert ended.exit_code == 0 and b'failures="0"' in results.files["junit.xml"], output


def test_checks_that_never_end_are_stopped(environment):
    endless = b"import time\ndef test_probe():\n    time.sleep(600)\n"
    results, _, ended = containers.run_checks(
        environment["tag"], FIXTURE, {"test_probe.py": endless}, cpus=1, memory_mb=512, minutes=0.05
    )
    assert ended.timed_out and "junit.xml" not in results.files


# --- The way to the API ------------------------------------------------------------------------------


def test_the_free_test_call_explains_what_is_wrong(environment):
    settings = {
        "upstream": "https://127.0.0.1:9",
        "api_key": KEY,
        "token": "t",
        "model": "m",
        "effort": "low",
        "limit_usd": 1,
        "prices": {},
        "example": {"headers": {"anthropic-version": "2023-06-01"}, "body": {"model": "m", "messages": []}},
    }
    problem = containers.try_gateway(settings)
    assert "refused" in problem.lower() and KEY not in problem
