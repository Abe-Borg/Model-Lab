"""The comparison at the end of a run: as a web page, as data, and as text for the terminal.

It is worked out from the saved records alone, so it can be made again at any time. Every planned trial
appears in it, including those that failed, were stopped, or never started.
"""

import base64
import json
import math
import statistics
from collections import Counter
from html import escape
from pathlib import Path

from . import ModelLabError, budget, runner

GROUPS = {"outcome": "The requested change", "regression": "What had to stay as it was"}


# --- Reading and summarising -------------------------------------------------------------------------


def load(folder):
    """Read the records of a run, as (run, trials)."""
    folder = Path(folder)
    try:
        run = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ModelLabError(f"{folder} does not hold the records of a run") from error
    if run.get("format") != runner.FORMAT:
        raise ModelLabError(f"{folder} was written by a different version of ModelLab")
    trials = []
    for name in run["trials"]:
        path = folder / "trials" / name
        trial = json.loads((path / "trial.json").read_text(encoding="utf-8"))
        if "spending" not in trial and (path / "gateway.jsonl").exists():
            # ModelLab was killed during this trial. What it spent is still in the gateway's log.
            log = budget.read_log(path / "gateway.jsonl")
            prices = run["prices"][run["agent"]["model"]]
            trial["spending"] = runner.spending_record(budget.account(log), prices)
        trials.append(trial)
    return run, trials


def counts(trial):
    """Whether a trial says something about the agent. If not, it is listed, but in no rate or average."""
    return reason_not_counted(trial) is None


def interval(successes, trials):
    """Wilson's 95% interval for a success rate. Honest for small numbers, unlike rate plus or minus."""
    if not trials:
        return None
    z, rate = 1.96, successes / trials
    centre, spread = rate + z * z / (2 * trials), z * math.sqrt(rate * (1 - rate) / trials + (z / trials / 2) ** 2)
    scale = 1 + z * z / trials
    return [round(max(centre - spread, 0) / scale, 3), round(min((centre + spread) / scale, 1), 3)]


def chance(a, n, b, m):
    """How often two equally good arms would differ at least this much (Fisher's exact test, two-sided)."""

    def ways(k):
        return math.comb(n, k) * math.comb(m, a + b - k)

    possible = range(max(0, a + b - m), min(n, a + b) + 1)
    return sum(ways(k) for k in possible if ways(k) <= ways(a)) / math.comb(n + m, a + b)


def spread(values):
    values = [value for value in values if value is not None]
    return {"median": statistics.median(values), "min": min(values), "max": max(values)} if values else None


def spread_of(trials, *path):
    """The spread of one number, found in each trial by following keys."""
    values = []
    for trial in trials:
        for key in path:
            trial = (trial or {}).get(key)
        values.append(trial)
    return spread(values)


def failed_in(trial, group):
    checks = trial["judgement"]["checks"]
    return any(check["group"] == group and check["required"] and check["result"] != "pass" for check in checks)


def summarise(run, trials):
    """The numbers for each arm, over the trials that count."""
    arms = {}
    for arm in run["experiment"]["arms"]:
        planned = [trial for trial in trials if trial["arm"] == arm["name"]]
        counted = [trial for trial in planned if counts(trial)]
        successes = sum(trial["success"] for trial in counted)
        measured = sum(trial["spending"]["measured_usd"] for trial in counted)
        arms[arm["name"]] = {
            "effort": arm["effort"],
            "planned": len(planned),
            "counted": len(counted),
            "not_counted": {trial["id"]: reason_not_counted(trial) for trial in planned if not counts(trial)},
            "endings": Counter(trial["state"] for trial in counted),
            "successes": successes,
            "success_interval": interval(successes, len(counted)),
            "correct": sum(trial["verdict"] == "pass" for trial in counted),
            "with_regressions": sum(failed_in(trial, "regression") for trial in counted),
            "false_claims": sum(claimed_falsely(trial) for trial in counted),
            "rules_broken": sum(bool(trial["changes"]["rules_broken"]) for trial in counted),
            "points": spread_of(counted, "judgement", "points"),
            "usd": spread_of(counted, "spending", "measured_usd"),
            "usd_cold_start": spread_of(counted, "spending", "cold_start_usd"),
            "usd_per_success": round(measured / successes, 6) if successes else None,
            "seconds": spread_of(counted, "seconds"),
            "output_tokens": spread_of(counted, "spending", "tokens", "output"),
            "prompt_tokens": spread([prompt_tokens(trial) for trial in counted]),
            "model_calls": spread_of(counted, "spending", "calls"),
            "tool_calls": spread([sum(trial["agent"]["tool_calls"].values()) for trial in counted]),
            "tool_errors": spread_of(counted, "agent", "tool_errors"),
            "api_retries": spread([len(trial["agent"]["retries"]) for trial in counted]),
            "permission_denials": spread_of(counted, "agent", "permission_denials"),
        }
    spent = [trial["spending"] for trial in trials if trial.get("spending")]
    return {
        "arms": arms,
        "measured_usd": round(sum(item["measured_usd"] for item in spent), 6),
        "upper_usd": round(sum(item["upper_usd"] for item in spent), 6),
        "findings": findings(run, arms),
    }


