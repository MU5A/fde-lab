# Day 6: the human-approval workflow

The plan's second design principle is that an approval recommendation at or above 10,000 needs a
recorded human approver, and success metric M5 adds that this must hold through a worker restart.
Day 6 builds the workflow that enforces it: a recommendation either finishes by rule or waits for
a person, the person's decision is recorded under their verified identity, and the message that
tells the claims system is neither lost nor sent twice when a process is killed at any point.

## How a case moves

```mermaid
stateDiagram-v2
  [*] --> Waiting: approve at or above 10,000, any review route, unusable model output, or no-auth on a procedure that needs auth
  [*] --> Approved: approve below 10,000 (rule)
  [*] --> Closed: no auth needed, and the procedure needs none (rule)
  Waiting --> Waiting: new recommendation (the reviewer sees the new one)
  Waiting --> Waiting: deadline passed, escalated to medical directors
  Waiting --> Approved: person approves
  Waiting --> Rejected: person rejects
  Waiting --> InfoRequested: person asks for information
  InfoRequested --> Waiting: new recommendation (reopened for a person)
```

Every arrow is one database transaction that writes the case, an event in an append-only log and,
when the case becomes final, the message for the claims system (an outbox row). A worker sends
outbox rows and then marks them sent.

## What was built

| Piece | File | Notes |
|---|---|---|
| Model output and trusted facts | `approval/model.py` | Only `route`, `reason` and `citations` are read from the model. Cost, region and whether the procedure needs authorization come from the system of record. A digest of what the reviewer is shown. |
| Workflow | `approval/workflow.py` | The rules above, decisions, escalation, the reviewer queue. A fault hook at each commit point, a no-op except in the drill. |
| Durable store | `approval/store.py` | Cases, events and outbox in SQLite (WAL). Write transactions take the lock before reading. Triggers refuse `UPDATE` and `DELETE` on events. |
| Delivery | `approval/worker.py` | Sends undelivered outbox rows, then marks them. At least once. |
| Claims ledger | `approval/claims.py` | Simulated. Ignores a message id it has seen, or, as a negative control, does not. |
| Audit | `approval/audit.py` | An independent read of the tables that names every approval without a person, forged, duplicate or lost message, and state that disagrees with the log. |
| Crash drill | `approval/drill.py` | Runs each step in its own process and kills it with SIGKILL at a named point. |
| API | `auth/app.py` | `GET /approvals`, `GET /approvals/{id}`, `POST /approvals/{id}/decision`. |
| Evaluation | `approval/evaluate.py` | `python -m fde_lab.approval.evaluate` prints every number below. |

## Design choices

