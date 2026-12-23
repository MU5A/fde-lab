# fde-lab

[![CI](https://github.com/MU5A/fde-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/MU5A/fde-lab/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

A fifteen-day forward-deployed-engineering lab. The project is one system, an AI
pre-authorization assistant, deployed into a simulated enterprise customer, built a module a day.
Each module ships with tests and a measured result, and says plainly what is simulated.

The customer is **Acme Health Plan**, a fictional health insurer. All data is synthetic and
reproducible from a seed. Nothing here comes from a real customer, pilot or patient.

## Why one system and not fifteen repos

Enterprise AI work rarely fails inside the model. It fails at the boundary: identity, data
isolation, messy documents, permission-aware retrieval, PII, human approval, and proof on the
customer's own data. Building those as one connected system shows how the pieces constrain each
other, which separate demos cannot.

## What this is not

- Not a product, and not medical software.
- Not evidence of results at a real customer. Accuracy numbers here are measured on synthetic
  data and are described that way.
- Not a claim to have connected to SAP, Okta, a mainframe or a GPU cluster. Those are simulated
  stand-ins, and each day's notes say which.

## Status

| Day | Date | Module | Status |
|---|---|---|---|
| 1 | Oct 16 | Discovery and scoping, synthetic customer, gold rules | **Done** |
| 2 | Oct 17 | OIDC auth bridge | **Done** |
| 3 | Oct 18 | Tenant isolation with row-level security | **Done** |
| 4 | Oct 19 | Permission-filtered retrieval | **Done** |
| 5 | Oct 20 | PII guardrail proxy | **Done** |
| 6 | Oct 21 | Human-approval workflow | **Done** |
| 7 | Oct 22 | Document extraction from noisy scans | **Done** |
| 8 | Oct 23 | ETL into a hybrid store | **Done** |
| 9 | Oct 24 | MCP server over a simulated legacy system | **Done** |
| 10 | Oct 25 | One-command deployment | **Done** |
| 11 | Oct 26 | Air-gapped install | **Done** |
| 12 | Oct 27 | Local quantized inference | **Done** |
| 13 | Oct 28 | Observability and customer health | **Done** |
| 14 | Oct 29 | Evaluation on customer-like data | **Done** |
| 15 | Oct 30 | Handoff: runbook, admin UI, chaos test | **Done** |

## Day 1: what exists

- [`docs/discovery.md`](docs/discovery.md): turns a vague executive request into a scoped
  four-week plan with measurable success metrics, stakeholders, risks, and the questions to ask
  on the first call.
- [`docs/architecture.md`](docs/architecture.md): the target design, with trust boundaries.
- [`docs/synthetic-data.md`](docs/synthetic-data.md): the dataset, the routing rules, and why the
  data cannot be real.
- A deterministic generator for members, providers, 1,500 pre-authorization requests with
  free-text notes, ground-truth routes, 126 access-controlled documents, and 15 users.
- The routing rules that define the gold labels, and an access-control oracle that later days
  test against.
- 37 tests. CI runs them on Python 3.11 and 3.12.

### What the tests prove

| Property | Test |
|---|---|
| The dataset never changes unless the golden digest is updated on purpose | `test_golden_digest` |
| Output does not depend on Python's hash seed | `test_independent_of_python_hash_seed` |
| More requests never change members, providers or users | `test_streams_are_independent` |
| Emails, SSNs and phone numbers are all in reserved or never-issued ranges | `test_synthetic_guard.py` |
| Routing rules hold at their boundaries (41 versus 42 therapy days, the approval threshold, the annual limit) | `test_gold_rules.py` |
| Every generated label equals the rules applied to its inputs | `test_routes_match_the_rules_for_every_generated_request` |
| Each routing reason has at least 20 cases, so it can be evaluated | `test_every_reason_has_enough_cases_to_evaluate` |
| The therapy duration written in a note equals the value it is graded against | `test_notes_state_the_therapy_duration_that_the_truth_records` |
| Only medical directors read exception memos. Reviewers read only their own region. | `test_acl.py` |

### Default dataset

| Route | Requests | Share |
|---|---|---|
| APPROVE_RECOMMENDED | 549 | 36.6% |
| NO_AUTH_NEEDED | 335 | 22.3% |
| CLINICAL_REVIEW | 288 | 19.2% |
| COVERAGE_REVIEW | 217 | 14.5% |
| NEEDS_INFO | 111 | 7.4% |

No route is a denial. The system routes, and clinicians decide.

## Day 2: what exists

- [`docs/auth.md`](docs/auth.md): the auth bridge, the attacks it stops and the test for each,
  what is simulated, and what it does not do.
- A FastAPI service that verifies RS256 tokens against the identity provider's published keys,
  checks issuer, audience and lifetime, and resolves exactly one role and region from the groups
  claim. No role or ambiguous role is a 403, never a guess.
- A Keycloak realm generated from the synthetic users and committed under `infra/keycloak/`, with
  a test that fails if it drifts from the generator.
- 171 tests that need nothing but Python (as of Day 2), plus 37 that run against real Keycloak
  tokens in a separate CI job. An unreachable Keycloak fails that job instead of skipping.
- A key-rotation bug the tests found and fixed. See "A bug the tests found" in the auth doc.

### What the tests prove

| Property | Test |
|---|---|
| `alg: none`, HS256-with-public-key and other forged-algorithm tokens are refused | `test_tokens.py` |
| Wrong issuer, wrong audience, expired, not-yet-valid and missing claims are 401 | `test_tokens.py` |
| A token for another application in the same realm is refused, using real Keycloak | `test_token_for_a_different_client_is_rejected` |
| A user in zero or two role groups is refused, and near-miss group names grant nothing | `test_tokens.py`, `test_keycloak_integration.py` |
| All 15 users against all 126 documents over HTTP equal the access oracle | `test_fetch_by_id_agrees_for_every_document` |
| Hand-written expectations, so a bug in the oracle cannot hide | `TestHandWrittenInvariants` |
| A rotated signing key works at once, and random key ids cannot hammer the provider | `test_jwks.py` |

## Day 3: what exists

- [`docs/tenant-isolation.md`](docs/tenant-isolation.md): the policies, nine traps and how each is
  handled, what the API change means, and what row-level security does not protect against.
- Postgres row-level security on every table, enforced for a dedicated application role that owns
  nothing and cannot bypass the policies. The API's queries carry no access filter at all.
- A startup guard that refuses to run as a superuser, an owner or a `BYPASSRLS` role, and refuses
  a schema with an unprotected table. These are the silent ways RLS stops working.
- Identifying columns (`ssn`, `phone`, `email`) that the application role cannot read, and an
  append-only decisions table for human decisions (see Day 6's limits).
- 262 tests (as of Day 3) in their own CI job against a real Postgres. A hidden resource now returns the same
  404 as a missing one, which closes a limit recorded on Day 2.
- A mutation run: 17 deliberate breakages of the policies, grants and session code, every one
  caught by the suite.

### What the tests prove

| Property | Test |
|---|---|
| The SQL policies equal the Python access oracle for all 15 users on documents, requests and members | `TestMatrix` |
| A query with no filter, an always-true filter, a cross join or a subquery cannot see hidden rows | `TestTheWorstQuery` |
| An unset, unknown or inconsistent identity sees nothing, including injection strings | `TestFailClosed` |
| A principal does not survive into the next user of a pooled connection | `TestPooledConnections` |
| The pool will not start as a superuser, an owner or a role that bypasses RLS | `TestStartupGuard` |
| Writing into another region, or under someone else's name, is refused | `test_decisions.py` |
| A failed write does not reveal whether a hidden request exists | `TestWhatAFailedWriteReveals` |
| A default view leaks across regions and a `security_invoker` view does not | `TestGotchas` |
| Any future table without row security fails the build | `TestCatalogGuards` |
| The Postgres store and the in-memory store return identical responses | `test_api_pg.py` |

## Day 4: what exists

- [`docs/retrieval.md`](docs/retrieval.md): how a question reaches the model, why the filter lives
  in the query, the traps, measured retrieval quality, and what it does not do.
- Full-text retrieval over document chunks where the access filter is supplied by the database.
  A chunk is visible exactly when its parent document is, so revoking a document hides its chunks
  at once. `POST /search` and `POST /ask`, with the question in the body and never the URL.
- A second, independent check of every passage before it reaches a prompt. A violation fails
  the request closed and the model is never called.
- 2,844 attack questions across all 15 users, each checked against every hidden document's
  canary and text in the prompt, with positive controls showing the attacks work on an unprotected
  index and the checker catches the result.
- Filtering after ranking, measured against filtering in the query: 27 percent fewer results.
- Quality on synthetic questions with ties counted against retrieval: strong when wording matches
  the documents, weak for a bare code that several notes also cite, and weak for paraphrases.
  The doc reports what the evaluation found, including a metric I made stricter after it flattered.
- 256 tests that need nothing but Python and 390 against Postgres. 15 deliberate breakages of the
  retrieval and evaluation code, every one caught.

### What the tests prove

| Property | Test |
|---|---|
| Nothing a caller may not read reaches the prompt, however it is asked for | `TestNoLeak` |
| In-query filtering returns exactly the top k of what the user may read | `TestCorrectness` |
| A chunk's visibility follows its document's, including after revocation and grant | `TestChunkAccess` |
| A broken retriever cannot reach the model | `TestAssistantFailsClosed`, `TestFailsClosedOverHttp` |
| Hostile query text changes nothing | `TestHostileInput` |
| Scores do not depend on documents the caller cannot see | `test_scores_do_not_depend_on_documents_the_caller_cannot_see` |
| The evaluation's own ranking and tie rules | `test_evaluate.py` |

## Day 5: what exists

- [`docs/pii-guard.md`](docs/pii-guard.md): the proxy, the traps, what was measured on synthetic
  data, what I changed after seeing results, and what it does not do.
- A proxy with the shape of a model that replaces names, member ids, SSNs, phones and emails with
  typed placeholders before any model call, and restores them in the answer, except SSNs.
- A blunter residue check of the masked text. Anything identifier-shaped left refuses the call:
  `/ask` returns a fixed 500 and the model is never called. It caught a detector bug on its first
  run.
- Measured on synthetic data: all 1,500 names, 1,500 member ids, 1,500 phones and 146 SSNs in the
  generated notes masked, and nothing masked in the 66 non-clinical documents. That corpus is a
  closed world, so 35 hand-written hostile variants say more: 23 masked, 5 blocked, 7 leaked. Every
  leak is a partial identifier, such as a surname alone or the last four of an SSN.
- 120 new tests that need nothing but Python, 376 in the default run. 31 deliberate breakages,
  every one caught. Three survived at first and led to a fix and new tests.

### What the tests prove

| Property | Test |
|---|---|
| The model never sees an identifier from any generated note, and the reviewer gets the real values back | `test_every_generated_note_is_masked_completely`, `TestProxy`, `test_the_reviewer_gets_real_values...` |
| A placeholder typed by a caller never comes back as a real value | `TestPlantedPlaceholders` |
| Invented, mangled and SSN placeholders are never restored | `TestRestore` |
| One call's values never reach another call, including 40 threads at once | `test_one_call_cannot...`, `test_concurrent_calls_keep_their_own_values` |
| Identifier-shaped leftovers block the call, and errors and logs carry kinds, never values | `TestResidue`, `test_an_identifier_the_masker_misses_fails_closed...` |
| Codes, ids, amounts and dates the model needs survive | `test_what_the_model_needs_is_neither_masked_nor_blocked` |
| Every hostile variant ends as recorded, known leaks included | `test_every_hostile_case_ends_as_recorded` |
| The server puts every model call behind the proxy | `test_the_server_puts_every_model_call_behind_the_proxy` |

## Day 6: what exists

- [`docs/approval.md`](docs/approval.md): the workflow, the traps, what was measured on synthetic
  data, what I changed after seeing results, and what it does not do.
- A workflow in which an approval recommendation at or above 10,000 waits for a reviewer in the
  request's region or a medical director, and is recorded under the identity in their token. The
  cost comes from the system of record, so a model cannot talk its way past the gate. Output the
  model got wrong goes to a person, and a deadline escalates, never approves.
- One transaction per change (case, append-only event, outbox message), and a worker that
  delivers each message at least once to a simulated claims ledger that ignores repeats.
- A crash drill that kills a real process with SIGKILL at five points: every run ends with
  exactly one approval in the ledger, by the person who made it. A receiver that does not
  ignore repeats gets two, and the audit names the duplicate.
- Measured on synthetic data with scripted hostile recommenders: nothing at or above the
  threshold finished without a person. Two findings changed the code: `NO_AUTH_NEEDED` closed all
  190 such requests until the procedure's own flag was checked, and a reviewer identity with
  region `*` could approve any region. One exposure is reported, not fixed: an always-approve
  model gets 466 requests below the threshold approved that the gold rules send to a person.
- 147 new tests that need nothing but Python, 523 in the default run. 65 deliberate breakages,
  every one caught. Four survived at first and led to new tests.

### What the tests prove

| Property | Test |
|---|---|
| Approvals at or above 10,000 wait for a person, at the exact boundary | `TestThreshold` |
| What the model says about cost or sign-off is never read | `test_the_cost_comes_from_the_system_of_record` |
| `NO_AUTH_NEEDED` closes only a procedure that needs no authorization | `TestNoAuthNeeded` |
| Once a person owns a case, no recommendation finishes it | `TestOnceAPersonOwnsACase` |
| Only a reviewer of the region or a medical director decides, and a hidden case is a plain 404 | `TestWhoMayDecide`, `test_a_hidden_case_and_a_missing_one_get_the_same_404` |
| A decision on a replaced recommendation is refused, and a case is decided once, even with 20 at once | `TestWhatADecisionMustMatch`, `TestTwoPeopleAtOnce` |
| A kill at any point leaves all of a change or none, and ends in one approval | `test_durability.py` |
| Escalation never approves | `TestEscalation` |
| The audit names each kind of damage planted in the records | `test_audit.py` |
| Every measured number in the doc | `test_evaluate.py` |

## Day 7: what exists

- [`docs/extraction.md`](docs/extraction.md): the extractor, the traps, what was measured on
  synthetic data, what I changed after seeing results, and what it does not do.
- Field extraction from faxed pre-authorization forms. **The scan is simulated**: a generated
  request laid out as the text of a faxed page and damaged by a noise model I wrote. No image and
  no OCR engine is involved, so the numbers describe the noise model, not a real engine.
- Typed repair of look-alike characters only where a field's shape says what a character must
  be, and cross-checks against a second source for every value that says who and what a request
  is about: name and date of birth against the directory, the procedure against the note, the
  diagnosis against the procedure, the amount against a fee schedule, the date against the fax
  stamp. A form with any reason goes to a person, and never reaches the Day 6 gate.
- Measured on synthetic data with a held-out noise seed: clean pages 1,500 of 1,500 accepted with
  every value right; light noise 1,241 accepted, 18 of them with a wrong value; heavy noise 402
  accepted, 17 with a wrong value. Without the cross-checks, 50 and 93. With them, no accepted form
  has the wrong member, procedure or diagnosis, and no amount lands on the wrong side of 10,000.
- One exposure is reported, not fixed: a therapy duration stated once in the note, "11 days" read
  as "71 days", turns a clinical review into an approval below the threshold. 1 of 1,241 accepted
  forms at light noise.
- 215 new tests that need nothing but Python, 738 in the default run. 58 deliberate breakages,
  every one caught. Two survived at first and led to new tests.

### What the tests prove

| Property | Test |
|---|---|
| Every generated request as a clean form is accepted with every value right | `test_every_generated_request_as_a_clean_form_is_accepted...` |
| Look-alikes are repaired only inside ids, codes, dates and amounts; anything else is unreadable | `test_parse.py` |
| A misread id that names another real member is caught by name and date of birth | `TestTheMember` |
| A misread procedure is caught by the note or the diagnosis | `TestTheProcedure` |
| An amount that loses a digit, or lands near the threshold, goes to a person | `TestTheAmount` |
| The note is never searched for fields, and a lost line is never filled from elsewhere | `TestThePage` |
| An unreadable or contradictory therapy duration is never zero and never accepted | `TestTherapyDays`, `TestTheNote` |
| Only an accepted form reaches the Day 6 gate, and its reasons carry no values | `TestTheGate` |
| Every measured number and every hostile outcome in the doc, known exposures included | `test_evaluate.py` |

## Day 8: what exists

- [`docs/etl.md`](docs/etl.md): the loader, the two stores and the sync between them, the traps,
  what was measured on synthetic data, what I changed after seeing results, and what it does not do.
- A loader for nightly extracts from Acme's claims platform. **The platform, its history of
  changes and the transfer job's faults are simulated**, and the embedding is a feature-hashed
  stand-in, not a language model.
- A file is refused whole, writing nothing, when its name, encoding, CSV, header, trailer or the
  sender's control totals fail. A bad row goes to quarantine with a code. A good row is applied
  only when its version is newer, so files can arrive late, early or twice.
- A relational side and a separate vector side, kept in step by a change log and a cursor
  committed with the vectors. The vector side holds only notes masked with the Day 5 masker. A
  reconciliation names thirteen ways the two sides can disagree and rebuilds what it can.
- Hybrid search with the access filter in the same query as the ranking, then a second check of
  every hit against the relational side.
- Measured on synthetic data: in order, every record equals the source. Through 14 faulty
  deliveries of 11 files, 1,498 of 1,500 records equal the source and the other 2 are named as
  behind the source. A naive loader over the same deliveries gets 12 live records wrong, brings
  back a withdrawn request and loads a record that does not exist; in order, it still gets 6 wrong.
- A crash drill that kills real load and sync processes: with the correct order the restart finds
  nothing to repair; with the cursor committed first it loses 57 records, all found and rebuilt.
- 174 new tests that need nothing but Python, 912 in the default run. 83 deliberate breakages,
  every one caught. Ten survived at first and led to new tests.

### What the tests prove

| Property | Test |
|---|---|
| A refused file writes nothing, whatever is wrong with it, including a cut at any byte | `TestWholeFileRefusals` |
| Any order of files, with repeats, ends in the same state, and a withdrawal stays withdrawn | `TestFilesAndOrder` |
| Each bad value has its own reason, and quarantine carries codes, never values | `TestRowChecks` |
| The vector side holds no identifier, and a note the masker cannot clean is held | `test_index.py` |
| Each kind of disagreement between the sides is named, and the repair rebuilds it | `test_reconcile.py` |
| The top k are the top k of what the caller may read, and nothing else is shown | `TestCorrectness`, `TestSecondCheck` |
| A kill at any point leaves nothing to repair, and the wrong order's losses are all found | `test_drill.py` |
| Every measured number in the doc, the naive loader's included | `test_evaluate.py` |

## Day 9: what exists

- [`docs/mcp.md`](docs/mcp.md): the MCP server, the traps, what was measured on synthetic data,
  what I changed after seeing results, and what it does not do.
- An MCP server (revision 2025-06-18, JSON-RPC over HTTP, written from the specification with
  the standard library) with three read-only tools over Acme's claims platform. **The platform is
  simulated**: a SOAP service whose one service account can read everything and write, and which
  hands back each member's name, SSN, phone and email inside every request.
- The caller is the Day 2 token, never the message. Each tool applies the Day 1 access rule to the
  region the platform reports, copies out an allow-list of fields, decodes the platform's codes
  and refuses any answer it cannot decode, and masks the note with the Day 5 masker.
- The only code that talks to the platform refuses its write operations before anything is sent,
  escapes every value, parses strictly, keeps at most 4 calls in flight and retries a busy fault
  at most twice within a deadline.
- Measured on synthetic data: 22,500 calls (every user for every request) match the Day 1 oracle
  with 0 disagreements; 0 member identifiers in any answer; 28 hostile calls, 0 reaching the
  platform. Under 40 calls at once to a platform that serves 4, all 40 answered with 0 busy faults.
  A naive pass-through wrapper over the same platform returns all 1,500 records to a north
  reviewer, 985 outside their region, every one with the member's SSN, and lets one call void a
  record.
- 232 new tests that need nothing but Python, 1,144 in the default run. 88 deliberate breakages,
  every one caught. Eight survived at first: three exposed code that did nothing and was removed,
  five led to new tests, one of them for a real gap (a gateway's error page was never retried).

### What the tests prove

| Property | Test |
|---|---|
| No write reaches the platform, whatever is asked | `TestOnlyReads`, `test_hostile_arguments_never_reach_the_platform` |
| A caller reads exactly what the Day 1 oracle allows, and a refusal looks like a missing id | `TestWhoMayRead`, `test_access_matches_the_oracle_for_every_user_and_request` |
| Only allow-listed fields leave, and no member identifier in any form | `TestWhatLeaves`, `test_no_member_identifier_in_any_answer` |
| An answer the server cannot fully decode is refused whole | `test_a_value_it_cannot_decode_refuses_the_whole_answer`, `test_a_missing_field_refuses_the_whole_answer` |
| Coverage is right on both end days and with no end date | `TestCoverage` |
| Lists are complete, ordered, paged and filtered even when the platform is not | `TestLists` |
| Arguments are checked exactly, and a rejected one is never logged | `TestArguments`, `TestAudit` |
| The JSON-RPC and HTTP rules, the token included | `test_server.py`, `test_transport.py` |
| The platform is never sent more than 4 calls at once | `TestCap`, `test_pressure` |
| Every measured number in the doc, the naive wrapper's included | `test_evaluate.py` |

## Day 10: what exists

- [`docs/deploy.md`](docs/deploy.md): the one command, the traps, what was measured, what I
  changed after seeing results, what is proved only in CI, and what it does not do.
- `python -m fde_lab.deploy up --config deploy/local.toml --release r1`: lock, strict
  configuration, generated owner-only secrets, preflight of the identity provider and the ports,
  a database install that never drops anything, then the new release checked on a candidate port
  while the old one serves, a swap, and a rollback if the new one fails. Running it again changes
  nothing, or repairs what is broken. The Day 6 worker now runs on a schedule. **The host is
  simulated** by plain processes on one machine, a release is a configuration of the installed
  code, and a stand-in identity provider is used where Keycloak is not running.
- `/healthz` answering 200 proved little: measured before this module, it answered with an
  unreachable issuer, and a second server on a busy port exited while the first kept answering.
  Readiness now needs our live process, the release named in `/healthz`, and a smoke test that
  signs in as three synthetic users and checks what each may and may not read.
- Measured against a naive deploy (stop, start, poll `/healthz`) on six scenarios, with synthetic
  users: the naive one reported success in all six; with a wrong audience or unreachable keys it
  left all 7 signed-in checks failing, once the release serving was not the one it reported, and
  once it killed an unrelated process its pid file named. This deploy refused or repaired each,
  and users failed 0 checks. Downtime in a swap: median 0.63 seconds over ten swaps on the build
  machine, because one host has one port.
- A drill kills the deploy with SIGKILL at six points; running the command again ends every time
  with the new release serving, one API and one worker, and nothing orphaned.
- A fifth CI job, "One-command deploy", runs the same command against real Keycloak and Postgres:
  every user's access with real tokens, a decision that survives a re-run and a new release, and
  the reset path measured deleting it, after which the deploy refuses the schema.
- 175 new tests that need nothing but Python, 1,319 in the default run, and 7 in CI's deploy job.
  84 deliberate breakages, every one caught. Four survived at first and led to new tests.

### What the tests prove

| Property | Test |
|---|---|
| A bad release never reaches users: wrong audience, unreachable keys, a process that cannot start | `TestBadReleasesNeverReachUsers` |
| Readiness refuses another server on the port, an older release, and fails at once if ours exits | `test_checks.py` |
| The smoke test fails an API that signs people in but lets them read everything | `test_smoke_catches_an_api_that_signs_people_in_but_lets_them_read_everything` |
| Running it again changes nothing, and repairs a killed API or worker | `TestRunningItAgain` |
| A failure after the swap brings the old release back, or says nothing serves | `TestRollback` |
| A kill at any of six points is repaired by running the command again | `test_drill.py` |
| A pid is never signalled unless it is our launcher for this state directory | `test_process.py` |
| No secret in the configuration, on a command line, in a log or in a child's environment | `test_config.py`, `test_no_secret_leaves_the_secrets_file`, `test_the_children_do_not_inherit_credentials` |
| The approvals queue and the claims ledger outlive a release, and the worker delivers | `test_the_queue_and_the_ledger_outlive_the_release` |
| Real Keycloak and Postgres: access, generated password, decisions kept, schema refused | `tests/deploy_ci` (CI only) |
| Every measured outcome in the doc, the naive deploy's included | `test_evaluate.py` |

## Day 11: what exists

- [`docs/airgap.md`](docs/airgap.md): the bundle, the installer, the egress guard, the traps,
  what was measured, what I changed after seeing results, what CI proves with no network, and
  what it does not do.
- `python -m fde_lab.airgap bundle` builds one archive with our code, the 21 third-party
  distributions the system runs on and nothing else (no pip, no test or lint tools), the
  installer and checked example configuration. The same inputs give the same bytes, and the build
  refuses if any file names the build machine's paths. **There is no image**: the bundle is the
  Python environment an image would hold, because Docker is not run here.
- `install.py`, standard library only, checks the digest before opening the archive, writes only
  regular files the manifest names, creates a virtual environment without pip, runs a check in the
  release's own interpreter, and switches `current` atomically. Running it again finds a changed,
  added or deleted file, a removed guard or a widened policy, and rebuilds the release.
- An egress guard, on in every Python process of the release before any of our code runs: a
  connection, datagram or lookup outside the allow-list is refused before anything is sent. It
  sees Python's sockets only; libpq, measured, goes around it. The control is the network, which
  CI proves by running the install in a namespace with loopback only.
- Measured before the guard existed: across the full Day 10 test run, every connection and lookup
  went to loopback. Against copying the build
  environment's site-packages, on this machine: 846 files instead of 3,978, no pip, pytest or
  ruff, 0 files naming the build machine instead of 1,821, our code from the release instead of
  the build checkout, and a lookup and a connection refused instead of sent.
- Two findings changed the Day 10 deploy: a new bundle under the same release reported
  `unchanged` while the old code kept serving, and a host refused by the policy was reported as
  unreachable. A release now records its interpreter, and the refusal has its own name.
- A sixth CI job, "Air-gapped install", installs and deploys inside `unshare --net` with
  loopback only, where pip cannot download anything.
- 236 new tests that need nothing but Python, 1,555 in the default run, and 5 in CI's air-gapped
  job. 121 deliberate breakages: of the first 118, 113 caught at first, two showed code that did
  nothing (removed), three led to new tests, and a second run caught those; three more after a CI
  finding, all caught.

### What the tests prove

| Property | Test |
|---|---|
| A wrong digest or one changed byte writes nothing | `TestTheDigest` |
| No hostile archive writes outside the release: `../`, links, devices, duplicates, sizes, modes, caps | `TestHostileBundles`, `TestStaging` |
| A bundle for another Python or platform is refused at install | `test_a_bundle_built_for_another_host_is_refused` |
| The release has no pip, runs our code from itself, and has the guard on | `TestAFreshInstall`, `TestTheCheck` |
| A changed, planted or deleted file, a removed guard or a widened policy is found on the next run | `TestRunningItAgain` |
| A kill at any step is repaired by running it again | `test_a_kill_at_any_step_is_repaired_by_running_it_again` |
| Connections, datagrams, lookups and reverse lookups outside the policy are refused before sending | `test_egress.py` |
| What the guard does not see, pinned: libpq by address, a child started with `-S` | `TestKnownGaps` |
| Same inputs, same bytes; nothing names the build machine; only the run-time closure | `test_bundle.py` |
| A new bundle is a new release, and a refused host is named | `test_deploy_from_bundle.py` |
| No network at all: install and deploy work, pip cannot (CI only) | `tests/airgap_ci` |
| Every measured outcome in the doc, the naive copy's included | `test_evaluate.py` |

## Day 12: what exists

- [`docs/inference.md`](docs/inference.md): the model, how a request moves, the design, the traps,
  how the design got here on the development split, the held-out result and why it is less
  impressive than it looks, and what it does not do.
- Triage with a 4-bit quantized model on this machine: `qwen2.5:0.5b`, Q4_K_M, served by Ollama on
  `127.0.0.1`. It was already on the machine; nothing was downloaded. The model reads the masked
  note and answers four questions (treatment length as written, red flag, documents status). Code
  checks each answer against the note, converts weeks to days, and applies the gold rules with the
  system of record's facts. The Day 6 gate is unchanged.
- The model is not called when the record decides (437 of the 1,200 held-out requests), the
  client reaches loopback addresses only, and every failure or unchecked answer goes to a person.
- Measured once on 1,200 held-out synthetic requests: 988 got the gold route and reason, 212 went
  to a person, and 0 got a wrong route. Nothing finished by rule against the gold label. Most of
  that is the checks, not the model's reading: on these templated notes a keyword rule would get
  the documents status right. Median 0.466 s per model call on an Apple M3.
- Four changes came from measurements on the development split: the model stopped copying
  sentences (224 of 300 rejected), the documents status is grounded (10 requests with documents to
  follow were approved), an urgent request needs a red flag from the model or a person (two missed
  red flags were approved), and the model is skipped when its answer cannot matter. One more
  finding, made on the test split, is recorded and not changed.
- Every reply is recorded (136 KB), so CI recomputes every count with no model.
- 89 new tests that need nothing but Python, 1,644 in the default run, and 2 that need the
  local model. 39 deliberate breakages: 37 caught at first, one survived and led to a new test,
  one did not apply; a second run caught all 39.

### What the tests prove

| Property | Test |
|---|---|
| The client reaches only literal loopback addresses, ignores proxy variables and never follows a redirect | `TestOnlyLoopback`, `test_proxy_settings_in_the_environment_are_ignored`, `test_a_redirect_is_not_followed` |
| A model that is down, slow or returns junk sends the request to a person | `TestChat`, `test_a_model_that_is_down` |
| A length, unit or documents status not stated in the note is refused | `TestTheModelCannotInventALength`, `TestTheDocumentsStatusMustBeStated` |
| The model's "no red flag" never clears an urgent request | `TestUrgentRequests` |
| The model sees no identifier from any of the 1,500 notes | `test_no_identifier_of_any_note_reaches_the_model` |
| A perfect reader gives the gold route for all but the 55 urgent requests held by design | `test_a_model_that_reads_every_note_right_gives_every_gold_route` |
| The model is never asked when the record decides | `test_the_model_is_not_asked_when_the_record_decides` |
| Every count in the doc, from the recorded replies of the real model | `test_evaluate.py` |
| The served model is the recorded one and replies byte for byte as recorded (local only) | `test_live_model.py` |

## Day 13: what exists

- [`docs/observability.md`](docs/observability.md): the signals, the traps, what was measured on
  synthetic data, what I changed after seeing results, and what it does not do.
- Health per tenant from ten signals, comparing the workflow's own records with telemetry, so
  telemetry that stops is a finding. "Not enough data" is a status of its own and never becomes
  `ok`. Served at `GET /ops/health` and by a command with an exit code for cron.
- Telemetry that holds times, counts and values from closed lists: no note, no name, no path. A
  failed write never fails a request, and the loss is counted.
- Measured on nine planted faults, with synthetic requests, the Day 12 model's recorded answers
  and simulated times and reviewers: a naive averaged dashboard says `ok` for seven of them. This
  module names the region in all nine and raises nothing on the healthy run. I wrote both the
  faults and the signals, so this is not a detection rate.
- The Day 1 plan's no-go rule, overrides above a third in the first fortnight, needs a minimum
  sample it does not state: on five decisions it condemns a region where reviewers really override
  20 percent one time in four. Two of three regions had fewer than ten decisions to judge.
- Time saved is credited for 276 of 1,200 requests, the ones approved by rule because the model
  read the note. Hours and money appear only when someone supplies the assumptions. The Day 12
  recording kept no token counts, so tokens are reported as not measured.
- 107 new tests that need nothing but Python, 1,751 in the default run. 89 deliberate breakages: 86
  caught at first, three survived and led to new tests, and a second run caught those.

### What the tests prove

| Property | Test |
|---|---|
| Each planted fault is named, in its own region, and a healthy run raises nothing | `test_each_planted_fault`, `test_a_healthy_deployment_raises_nothing` |
| No note, name, reply or path reaches telemetry | `TestWhatARowCanHold`, `test_the_route_is_kept_and_the_path_is_not` |
| A failed telemetry write changes no answer, and the loss is counted | `TestAWriteThatFails`, `test_telemetry_that_cannot_be_written_changes_no_answer` |
| Silence and missing records are never healthy | `TestTraffic`, `test_no_records_is_not_healthy_and_creates_nothing` |
| Every limit, at its edge | `test_health.py` |
| A reviewer sees their region and no hint of another | `TestWhoSeesWhat`, `TestOpsHealth` |
| Only the model's own approvals are credited, once each | `TestWhatTheModelIsCreditedWith` |
| Cost shares add up to the cent, and unmeasured tokens are not zero | `TestAllocate`, `TestTokens` |
| A real deployment reports a dead worker and deletes old telemetry | `tests/deploy/test_observe.py` |
| Every measured number in the doc except the write timings | `test_evaluate.py` |

## Day 14: what exists

**No usable hand labels exist for this day.** The reference readings were made by the assistant that
wrote the notes, so nothing here shows agreement with a person.

- [`docs/evaluation.md`](docs/evaluation.md): twenty held-out synthetic requests with notes rewritten
  away from the templates, what the Day 12 model and an automatic judge did with them, and what this
  does not show. [`docs/labelling.md`](docs/labelling.md) is for a person who labels them later.
- Triage used 0 of the 20 answers and sent every case to a person. Part of that is my doing: the notes
  avoid the two phrases the documents check knows. Without the checks, 11 of 20 cases would have had
  the wrong reason, five of them approvals.
- The judge passed all 60 wrong readings. With the two verdicts named in the other order in its prompt,
  it passed 9 of 20 right readings and 9 of 20 of each wrong kind on template notes. It follows the
  prompt and not the note, so it is not used.
- 65 new tests that need nothing but Python, 1,816 in the default run. 79 deliberate breakages: two
  survived at first and led to new tests, and all are now caught.

### What the tests prove

| Property | Test |
|---|---|
| The cases are held out, chosen by a fixed rule, and synthetic | `test_cases.py` |
| Triage uses no answer on these notes, and what the checks prevented | `test_triage_sends_every_case_to_a_person`, `test_what_the_checks_prevented` |
| A perfect, a lazy, a harsh and a silent judge get the scores they should | `test_scores_of_judges_whose_quality_is_known` |
| The real judge passes wrong readings, and follows the prompt's wording | `test_the_judge_passes_almost_everything`, `test_the_judges_verdict_follows_the_wording_of_the_prompt` |
| Every count in the doc, from the recorded replies of the real model | `test_evaluate.py` |

## Day 15: what exists

- [`docs/handoff.md`](docs/handoff.md): what the chaos test found, what was repaired and how fast, and
  what is not handed over. First on that list: **nothing backs up the approvals file**.
- [The runbook](src/fde_lab/handoff/runbook.md): one entry for every error code the deploy can print and
  every health signal, held to the source by a test. It ships in the package, and
  `python -m fde_lab.handoff runbook <code>` prints an entry.
- `python -m fde_lab.handoff.chaos`: eight planted faults, each in a real deployment with synthetic cases
  being decided, repaired with the commands taken from the runbook. Seven are repaired with no decision
  lost or sent twice. The eighth, a damaged approvals file, has no repair.
- Run first on the Day 10 code, it found that the documented repair took down a serving API when the
  claims system was blocked, and answered `unchanged` for a frozen worker while 32 of 36 decisions never
  left. Both are fixed.
- `/healthz` answers in six of the eight faults. The health command shows seven, and misses the identity
  provider being down.
- `/admin`: a read-only operations page for administrators, with no JavaScript and no cookie, that puts
  the runbook entries that apply first.
- 92 new tests that need nothing but Python, 1,908 in the default run. 74 deliberate breakages: 11
  survived at first and led to new tests, and all are now caught.

No person at any customer has followed this runbook, so the Day 1 metric M6 is not met.

### What the tests prove

| Property | Test |
|---|---|
| What notices each of eight faults, and what does not | `test_what_notices_the_fault` |
| The runbook's own commands repair seven, losing no decision and sending none twice | `test_the_runbook_repairs_it_and_loses_no_decision` |
| Running the repair before the cause is fixed does no harm | `test_repairing_before_the_cause_is_fixed_does_no_harm` |
| Every code and signal has one entry, and no entry is stale | `TestCoverage` |
| A worker that cannot start does not take the API with it, in a repair or an upgrade | `test_a_worker_that_cannot_start_does_not_take_the_api_with_it` |
| Only administrators see the page, and the token is never sent back | `TestWhoMaySee`, `TestNothingLeaksOrRuns` |
| A page that cannot read its data is critical, never healthy | `test_unreadable_health_is_critical_and_the_rest_is_still_shown` |

## Run it

Requires Python 3.11 or newer. The integration and database tests also need Docker, and the
air-gapped job needs Linux and `sudo` for a network namespace.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
python -m fde_lab.datagen --seed 42 --out data/generated --print-digest

docker compose -f infra/compose.yaml up -d --wait
python -m fde_lab.db
python -m fde_lab.retrieval.evaluate
python -m fde_lab.pii.evaluate
python -m fde_lab.approval.evaluate
python -m fde_lab.extract.evaluate
python -m fde_lab.etl.evaluate
python -m fde_lab.mcp.evaluate
python -m fde_lab.deploy.evaluate
python -m fde_lab.airgap.evaluate
python -m fde_lab.inference.evaluate --replay tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl
python -m fde_lab.evaluation.evaluate --replay tests/evaluation/data
REQUIRE_KEYCLOAK=1 pytest -m integration -q
REQUIRE_POSTGRES=1 pytest -m db -q
DATABASE_URL=postgresql://fde_app:synthetic-app@localhost:5432/fdelab python -m fde_lab.auth

# Day 10: the one command, here with the stand-in identity provider and no database
python -m fde_lab.deploy.idp --port 8180 &
python -m fde_lab.deploy up --config deploy/local.toml --release r1

# Day 11: build the offline bundle, then install it with the standard library alone
python -m fde_lab.airgap bundle --out dist/fde-lab.tar.gz --config deploy/airgap.toml
tar -xzf dist/fde-lab.tar.gz -C /tmp install.py
python3 -I -S /tmp/install.py dist/fde-lab.tar.gz --prefix /tmp/fde-lab \
  --sha256 "$(cut -d' ' -f1 dist/fde-lab.tar.gz.sha256)"

# Day 12: with qwen2.5:0.5b served by Ollama on 127.0.0.1:11434
REQUIRE_MODEL=1 pytest -m model -q
python -m fde_lab.inference.evaluate --split dev

# Day 13: the health of the Day 10 deployment, then the planted faults
python -m fde_lab.observe health --config deploy/local.toml
python -m fde_lab.observe.evaluate --replay tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl

# Day 15: the runbook, then eight faults repaired with it
python -m fde_lab.handoff runbook
python -m fde_lab.handoff.chaos
```

## Layout

```
docs/                    discovery, architecture, synthetic data, auth bridge, tenant isolation,
                         retrieval, PII guard, approval workflow, extraction, ETL, MCP server,
                         deployment, air-gapped install, local inference, observability, evaluation, labelling,
                         handoff
deploy/                  the deployment's configuration, local, CI and air-gapped; no secrets
src/fde_lab/datagen/     generator, routing rules, access-control oracle
src/fde_lab/auth/        token verification, role resolution, API, Keycloak realm builder
src/fde_lab/db/          schema and policies, session handling, startup guard, Postgres store
src/fde_lab/retrieval/   chunking, search, guard, prompt, assistant, evaluation
src/fde_lab/pii/         identifier detection, masking proxy, residue check, evaluation
src/fde_lab/approval/    workflow, durable store, outbox worker, claims stand-in, audit, crash drill
src/fde_lab/extract/     simulated form and scanner, field reading, cross-checks, evaluation
src/fde_lab/etl/         simulated platform and channel, loader, two stores, sync, reconciliation, search
src/fde_lab/mcp/         simulated SOAP platform, read-only client, tools, MCP protocol, HTTP transport
src/fde_lab/deploy/      configuration, state and secrets, processes, checks, install, deploy, worker,
                         stand-in identity provider, evaluation against a naive deploy
src/fde_lab/airgap/      bundle builder, standalone installer, egress guard, evaluation against a
                         naive copy of the environment
src/fde_lab/inference/   loopback-only model client, questions and checks, triage, evaluation
src/fde_lab/observe/     telemetry, health per tenant, usage and value, planted-fault evaluation
src/fde_lab/evaluation/  customer-like cases, labelling tool, judge, evaluation
src/fde_lab/handoff/     the runbook and its reader, operations page, chaos test
infra/                   Keycloak and Postgres compose file, the generated realm
tests/                   determinism, synthetic-data guard, rules, access control
tests/auth/              token attacks, access matrix, key rotation, real-Keycloak tests
tests/db/                row-level security, pooling, writes, startup guard, retrieval on Postgres
tests/retrieval/         chunking, query handling, prompt, guard, evaluation metric
tests/pii/               detectors, masking and restore, residue check, hostile variants, /ask
tests/approval/          gate, decisions, escalation, process kills, audit, /approvals, measured results
tests/extract/           parsers, page reading, cross-checks, form and noise, measured results
tests/etl/               file and row checks, order, sync, reconciliation, search, process kills, results
tests/mcp/               client, tools, access, decoding, protocol, HTTP and tokens, pressure, results
tests/deploy/            configuration, state, processes, checks, deploys, kill drill, measured results
tests/deploy_ci/         the deployed release against real Keycloak and Postgres (CI only)
tests/airgap/            guard, bundle, installer, hostile archives, kill drill, deploy from a bundle
tests/airgap_ci/         install and deploy in a network namespace with loopback only (CI only)
tests/inference/         client over loopback, hostile answers, triage, replayed results, live model
tests/observe/           telemetry, signals at their limits, value, /ops/health, measured results
tests/evaluation/        case selection, labelling tool, judges of known quality, replayed results
tests/handoff/           runbook against the source, its commands, the page, eight faults repaired
```

## License

[MIT](LICENSE)
