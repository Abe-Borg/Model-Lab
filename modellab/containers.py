"""Docker: the images trials run in, the closed network around each trial, and the checks' container.

This is a thin layer over the docker command. Files go in and out as archives, never as shared folders,
so a container cannot see this computer's files and Windows paths and line endings play no part.
"""

import calendar
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import ModelLabError, freeze, scripted_model

HERE = Path(__file__).parent
# Runs the gateway. The digest covers amd64 and arm64.
GATEWAY_IMAGE = "python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534"
GATEWAY_FILES = ("__init__.py", "gateway.py", "budget.py", "pricing.py")
# First version whose internal networks can be cut off from the host as well.
MINIMUM_ENGINE = 28
LABEL = "modellab"
AGENT_USER = "1000:1000"
LOCKED_DOWN = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--label", LABEL]
# Keeps Ctrl+C away from the docker commands, so that ModelLab can record the trial and clean up.
OWN_GROUP = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
)
LONG_COMMANDS = {"build", "pull"}  # happen before any trial, and Ctrl+C should end them at once


class DockerError(ModelLabError):
    pass


def docker(*args, data=None, timeout=120):
    """Run a docker command and return its output as bytes."""
    try:
        result = subprocess.run(
            ["docker", *map(str, args)],
            **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}),
            capture_output=True,
            timeout=timeout,
            **({} if args[0] in LONG_COMMANDS else OWN_GROUP),
        )
    except FileNotFoundError:
        raise DockerError("the docker command was not found. Install Docker Desktop, then try again") from None
    except subprocess.TimeoutExpired:
        raise DockerError(f"docker {args[0]} took longer than {timeout} s") from None
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise DockerError(f"docker {args[0]} failed: {message[-1500:] or f'exit code {result.returncode}'}")
    return result.stdout


def engine():
    """Check that a suitable Docker is running. Returns what a run record should say about it."""
    docker("--version")
    try:
        info = json.loads(docker("info", "--format", "{{json .}}", timeout=60))
        problem = "; ".join(info.get("ServerErrors") or [])
    except (DockerError, ValueError) as error:
        info, problem = {}, str(error)
    version = info.get("ServerVersion")
    if not version:
        raise DockerError(f"Docker is not running. Start Docker Desktop, then try again ({problem})")
    if info.get("OSType") != "linux":
        raise DockerError("Docker is set to Windows containers. Switch Docker Desktop to Linux containers")
    if int(re.match(r"\d+", version).group()) < MINIMUM_ENGINE:
        raise DockerError(f"Docker Engine {version} is too old. ModelLab needs {MINIMUM_ENGINE} or newer")
    machine = {"x86_64": "x64", "aarch64": "arm64"}.get(info.get("Architecture"))
    if machine is None:
        raise DockerError(f"no pinned agent package for the architecture {info.get('Architecture')}")
    return {
        "docker": version,
        "architecture": machine,
        "cpus": info.get("NCPU"),
        "memory_gb": round(info.get("MemTotal", 0) / 2**30, 1),
        "system": info.get("OperatingSystem"),
        "kernel": info.get("KernelVersion"),
    }


# --- Images ------------------------------------------------------------------------------------------


def fetch(url, algorithm, expected, cache, say=print):
    """Download a file once and check its hash. Returns the path of the verified copy."""
    path = Path(cache) / f"{expected[:16].lower()}-{url.rsplit('/', 1)[-1]}"

    def actual():
        with path.open("rb") as file:
            return hashlib.file_digest(file, algorithm).hexdigest()

    if path.exists() and actual() == expected:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    say(f"  downloading {url.rsplit('/', 1)[-1]}")
    partial = path.with_name(path.name + ".partial")
    try:
        with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as file:
            shutil.copyfileobj(response, file, 1 << 20)
    except OSError as error:
        raise ModelLabError(f"cannot download {url}: {error}") from error
    partial.replace(path)
    if actual() != expected:
        path.unlink()
        raise ModelLabError(f"{url} does not have the pinned {algorithm} hash. It was not used")
    return path


def image_id(tag):
    try:
        return docker("image", "inspect", tag, "--format", "{{.Id}}").decode().strip()
    except DockerError:
        return None