def reason_not_counted(trial):
    """Why a trial says nothing about the agent, or None if it does."""
    if trial["state"] in runner.NOT_THE_AGENT or trial["state"] == "running":
        return trial["state"]
    if trial["verdict"] not in ("pass", "fail"):
        return "not verified"
    if not trial["treatment"]["confirmed"]:
        return "model and effort not confirmed"
    return None


def claimed_falsely(trial):
    return bool(trial.get("agent")) and trial["agent"]["claim"] == "complete" and trial["verdict"] == "fail"


def prompt_tokens(trial):
    tokens = trial["spending"]["tokens"]
    return sum(tokens.values()) - tokens["output"] if tokens else None


def findings(run, arms):
    """What the numbers do and do not show, in sentences."""
    (first, a), *others = arms.items()
    lines = []
    if not all(arm["counted"] for arm in arms.values()):
        missing = ", ".join(name for name, arm in arms.items() if not arm["counted"])
        lines.append(f"No comparison is possible: no trial of {missing} counts.")
        others = []
    for name, b in others:
        score = (
            f"{first} succeeded in {a['successes']} of {a['counted']} trials, "
            f"{name} in {b['successes']} of {b['counted']}."
        )
        if a["successes"] == a["counted"] and b["successes"] == b["counted"]:
            low = min(a["success_interval"][0], b["success_interval"][0])
            lines.append(
                f"{score} That shows no difference. With so few trials, a true success rate of {low:.0%} is still "
                f"possible."
            )
        else:
            odds = chance(a["successes"], a["counted"], b["successes"], b["counted"])
            meaning = "is unlikely to be chance" if odds < 0.05 else "could easily be chance"
            lines.append(f"{score} A difference like this {meaning} (Fisher's exact test, p = {odds:.2f}).")
        for key, verb, extent, show in (("usd", "cost", "much", money), ("seconds", "took", "long", minutes)):
            lines.append(ratio(first, a[key], name, b[key], verb, extent, show))
    for name, arm in arms.items():
        if arm["false_claims"]:
            trials = f"{arm['false_claims']} of {arm['counted']} trials"
            lines.append(f"In {trials}, {name} claimed to be complete but failed the checks.")
        for trial, reason in arm["not_counted"].items():
            lines.append(f"{trial} is not counted: {reason.replace('_', ' ')}.")
    if run["stopped_because"]:
        lines.append(f"The run stopped early: {run['stopped_because']}.")
    return lines


def ratio(first, a, second, b, verb, extent, show):
    if not a["median"]:
        return f"{first} {verb} nothing that could be measured."
    apart = a["max"] < b["min"] or b["max"] < a["min"]
    overlap = "The ranges do not overlap" if apart else "The ranges overlap"
    return (
        f"A {second} trial {verb} {b['median'] / a['median']:.2f} times as {extent} as a {first} trial, "
        f"{show(b['median'])} against {show(a['median'])} (medians). {overlap}."
    )


# --- Showing values ----------------------------------------------------------------------------------


def money(usd):
    return f"${usd:.2f}" if usd >= 0.995 else f"${usd:.3f}"


def minutes(seconds):
    return f"{seconds / 60:.1f} min" if seconds >= 60 else f"{seconds:.0f} s"


