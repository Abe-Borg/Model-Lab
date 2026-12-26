# ModelLab, for coding agents

ModelLab compares coding agents on frozen tasks. [README.md](README.md) says what it does and how it is used,
[docs/decisions.md](docs/decisions.md) why it is built this way. Read both before changing behaviour.

## Rules

- **Never start a paid run.** `run ... --authorize-usd N` spends the owner's money, and only the owner starts it.
  Everything else is free: `check`, `rehearse`, `run` without an amount, `report`, `recheck`, all tests.
- **Results stay honest.** No trial is ever left out of a report. What was not proven is an `error`, neither a
  pass nor a fail. Do not weaken a check, a limit or a test to get something to pass.
- **`benchmarks/` is frozen, byte for byte.** Do not reformat or tidy it. After an intentional change, raise
  `version` in `benchmark.toml`, run `freeze`, then `check`. Tests that need to change a benchmark work on the
  `copied` fixture.
- **Money.** Any change to `gateway.py`, `budget.py` or `pricing.py` needs a test which shows that the limit
  still holds. What cannot be priced is refused, and what is uncertain counts in full.
- **Secrets.** The API key exists only in memory and on the gateway's standard input. Never print it, write it
  to a file, or pass it as an argument or environment variable to anything.
- **No dependencies.** `modellab/` uses only the standard library. `gateway.py`, `budget.py` and `pricing.py` are
  also copied into the gateway's container on their own, so they import nothing else from the package.
- **Windows is the main platform.** Name the encoding whenever text is read or written, use `pathlib`, run no
  shell scripts on the host, and move files in and out of containers with `docker cp`, not shared folders.
- **Nothing from an agent is trusted**: not its claims, its event stream, its file names or its text. Escape it in
  the report, and remove control characters before it reaches a terminal.

When behaviour changes, update README.md. When a dependency changes, update requirements.txt.

## Commands

```bash
python -m pip install -r requirements.txt
python -m pytest                    # about a minute, no Docker needed
python -m pytest -m docker          # about four minutes, needs Docker, costs nothing
python -m modellab rehearse experiments/low-vs-medium.toml
ruff format modellab tests          # the code style; ruff is not in requirements.txt
```

## Where things are

| File | Purpose |
|---|---|
| `modellab/cli.py` | the commands, and everything that must be true before money is spent |
| `modellab/config.py` | reads benchmarks and experiments; unknown or missing settings are errors |
| `modellab/freeze.py` | hashes, archives, differences between folders, `lock.json` |
| `modellab/runner.py` | plans trials, runs them in order, decides how each ended, writes the records |
| `modellab/containers.py` | everything that calls Docker: images, networks, a trial's containers, the checks' container |
| `modellab/claude_code.py` | the agent: package, command line, environment, reading its event stream |
| `modellab/gateway.py` | runs in its own container; checks, pays for, passes on and measures every model call |
| `modellab/budget.py`, `pricing.py` | reservations and totals; what tokens cost |
| `modellab/scripted_model.py` | the model in a rehearsal, its six behaviours, and three more for tests and for `Run.examples` |
| `modellab/verify.py` | puts together what is judged, runs the checks, turns results into a verdict |
| `modellab/report.py` | the comparison as HTML, JSON and text, made from the records alone |
| `modellab/data/` | prices, and the hashes of known Claude Code versions |
| `tests/fakes.py` | a stand-in for Docker that can play any ending of a trial |

Before a paid run, `Run.examples` records what Claude Code really sends, and the API has to count it for free.
A trial goes through `Run.run_trial`: start the gateway, probe the network, copy the project in and compare its
hash, run the agent, collect its files, then `finish_trial` and `judge`.

## Things that are easy to get wrong

- A trial's record is saved before it starts, before the checks run, and at the end. Keep that order: ModelLab can
  be stopped at any moment, and the record has to be true at each of them.
- Claude Code repeats a request after most errors, but not after a 402 with `x-should-retry: false`. That is why
  the gateway refuses calls this way.
- What Claude Code 2.1.355 does when a call goes wrong, found by trying it: after a dropped connection it repeats the
  request; after an `error` event inside a stream it repeats it without streaming; after 300 silent seconds it hangs up
  and repeats it; after `stop_reason: refusal` it repeats it once and then asks an older model.
- `broken_by` in the gateway's log says who ended a failed call. `end_state` relies on it, so that the API's trouble is
  never charged to the agent, and the agent's own failure is never excused.
- `CLAUDE_CODE_EFFORT_LEVEL` overrides `--effort`. The gateway checks the effort that is really sent.
- Dockerfiles have to build without buildx, which some Docker Engines lack: no `COPY --chmod`, no `RUN --mount`.
  The Windows job in GitHub Actions has no buildx, so it notices.
- When Claude Code's version changes, its requests can too. Rehearse before trusting a new version, and record new
  samples for `tests/samples` if its event stream has changed.