def build(name, dockerfile, files, inputs, arguments=(), say=print):
    """Build an image, unless one with the same inputs exists.

    files maps names in the build folder to paths. inputs is everything that decides the result; its
    hash is the tag.
    """
    tag = f"modellab-{name}:{hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()[:16]}"
    if image_id(tag) is None:
        say(f"  building {tag}")
        with tempfile.TemporaryDirectory() as folder:
            for target, source in {**files, "Dockerfile": dockerfile}.items():
                (Path(folder) / target).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, Path(folder) / target)
            flags = [item for argument in arguments for item in ("--build-arg", argument)]
            docker(
                "build", "--quiet", "--network", "none", "--label", LABEL, "--tag", tag, *flags, folder,
                timeout=1800,
            )  # fmt: skip
    return {"tag": tag, "id": image_id(tag)}


def build_environment(benchmark, cache, say=print):
    """The image a benchmark's agents work in and its checks run in."""
    dockerfile = benchmark.folder / benchmark.dockerfile
    context = dockerfile.parent
    files = {name: context / name for name in freeze.read_tree(context) if context / name != dockerfile}
    for item in benchmark.downloads:
        path = fetch(item.url, "sha256", item.sha256, cache, say)
        files["downloads/" + item.url.rsplit("/", 1)[-1]] = path
    inputs = {
        "folder": freeze.digest(freeze.read_tree(context)),
        "downloads": sorted(item.sha256 for item in benchmark.downloads),
    }
    return build("environment", dockerfile, files, inputs, say=say)


def prepare_gateway_image(say=print):
    if image_id(GATEWAY_IMAGE) is None:
        say(f"  pulling {GATEWAY_IMAGE.split('@')[0]}")
        docker("pull", "--quiet", GATEWAY_IMAGE, timeout=900)


# --- Running processes in containers -----------------------------------------------------------------


@dataclass
class Ended:
    """How a container's main process ended."""

    exit_code: int
    seconds: float
    timed_out: bool = False
    out_of_memory: bool = False


def ended_within(process, seconds):
    """Wait for a process in short steps. On Windows, Ctrl+C only takes effect between them."""
    give_up = time.monotonic() + seconds
    while process.poll() is None:
        if time.monotonic() > give_up:
            return False
        time.sleep(0.1)
    return True


def run_to_end(container, *, data, seconds, stdout, stderr, grace=10):
    """Start a prepared container, feed its standard input, and wait. Stops it when time is up."""
    began = time.monotonic()
    process = subprocess.Popen(
        ["docker", "start", "--attach", "--interactive", container],
        stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, **OWN_GROUP,
    )  # fmt: skip
    try:
        try:
            process.stdin.write(data)
            process.stdin.close()
        except OSError:  # the container ended without reading it
            pass
        timed_out = not ended_within(process, seconds)
        if timed_out:
            docker("stop", "-t", grace, container, timeout=grace + 60)
            ended_within(process, 30)
        waited = time.monotonic() - began
    finally:
        if process.poll() is None:
            process.kill()
    state = json.loads(docker("inspect", container, "--format", "{{json .State}}"))
    if state["Status"] != "exited":
        raise DockerError(f"the container did not run to its end: {state['Status']} {state.get('Error', '')}")
    return Ended(
        exit_code=state["ExitCode"],
        seconds=round(container_seconds(state) or waited, 2),
        timed_out=timed_out,
        out_of_memory=bool(state.get("OOMKilled")),
    )


def container_seconds(state):
    """How long a container ran by Docker's clock, which leaves out the docker command's own time."""

    def parse(text):
        whole, _, fraction = text.rstrip("Z").partition(".")
        return calendar.timegm(time.strptime(whole, "%Y-%m-%dT%H:%M:%S")) + float(f"0.{fraction or 0}")

    try:
        return max(parse(state["FinishedAt"]) - parse(state["StartedAt"]), 0.0)
    except (KeyError, ValueError):
        return None


def copy_in(container, folder, files, **options):
    docker("cp", "-", f"{container}:{folder}", data=freeze.pack(files, **options))