def whole(number):
    return f"{number:,.0f}"


def ranged(values, show):
    if values is None:
        return "-"
    text = show(values["median"])
    return text if values["min"] == values["max"] else f"{text} ({show(values['min'])} to {show(values['max'])})"


def spent(trial):
    spending = trial.get("spending")
    if not spending:
        return "-"
    unsure = spending["upper_usd"] - spending["measured_usd"] > 0.0005
    return money(spending["measured_usd"]) + (f" (at most {money(spending['upper_usd'])})" if unsure else "")


def checks_passed(trial):
    checks = (trial.get("judgement") or {}).get("checks")
    return f"{sum(check['result'] == 'pass' for check in checks)} of {len(checks)}" if checks else "-"


def result(trial):
    """One word for a trial, which never hides why it is not a success."""
    if trial.get("success"):
        return "success"
    return {"pass": "correct, but not a success", "fail": "failed", "error": "not verified"}.get(
        trial["verdict"], "no result"
    )


def measures(arm):
    """The rows of the comparison, as (what, value)."""

    def of(number):
        return f"{number} of {arm['counted']}"

    low, high = arm["success_interval"] or (0, 1)
    return [
        ("Trials that count", f"{arm['counted']} of {arm['planned']} planned"),
        ("Succeeded (95% interval)", of(arm["successes"]) + (f" ({low:.0%} to {high:.0%})" if arm["counted"] else "")),
        ("Work passed the checks, however it ended", of(arm["correct"])),
        ("Broke something that worked before", of(arm["with_regressions"])),
        ("Claimed completion, but failed the checks", of(arm["false_claims"])),
        ("Changed files it had to leave alone", of(arm["rules_broken"])),
        (
            "How trials ended",
            ", ".join(f"{count} {state.replace('_', ' ')}" for state, count in arm["endings"].items()) or "-",
        ),
        ("Points", ranged(arm["points"], whole)),
        ("Cost per trial", ranged(arm["usd"], money)),
        ("Cost per trial, starting with an empty cache", ranged(arm["usd_cold_start"], money)),
        ("Cost of all trials per success", money(arm["usd_per_success"]) if arm["usd_per_success"] else "no success"),
        ("Time per trial", ranged(arm["seconds"], minutes)),
        ("Output tokens", ranged(arm["output_tokens"], whole)),
        ("Prompt tokens, including cached ones", ranged(arm["prompt_tokens"], whole)),
        ("Model calls", ranged(arm["model_calls"], whole)),
        ("Tool calls", ranged(arm["tool_calls"], whole)),
        ("Tool calls that returned an error", ranged(arm["tool_errors"], whole)),
        ("Model calls repeated after an API error", ranged(arm["api_retries"], whole)),
        ("Requests for human help, all denied", ranged(arm["permission_denials"], whole)),
    ]


def same_test(a, b):
    """Whether two runs gave their agents the same task and limits, and judged the work the same way."""

    def essence(run):
        benchmark, judged = run["benchmark"], run["checked_with"]
        parts = [benchmark["parts"][name] for name in ("prompt", "fixture", "environment")]
        rules = [list(benchmark[name]) for name in ("tools", "deliverables", "leave_alone")]
        return [*parts, *rules, benchmark["limits"], judged["checks"], judged["rubric"]]

    return essence(a) == essence(b)


def history(folder, run):
    """Every run of the same benchmark next to this one, as (run, one arm's numbers, same test or not)."""
    rows = []
    for path in sorted(Path(folder).resolve().parent.glob("*/results.json")):
        try:
            other = json.loads(path.read_text(encoding="utf-8"))
            record = other["run"]
            if record["benchmark"]["name"] == run["benchmark"]["name"] and record["kind"] == run["kind"]:
                rows.extend((record, arm, same_test(record, run)) for arm in other["summary"]["arms"].values())
        except (OSError, ValueError, KeyError, TypeError):
            continue  # damaged, or from another version of ModelLab
    return rows


# --- Text --------------------------------------------------------------------------------------------


def table(rows):
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]


