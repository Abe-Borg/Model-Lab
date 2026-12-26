# Design decisions

Why ModelLab is built the way it is, and what was considered instead. Facts about other tools were checked on
2026-12-22 and will age.

## A small runner of its own, for now

ModelLab's value is in the design of experiments, in verification and in the record, not in yet another
sandbox. So it should use an existing framework where one meets the needs. Two came close.

**[Harbor](https://www.harborframework.com/) 0.31.0** (Apache 2.0) runs coding agents in containers,
has an adapter for Claude Code, and can verify in a separate environment. What it lacks for this experiment:

- It has no reservation before a call and no limit for a whole experiment. Claude Code's own `--max-budget-usd`,
  which it can set, is checked after money has been spent.
- With Docker on your own computer, the real API key goes into the agent's container. Only its hosted service has
  a way to keep the key out.
- It installs 115 packages (354 MB), changes quickly before its 1.0, and sends telemetry unless
  `HARBOR_TELEMETRY` turns it off.

**[Inspect AI](https://inspect.aisi.org.uk/) 0.3.298 with inspect-swe 0.3.6** (MIT) keeps the key outside the
container. But it checks its cost limit only after a call, and its bridge takes requests apart and builds them
anew. Cache settings and the effort of single messages get lost on the way, and so do beta features unless each
one is listed. The agent under test would no longer be the agent that people use.

Both gaps are at the centre of what ModelLab has to guarantee. What is left when they are filled is small,
because ModelLab does not rebuild a sandbox: Docker isolates, pytest checks, and Claude Code is the agent. For
phase 3, Harbor's collection of adapters is the first thing to look at again.

## Every model call goes through a gateway

The gateway is the only thing that an agent's container can reach. This one place makes four guarantees
possible that could not be made from inside the container:

- a call is only made if the most it can cost still fits the limit;
- the API key never enters the agent's container;
- model and effort are confirmed in the requests and answers themselves, not taken from a setting. This matters:
  the environment variable `CLAUDE_CODE_EFFORT_LEVEL`, for example, silently overrides `--effort`;
- cost is measured the same way for every agent.

Requests and answers pass through unchanged. The gateway knows the request fields that it can price and refuses
all others, so a new and possibly more expensive feature stops a trial instead of slipping past the limit.

For most calls it assumes one token per byte of the request, which is far too high but costs nothing to find
out. When that would not fit, it asks the API for a token count, which is free. It also has to ask once the agent
has opened a PDF or an image, whose size in bytes says nothing about its tokens. If the API is overloaded at that
moment, the call is not sent, and the agent gets the API's error and tries again by itself. If the API cannot count
the tokens at all, the trial ends.

That last case would waste a trial's money, and those of the trials before it. So before a paid run ModelLab has the
API count a request that is just like it: the real Claude Code makes it, with all its tools, settings and beta features,
after it has opened a document that a script told it to open. A plain "Hello" would be counted without trouble and prove
little.

The gateway also writes down whose doing it was when a call failed: the API's, the agent's or ModelLab's. If the agent
hangs up, the gateway ends the call too. Otherwise a silent API would keep the call open and its money reserved. When
the API had been silent for four minutes, the failure is the API's, whoever hung up. Claude Code gives up after five.

## The agent ends, then the work is judged

The checks are never in the agent's container, not even after it has ended. Only the files that the benchmark
lists as deliverables are carried over into a clean copy of the project, so a changed test, a `conftest.py` or
a `pytest.ini` has no effect on the judgement.

The checks start the project as a separate process under another user, and compare the PDF files it writes with
positions that are known in advance. They do not import the project, because code in the same process could
change the checks. The one exception is `project-tests`, which runs the project's own tests.

## State and verdict are separate

"Did the agent finish?" and "is the work right?" have different answers often enough that one field for both
would hide something. A trial that ran out of time is not a success, but its work is still checked, because
"right, but too slow" and "wrong" lead to different decisions.

Trials that say nothing about the agent, such as those that an API outage ended, are left out of the rates.
Counting them as failures would blame an arm for bad luck, and dropping them would hide that they happened. So
they are listed with the reason.

Some outages look like the agent's own failure. A call that broke off has to count at the most it can have cost,
or the limit would not hold. With the settings of the first experiment, four such calls can end a trial for
which $0.24 was measured and $3 was allowed. ModelLab keeps the limit, but asks what would have happened without
these calls: if there had been money for the next one, the agent did not run out of it. For time there is no
such clean test, because nobody can say what the agent would have done with the minutes it lost. The line is
drawn at a tenth of the trial's time. Without a line, one repeated call of two seconds would excuse every
timeout.

A trial in which the model declines the task gets a state of its own. It is no failure of the work, because there is
none, and no mistake in the experiment either. One such trial can be a false alarm of the API's safety checks, so the
run goes on. After a second one it stops, because the comparison would lose more trials than it can spare. If the model
declines a request, but does it when Claude Code asks again, the trial counts like any other.

A trial in which the model was never called, or in which model and effort are not confirmed, never counts either. The
first of these also stops the run, because the next trial would start in the same way.

## Checks have to prove themselves

A check that never fails looks the same as an agent that never makes a mistake. Every benchmark therefore comes
with known solutions, and each must fail exactly the checks that it should. They run in the same containers as
the real thing before the first paid call.

The expected positions are not taken from a solution either. The drawings are made from the positions, and the
tests render each drawing with PDFium, the engine in Chrome, to confirm that a viewer shows the targets there.

## Trials come in blocks

Each block has one trial per configuration, and the configurations take turns going first. A block only starts
if the authorized amount covers all of it. If the money runs out, both sides have the same number of trials.

Trials run one after the other. Running them at the same time would save time, but they would compete for the
computer and for rate limits, and the measured times would mean less.

The API caches prompts for a few minutes, so a trial can get a discount from the one before it. The report
gives the measured cost and also the cost as if each trial had started with an empty cache.

## Files travel as archives

Projects go into containers through `docker cp` as tar archives with fixed times and owners, not through shared
folders. That way a container sees none of the computer's files, line endings and file permissions on Windows
play no part, and every trial starts from identical bytes.

## Docker Engine 28 or newer

An `--internal` Docker network has no way to the internet, but a container on it can normally still reach
services on the computer itself. Version 28 added `gateway_mode_ipv4=isolated`, which closes that gap.
ModelLab also tries out the isolation from the inside before every trial, instead of relying on the setting.

## A rehearsal uses everything but the model

The rehearsal replaces the model API with a script that answers in the API's own format. Claude Code, the
containers, the gateway, the budget, the checks and the report are the real ones. Its scripted agents show
every kind of failure, because a report that is only ever seen with good results cannot be trusted with bad ones.
The script also does what real agents do and what is easy to forget, such as opening a drawing, and it lets one
call and one token count fail on the way.

A rehearsal has as many trials as the experiment, so it cannot show everything. The tests with Docker play two more
endings with the real Claude Code: a model that declines the task, and a connection that keeps breaking off.

## Careful statistics

The report gives success rates with Wilson's 95% interval, compares them with Fisher's exact test, and shows
medians with the full range. All three stay honest for a handful of trials. It never names a winner. With three
trials per configuration no difference in success can reach the usual 5% level, and the report says so instead
of leaving it to the reader.
