# Day 13: observability and customer health

Until today a region of Acme could stop working and nobody would be told. This day answers two
questions per tenant (the three regions of the fictional Acme Health Plan): is the service working
for them, and what does it cost and save. It keeps what was counted apart from what was assumed.

```bash
python -m fde_lab.observe health --config deploy/local.toml
python -m fde_lab.observe usage --config deploy/local.toml --minutes-per-review 10 30 --host-cost-per-hour 1.00
python -m fde_lab.observe.evaluate --replay tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl
```

**What is simulated.** The requests are synthetic and the model's answers are the ones recorded on
Day 12. Arrival times, call durations, reviewers' decisions and every fault are simulated. The
minutes per review and the host's hourly cost are inputs I made up to show the arithmetic. No local
model was called today.

## How it fits together

```mermaid
flowchart LR
  API[API] -- route, status, time --> T[(Telemetry)]
  TR[Triage] -- code, time, tokens --> T
  WF[(Workflow records)] --> H[Health per tenant]
  T --> H
  L[(Claims ledger)] --> H
  B[Worker heartbeat] --> H
  H --> E["/ops/health and the command"]
  T --> U[Usage, cost, time saved]
  WF --> U
```

| Piece | File | Notes |
|---|---|---|
| Telemetry store | `observe/telemetry.py` | SQLite. Times, counts, a request id for model calls, and values from closed lists. |
| Request timing | `observe/middleware.py` | Written after the response is sent, in a worker thread. |
| Health | `observe/health.py` | Ten signals per tenant and four shared ones, each `ok`, `warn`, `critical` or `not_enough_data`. |
| Usage and value | `observe/value.py` | Counts, tokens, cost shared to the cent, hours saved as a range. |
| Command | `observe/__main__.py` | Reads the state directory, needs no token, exits 0, 1, 2 or 3 for cron. |
| Endpoint | `GET /ops/health` | Administrators and medical directors see every region, a reviewer their own, an analyst 403. |

The Day 10 deployment now records request telemetry, serves `/ops/health`, and its worker deletes
telemetry older than 90 days.

Since Day 15 the command also has an `api` signal, from asking the release that should serve, and an
unreadable record file is named. See [handoff.md](handoff.md).

## Design choices

- **The workflow's records are the authority, telemetry is a witness.** Health compares the two, so
  telemetry that stops arriving is itself a finding.
- **A tenant is as healthy as its worst signal, and tenants are never averaged.** One region failing
  a third of its calls is an 11 percent failure rate for the customer.
- **"We cannot tell" is a status.** Signals not judged are listed by name, and a tenant with no
  cases keeps the whole report from saying `ok`.
- **An override is a decision against a recommended outcome.** Rejecting an approval
  recommendation is one. "A clinician should look" recommends no outcome, so nothing decided there
  counts.
- **Stuck work is found however old it is.** Overdue cases and undelivered decisions ignore the
  reporting window.
- **Time saved is claimed for one thing**: a request approved by rule because the model read its
  note. Not for requests the system of record decides alone, and not for requests a person decided.
- **No default for money or minutes.** Without them the report says `not_computed`; with them it
  repeats them beside the result.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| One broken region disappears in the customer's average | Worst signal per tenant, no averaging | `test_each_planted_fault`, `test_one_broken_region_does_not_colour_another` |
| No data looks like no errors | Silence is critical when the window before was busy, `not_enough_data` otherwise | `TestTraffic` |
| Telemetry stops and the dashboard stays green | Cases with no telemetry are counted against the workflow's records | `TestTelemetryAgainstTheWorkflow` |
| Timeouts left out of latency make an outage look fast | Failed calls count towards the 95th percentile | `test_timeouts_count_towards_latency` |
| Requests that never reached the model make it look fast | Only real calls count | `test_requests_the_model_was_not_asked_about_do_not_make_it_look_fast` |
| An outage hides a drop in answer quality | Refused answers are a share of the calls that answered | `test_an_outage_does_not_hide_refused_answers` |
| A request id or a scanner's path becomes a metric | The route template is stored, never the path | `test_the_route_is_kept_and_the_path_is_not` |
| Clinical text or a name reaches telemetry | Closed lists; anything else is `other` or `unknown` | `test_the_note_the_answer_and_the_raw_reply_are_not_stored` |
| Broken telemetry breaks the service | A failed write never raises; the loss is counted and written later | `TestAWriteThatFails`, `test_telemetry_that_cannot_be_written_changes_no_answer` |
| A missing token count is summed as zero | Stored as NULL, reported as calls not measured | `TestTokens` |
| An override is judged on the latest route, not the one shown | The route comes from the event before the decision | `test_the_route_is_the_one_the_person_was_shown` |
| A reviewer learns that another region is in trouble | The overall status is worked out again from what they may see | `test_a_reviewer_sees_their_region_and_no_hint_of_another` |
| A retried request is credited twice | Cost counts calls, savings count requests | `test_a_retry_costs_twice_and_saves_once` |
| The command reports on an empty folder as healthy | Missing records exit 3 and nothing is created | `test_no_records_is_not_healthy_and_creates_nothing` |