def as_text(run, trials, summary):
    lines = []
    if run["kind"] == "rehearsal":
        lines += ["REHEARSAL: a script played the model. These numbers say nothing about any model.", ""]
    rows = [("Trial", "How it ended", "Checks", "Result", "Agent's claim", "Cost", "Time")]
    for trial in trials:
        claim = (trial.get("agent") or {}).get("claim") or "-"
        time = minutes(trial["seconds"]) if trial.get("seconds") is not None else "-"
        ended = trial["state"].replace("_", " ")
        rows.append((trial["id"], ended, checks_passed(trial), result(trial), claim, spent(trial), time))
    lines += [*table(rows), ""]
    arms = summary["arms"]
    shown = [measures(arm) for arm in arms.values()]
    rows = [("", *arms), *((row[0][0], *(value for _, value in row)) for row in zip(*shown, strict=True))]
    lines += table(rows)
    if run["kind"] != "rehearsal":
        lines += ["", *summary["findings"]]
    return "\n".join(lines)


# --- Web page ----------------------------------------------------------------------------------------

STYLE = """
:root {
  color-scheme: light dark;
  --ink: #1b1f24; --soft: #59636e; --line: #d5dae0; --page: #ffffff; --box: #f5f7f9;
  --good: #dcf3e2; --good-ink: #11512a; --bad: #fbdedd; --bad-ink: #8a1417; --note: #fdf0cd; --note-ink: #614300;
}
@media (prefers-color-scheme: dark) {
  :root {
    --ink: #e4e7eb; --soft: #a0a9b3; --line: #3a424b; --page: #14181d; --box: #1d2329;
    --good: #173a25; --good-ink: #a8e6bd; --bad: #4b1d1f; --bad-ink: #ffbdbb; --note: #42340f; --note-ink: #f7dc93;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0 auto; padding: 32px 24px 80px; max-width: 1120px; background: var(--page); color: var(--ink);
  font: 15px/1.5 system-ui, "Segoe UI", sans-serif;
}
h1 { font-size: 26px; line-height: 1.25; margin: 0 0 8px; }
h2 { font-size: 19px; margin: 44px 0 8px; }
h3 { font-size: 15px; margin: 20px 0 6px; }
p { margin: 6px 0; max-width: 78ch; }
ul { margin: 8px 0; padding-left: 20px; max-width: 78ch; }
a { color: inherit; }
.soft { color: var(--soft); }
.wide { overflow-x: auto; margin: 12px 0; }
table { border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { text-align: left; vertical-align: top; padding: 6px 12px; border-bottom: 1px solid var(--line); }
th { font-weight: 600; }
thead th { border-bottom-width: 2px; }
tbody th { font-weight: 400; }
th a { white-space: nowrap; }
tr.main > * { font-weight: 650; }
tr.group th { font-weight: 600; padding-top: 16px; }
.tag { display: inline-block; padding: 1px 8px; border-radius: 4px; white-space: nowrap; background: var(--box); }
.good { background: var(--good); color: var(--good-ink); }
.bad { background: var(--bad); color: var(--bad-ink); }
.note { background: var(--note); color: var(--note-ink); }
.banner { padding: 12px 16px; border-radius: 6px; margin: 0 0 20px; max-width: none; }
details { border: 1px solid var(--line); border-radius: 6px; margin: 10px 0; padding: 0 16px; }
details[open] { padding-bottom: 14px; }
summary { cursor: pointer; padding: 10px 0; }
code, pre { font: 12.5px/1.45 ui-monospace, Consolas, monospace; overflow-wrap: anywhere; }
pre { background: var(--box); padding: 10px 12px; border-radius: 6px; margin: 6px 0; white-space: pre-wrap; }
figure { display: inline-block; margin: 6px 12px 6px 0; }
figure img {
  display: block; width: 330px; max-width: 100%; background: #fff; border: 1px solid var(--line); border-radius: 4px;
}
figcaption { font-size: 13px; color: var(--soft); }
"""


class Html(str):
    """Text that already is HTML. Everything else is escaped before it reaches the page."""


def show(value):
    return value if isinstance(value, Html) else Html(escape(str(value)))


def tag(name, value, **attributes):
    """An element. A list as its value stands for several parts, one after the other."""
    extra = "".join(f' {key.rstrip("_")}="{escape(str(item))}"' for key, item in attributes.items() if item)
    parts = value if isinstance(value, (list, tuple)) else [value]
    return Html(f"<{name}{extra}>{''.join(map(show, parts))}</{name}>")


