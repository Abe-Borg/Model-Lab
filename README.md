# ModelLab

ModelLab compares AI coding agents on real development tasks, so that a question like "can I use a lower
reasoning effort for this kind of work?" gets an answer from evidence instead of from a leaderboard.

An experiment gives each configuration the same frozen project and the same task, several times, each time in
a new, closed container. When an agent stops, its work is taken out and judged in another container, by checks
that the agent never saw. What an agent says about its own work is recorded, but never believed.

**Status: first release.** One agent (Claude Code), one benchmark (a fix to PDF coordinate transformations)
and one experiment (Low against Medium reasoning effort) work from end to end. The whole path has been tested
on Linux and on Windows, with a script in the model's place. No paid run has been made yet, so nobody knows how
hard the benchmark is for a real model, or what a real run costs. See [Roadmap](#roadmap).

## What you need

- Windows, macOS or Linux with Python 3.11 or newer. ModelLab uses no other Python packages.
- Docker Desktop with Linux containers, or Docker Engine, version 28 or newer. The images take about 2.5 GB.
- For a paid run: an API key from the [Claude Console](https://platform.claude.com/). A Claude subscription
  does not work, because it has no price per call that could be limited.

## Try it without spending anything

Start Docker and open a terminal in this folder. The examples are for Windows. On macOS and Linux, use
`python3` instead of `py`, and `/` instead of `\`.

```powershell
py -m modellab check experiments\low-vs-medium.toml
```

This builds the images and judges 16 solutions whose faults are known, which proves that the checks can tell
right from wrong. The first time takes a few minutes, mostly for downloads.

```powershell
py -m modellab rehearse experiments\low-vs-medium.toml
```

This runs the whole experiment in two to three minutes, with the real Claude Code but a script in the model's
place. Six scripted agents do on purpose what real ones do by accident: one does the job, the others claim
success for wrong work, never finish, run out of budget, stop early, and crash. Open the `report.html` that is
named at the end to see how each of them is reported.

## Run the experiment

Without an amount, `run` only shows the plan. It makes no call and needs no key.

```powershell
py -m modellab run experiments\low-vs-medium.toml
```

```
low-vs-medium: Is Low reasoning effort good enough for a fix like this one, and what does it save?
  Benchmark  pdf-rotation version 1: Fix PDF coordinate transformations
  Agent      Claude Code 2.1.355 with claude-opus-5-6
  Compare    low (effort low), medium (effort medium)
  Trials     6: 01-low, 02-medium, 03-medium, 04-low, 05-low, 06-medium
  Limits     $3.00, 20 minutes and 80 turns per trial
  Worst case $18.00 and 2.0 hours. Prices as of 2026-12-22
  Uploads    the synthetic project (45 KB) and the prompt, to the model API
```

To run it, give this terminal window the key, then name the most that the run may spend:

```powershell
$env:MODELLAB_ANTHROPIC_API_KEY = Read-Host "API key"
```

```powershell
py -m modellab run experiments\low-vs-medium.toml --authorize-usd 18
```

The $18 are the worst case, six trials of at most $3 each, not an estimate. With less (at least $6), ModelLab
runs as many complete pairs as the amount covers. Ctrl+C stops a run at any time, and everything up to then is
recorded.

Before the first paid call, ModelLab makes a free test. For each configuration it lets the real Claude Code open a
document of the project, with a script in the model's place, and records the request that Claude Code sends then. The
API is asked to count the tokens of these requests, which costs nothing. If it cannot be reached, or turns down the
key, the model or anything else in one of these requests, the run ends there, and nothing has been spent.

Claude Opus 5.6 needs an organization that allows 30-day data retention. If yours has zero data retention, use
another model, as described under [Changing the experiment](#changing-the-experiment).

## Reading the result

Each run gets a folder in `runs`, with `report.html` for people and `results.json` for programs. The report
shows, in this order:

1. what the numbers do and do not show, in sentences;
2. both configurations side by side: success, regressions, false claims, cost, time, tokens, tool use, retries;
3. every planned trial, including those that failed, were stopped, or never started;
4. every check for every trial, and for each failure the message and a drawing of expected and actual positions;
5. exactly what was tested: model, versions, settings, images, hashes, prices, limits and computer;
6. why the checks can be trusted;
7. every earlier run of the same benchmark on this computer, marked where it is not comparable.

A trial has a *state*, how the agent ended, and a *verdict*, whether its work passes the checks. The two are
kept apart because an agent can finish and be wrong, or run out of time with the work done. A trial is a
**success** only if the agent finished by itself within every limit, its work passes every required check, and
it left alone what it was told to.

| State | Meaning | Counts for the comparison |
|---|---|---|
| `completed` | The agent finished by itself | yes |
| `timeout`, `budget_stop`, `turn_limit` | It reached a limit | yes, and it is no success |
| `agent_error` | It ended with an error | yes, and it is no success |
| `api_error` | The model API refused or failed, or its failures used up the trial's money or time | no, but it is listed |
| `model_refusal` | The model declined the task | no, but it is listed |
| `metering_stop`, `treatment_error` | A call could not be priced, or was not the model and effort under test | no, but it is listed |
| `infrastructure_error`, `interrupted`, `not_started` | ModelLab, Docker or you ended it, or Claude Code never called the model | no, but it is listed |

After some of these endings, the next trial would only fail in the same way or waste money, so the whole run stops:
`metering_stop`, `treatment_error`, `infrastructure_error`, an `api_error` that will not pass by itself, such as a
rejected key, and a second `model_refusal`. After any other ending, the run goes on.

**When the API fails.** An agent answers for how it used its money and time, but not for what failed calls took of them.
If it reached the spending limit, but would have had the money for its next call without the calls that the API broke
off, that is an `api_error`. So is a timeout if failed calls and the wait for them took more than a tenth of the time.
Otherwise it stays a `timeout`, and the report says how many seconds were lost.

**When the model declines.** The API can answer that the model declines a request. Claude Code then asks once more, and
after that it turns to an older model by itself. The gateway stops that, because an older model's work would say nothing
about the one under test.

**What three trials can show.** Three successes out of three still allow for a true success rate of 44%, and
even 3 of 3 against 0 of 3 happens by chance one time in ten. Three trials per configuration are enough to find
large differences and to see how much results vary. To settle a close question, raise `repeats` in the
experiment file. The report always gives the interval, and says when a difference could be chance.

## How spending is limited

1. A paid run needs both the key in `MODELLAB_ANTHROPIC_API_KEY` and an amount in `--authorize-usd`. ModelLab
   ignores `ANTHROPIC_API_KEY` on purpose, so that it cannot use a key that was set for something else.
2. A pair of trials only starts if the rest of the amount covers the worst case of both.
3. Every model call passes through ModelLab's gateway, which first reserves the most that the call can cost: the
   whole prompt at the price of writing it to the cache, the full output limit, and 10% for US-only
   inference. If that does not fit into what is left of the trial's limit, the call is not made and the trial
   ends.
4. After the call, the reservation is replaced by the cost of the tokens that the API reported. If a call broke
   off, the most it can have cost counts as spent. That can end a trial early, but it never lets one go past its limit.
5. If a request has no known price, or an answer does not say what it cost, the trial and the run stop.
6. A paid run does not start if the prices in `modellab/data/prices.json` were last checked over 90 days ago.
7. The gateway only lives as long as ModelLab does. If ModelLab crashes, no further call can be made.

A trial can therefore stop up to one worst-case call below its limit, which is about $1 with the settings of
this experiment. As a second line of defence, you can set a spending limit for the key's workspace in the Claude
Console.

## What keeps the comparison fair, and where that ends

- **Same start.** Benchmarks are frozen: `lock.json` holds a hash of every part, and nothing runs if a byte has
  changed. ModelLab also reads the project back out of each agent's container and compares it with the lock.
- **Only one difference.** Both configurations use the same Claude Code, image, prompt, tools and limits. The
  gateway checks model and effort in every request, and the model in every answer.
- **Isolation.** The agent's container can reach nothing but the gateway, which ModelLab tests from the inside
  before each trial. It has no API key, no access to this computer's files, and no connection to other trials.
- **Independent judgement.** Only the agent's deliverables are carried over into a clean copy of the project.
  The checks run in a container without a network. The project's code runs there as a user who can neither read
  the checks nor write the results.
- **Checks that are known to work.** Before a run, the checks must give exactly the expected result for a
  correct solution and for 15 wrong or incomplete ones.
- **Order.** The configurations take turns going first, so that the time of day favours neither.

What ModelLab does not promise:

- One benchmark is one task. It says little about other kinds of work.
- This repository is public, and so are its checks and the reference solution. They are hidden from the agent's
  container, but a future model might have seen them in training. Keep a benchmark that has to stay secret in a
  private repository.
- 15 of the 16 checks only look at what the project's command line produces. The last one, `project-tests`,
  runs the project's own tests together with its code, so code written to deceive could fake that one.
- Claude Code works slightly differently behind a gateway than when it talks to Anthropic directly. For example,
  long tool inputs arrive in one piece instead of bit by bit. This is the same for every configuration, but it
  can change the times a little.
- Containers share the computer's kernel. They keep a coding agent in its place, but they are not made for
  running malware.
- Costs are worked out from token counts and the price list. The invoice is what counts in the end.

## The records of a run

```
runs/20261222-191023-low-vs-medium/
  report.html            the comparison, for people
  results.json           the same, for programs
  run.json               the plan: versions, hashes, prices, settings, computer
  prompt.md              the task as it was given
  trials/01-low/
    trial.json           everything measured about this trial
    agent-events.jsonl   every message and tool call, as Claude Code reported them
    agent-errors.txt     what Claude Code printed as errors
    gateway.jsonl        every model call: what was reserved, tokens, cost, outcome
    changes.patch        what the agent changed, for reading
    agent-files.tar      the changed files themselves
    artifacts/           drawings of expected and actual positions, made by the checks
```

This folder is the long-term record, and the history in each report is read from it. Git ignores it, because it
can hold private code, so include it in your backups.

## Changing the experiment

An experiment is a short TOML file. Copy `experiments/low-vs-medium.toml` and change what you want to compare.
Every configuration has a name and an effort (`low`, `medium`, `high`, `xhigh` or `max`); model, Claude Code
version and output limit are the same for all of them. To compare two models, run one experiment for each with
the same benchmark. The report's history then shows both.

**A new model:** add its price to `modellab/data/prices.json` from the page named there, and set `as_of` to the
day on which you compared all prices.

**A new Claude Code version:** add its hashes to `modellab/data/claude_code.json`. The npm registry has them, for
example at `https://registry.npmjs.org/@anthropic-ai/claude-code-linux-x64/2.1.355` under `dist.integrity`.

Rehearse after either change. If Claude Code now sends something that the gateway cannot price, the rehearsal
shows it for free.

## Making a benchmark

Copy `benchmarks/pdf-rotation` and replace its parts:

| Part | Purpose |
|---|---|
| `benchmark.toml` | tools, limits, deliverables, the environment's downloads, and the rubric |
| `prompt.md` | the task, exactly as the agent gets it |
| `fixture/` | the project to start from |
| `environment/` | the Dockerfile in which agents work and checks run |
| `checks/` | the hidden checks: pytest tests, where the check `rotated-90` is `test_rotated_90` |
| `controls/` | known solutions, right and wrong, and which checks each of them must fail |
| `authoring/` | optional: how the test data was made |
| `lock.json` | the hashes, written by `freeze` |

ModelLab insists on controls that show the checks to work: the unchanged project must fail every check of what
was asked for, a correct solution must pass everything, and for every check there must be a wrong solution that
fails it.

For a real project, copy a snapshot of it into `fixture/`. The original is never touched. Set
`data_class = "private"`, and ModelLab refuses to send it to the model API until you add
`--upload-private-code`.

After any change, raise `version` in `benchmark.toml` and freeze the benchmark again. One version number never
stands for two different benchmarks, so old results stay comparable with each other.

```powershell
py -m modellab freeze benchmarks\pdf-rotation
```

## All commands

| Command | What it does | Cost |
|---|---|---|
| `check EXPERIMENT` | builds the images and proves that the checks work | free |
| `rehearse EXPERIMENT` | runs the experiment with a scripted model | free |
| `run EXPERIMENT` | shows the plan | free |
| `run EXPERIMENT --authorize-usd N` | runs the experiment | up to N |
| `report RUN` | writes the report of an earlier run again | free |
| `recheck RUN BENCHMARK` | judges the saved work of an earlier run again, for example with improved checks | free |
| `freeze BENCHMARK` | records the exact contents of a benchmark under its version number | free |
| `clean` | removes containers and networks that were left behind; not while another run is going on | free |

| Environment variable | Purpose |
|---|---|
| `MODELLAB_ANTHROPIC_API_KEY` | The key for paid runs. It is passed to the gateway through its standard input and never written to a file, a command line or a container's settings. |
| `MODELLAB_CA_FILE` | A PEM file with the root certificate of a company network that inspects HTTPS traffic. |
| `MODELLAB_HTTPS_PROXY` | `http://host:port` of a proxy through which the gateway must reach the API. |

To free the disk space of the images, list them with `docker image ls --filter label=modellab` and remove them
with `docker image rm`. ModelLab builds what it needs again. Downloads are kept in `.cache`.

## Working on ModelLab

The tests need three packages, listed in `requirements.txt`:

```powershell
py -m venv .venv
```

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
```

```powershell
.venv\Scripts\python -m pytest
```

This takes about a minute and needs neither Docker nor a network. The tests of the real thing, with Docker and
Claude Code but without a real model, take about four minutes:

```powershell
.venv\Scripts\python -m pytest -m docker
```

GitHub runs all of them after every push, on Linux and on Windows. The Windows machine there has no Docker
Desktop, but uses a Linux Docker Engine in WSL 2, as Docker Desktop does.

[docs/decisions.md](docs/decisions.md) explains why ModelLab is built the way it is, and
[benchmarks/pdf-rotation](benchmarks/pdf-rotation/README.md) describes the benchmark.

## Roadmap

| Phase | Works today | Missing |
|---|---|---|
| 1. One rigorous experiment | everything in this file | a first paid run, which will show whether the benchmark is hard enough to tell the configurations apart |
| 2. Benchmark library | versioned and frozen benchmarks, snapshots of real projects, checking old work again, JSON results | a second benchmark, importing and sharing, reusable checks |
| 3. More agents and kinds of work | - | adapters for other agents and providers, benchmarks for AI features inside applications |
| 4. Decision support | repeated trials with intervals, history on one computer | trends, trade-offs between cost and quality, recommendations, scheduled runs |