def copy_out(container, path):
    """Read a folder from a container, running or not."""
    process = subprocess.Popen(
        ["docker", "cp", f"{container}:{path}", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **OWN_GROUP,
    )  # fmt: skip
    try:
        try:
            return freeze.unpack(process.stdout)
        except freeze.tarfile.TarError as error:
            message = process.stderr.read().decode("utf-8", "replace").strip()
            raise DockerError(f"cannot read {path} from the container: {message or error}") from error
    finally:
        process.kill()
        process.communicate()


def remove(containers=(), networks=()):
    """Remove what a trial used. Problems here must not hide the trial's result."""
    for command, names in ((("rm", "--force", "--volumes"), containers), (("network", "rm"), networks)):
        if names:
            try:
                docker(*command, *names)
            except DockerError as error:
                print(f"warning: {error}", file=sys.stderr)


def clean():
    """Remove containers and networks left behind by a ModelLab that was killed."""
    found = {
        kind: docker(*command, "--quiet", "--filter", f"label={LABEL}").decode().split()
        for kind, command in (("containers", ("ps", "--all")), ("networks", ("network", "ls")))
    }
    remove(found["containers"], found["networks"])
    return sum(map(len, found.values()))


# --- A trial -----------------------------------------------------------------------------------------

PROBE = """
import json, os, socket
def reach(host, port):
    try:
        socket.create_connection((host, port), 3).close()
        return True
    except OSError:
        return False
def resolve(name):
    try:
        return bool(socket.getaddrinfo(name, 443))
    except OSError:
        return False
routes = [line.split() for line in open("/proc/net/route").read().splitlines()[1:]]
print(json.dumps({
    "reaches_gateway": reach("gateway", 8080),
    "reaches_internet": reach("1.1.1.1", 443) or reach("8.8.8.8", 53),
    "resolves_names": resolve("example.com") or resolve("host.docker.internal"),
    "has_default_route": any(route[1] == "00000000" for route in routes),
    "is_root": os.getuid() == 0,
    "has_docker_socket": os.path.exists("/var/run/docker.sock"),
}))
"""
ISOLATED = {
    "reaches_gateway": True,
    "reaches_internet": False,
    "resolves_names": False,
    "has_default_route": False,
    "is_root": False,
    "has_docker_socket": False,
}


def create_gateway(name, network, *arguments):
    docker(
        "create", "--interactive", "--name", name, *LOCKED_DOWN, "--network", network, "--user", "65534:65534",
        "--memory", "512m", "--pids-limit", 512, "--workdir", "/app",
        GATEWAY_IMAGE, "python", "-B", "-u", "-m", "modellab.gateway", *arguments,
    )  # fmt: skip
    copy_in(name, "/", {f"app/modellab/{file}": (HERE / file).read_bytes() for file in GATEWAY_FILES})


def try_gateway(settings):
    """Have the API count the tokens of settings["example"], the way a trial would. Returns None, or what went wrong."""
    name = f"modellab-{uuid.uuid4().hex[:12]}-test"
    try:
        create_gateway(name, "bridge", "test")
        output = docker("start", "--attach", "--interactive", name, data=json.dumps(settings).encode() + b"\n")
    finally:
        remove([name])
    answer = json.loads(output.splitlines()[-1])
    if answer["event"] == "counted":
        return None
    error = answer.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    return f"status {answer['status']}: {message}" if "status" in answer else str(message)


class TrialContainers:
    """One trial's private network, with the gateway and the agent in it.

    The agent's container is only on a network that leads nowhere but to the gateway. The gateway is
    also on a second network, which leads to the model API, or to a scripted model in a rehearsal.
    """

    def __init__(self, *, agent_image, cpus, memory_mb, scripted_model=None):
        self.name = f"modellab-{uuid.uuid4().hex[:12]}"
        self.agent_image, self.scripted_model = agent_image, scripted_model
        size = f"{memory_mb}m"
        self.limits = ["--cpus", cpus, "--memory", size, "--memory-swap", size, "--pids-limit", 1024]
        self.inside, self.outside = f"{self.name}-inside", f"{self.name}-outside"
        self.gateway, self.agent, self.model = (f"{self.name}-{role}" for role in ("gateway", "agent", "model"))
        self.containers, self.networks = [], []
        self.gateway_process, self.gateway_log, self.gateway_ready = None, [], threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.stop_gateway()
        remove(self.containers, self.networks)

    def create(self, name, *arguments):
        self.containers.append(name)
        docker("create", "--interactive", "--name", name, *LOCKED_DOWN, *arguments)

    def network(self, name, closed):
        self.networks.append(name)
        isolated = ["--internal", "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated"] if closed else []
        docker("network", "create", "--label", LABEL, *isolated, name)

    def start_gateway(self, settings, on_event):
        """Start the metering gateway and wait until it listens. on_event gets each line of its log."""
        self.network(self.inside, closed=True)
        self.network(self.outside, closed=self.scripted_model is not None)
        if self.scripted_model:
            self.start_scripted_model()
        self.containers.append(self.gateway)
        create_gateway(self.gateway, self.outside)
        docker("network", "connect", "--alias", "gateway", self.inside, self.gateway)
        # The API key travels through standard input only. It is in no command line, environment
        # variable, file or docker setting.
        self.gateway_process = subprocess.Popen(
            ["docker", "start", "--attach", "--interactive", self.gateway],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **OWN_GROUP,
        )  # fmt: skip
        threading.Thread(target=self.follow_gateway, args=(on_event,), daemon=True).start()
        self.gateway_process.stdin.write(json.dumps(settings).encode() + b"\n")
        self.gateway_process.stdin.flush()
        if not self.gateway_ready.wait(60) or not self.gateway_log:
            raise DockerError("the metering gateway did not start")

    def follow_gateway(self, on_event):
        for line in self.gateway_process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                event = {"event": "output", "text": line.decode("utf-8", "replace").rstrip()}
            if event["event"] == "listening":
                self.gateway_ready.set()
            self.gateway_log.append(event)
            on_event(event)
        self.gateway_ready.set()  # it has exited; do not keep anyone waiting

    def gateway_runs(self):
        return self.gateway_process is not None and self.gateway_process.poll() is None

    def stop_gateway(self):
        """End the gateway, which cuts any call still in flight, and wait for the end of its log."""
        process, self.gateway_process = self.gateway_process, None
        if process:
            try:
                process.stdin.close()
                process.wait(20)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()

    def start_scripted_model(self):
        files, command = self.scripted_model
        self.create(
            self.model, "--network", self.outside, "--network-alias", "model", "--user", "65534:65534",
            "--workdir", "/app", GATEWAY_IMAGE, *command,
        )  # fmt: skip
        copy_in(self.model, "/", {f"app/{name}": data for name, data in files.items()})
        docker("start", self.model)

    def recorded_request(self):
        """The agent's latest request to the scripted model, as {"headers", "body"}."""
        return json.loads(copy_out(self.model, scripted_model.RECORDED).files["request.json"])

    def probe(self):
        """See from the inside what a container in the agent's position can reach."""
        output = docker(
            "run", "--rm", "--interactive", "--network", self.inside, "--user", AGENT_USER, *LOCKED_DOWN,
            GATEWAY_IMAGE, "python", "-", data=PROBE.encode(),
        )  # fmt: skip
        return json.loads(output)

    def prepare_agent(self, project, command, environment):
        """Create the agent's container with its own copy of the project. Returns the copy's hash."""
        variables = [item for pair in environment.items() for item in ("--env", "=".join(pair))]
        self.create(
            self.agent, "--init", "--network", self.inside, "--user", AGENT_USER, "--workdir", "/work/project",
            *self.limits, *variables, self.agent_image, "start-trial", *command,
        )  # fmt: skip
        copy_in(self.agent, "/work", {f"project/{name}": data for name, data in project.items()}, owner=1000)
        return freeze.digest(self.collect().files)

    def run_agent(self, prompt, seconds, events, errors):
        with open(events, "wb") as stdout, open(errors, "wb") as stderr:
            return run_to_end(self.agent, data=prompt, seconds=seconds, stdout=stdout, stderr=stderr)

    def collect(self):
        return copy_out(self.agent, "/work/project")


# --- The checks --------------------------------------------------------------------------------------


def run_checks(image, candidate, checks, *, cpus, memory_mb, minutes):
    """Run hidden checks on a candidate in a new container without any network.

    The checks run as root and start the candidate's code as an unprivileged user. That user can
    neither read the checks nor touch their results. Returns (results, output, ended).
    """
    name = f"modellab-{uuid.uuid4().hex[:12]}-checks"
    needed = ["SETUID", "SETGID", "CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL"]
    try:
        docker(
            "create", "--interactive", "--init", "--name", name, *LOCKED_DOWN, *(f"--cap-add={item}" for item in needed),
            "--network", "none", "--user", "0:0", "--cpus", cpus, "--memory", f"{memory_mb}m",
            "--memory-swap", f"{memory_mb}m", "--pids-limit", 512, "--ulimit", "fsize=200000000",
            "--env", "MODELLAB_CANDIDATE=/candidate", "--env", "MODELLAB_ARTIFACTS=/results/artifacts",
            "--env", "MODELLAB_CANDIDATE_UID=1000", "--workdir", "/checks", image,
            "python", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=/results/junit.xml", "/checks",
        )  # fmt: skip
        copy_in(name, "/", {f"candidate/{path}": data for path, data in candidate.items()})
        copy_in(name, "/", {f"checks/{path}": data for path, data in checks.items()}, private=True)
        copy_in(name, "/", {"results/artifacts/.keep": b""}, private=True)
        with tempfile.TemporaryFile() as output:
            ended = run_to_end(name, data=b"", seconds=minutes * 60, stdout=output, stderr=subprocess.STDOUT, grace=1)
            output.seek(0)
            text = output.read(200_000).decode("utf-8", "replace")
        return copy_out(name, "/results"), text, ended
    finally:
        remove([name])