def grid(head, rows, **attributes):
    """A table. The first cell of each row names the row. A row can be a tuple, or (class, tuple)."""
    body = []
    for row in rows:
        style, cells = row if len(row) == 2 and isinstance(row[1], tuple) else (None, row)
        body.append(
            tag("tr", [tag("th", cells[0], scope="row"), *(tag("td", cell) for cell in cells[1:])], class_=style)
        )
    top = [tag("thead", tag("tr", [tag("th", cell, scope="col") for cell in head]))] if head else []
    return tag("div", tag("table", [*top, tag("tbody", body)]), class_="wide", **attributes)


def label(text, kind=None):
    return tag("span", text, class_=f"tag {kind}" if kind else "tag")


def code(text):
    return tag("code", text)


def state_label(trial):
    good = trial["state"] == "completed"
    return label(trial["state"].replace("_", " "), None if good else "note")


def result_label(trial):
    kinds = {"success": "good", "failed": "bad"}
    return label(result(trial), kinds.get(result(trial), "note"))


def as_html(folder, run, trials, summary):
    title = f"{run['experiment']['name']} on {run['benchmark']['name']}"
    sections = [
        header(run, trials, summary),
        comparison(run, summary),
        trial_table(trials),
        check_matrix(trials),
        tag("h2", "Evidence for each trial"),
        *(evidence(folder, run, trial) for trial in trials),
        settings(run, trials, summary),
        trust(run),
        history_table(folder, run),
        reading(run),
    ]
    policy = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{STYLE}</style></head><body>\n"
        + "\n".join(section for section in sections if section)
        + "\n</body></html>\n"
    )


def header(run, trials, summary):
    parts = []
    if run["kind"] == "rehearsal":
        warning = (
            "A script played the model, to test ModelLab itself without spending anything. The arms ran different "
            "scripts on purpose. Nothing here says anything about any model or effort level."
        )
        parts.append(tag("p", [tag("strong", "Rehearsal. "), warning], class_="banner note"))
    arms = " and ".join(f"{arm['name']} (effort {arm['effort']})" for arm in run["experiment"]["arms"])
    what = (
        f"{run['benchmark']['title']}. {run['agent']['model']} in Claude Code {run['agent']['version']}, {arms}. "
        f"{len(trials)} trials, {run['created_at'][:10]}."
    )
    parts += [tag("h1", run["experiment"]["question"]), tag("p", what, class_="soft")]
    if run["kind"] != "rehearsal":
        parts.append(tag("ul", [tag("li", line) for line in summary["findings"]]))
    return "\n".join(parts)


def comparison(run, summary):
    arms = summary["arms"]
    rows = []
    for row in zip(*(measures(arm) for arm in arms.values()), strict=True):
        name = row[0][0]
        rows.append(("main" if name.startswith("Succeeded") else None, (name, *(value for _, value in row))))
    about = (
        "A trial succeeds when the agent finishes by itself within every limit, its work passes every required check, "
        "and it left alone what it was told to. Costs, times and counts are medians, with the range in brackets. An "
        "earlier trial can leave part of the prompt in the API's cache; pricing each trial from an empty cache removes "
        "that advantage."
    )
    return tag("h2", "Comparison") + tag("p", about, class_="soft") + grid(["", *arms], rows)


def trial_table(trials):
    rows = []
    for trial in trials:
        agent = trial.get("agent") or {}
        claim = agent.get("claim") or "none"
        name = tag("a", trial["id"], href=f"#{trial['id']}")
        if "behaviour" in trial:
            name = [name, tag("div", f"script: {trial['behaviour']}", class_="soft")]
        rows.append(
            (
                name,
                state_label(trial),
                result_label(trial),
                checks_passed(trial),
                label(claim, "bad") if claimed_falsely(trial) else claim,
                spent(trial),
                minutes(trial["seconds"]) if trial.get("seconds") is not None else "-",
                sum(agent["tool_calls"].values()) if agent else "-",
            )
        )
    head = ["Trial", "How it ended", "Result", "Checks passed", "Agent's claim", "Cost", "Time", "Tool calls"]
    return tag("h2", "Every planned trial, in the order they ran") + grid(head, rows)