## Measured on synthetic data

Every table is pinned by `tests/observe/test_evaluate.py`.

### Ten scenarios

The 1,200 requests of the Day 12 test split, spread over four simulated weeks and run through the
real Day 6 workflow. Each fault is planted in one region (coast) in the last two weeks. The naive
dashboard was written for comparison: the same limits, averaged over the customer, latency of
successful calls only, and nothing for what did not happen.

| Scenario | Naive dashboard | Coast | Why |
|---|---|---|---|
| Healthy | ok | ok | |
| A third of calls unreachable | warn | critical | model failures |
| One call in ten times out | **ok** | critical | latency, and a warning on failures |
| Answers get worse | warn | critical | refused answers |
| No requests arrive | **ok** | critical | traffic |
| Telemetry is lost | **ok** | critical | cases not measured |
| Reviewers overrule four in five | **ok** | critical | overrides |
| Reviewers stop for the last 5 days | **ok** | warn | overdue with the directors |
| The worker stops for the last day | **ok** | critical, as are all regions | undelivered decisions, worker heartbeat |
| One large approval with no person | **ok** | critical | Day 6 audit |

The naive dashboard says `ok` for 7 of the 9 faults and names the region for none. This module
names coast in all nine, raises nothing on the healthy run, and leaves the other two regions `ok` in
the eight faults that are coast's alone. I chose the faults and wrote the signals, so this shows
that each signal works. It is not a detection rate for faults I did not think of.

### The override alarm, and why it mostly cannot answer yet

The Day 1 plan says no-go "if reviewers override more than a third of recommendations after the
first fortnight". The chance that an alarm fires, exact from the binomial distribution:

| Decisions | Rate above a third, reviewers really override 20% | This module's `critical`, really 20% | This module's `critical`, really 60% |
|---|---|---|---|
| 5 | 26.3% | never judged | never judged |
| 10 | 12.1% | 0.1% | 38.2% |
| 26 | 5.9% | 0.0% | 80.1% |
| 100 | 0.1% | 0.0% | 100.0% |

The simple rule condemns a good region one time in four on five decisions. This module's `critical`
needs the lower end of the 95 percent Wilson interval above a third, and the price is the last
column: at ten decisions it misses most regions where reviewers really override 60 percent. Between
the two it says `warn`. From ten decisions up, `warn` or `critical` together fire exactly as often as the
simple rule.

In the healthy run each region had 9, 15 and 8 decisions that could be judged in 14 days, so two of
three regions get `not_enough_data`. This volume is 600 requests a fortnight; assumption A2 is
about 3,000. **The plan's go or no-go rule needs a minimum number of decisions per region, and as
written it has none.** That is a question for Acme, so I have not changed the plan.

### Time saved and cost

Over the four simulated weeks:

| | Requests |
|---|---|
| Total, which a naive report credits to the assistant | 1,200 |
| Approved by rule because the model read the note, the only ones credited | 276 |
| Finished by rule without the model, which a rule engine would also do | 274 |
| For a person | 650 |

At an assumed 10 to 30 minutes per review, 276 requests are 46 to 138 hours. Crediting all 1,200
would claim 200 to 600, 4.3 times as much, on the same assumption.

