"""The agent under test: how to install and start Claude Code, and how to read what it reports."""

import base64
import json
import re
from collections import Counter
from pathlib import Path

from . import ModelLabError, containers

VERSIONS = Path(__file__).parent / "data" / "claude_code.json"
STATUS = re.compile(r"STATUS:[\s*`]*(INCOMPLETE|COMPLETE)\b")


def package(version, architecture):
    """Return the npm package of a version as (url, SHA-512 in hexadecimal)."""
    known = json.loads(VERSIONS.read_text(encoding="utf-8"))["versions"]
    if version not in known:
        raise ModelLabError(
            f"Claude Code {version} is not in {VERSIONS.name}. ModelLab only installs versions whose hash is "
            f"recorded there: {', '.join(known)}"
        )
    name = f"claude-code-linux-{architecture}"
    integrity = known[version][architecture].removeprefix("sha512-")
    return (
        f"https://registry.npmjs.org/@anthropic-ai/{name}/-/{name}-{version}.tgz",
        base64.b64decode(integrity).hex(),
    )


def build_image(version, architecture, environment, cache, say=print):
    """Add Claude Code to a benchmark's environment image."""
    url, sha512 = package(version, architecture)
    images = Path(__file__).parent / "images"
    dockerfile, start = images / "agent.Dockerfile", images / "start-trial.sh"
    inputs = {
        "environment": environment["tag"],
        "package": sha512,
        "dockerfile": dockerfile.read_text(encoding="utf-8"),
        "start": start.read_text(encoding="utf-8"),
    }
    files = {"claude-code.tgz": containers.fetch(url, "sha512", sha512, cache, say), "start-trial.sh": start}
    return containers.build("agent", dockerfile, files, inputs, [f"ENVIRONMENT={environment['tag']}"], say)


def command(*, model, effort, tools, turns):
    """The command line of one trial. Effort is the only part that differs between arms."""
    return [
        "claude", "--print", "--output-format", "stream-json", "--verbose",
        "--model", model, "--effort", effort, "--max-turns", str(turns),
        "--tools", ",".join(tools), "--permission-mode", "bypassPermissions",
        # Nobody can answer, and nothing but the project may shape the agent: no user settings or MCP.
        "--permission-prompts", "none",
        "--setting-sources", "project", "--strict-mcp-config", "--no-session-persistence",
    ]  # fmt: skip


def environment(*, token, max_output_tokens):
    """Environment variables of one trial. The token only opens the gateway; it is not an API key."""
    return {
        "ANTHROPIC_BASE_URL": "http://gateway:8080",
        "ANTHROPIC_AUTH_TOKEN": token,
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_output_tokens),
        "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",  # says which requests are the agent's own turns
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "LANG": "C.UTF-8",
        "TZ": "UTC",
    }


def get(event, key, *types):
    """A field, if it has the type it should have."""
    value = event.get(key)
    return value if isinstance(value, types) else None


def read_events(path):
    """Summarise the event stream of a run.

    The stream may stop anywhere, even in mid-line. The commands that an agent runs could also write to it,
    so this takes nothing about its shape for granted, and no verdict depends on it.
    """
    tools, errors, retries, text, start, end = Counter(), 0, [], "", {}, {}
    with open(path, encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                start = start or event
            elif kind == "system" and event.get("subtype") == "api_retry":
                retries.append({"status": get(event, "error_status", int), "error": str(event.get("error"))[:200]})
            elif kind in ("assistant", "user"):
                for block in get(get(event, "message", dict) or {}, "content", list) or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        tools[str(block.get("name"))[:100]] += 1
                    elif block.get("type") == "tool_result" and block.get("is_error"):
                        errors += 1
                    elif kind == "assistant" and block.get("type") == "text":
                        text = get(block, "text", str) or text
            elif kind == "result":
                end = event
    text = get(end, "result", str) or text
    claims = STATUS.findall(text)
    api_ms = get(end, "duration_api_ms", int, float)
    return {
        "version": get(start, "claude_code_version", str),
        "model": get(start, "model", str),
        "tools_offered": get(start, "tools", list),
        "permission_mode": get(start, "permissionMode", str),
        "finished": bool(end),
        "error": bool(end.get("is_error")),
        "ending": get(end, "terminal_reason", str) or get(end, "subtype", str),
        "api_error_status": get(end, "api_error_status", int),
        "turns": get(end, "num_turns", int),
        "tool_calls": dict(tools.most_common()),
        "tool_errors": errors,
        "retries": retries,
        "permission_denials": len(get(end, "permission_denials", list) or []),
        "reported_usd": get(end, "total_cost_usd", int, float),
        "api_seconds": None if api_ms is None else round(api_ms / 1000, 2),
        "claim": claims[-1].lower() if claims else None,
        "final_message": text[-4000:],
    }