def check_matrix(trials):
    judged = [trial for trial in trials if (trial.get("judgement") or {}).get("checks")]
    if not judged:
        return tag("h2", "Checks") + tag("p", "No trial could be checked.")
    rows = []
    for group, title in GROUPS.items():
        rows.append(("group", (title, *("" for _ in range(len(judged) + 1)))))
        for position, check in enumerate(judged[0]["judgement"]["checks"]):
            if check["group"] != group:
                continue
            cells = []
            for trial in judged:
                outcome = trial["judgement"]["checks"][position]["result"]
                cells.append(label(outcome, {"pass": "good", "fail": "bad"}.get(outcome, "note")))
            extra = "" if check["required"] else " (not required)"
            rows.append((check["title"] + extra, check["points"], *cells))
    points = [trial["judgement"]["points"] for trial in judged]
    rows.append(("main", ("Points", judged[0]["judgement"]["points_possible"], *points)))
    head = ["Check", "Points", *(tag("a", trial["id"], href=f"#{trial['id']}") for trial in judged)]
    about = (
        "The agent never saw these checks. They ran after it had ended, on a clean copy of the project with only its "
        "deliverables carried over."
    )
    return tag("h2", "Checks") + tag("p", about, class_="soft") + grid(head, rows)


def evidence(folder, run, trial):
    """Everything there is to see about one trial."""
    detail = f" ({trial['detail']})" if trial["detail"] else ""
    parts = [
        tag("p", f"{runner.STATES[trial['state']]}{detail}."),
        *failed_checks(folder, trial),
        *what_changed(folder, trial),
    ]
    if agent := trial.get("agent"):
        parts += [tag("h3", "What the agent said at the end"), tag("pre", agent["final_message"] or "(nothing)")]
    if rows := records(folder, run, trial):
        parts += [tag("h3", "Records"), grid(None, rows)]
    line = [tag("strong", trial["id"]), " ", state_label(trial), " ", result_label(trial)]
    return tag("details", [tag("summary", line), *parts], id=trial["id"])


def failed_checks(folder, trial):
    judgement = trial.get("judgement") or {}
    if problem := judgement.get("problem"):
        yield tag("p", f"The work could not be checked: {problem}. The recheck command tries again.")
        yield tag("pre", judgement.get("output") or "(no output)")
    for check in judgement.get("checks", []):
        if check["result"] == "pass":
            continue
        yield tag("h3", f"{'Failed' if check['result'] == 'fail' else 'Not checked'}: {check['title']}")
        yield tag("pre", check["message"])
        for name, path in trial.get("artifacts", {}).items():
            if name.startswith(check["id"] + "--") and name.endswith(".svg"):
                picture = base64.b64encode((Path(folder) / "trials" / trial["id"] / path).read_bytes()).decode()
                source = f"data:image/svg+xml;base64,{picture}"
                image = Html(f'<img alt="Expected and actual positions" src="{source}">')
                yield tag("figure", [image, tag("figcaption", name.removesuffix(".svg").partition("--")[2])])


def what_changed(folder, trial):
    changes = trial.get("changes")
    if not changes:
        return
    files = [tag("li", [code(name), f" {change}"]) for name, change in changes["files"].items()]
    yield tag("h3", "What the agent changed")
    yield tag("ul", files or [tag("li", "nothing")])
    if changes["rules_broken"]:
        yield tag("p", [label("told to leave alone", "bad"), " ", ", ".join(changes["rules_broken"])])
    if changes["not_collected"]:
        yield tag(
            "p", "Not collected: " + "; ".join(f"{name} ({why})" for name, why in changes["not_collected"].items())
        )
    patch = (Path(folder) / "trials" / trial["id"] / "changes.patch").read_text(encoding="utf-8")
    if patch:
        cut = "\n[cut here; the whole patch is in changes.patch]" if len(patch) > 60_000 else ""
        yield tag("details", [tag("summary", "Patch"), tag("pre", patch[:60_000] + cut)])


