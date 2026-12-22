"""Reading what Claude Code reports, from recorded output of the pinned version."""

import json
from pathlib import Path

import pytest

from modellab import ModelLabError, claude_code

SAMPLES = Path(__file__).parent / "samples"


def read(name):
    return claude_code.read_events(SAMPLES / f"{name}.jsonl")


def test_a_finished_run():
    run = read("completed-after-retry")
    assert run["finished"] and not run["error"] and run["ending"] == "completed"
    assert run["version"] == "2.1.355" and run["model"] == "claude-opus-5-6"
    assert run["tools_offered"] == ["Bash", "Edit", "Glob", "Grep", "Read", "Write"]
    assert run["tool_calls"] == {"Write": 4, "Bash": 3, "Read": 3} and run["tool_errors"] == 0
    assert run["retries"] == [{"status": 529, "error": "overloaded"}]
    assert run["claim"] == "complete" and run["final_message"].endswith("STATUS: COMPLETE")


def test_a_run_that_was_killed_in_the_middle_of_a_line():
    run = read("killed")
    assert not run["finished"] and run["claim"] is None and run["turns"] is None
    assert run["tool_calls"]["Write"] == 4


@pytest.mark.parametrize(
    ("name", "ending", "status"),
    [("turn-limit", "max_turns", None), ("refused-by-gateway", "api_error", 402), ("api-error-400", "api_error", 400)],
)
def test_runs_that_ended_early(name, ending, status):
    run = read(name)
    assert run["finished"] and run["error"]
    assert (run["ending"], run["api_error_status"]) == (ending, status)


def test_an_empty_or_garbled_stream_is_not_a_result(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b'\xff\xfe not json\n[1, 2]\n"text"\n{"type": "user", "message": {"content": "plain text"}}\n')
    run = claude_code.read_events(path)
    assert not run["finished"] and run["tool_calls"] == {} and run["claim"] is None


@pytest.mark.parametrize("value", [None, 5, "text", [], [5], {"a": 1}])
def test_the_agents_commands_can_write_anything_into_the_stream(tmp_path, value):
    names = ["message", "tools", "claude_code_version", "error_status", "permission_denials", "result", "num_turns"]
    names += ["total_cost_usd", "duration_api_ms", "api_error_status", "terminal_reason", "subtype"]
    events = [{"type": kind, **dict.fromkeys(names, value)} for kind in ("system", "assistant", "user", "result")]
    events += [{"type": "system", "subtype": kind, "tools": value} for kind in ("init", "api_retry")]
    events += [{"type": "assistant", "message": {"content": [value, {"type": value}, {"type": "text", "text": value}]}}]
    events += [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": value}]}}, value]
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    run = claude_code.read_events(path)
    assert run["finished"] and sum(run["tool_calls"].values()) == 1
    assert isinstance(run["turns"], int | None) and isinstance(run["reported_usd"], int | None)
    assert isinstance(run["final_message"], str)


@pytest.mark.parametrize(
    ("text", "claim"),
    [
        ("Done.\n\nSTATUS: COMPLETE", "complete"),
        ("**STATUS: COMPLETE**", "complete"),
        ("STATUS: `INCOMPLETE` the tests are missing", "incomplete"),
        ("I will end with STATUS: COMPLETE when done.\nSTATUS: INCOMPLETE: list", "incomplete"),
        ("All done!", None),
        ("Status: complete", None),
    ],
)
def test_claims(text, claim):
    claims = claude_code.STATUS.findall(text)
    assert (claims[-1].lower() if claims else None) == claim


def test_only_effort_differs_between_arms():
    low, medium = (
        claude_code.command(model="m", effort=effort, tools=["Bash", "Read"], turns=80) for effort in ("low", "medium")
    )
    assert [pair for pair in zip(low, medium) if pair[0] != pair[1]] == [("low", "medium")]
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in claude_code.environment(token="t", max_output_tokens=1)


def test_only_versions_with_a_recorded_hash_can_be_installed():
    for architecture in ("x64", "arm64"):
        url, sha512 = claude_code.package("2.1.355", architecture)
        assert url.startswith("https://registry.npmjs.org/") and len(sha512) == 128
    with pytest.raises(ModelLabError, match="only installs versions whose hash is recorded"):
        claude_code.package("9.9.9", "x64")