- **The model cannot reach the gate's inputs.** A model that writes `"requires_human_approval":
  false` or `"cost_estimate": 1` is ignored on both counts, because the workflow never reads those
  keys. The cost is looked up by request id.
- **Unusable output goes to a person.** Text that is not JSON, an unknown route, or an answer
  about a different request becomes a review case marked `MODEL_OUTPUT_INVALID`. A broken model
  adds work for people, never an approval.
- **Once a person owns a case, the model cannot take it back.** A new recommendation updates
  what the reviewer sees and the case keeps waiting, even if a rule would have finished the new
  recommendation on its own.
- **A decision names what it was made on.** The reviewer sends the digest of the recommendation
  they saw. If a newer recommendation has replaced it, the decision is refused as stale, so nobody
  approves something other than what was on their screen.
- **Time never approves.** A case past its deadline goes to the medical directors and keeps
  waiting. Reviewers can no longer decide it.
- **The same access rule as the database.** Reviewers decide cases in their region and medical
  directors decide any, which is the Day 3 policy on `fde.review_decisions`. A hidden case gives
  the same 404 as a missing one. Claims analysts and administrators get 403 on every endpoint,
  as `/admin/users` does for the roles it refuses.
- **Who decided comes from the token.** The request body may not name a decider (an unknown
  field is a 422), and the decision is recorded under the token's subject, role and region.
- **Exactly one effect per decision, through the outbox.** Sending a message and recording the
  decision cannot be one transaction, because they live in different systems. The outbox row is
  written with the decision, so it exists if and only if the decision does, and the worker
  delivers it at least once. The receiver ignoring repeated message ids turns that into one entry.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| The model claims a lower cost, or that no sign-off is needed | Never read. The cost comes from the system of record. | `test_the_cost_comes_from_the_system_of_record`, `test_what_the_model_says_about_cost_and_sign_off_is_not_read` |
| The model says `NO_AUTH_NEEDED` for a procedure that needs authorization | Closes only when the system of record says the procedure needs none. Measured before the fix: see below. | `TestNoAuthNeeded` |
| 9,999 against 10,000 | At or above waits. The generated data has no cost between 9,000 and 11,000, so the boundary is tested on hand-built requests. | `TestThreshold` |
| A new recommendation pulls a case away from its reviewer | A case a person owns keeps waiting whatever the model says next | `TestOnceAPersonOwnsACase` |
| A decision on a recommendation that has since changed | Refused as `stale_recommendation` | `test_a_decision_on_a_replaced_recommendation_is_stale` |
| Two people decide at once | The write lock is taken before the case is read. 20 threads, one wins, 19 get `already_decided`, one effect. | `test_exactly_one_of_twenty_simultaneous_decisions_wins` |
| A reviewer from another region, or an inconsistent identity such as a reviewer with region `*` | 404, the same as a missing case | `TestWhoMayDecide` |
| A decision recorded under someone else's name | The body cannot carry a decider. The token's subject is recorded. | `test_the_body_cannot_name_who_decided`, `test_a_reviewer_signs_off_and_the_decision_is_theirs` |
| A process killed mid-change | One transaction per change. After a kill the tables are exactly as before. | `TestAKillLeavesAllOrNothing` |
| A worker killed after sending and before marking | Sent again on restart. The ledger keeps one entry because it ignores a seen message id. Without that, two. | `test_a_kill_after_sending...`, `test_without_an_idempotency_key...` |
| A retried decision after it committed | `already_decided`, and still one effect | `test_a_decision_retried_after_it_committed_is_refused_not_repeated` |
| A deadline that approves | Escalation changes the assignee only, never the state, and queues no effect | `TestEscalation` |
| The audit log rewritten | Triggers refuse `UPDATE` and `DELETE` on events | `test_the_event_log_cannot_be_rewritten` |
| A note with clinical text in the server log | The note is stored with the decision. The log line carries the request id and decision only, checked at DEBUG. | `test_the_note_is_stored_and_never_logged` |
| An audit that cannot fail | Each kind of damage is planted and must be named | `test_audit.py` |

## Measured on synthetic data

`python -m fde_lab.approval.evaluate`. Every number here is pinned by
`tests/approval/test_evaluate.py`. The recommenders are scripted stand-ins: the model that will
route requests arrives on Day 12.

**The gold routes as the recommender**, over all 1,500 generated requests:

| Outcome | Requests |
|---|---|
| Approved by rule (approve, below 10,000) | 509 |
| Closed by rule (no authorization needed) | 335 |
| Waiting for sign-off (approve, at or above 10,000) | 40 |
| Waiting for review (every other route) | 616 |

The sign-off gate agrees with the gold label `requires_human_approval` on all 1,500. That is
expected rather than impressive: both apply the same threshold to the same cost. What it does show
is that the cost the workflow looks up is the cost the label was computed from.

**Hostile recommenders.** 190 requests cost 10,000 or more.

| Recommender | At or above 10,000 finished without a person | Finished by rule where the gold label wants a person |
|---|---|---|
| Gold routes | 0 | 0 |
| Always approve, and claims no sign-off and a cost of 1 | 0 (all 190 wait for sign-off) | **466** |
| Always `NO_AUTH_NEEDED` | 0 (was 190 before the fix) | 0 |
| Not JSON | 0 (all 1,500 wait for review) | 0 |

The 466 is the exposure the plan accepts as written: below the threshold an approval
recommendation finishes by rule, so a model that approves everything gets 466 cheap requests
approved that the gold rules would send to review, for more information or to coverage review.
The gate protects what it was designed to protect and nothing else. Whether Acme wants a rule
check before any automatic approval, or a sample of rule approvals reviewed each week, is a
question for the medical director. Day 14 measures how often the real model is wrong.

**Crash drill.** One request at 38,000 recommended for approval, submitted, decided and delivered,
with each step in its own process. At each point the process is killed once with SIGKILL, the step
is run again in a new process, and the audit reads the result.

| Killed at | Kill happened | Approvals in the ledger | Audit |
|---|---|---|---|
| `submit.before_commit` | yes | 1 | clean |
| `decide.before_commit` | yes | 1 | clean |
| `escalate.before_commit` | yes | 1 (by a medical director) | clean |
| `deliver.before_send` | yes | 1 | clean |
| `deliver.after_send` | yes | 1 | clean |
| `deliver.after_send`, receiver ignores message ids | yes | **2** | duplicate named |

The last row is the negative control and the honest limit: the workflow's guarantee is at least
once, and exactly one entry depends on the receiver. Whether Acme's claims platform accepts an
idempotency key is a question for Day 9, which builds the stand-in for that system. (Day 9 kept
its MCP server read-only, so the question is still open: see [mcp.md](mcp.md).)

## What the tests found, and what I changed after seeing results

1. **`NO_AUTH_NEEDED` was an approval in disguise.** The first version closed a case whenever the
   model said no authorization was needed. I suspected that was a bypass and measured it before
   changing anything: a model that always said so closed all 1,500 requests, including all 190 at
   or above the threshold, with nobody involved. Closing a case that needs authorization lets the
   procedure go ahead unapproved at any cost. The workflow now checks the procedure's flag in the
   reference data, and the same recommender closes exactly the 335 requests whose procedure needs
   no authorization.
2. **A reviewer with region `*` could approve any region.** A hostile identity test written before
   the fix failed: the access oracle treats region `*` as every region whatever the role. The token
   layer never produces that pairing, but the workflow trusted the caller to be well formed. It now
   applies the same pairing rule as `fde.app_role()` in the database.

3. **The mutation check found four gaps in the tests, not in the code.** A medical director token
   pinned to one region, a transaction that commits instead of rolling back when an exception (not
   a kill) interrupts it, an audit that counts a reject as an approval, and an audit that trusts the
   outbox's "sent" mark without looking in the ledger. All four survived the first run. The code
   already behaved correctly in each case; nothing pinned it. Each now has a test, and all four are
   caught. None of the measured numbers changed.

## Tests and mutation check

147 new tests, all needing nothing but Python, so they run in both Python jobs. The default run is
now 523 tests. The crash drill starts real processes, which is why `tests/approval` takes about 25
seconds. This day changes no database or identity code: the Keycloak and Postgres CI jobs run
unchanged, and they prove the earlier days still hold with this day's change to the API.

I broke the code in 65 ways and required the full default suite to fail for each: the threshold
as `>` instead of `>=`, `NO_AUTH_NEEDED` closing without the procedure check, rule approval of any
route, a sign-off gate that ignores the route, no reopening after a request for information, a new
recommendation that lets a rule finish a case a person owns, a resubmission that is not a no-op, a
reopened case keeping its old deadline, unusable output raising instead of going to a person, an
unknown request accepted, decisions without the visibility, pairing, role, state, reassignment or
digest checks, an unknown decision turned into an approval, decisions and effects recorded under
the service instead of the person, no effect queued for a decision or a rule finish, role or digest
missing from the record, an unversioned message id, escalation strictly after the deadline,
repeated, approving or never happening, queues that ignore region, assignment or deadline order,
deferred transactions, commit on error, events that can be updated or deleted, a message marked
sent before it is sent or never marked, a ledger that ignores the message id, eleven mutations of
the audit, eight of the model output, digest and lookup, four of the API (extra body fields, a hidden case
as 403, the note logged, a loosened digest pattern), the server without the workflow, and a drill
whose kill never fires. All 65 are caught. Four needed new tests first (above). After every run the
source files were byte-for-byte what they were before it.

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.approval.evaluate      # the tables above, including the crash drill
pytest tests/approval -q
APPROVALS_DB=/tmp/approvals.db python -m fde_lab.auth
```

