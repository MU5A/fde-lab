# Day 15: handoff

The vendor leaves and Acme's IT team (fictional) runs the assistant. They get three things: a
[runbook](../src/fde_lab/handoff/runbook.md), a read-only operations page, and a chaos test that
breaks a real deployment and repairs it with the runbook's own commands.

```bash
python -m fde_lab.handoff runbook                 # every entry
python -m fde_lab.handoff runbook worker_failed   # the entry for a signal or an error code
python -m fde_lab.handoff.chaos                   # eight faults, under a minute
```

The page is at `/admin` on the deployed API, for administrators.

**What is simulated.** The faults are planted. The person deciding cases is a script, on synthetic
requests. The identity provider and the claims ledger are the Day 10 and Day 6 stand-ins. The
processes, signals, files and repairs are real, on one machine. Health calls a worker dead after 30
silent seconds. The drill does not wait: it makes a heartbeat that has stopped changing 31 seconds older.

## The runbook is run, not only written

A runbook goes wrong quietly: a flag changes, a code is added, and nobody finds out until the night it
is needed. So there is one copy, it ships inside the package (an air-gapped host has it), and
tests hold it to the code:

- every error code the deploy can print and every health signal has exactly one entry, and no
  entry names a code that does not exist. The codes are read from the source;
- every command in it is run by a test, taken from the Markdown as it stands;
- entries marked **Drilled** were used to repair a deployment broken on purpose.

## The chaos test

Each fault gets its own deployment with 36 synthetic cases that need a person's signature. A medical
director decides some before the fault, some during it and the rest after. Then four things
are checked: the release serves and passes the Day 10 smoke test, health raises nothing new, the Day 6
audit is clean, and every decision the API said it saved reached the claims ledger once.

### What notices each fault

| Fault | `/healthz` answers | `status` shows | `health` shows |
|---|---|---|---|
| API killed while three people decide | no | `api` null | `api` |
| API frozen | no | **nothing** | `api` |
| Worker killed | **yes** | `worker` null | `worker` |
| Worker frozen | **yes** | **nothing** | `worker` |
| Claims system refuses writes | **yes** | `worker` null | records unreadable, claims-ledger |
| Identity provider down | **yes** | **nothing** | **nothing** |
| Telemetry file damaged | **yes** | **nothing** | records unreadable, telemetry |
| Approvals file damaged | **yes** | `worker` null | records unreadable, approvals |

A monitor on `/healthz` misses six of the eight. `health` misses one, the identity provider, and that
is still open. I chose the faults, so these are not detection rates.

### What the runbook's repair did

| Fault | Repair | Seconds | Decisions lost or sent twice |
|---|---|---|---|
| API killed | `deployed` | 1.5 | 0 |
| API frozen | `deployed` | 16.4 | 0 |
| Worker killed | `worker_restarted` | 0.5 | 0 |
| Worker frozen | `worker_restarted` | 10.5 | 0 |
| Claims system refuses writes | access restored by hand, then `worker_restarted` | 0.4 | 0 |
| Identity provider down | brought back by hand, then `unchanged` | 0.1 | 0 |
| Telemetry file damaged | file moved aside | under 0.1 | 0 |
| Approvals file damaged | **none.** Stopped, files kept | | not known, see below |

Times are from one run on the build machine (Apple M3), from starting the entry's commands to their end.
They leave out the time a person takes to notice and read. The two frozen processes take ten seconds
longer because each is given ten seconds to stop before it is killed.

After the telemetry repair, health is readable and not green: `telemetry_dropped` and
`unmeasured_cases` stay until the older cases leave the 14-day window. Those cases cannot be measured
any more, and the runbook says so.

## What the chaos test found in my own deployment

I ran it first on the Day 10 code as it was. The documented repair, running `up` again, went wrong in
three of the eight faults and was slow in a fourth.

| Fault | Before | Now |
|---|---|---|
| Worker frozen | `up` said `unchanged` and left it frozen. 32 of 36 decisions never reached the ledger. | Worker replaced, all 36 delivered |
| Claims system refuses writes, `up` run before that is fixed | **The API, which was serving, was taken down**: `rollback_failed`, nothing serves | `worker_failed`, the API is not touched |
| Identity provider down | Reported that nothing serves (exit code 2) while r1 was answering | Exit code 1, `serving: r1` |
| API frozen | 51.7 seconds to repair, and neither `status` nor `health` showed anything | 16.4 seconds, and `health` shows `api` |

- **The first was a false sentence.** The deploy's own description said the unchanged path checks that
  the worker "is beating". It checked that the process exists.
- **The second is the one that matters.** A person following the instructions would have turned late
  deliveries into an outage. `up` now restarts only the worker when the API is fine. The same
  hazard existed for an upgrade, where the old release could not come back without its worker. It now
  comes back without one (`rolled_back_without_worker`).
- **Health had no signal for the API itself**, because Day 13 served it from the API. The command now
  asks.
- **"Records unreadable" did not say which file.** The three need different repairs, and moving the
  approvals file aside would lose decisions. It now names the file.
