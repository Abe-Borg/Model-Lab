"""Judging a result: only the deliverables count, on a clean copy, by checks the agent never saw."""

import io
import os
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree

from . import ModelLabError, containers, freeze


def candidate(benchmark, fixture, workspace):
    """The fixture with the agent's deliverables in place of its own. Everything else is as shipped."""
    kept = {name: data for name, data in fixture.items() if not freeze.matches(name, benchmark.deliverables)}
    made = {name: data for name, data in workspace.items() if freeze.matches(name, benchmark.deliverables)}
    return {**kept, **made}


def read_junit(data):
    """Return {test name: (result, message, seconds)} from a JUnit report."""
    results = {}
    for case in ElementTree.parse(io.BytesIO(data)).iter("testcase"):
        result, message = "pass", ""
        for tag, meaning in (("failure", "fail"), ("error", "error"), ("skipped", "error")):
            if (element := case.find(tag)) is not None:
                result, message = meaning, element.text or element.get("message") or tag
                break
        results[case.get("name")] = (result, message, float(case.get("time") or 0))
    return results


def judge(benchmark, junit):
    """Match results to the rubric. A check without a result was not passed, and is an error."""
    found, checks = read_junit(junit), []
    for check in benchmark.checks:
        name = "test_" + check.id.replace("-", "_")
        result, message, seconds = found.pop(name, ("error", "the check did not run", 0.0))
        checks.append(
            {
                "id": check.id,
                "group": check.group,
                "title": check.title,
                "required": check.required,
                "points": check.points,
                "result": result,
                "message": message.strip()[:6000],
                "seconds": round(seconds, 2),
            }
        )
    if found:
        raise ModelLabError(f"checks that are not in benchmark.toml: {', '.join(sorted(found))}")
    required = [check["result"] for check in checks if check["required"]]
    verdict = "error" if "error" in required else "fail" if "fail" in required else "pass"
    return {
        "verdict": verdict,
        "points": sum(check["points"] for check in checks if check["result"] == "pass"),
        "points_possible": sum(check["points"] for check in checks),
        "checks": checks,
    }


def verify(benchmark, image, checks, files):
    """Run the checks on a candidate. Returns (judgement, artifacts)."""
    found, output, ended = containers.run_checks(
        image, files, checks, cpus=benchmark.cpus, memory_mb=benchmark.memory_mb, minutes=benchmark.verify_minutes
    )
    junit = found.files.get("junit.xml")
    if junit is None:
        reason = "the checks ran out of time" if ended.timed_out else "the checks did not finish"
        return {
            "verdict": "error", "points": 0, "points_possible": sum(check.points for check in benchmark.checks),
            "checks": [], "problem": f"{reason} (exit code {ended.exit_code})", "output": output[-4000:],
        }, {}  # fmt: skip
    artifacts = {
        name.removeprefix("artifacts/"): data
        for name, data in found.files.items()
        if name.startswith("artifacts/") and not name.endswith(".keep")
    }
    return judge(benchmark, junit), artifacts


def apply_control(benchmark, fixture, control):
    """What an agent would have delivered, had it made this known-good or known-bad change."""
    workspace = dict(fixture)
    for name in control.apply:
        workspace.update(freeze.read_tree(benchmark.folder / "controls" / name))
    return candidate(benchmark, fixture, workspace)


def run_controls(benchmark, lock, image, say=print):
    """Show that the checks tell good work from bad. Returns one entry per control."""
    fixture, _, checks = freeze.read_frozen(benchmark, lock)

    def run(control):
        judgement, _ = verify(benchmark, image, checks, apply_control(benchmark, fixture, control))
        failed = [check["id"] for check in judgement["checks"] if check["result"] != "pass"]
        return {
            "name": control.name,
            "about": control.about,
            "expected": sorted(control.fails),
            "failed": sorted(failed),
            "problem": judgement.get("problem"),
            "as_expected": not judgement.get("problem") and sorted(failed) == sorted(control.fails),
        }

    results = []
    pool = ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2))
    try:
        for result in pool.map(run, benchmark.controls):
            results.append(result)
            failed = len(result["failed"])
            detail = "passes every check" if not failed else f"fails {failed} of {len(benchmark.checks)} checks"
            say(f"  {'ok  ' if result['as_expected'] else 'BAD '} {result['name']:<30} {detail}")
            if not result["as_expected"]:
                say(f"       expected to fail: {', '.join(result['expected']) or 'nothing'}")
                say(f"       failed:           {', '.join(result['failed']) or result['problem'] or 'nothing'}")
    finally:
        pool.shutdown(cancel_futures=True)
    return results