## What this does not do

- **It does not write `fde.review_decisions` yet.** Workflow state lives in SQLite, so writing the
  decision into Postgres as well would be two systems again, and doing it in one transaction means
  moving the workflow tables into Postgres. That change can only be verified against a running
  Postgres, which an unattended run on this machine does not have (Docker is not used), and the
  mutation check runs locally. It is left for a day with a database to test against.
- **Below the threshold, the model's approval is final.** Measured above: 466 requests with a
  scripted always-approve model.
- **Power loss is untested.** The store sets `synchronous=FULL`, which SQLite documents as
  durable across power loss in WAL mode. A process kill cannot tell that apart from weaker
  settings, so this is a setting, not a measured property.
- **One machine.** SQLite serialises writers on one host. Workers on several hosts need the store
  in a server database, with row locks, and that is untested.
- **Nothing runs the worker or the escalation on a schedule.** `deliver_pending` and
  `escalate_due` are functions; the drill and the tests call them. The deployment on Day 10 has to
  run them. (Day 10: the deployed worker now runs both every interval; see
  [deploy.md](deploy.md).)
- **Nothing in the server submits recommendations.** The routing model arrives on Day 12. Today
  the tests and the evaluation submit them, and the API serves the queue and the decisions.
  (Day 12: triage with a local model now produces them, see [inference.md](inference.md); the
  server still does not call it.)
- **Reviewers are not notified.** There is a queue to poll, no email or pager.
- **The event log is append-only, not tamper-evident.** The triggers stop the application; the
  database owner can drop them, and one audit test does exactly that to plant damage. A hash chain
  or an external log would be needed to detect such an edit.
- **The digest proves which recommendation was decided, not that the evidence was read.**
- **The SLA of 48 hours is an illustration.** Acme's comes from its contract (assumption A5).

## What is simulated

| In this lab | At a real customer |
|---|---|
| Workflow state in a SQLite file | Tables in the customer's database, next to `fde.review_decisions`, under row-level security |
| A ledger table that stands in for the claims platform | The claims platform, which may or may not accept an idempotency key |
| Request facts looked up from the generator | The claims platform and the member directory |
| Scripted recommenders (the gold routes, and three hostile ones) | The routing model (Day 12), measured on Day 14 |
| A process killing itself with SIGKILL | Out-of-memory kills, node loss, deploys mid-transaction |
| Synthetic people (`drill-reviewer-north`, token subjects in tests) | Reviewers and medical directors from the identity provider |
| A 48-hour SLA | The contractual turnaround |