- **A deploy history cut short by a crash** would have made every later read of it fail. I saw that
  while writing the page, not in the drill. The torn line is now skipped.

## The operations page

`GET /admin` is a form. `POST /admin` with an administrator's token shows what to do, the release, the
fourteen kinds of signal and the last ten deploys.

- **It cannot change anything.** The API has no right to restart itself, and when the API is down so is
  the page. Repairs are commands on the host.
- **No JavaScript and no cookie.** The content policy forbids every script, and with no cookie a forged
  form from another site carries no authority. The token travels in the body, never in a URL, and is
  never in the page that comes back.
- **Half a page is better than none.** If the health records or the state directory cannot be read, it
  says so, calls the whole critical and shows the other half.
- **Only administrators.** Reviewers and medical directors keep `/ops/health`.

I opened it in a browser against a deployment with a killed worker, on a wide and a narrow window. The
style loaded under the policy and nothing ran off the side. "What to do" was below more than thirty
rows of signals, so I moved it to the top.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| The runbook and the code drift apart | Codes read from the source, commands run from the Markdown | `TestCoverage`, `test_commands.py`, `test_chaos.py` |
| A repair makes things worse | The entry is run before the cause is fixed, too | `test_repairing_before_the_cause_is_fixed_does_no_harm` |
| A process that exists is taken for one that works | Heartbeat age and pid for the worker, one question for the API | `test_a_frozen_worker_is_replaced_and_the_api_is_left_alone`, `test_a_heartbeat_counts_only_if_recent_and_from_the_recorded_worker` |
| An answer is lost when the API dies, and the person thinks the decision was too | Everything unanswered is tried again, and "already decided" is counted as saved | `test_the_runbook_repairs_it_and_loses_no_decision` |
| Text in a record becomes markup on an administrator's screen | Everything is escaped, and scripts are forbidden | `test_text_from_records_is_never_markup` |
| The token ends up in a log, a cookie or the page | Body only, never sent back | `test_the_token_is_not_in_the_answer_or_a_cookie`, `test_a_token_in_the_url_or_a_header_is_not_enough` |
| A page that cannot read its data looks healthy | Unreadable is critical | `test_unreadable_health_is_critical_and_the_rest_is_still_shown` |
| An old refusal, since put right, still asks for action | Only the latest deploy does | `test_only_the_latest_deploy_asks_for_action` |

## Tests and mutation check

92 new tests that need nothing but Python, so they run in both Python jobs: 76 in `tests/handoff`, and
16 in `tests/deploy` and `tests/observe` for what changed there. The default run is now 1,908 tests. One Day
10 test changed with the behaviour: a killed worker used to cost a full redeploy, and now the API's pid
must stay the same. The deploy, Keycloak, Postgres and air-gapped jobs prove that the earlier days
still hold, the first with real Keycloak and Postgres under the changed deploy.

I broke the code and the runbook in 74 ways, on copies of the tree, and required the tests to fail for each:
the page's role check, body limits, escaping, policy, headers and what it says when it cannot read; the
runbook's parser, codes, groups, pointers and commands, three of them caught only by the drill; the
history file; the named file and the API signal in health; and in the deploy, the heartbeat's age and pid,
the first question to the API, the worker-only repair, what a refusal says still serves, and the rollback
that keeps the API.

The first run caught 62 of 73. The 11 survivors were missing tests: among them, a form sent as plain
text was accepted, a warning did not have to bring its entry, and an answer from another release counted
as ours. Each now has a test, and a second run of those 11, with one more for the order of the page,
caught all 12. The chaos test itself was not mutated.

## What is not handed over

In the order I would raise it with Acme:

1. **Nothing backs up the approvals file.** It is the only record of who approved what. If it is
   damaged there is no repair: a decision delivered to the claims system can be read back from there, and
   anything not yet delivered, every open case and the event log are gone. This should block go-live.
2. **Nobody is told, and nothing restarts by itself.** `health` has an exit code and `up` is safe to
   repeat, so both suit a scheduler. I have not run either from one.
3. **No signal for the identity provider.** The first sign is a call from a user.
4. **The Day 1 metric M6 is not met.** It asks Acme's IT to install, add a user, change the prompt and
   pull logs from the runbook alone, while someone watches. No person has followed this runbook. A script
   ran its commands, which shows that they work and not that they are clear. Changing the prompt cannot
   be done from it at all: the prompt is code.
5. **A person pastes a token into the page.** A real one would sign in through the identity provider
   (authorization code with PKCE), which needs a session and its protections.
6. **Faults not drilled**: a full disk, a clock that jumps, a slow network, a host that restarts, a
   worker frozen while it holds a file's write lock, two faults at once, and Postgres going away. CI runs
   the chaos test without a database.
7. **No case study.** The architecture page listed one with this day. There is no customer, so there
   is nothing true to put in it.

## What is simulated

| In this lab | At a real customer |
|---|---|
| Planted faults, one at a time | Faults that come together, half-finished |
| A script that decides cases | Reviewers, who give up and phone someone |
| The claims ledger is a file whose permissions are removed | A platform that times out, or accepts and then fails |
| A heartbeat made older | Thirty seconds of silence |