def records(folder, run, trial):
    """What was measured and proven about a trial, as (what, value)."""
    agent, spending, rows = trial.get("agent"), trial.get("spending"), []

    def listed(numbers):
        return ", ".join(f"{name.replace('_', ' ')} {count:,}" for name, count in numbers.items()) or "none"

    if treatment := trial.get("treatment"):
        sent, served = (", ".join(treatment[key]) or "none" for key in ("effort_sent", "models_served"))
        proof = label("confirmed", "good") if treatment["confirmed"] else label("not confirmed", "note")
        calls = f" effort sent: {sent}; model that answered: {served}; side calls: {treatment['side_calls']}"
        rows.append(("Model and effort", [proof, calls]))
    if "input" in trial:
        same = trial["input"] == run["benchmark"]["parts"]["fixture"]
        proof = label("as frozen", "good") if same else label("different", "bad")
        rows.append(("Starting point", [proof, " ", code(trial["input"])]))
    if isolation := trial.get("isolation"):
        proof = label("closed", "good") if isolation == runner.containers.ISOLATED else label("open", "bad")
        rows.append(("Isolation", [proof, " tried from the agent's place before it started: ", describe(isolation)]))
    if spending:
        rows.append(("Model calls", f"{listed(spending['outcomes'])}; ended with: {listed(spending['stop_reasons'])}"))
        rows.append(("Tokens", listed(spending["tokens"])))
        own = f"; Claude Code's own figure: {money(agent['reported_usd'])}" if agent and agent["reported_usd"] else ""
        rows.append(("Cost", spent(trial) + own))
        for name, key in (("API errors", "api_errors"), ("Calls refused", "refused")):
            if spending[key]:
                rows.append((name, "; ".join(map(error_text, spending[key]))))
    if agent:
        trouble = f"{agent['tool_errors']} returned an error; {agent['permission_denials']} permission requests denied"
        rows.append(("Tools", f"{listed(agent['tool_calls'])}; {trouble}"))
        rows.append(("Turns", agent["turns"] or "unknown, because the agent did not get to report them"))
    if trial.get("started_at"):
        rows.append(("Started and ended", f"{trial['started_at']} to {trial.get('ended_at') or '?'}"))
    base = f"trials/{trial['id']}"
    files = [name for name in RECORDS if (Path(folder) / base / name).exists()]
    links = {**{name: name for name in files}, **trial.get("artifacts", {})}
    if links:
        shown = [part for name, path in links.items() for part in (tag("a", name, href=f"{base}/{path}"), " · ")]
        rows.append(("Files", shown[:-1]))
    return rows


RECORDS = (
    "agent-events.jsonl", "agent-errors.txt", "gateway.jsonl", "changes.patch", "agent-files.tar",
)  # fmt: skip


def describe(found):
    """What a container could do, from the answers yes and no."""
    can = [name.replace("_", " ") for name, value in found.items() if value]
    cannot = [name.replace("_", " ") for name, value in found.items() if not value]
    return f"{', '.join(can) or 'nothing'}; not: {', '.join(cannot) or 'nothing'}"


def error_text(error):
    return " ".join(str(value) for value in error.values()) if isinstance(error, dict) else str(error)


def settings(run, trials, summary):
    benchmark, agent, experiment = run["benchmark"], run["agent"], run["experiment"]
    limits, host, source, judged = benchmark["limits"], run["host"], run["modellab"], run["checked_with"]
    rehearsal = run["kind"] == "rehearsal"
    allowed = (
        f"{money(limits['usd'])}, {limits['minutes']:g} minutes, {limits['turns']} turns, {limits['cpus']:g} CPUs, "
        f"{limits['memory_mb']} MB"
    )
    computer = (
        f"Docker {host['docker']} on {host['system']}, {host['architecture']}, {host['cpus']} CPUs, "
        f"{host['memory_gb']} GB, kernel {host['kernel']}; Python {host['python']} on {host['platform']}"
    )
    total = f"{money(summary['measured_usd'])} measured, {money(summary['upper_usd'])} at most"
    rows = [
        ("Benchmark", [f"{benchmark['name']} version {benchmark['version']} ", code(benchmark["fingerprint"])]),
        *((f"Hash of {name}", code(value)) for name, value in benchmark["parts"].items()),
        ("Checked with", f"the checks of version {judged['version']}, {judged['at']}"),
        (
            "Experiment",
            [
                f"{experiment['name']}, {experiment['repeats']} trials per arm, seed {experiment['seed']} ",
                code(experiment["file"]),
            ],
        ),
        ("Model", agent["model"]),
        ("Agent", f"Claude Code {agent['version']}"),
        *((f"Command for {name}", code(" ".join(command))) for name, command in agent["commands"].items()),
        ("Agent's environment", code(" ".join(f"{name}={value}" for name, value in agent["environment"].items()))),
        ("Limits per trial", allowed),
        ("Environment image", code(run["images"]["environment"]["id"])),
        ("Agent image", code(run["images"]["agent"]["id"])),
        ("Gateway image", code(run["images"]["gateway"])),
        ("Computer", computer),
        ("ModelLab", [f"{source['version']}, commit {source['commit'] or 'unknown'}, code ", code(source["code"])]),
        ("Prices", f"as of {run['prices']['as_of']}, from {run['prices']['source']}"),
        ("Authorized", "nothing, because no paid call was made" if rehearsal else money(run["authorized_usd"])),
        ("Spent", f"scripted: {total}" if rehearsal else total),
        ("Run", f"{run['id']}, {run['created_at']} to {run['ended_at'] or 'not ended'}, {run['status']}"),
    ]
    return tag("h2", "Exactly what was tested") + grid(None, rows)


