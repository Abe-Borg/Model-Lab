"""Benchmark and experiment files, read strictly: an unknown or missing setting is an error."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import ModelLabError

NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DATA_CLASSES = ("synthetic", "public", "private")
GROUPS = ("outcome", "regression")
REQUIRED = object()


class Table:
    """A TOML table that knows which of its keys have been read."""

    def __init__(self, values, where):
        if not isinstance(values, dict):
            raise ModelLabError(f"{where} must be a table")
        self.values, self.where = dict(values), where

    def take(self, key, kind, default=REQUIRED):
        if key not in self.values:
            if default is REQUIRED:
                raise ModelLabError(f"{self.where}: '{key}' is missing")
            return default
        value = self.values.pop(key)
        if kind is float and type(value) is int:
            value = float(value)
        if type(value) is not kind:
            raise ModelLabError(f"{self.where}: '{key}' must be a {kind.__name__}")
        return value

    def name(self, key="name"):
        value = self.take(key, str)
        if not NAME.fullmatch(value):
            raise ModelLabError(f"{self.where}: '{key}' may use a-z, 0-9, '.' and '-', not {value!r}")
        return value

    def choice(self, key, options, default=REQUIRED):
        value = self.take(key, str, default)
        if value not in options:
            raise ModelLabError(f"{self.where}: '{key}' must be one of {', '.join(options)}, not {value!r}")
        return value

    def positive(self, key, kind):
        value = self.take(key, kind)
        if not 0 < value < float("inf"):
            raise ModelLabError(f"{self.where}: '{key}' must be more than 0")
        return value

    def strings(self, key):
        value = self.take(key, list)
        if not all(isinstance(item, str) and item for item in value):
            raise ModelLabError(f"{self.where}: '{key}' must be a list of strings")
        return tuple(value)

    def table(self, key):
        return Table(self.take(key, dict), f"{self.where} [{key}]")

    def tables(self, key):
        items = self.take(key, list)
        return [Table(item, f"{self.where} [[{key}]] {i}") for i, item in enumerate(items, start=1)]

    def done(self):
        if self.values:
            raise ModelLabError(f"{self.where}: unknown setting {', '.join(map(repr, self.values))}")


def read_toml(path):
    try:
        return Table(tomllib.loads(Path(path).read_bytes().decode("utf-8")), str(path))
    except OSError as error:
        raise ModelLabError(f"cannot read {path}: {error.strerror}") from error
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ModelLabError(f"{path} is not valid TOML: {error}") from error


def unique(items, what, where):
    seen = set()
    for item in items:
        if item in seen:
            raise ModelLabError(f"{where}: {what} {item!r} appears twice")
        seen.add(item)


@dataclass(frozen=True)
class Check:
    id: str
    group: str
    title: str
    points: int
    required: bool


@dataclass(frozen=True)
class Control:
    name: str
    about: str
    apply: tuple
    fails: tuple


@dataclass(frozen=True)
class Download:
    url: str
    sha256: str


@dataclass(frozen=True)
class Limits:
    minutes: float
    usd: float
    turns: int


@dataclass(frozen=True)
class Benchmark:
    folder: Path
    name: str
    version: int
    title: str
    objective: str
    data_class: str
    prompt: str
    fixture: str
    tools: tuple
    deliverables: tuple
    leave_alone: tuple
    limits: Limits
    dockerfile: str
    downloads: tuple
    cpus: float
    memory_mb: int
    checks_folder: str
    verify_minutes: float
    checks: tuple
    controls: tuple


def load_benchmark(folder):
    folder = Path(folder).resolve()
    top = read_toml(folder / "benchmark.toml")
    task, limits, environment, verify = (top.table(key) for key in ("task", "limits", "environment", "verify"))
    checks = []
    for item in top.tables("checks"):
        checks.append(
            Check(
                id=item.name("id"),
                group=item.choice("group", GROUPS),
                title=item.take("title", str),
                points=item.positive("points", int),
                required=item.take("required", bool, True),
            )
        )
        item.done()
    downloads = []
    for item in environment.tables("downloads"):
        downloads.append(Download(url=item.take("url", str), sha256=item.take("sha256", str)))
        item.done()
        if not downloads[-1].url.startswith("https://") or not re.fullmatch(r"[0-9a-f]{64}", downloads[-1].sha256):
            raise ModelLabError(f"{item.where}: needs an https:// url and a 64-digit sha256")
    benchmark = Benchmark(
        folder=folder,
        name=top.name(),
        version=top.positive("version", int),
        title=top.take("title", str),
        objective=top.take("objective", str),
        data_class=top.choice("data_class", DATA_CLASSES),
        prompt=task.take("prompt", str),
        fixture=task.take("fixture", str),
        tools=task.strings("tools"),
        deliverables=task.strings("deliverables"),
        leave_alone=task.strings("leave_alone"),
        limits=Limits(
            minutes=limits.positive("minutes", float),
            usd=limits.positive("usd", float),
            turns=limits.positive("turns", int),
        ),
        dockerfile=environment.take("dockerfile", str),
        downloads=tuple(downloads),
        cpus=environment.positive("cpus", float),
        memory_mb=environment.positive("memory_mb", int),
        checks_folder=verify.take("checks", str),
        verify_minutes=verify.positive("minutes", float),
        checks=tuple(checks),
        controls=load_controls(folder / "controls" / "controls.toml", checks),
    )
    for table in (task, limits, environment, verify, top):
        table.done()
    unique((check.id for check in checks), "check", top.where)
    for group in GROUPS:
        if not any(check.group == group and check.required for check in checks):
            raise ModelLabError(f"{top.where}: needs at least one required {group} check")
    return benchmark


def load_controls(path, checks):
    top, controls, ids = read_toml(path), [], {check.id for check in checks}
    for item in top.tables("controls"):
        control = Control(item.name(), item.take("about", str), item.strings("apply"), item.strings("fails"))
        item.done()
        if unknown := set(control.fails) - ids:
            raise ModelLabError(f"{item.where}: unknown check {', '.join(sorted(unknown))}")
        controls.append(control)
    top.done()
    unique((control.name for control in controls), "control", top.where)

    # Without these three facts the checks have not been shown to measure anything.
    outcome = {check.id for check in checks if check.group == "outcome"}
    if not any(not control.apply and set(control.fails) == outcome for control in controls):
        raise ModelLabError(f"{path}: needs a control with nothing applied that fails exactly the outcome checks")
    if not any(control.apply and not control.fails for control in controls):
        raise ModelLabError(f"{path}: needs a control with a correct solution that fails nothing")
    never_failed = ids - {check for control in controls if control.apply for check in control.fails}
    if never_failed:
        raise ModelLabError(f"{path}: no wrong solution fails {', '.join(sorted(never_failed))}")
    return tuple(controls)


@dataclass(frozen=True)
class Arm:
    name: str
    effort: str


@dataclass(frozen=True)
class Experiment:
    path: Path
    name: str
    question: str
    benchmark: Benchmark
    repeats: int
    seed: int
    harness: str
    harness_version: str
    model: str
    max_output_tokens: int
    arms: tuple


def load_experiment(path):
    path = Path(path).resolve()
    top = read_toml(path)
    agent = top.table("agent")
    arms = []
    for item in top.tables("arms"):
        arms.append(Arm(name=item.name(), effort=item.choice("effort", EFFORTS)))
        item.done()
    experiment = Experiment(
        path=path,
        name=top.name(),
        question=top.take("question", str),
        benchmark=load_benchmark(path.parent / top.take("benchmark", str)),
        repeats=top.positive("repeats", int),
        seed=top.take("seed", int),
        harness=agent.choice("harness", ("claude-code",)),
        harness_version=agent.take("version", str),
        model=agent.take("model", str),
        max_output_tokens=agent.positive("max_output_tokens", int),
        arms=tuple(arms),
    )
    agent.done()
    top.done()
    unique((arm.name for arm in arms), "arm", top.where)
    if len(arms) < 2:
        raise ModelLabError(f"{path}: a comparison needs at least two arms")
    return experiment
