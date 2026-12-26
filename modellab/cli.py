"""The command line: python -m modellab COMMAND."""

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

from . import ModelLabError, claude_code, config, containers, freeze, pricing, report, runner, verify

KEY = "MODELLAB_ANTHROPIC_API_KEY"
CACHE = Path(".cache")
RUNS = Path("runs")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m modellab", description="Repeatable experiments with AI coding agents."
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, function, about, argument):
        item = commands.add_parser(name, help=about, description=about)
        if argument:
            item.add_argument("path", type=Path, metavar=argument)
        item.set_defaults(run=function)
        return item

    command("check", check, "test the setup and prove that the checks tell right from wrong (free)", "EXPERIMENT")
    command("rehearse", rehearse, "run the whole experiment with a scripted model (free)", "EXPERIMENT")
    paid = command("run", run, "run the experiment with the real model, up to the amount you authorize", "EXPERIMENT")
    paid.add_argument(
        "--authorize-usd",
        type=float,
        metavar="N",
        help="the most this run may spend; without it, only the plan is shown",
    )
    paid.add_argument(
        "--upload-private-code",
        action="store_true",
        help="allow a benchmark marked private to be sent to the model API",
    )
    command("report", make_report, "write the comparison of an earlier run again (free)", "RUN")
    again = command("recheck", recheck, "run the checks on the saved work of an earlier run again (free)", "RUN")
    again.add_argument(
        "benchmark", type=Path, metavar="BENCHMARK", help="may be a newer version of the one that was run"
    )
    command(
        "freeze", freeze_benchmark, "record the exact contents of a benchmark under its version number", "BENCHMARK"
    )
    command("clean", clean, "remove containers and networks left behind; not while another run is going on", None)

    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # some Windows consoles cannot show every character
        stream.reconfigure(errors="backslashreplace")
    try:
        return args.run(args) or 0
    except ModelLabError as error:
        print(f"modellab: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("modellab: interrupted", file=sys.stderr)
        return 130


# --- Getting ready -----------------------------------------------------------------------------------


def set_up(experiment, *, fresh=False):
    """Build what a run needs and make sure the checks can be trusted. Costs nothing."""
    benchmark = experiment.benchmark
    lock = freeze.verify_lock(benchmark)
    print(f"{benchmark.name} version {benchmark.version}, as frozen ({lock['fingerprint'][7:19]})")
    host = containers.engine()
    print(f"Docker Engine {host['docker']}, {host['cpus']} CPUs, {host['memory_gb']} GB")
    containers.prepare_gateway_image()
    environment = containers.build_environment(benchmark, CACHE)
    agent = claude_code.build_image(experiment.harness_version, host["architecture"], environment, CACHE)
    return {
        "host": host,
        "environment": environment,
        "agent": agent,
        "controls": controls(benchmark, lock, environment, fresh),
    }, lock


def controls(benchmark, lock, environment, fresh):
    """Run the known answers through the checks, or use the result for this exact combination."""
    code = {name: (Path(__file__).parent / name).read_bytes() for name in ("verify.py", "containers.py", "freeze.py")}
    inputs = [lock["fingerprint"], lock["controls"], environment["tag"], freeze.digest(code)]
    path = CACHE / f"controls-{freeze.sha256(json.dumps(inputs).encode())[7:23]}.json"
    if path.exists() and not fresh:
        result = json.loads(path.read_text(encoding="utf-8"))
        print(f"Checks proven on {len(result['results'])} known answers ({result['at']})")
        return result
    print(f"Running the checks on {len(benchmark.controls)} known answers")
    result = {"at": runner.now(), "results": verify.run_controls(benchmark, lock, environment["tag"])}
    if wrong := [item["name"] for item in result["results"] if not item["as_expected"]]:
        raise ModelLabError(f"the checks cannot be trusted: wrong result for {', '.join(wrong)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    runner.write_json(path, result)
    return result


def run_folder(experiment, kind):
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
    return RUNS / f"{stamp}-{experiment.name}{'-rehearsal' if kind == 'rehearsal' else ''}"


def execute(current, prepared):
    current.prepare(**prepared)
    print(f"Recording in {current.folder}")
    finished = current.execute()
    return show_report(current.folder) or (0 if finished else 3)


def show_report(folder):
    text = report.write(folder)
    print(f"\n{text}\n")
    print(f"Report:  {folder / 'report.html'}")
    print(f"Data:    {folder / 'results.json'}")


# --- Commands ----------------------------------------------------------------------------------------


def check(args):
    set_up(config.load_experiment(args.path), fresh=True)
    print("Ready. Nothing was spent.")


def rehearse(args):
    experiment = config.load_experiment(args.path)
    known_price(experiment)
    prepared, lock = set_up(experiment)
    print("REHEARSAL: a script plays the model. This tests ModelLab, not any model.")
    return execute(runner.Run(experiment, lock, run_folder(experiment, "rehearsal"), rehearsal=True), prepared)


def run(args):
    experiment = config.load_experiment(args.path)
    benchmark, table = experiment.benchmark, known_price(experiment)
    trials = runner.plan_trials(experiment)
    freeze.verify_lock(benchmark)
    size = sum(map(len, freeze.read_tree(benchmark.folder / benchmark.fixture).values()))
    limits = benchmark.limits
    worst, hours = len(trials) * limits.usd, len(trials) * limits.minutes / 60
    print(f"{experiment.name}: {experiment.question}")
    print(f"  Benchmark  {benchmark.name} version {benchmark.version}: {benchmark.title}")
    print(f"  Agent      Claude Code {experiment.harness_version} with {experiment.model}")
    print(f"  Compare    {', '.join(f'{arm.name} (effort {arm.effort})' for arm in experiment.arms)}")
    print(f"  Trials     {len(trials)}: {', '.join(trial['id'] for trial in trials)}")
    print(f"  Limits     ${limits.usd:.2f}, {limits.minutes:g} minutes and {limits.turns} turns per trial")
    print(f"  Worst case ${worst:.2f} and {hours:.1f} hours. Prices as of {table['as_of']}")
    print(f"  Uploads    the {benchmark.data_class} project ({size / 1000:.0f} KB) and the prompt, to the model API")
    if args.authorize_usd is None:
        print(f"\nNothing was run or spent. To run it, set {KEY} and add: --authorize-usd {worst:.2f}")
        return 2
    block = len(experiment.arms) * limits.usd
    if not block <= args.authorize_usd < float("inf"):
        raise ModelLabError(f"--authorize-usd must cover at least one trial of each arm, which is ${block:.2f}")
    if benchmark.data_class == "private" and not args.upload_private_code:
        raise ModelLabError(
            f"{benchmark.name} is marked private. Add --upload-private-code to send it to the model API"
        )
    if pricing.price_age_days(table) > pricing.MAX_PRICE_AGE_DAYS:
        raise ModelLabError(
            f"prices were last checked on {table['as_of']}, over {pricing.MAX_PRICE_AGE_DAYS} days ago. Compare "
            f"{pricing.PRICE_FILE} with {table['source']}, correct it, and set as_of to today"
        )
    access = api_access()
    print()
    prepared, lock = set_up(experiment)
    current = runner.Run(
        experiment, lock, run_folder(experiment, "paid"), access=access, authorized_usd=args.authorize_usd
    )
    print("Recording what Claude Code sends, with a script as the model")
    examples = runner.Run(experiment, lock, current.folder, rehearsal=True).examples(prepared["agent"])
    print("Testing the way to the model API: it counts the tokens of these requests, which is free")
    for arm, example in zip(experiment.arms, examples, strict=True):
        settings = current.settings({"effort": arm.effort}, "test")
        if problem := containers.try_gateway({**settings, "example": example}):
            if "CERTIFICATE_VERIFY_FAILED" in problem:
                problem += ". If your network inspects HTTPS traffic, set MODELLAB_CA_FILE to its root certificate"
            raise ModelLabError(f"the model API cannot be used: {problem}")
    return execute(current, prepared)


def known_price(experiment):
    table = pricing.load_prices()
    if experiment.model not in table["models"]:
        raise ModelLabError(
            f"there is no price for {experiment.model}, so its spending cannot be limited. Add it to "
            f"{pricing.PRICE_FILE} from {table['source']}"
        )
    return table


def api_access():
    """The API key and the network settings, from the environment. The key is only ever kept in memory."""
    key = os.environ.get(KEY, "").strip()
    if not key:
        raise ModelLabError(
            f"{KEY} is not set. It needs an API key from the Claude Console. To enter one without leaving it in the "
            f'history of the terminal, use $env:{KEY} = Read-Host "API key" in PowerShell, or '
            f"read -rs {KEY} && export {KEY} on macOS and Linux"
        )
    if not re.fullmatch(r"sk-ant-api\S+", key):
        raise ModelLabError(
            f"{KEY} does not look like a Claude Console API key (sk-ant-api...). Subscriptions have no price per call, "
            f"so they cannot be used here"
        )
    access = {"api_key": key}
    if proxy := os.environ.get("MODELLAB_HTTPS_PROXY"):
        access["proxy"] = proxy
    if bundle := os.environ.get("MODELLAB_CA_FILE"):
        try:
            access["ca_pem"] = Path(bundle).read_text(encoding="ascii", errors="ignore")
        except OSError as error:
            raise ModelLabError(f"cannot read MODELLAB_CA_FILE: {error}") from error
    return access


def make_report(args):
    return show_report(args.path)


def recheck(args):
    """Judge saved work again, for example after Docker failed or the checks were improved."""
    report.load(args.path)
    benchmark = config.load_benchmark(args.benchmark)
    lock = freeze.verify_lock(benchmark)
    _, _, checks = freeze.read_frozen(benchmark, lock)
    containers.engine()
    environment = containers.build_environment(benchmark, CACHE)
    controls(benchmark, lock, environment, fresh=False)
    runner.recheck(
        args.path, benchmark, lock, lambda files: verify.verify(benchmark, environment["tag"], checks, files)
    )
    return show_report(args.path)


def freeze_benchmark(args):
    lock = freeze.write_lock(config.load_benchmark(args.path))
    print(f"Froze {lock['benchmark']} version {lock['version']} as {lock['fingerprint']}")


def clean(args):
    containers.engine()
    print(f"Removed {containers.clean()} containers and networks")