def trust(run):
    controls = run["controls"]
    rows = []
    for item in controls["results"]:
        proof = label("as expected", "good") if item["as_expected"] else label("not as expected", "bad")
        rows.append((item["about"], proof, ", ".join(item["failed"]) or "nothing"))
    about = (
        f"Before any trial, the same checks judged {len(rows)} solutions whose faults are known. Each failed exactly "
        f"the checks it should. Done {controls['at']}."
    )
    known = [tag("summary", "Show the known solutions"), grid(["Known solution", "Result", "Checks it fails"], rows)]
    return tag("h2", "Why the checks can be trusted") + tag("p", about, class_="soft") + tag("details", known)


def history_table(folder, run):
    rows = []
    for record, arm, same in history(folder, run):
        version = record["benchmark"]["version"]
        rows.append(
            (
                record["created_at"][:16].replace("T", " ") + (" (this run)" if record["id"] == run["id"] else ""),
                record["agent"]["model"],
                record["agent"]["version"],
                arm["effort"],
                f"{arm['successes']} of {arm['counted']}",
                ranged(arm["usd"], money),
                ranged(arm["seconds"], minutes),
                label("same", "good") if same else label(f"differs (version {version})", "note"),
            )
        )
    if not rows:
        return ""
    head = ["Run", "Model", "Claude Code", "Effort", "Succeeded", "Cost per trial", "Time per trial", "Benchmark"]
    what = "rehearsals" if run["kind"] == "rehearsal" else "runs"
    about = "Results are directly comparable only where the benchmark is the same."
    title = f"All {what} of this benchmark on this computer"
    return tag("h2", title) + tag("p", about, class_="soft") + grid(head, rows)


def reading(run):
    lines = [
        "One benchmark is one task. A result here says how these arms did on this task, not on programming in general.",
        (
            "A trial that was stopped still counts, and its work is still checked. Only trials that say nothing about "
            "the agent are left out: those that ModelLab, Docker, the network or the API spoiled, those in which the "
            "model declined the task, and those that never started. They are listed with the reason."
        ),
        (
            "Cost is worked out from the token counts in the API's answers and the price list above. If a call broke "
            "off, the most it can have cost is shown as well. The invoice is what counts in the end."
        ),
        "Time is the agent's running time and includes waiting for the API, which varies with load.",
        (
            "Cost is not the whole price of a failure: a result that fails the checks also costs a person the time to "
            "repair it."
        ),
    ]
    return tag("h2", "How to read this") + tag("ul", [tag("li", line) for line in lines])


# --- Everything --------------------------------------------------------------------------------------


def write(folder):
    """Write results.json and report.html for a run. Returns the text for the terminal."""
    folder = Path(folder)
    run, trials = load(folder)
    summary = summarise(run, trials)
    runner.write_json(folder / "results.json", {"run": run, "summary": summary, "trials": trials})
    (folder / "report.html").write_text(as_html(folder, run, trials, summary), encoding="utf-8", newline="\n")
    return as_text(run, trials, summary)