With each call at Day 12's measured median of 0.466 s, the 763 calls are 355.6 seconds of work in
four weeks. At an assumed 1.00 an hour the host costs 672.00 and the busy time 0.0988. At A2's
volume the same mix would keep the model busy 32.1 minutes a month (an extrapolation). So a price
per token or per busy second would hide almost the whole cost. The report shares out the host's full
cost by requests: 0.56 each here, a figure set by volume and the made-up rate, not by the model.

**Tokens are not measured here.** The Day 12 recording kept the replies and not the counts, so the
report says 763 calls not measured, and never 0 tokens. The client now keeps both counts the model
server reports, tested with scripted replies.

### What telemetry costs

One write takes a median of 2.6 ms and a 95th percentile of 3.2 ms (1,000 writes, Apple M3, run once
beside other work). It happens after the response is sent. Most of it is SQLite opening and folding
back its log each time: with another connection held open, the median is 0.27 ms. At this volume I
left it alone.

## What I changed after seeing results

1. **My planted bypass was not one.** The first run reported `ok` for "one large approval with no
   person". The health report was right: my evaluation had picked a case a simulated reviewer had
   already approved. The fault is now planted before anyone decides.
2. **"No data" was `ok` at the top.** In the first version a report where no tenant could be judged
   had an overall status of `ok`, because the platform signals were fine. Writing the test for the
   command's exit code showed it. One tenant that cannot be judged now keeps the whole from `ok`.
3. **The limit for refused answers was set after looking.** 25 to 31 percent of answers per region
   are refused in normal running, so I set the warning at 40. It describes this model on these
   notes.
4. **The evaluation took four minutes, and now takes half a minute.** The cause was the same log
   folding as above. The outcomes did not change.

## Tests and mutation check

107 new tests that need nothing but Python, so they run in both Python jobs: 104 in `tests/observe`
and 3 in `tests/deploy`, which start a real deployment. The default run is now 1,751 tests. This
day changes no database or identity code. The Keycloak, Postgres, deploy and air-gapped CI jobs
prove the earlier days still hold with the API's new middleware and endpoint.

I broke the code in 89 ways, on copies of the tree, and required `tests/observe` or
`tests/deploy/test_observe.py` to fail for each: the closed lists, NULL for a missing count, the
failed write and its count, the prune; the route template, the status and the tenant in the
middleware; every limit, minimum and grace period in health, the percentile, the interval, what
counts as an override, a call or a failure, the coverage check, the audit's regions, the worker, the
overall status and who may see it; the credit, the window, the shares and the assumptions in value;
the command's exit codes and refusals; the endpoint's role check, errors and view; the deployment's
settings, scrubbing and prune; and the token counts through the client and triage.

The first run caught 86. The three survivors were missing tests: nothing checked that a locked file
gives up quickly, that a recommendation replaced before the decision is not the one judged, or that
a state folder with only one of its two record files is refused. Each now has a test, and a second
run of those three caught all of them. The copies were compared with the original afterwards and
every source file matched.

## What it does not do

- **Nobody is told.** The command has an exit code for cron, and there is no pager, email or
  dashboard.
- **Triage is still not deployed** (a Day 12 limit), so in the deployment only request timings are
  recorded. The model signals are exercised by the evaluation and the tests.
- **The limits are choices**, apart from the third for overrides and zero approvals without a
  person, which are the plan's. Each region would need its own history to do better.
- **A slow decline is missed.** Each window is compared with fixed limits, and only traffic with the
  window before.
- **Repeated looks raise false alarms.** The table above is for one look at one region. A job that
  runs every hour looks many times.
- **Time saved is not measured.** It is a count multiplied by a guess. A real figure needs the
  baseline in metric M7, and says nothing yet about requests a person decided with better evidence.
- **Small numbers can say something about people.** A region's override rate over ten decisions may
  describe one reviewer. Who may see it is Acme's decision.
- **Request ids are kept with model calls** for 90 days, to match them with the workflow. They are
  not member identifiers, but they can be joined to them inside the claims platform.
- **One host.** Telemetry is a file beside the service, and is lost with the disk.

## What is simulated

| In this lab | At a real customer |
|---|---|
| SQLite telemetry and a report built on request | Their metrics and log platform, with retention rules of their own |
| Arrival times, reviewers, faults and call durations | Live traffic |
| The minutes per review and the hourly host cost | A measured baseline, and Finance's figure |
| The naive dashboard | Whatever they have today; it is written here to show the traps |
