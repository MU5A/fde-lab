# Day 12: local quantized inference

The routing model the Day 6 workflow was built for arrives today. It runs on this machine: a
4-bit quantized model, served on loopback, that never sees an identifier and never decides a route.
It reads the masked referral note and answers four small questions. Code checks the answers against
the note and applies the gold rules with facts from the system of record. Whatever cannot be
checked goes to a person.

```bash
ollama serve                                     # already running here as a Homebrew service
python -m fde_lab.inference.evaluate --split test --record tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl
python -m fde_lab.inference.evaluate --replay tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl
```

## The model

| | |
|---|---|
| Model | `qwen2.5:0.5b` (Apache 2.0), 494.03M parameters |
| Quantization | Q4_K_M, GGUF, digest `a8b0c515...f1827c67` |
| Runtime | Ollama 0.32.5, `/api/chat` on `127.0.0.1:11434`, greedy decoding, seed 0 |
| Output | constrained to a JSON schema by Ollama, then checked again in code |
| Machine | Apple M3, 16 GB. Resident size reported by `ollama ps` after the run: 458 MB, 100% GPU |

The model was already on this machine. Nothing was downloaded for this day. The owner approved using it
in chat after the unattended run stopped on it.

## How a request moves

```mermaid
flowchart LR
  R[Request] --> D{Do the record facts decide it?}
  D -- yes: no auth needed, inactive, excluded, over the limit --> W[Day 6 workflow]
  D -- no --> P[Day 5 PII proxy: mask the note]
  P --> M[Local model: four answers]
  M --> C{Checks against the note}
  C -- fail --> H[Empty answer: a person reviews]
  C -- pass --> G[Gold rules on record facts + note facts]
  G --> U{Urgent and the model says no red flag?}
  U -- yes --> H
  U -- no --> W
  H --> W
```

## What was built

| Piece | File | Notes |
|---|---|---|
| Client | `inference/client.py` | Plain HTTP to a literal loopback address only, refused when built otherwise. Ignores proxy variables, never follows a redirect, has a timeout. Every failure is a code. |
| Questions and checks | `inference/facts.py` | The prompt, the output schema and the checks. Weeks become days in code. |
| Triage | `inference/triage.py` | Skips the model when the record decides, masks the note, checks the answer, applies the gold rules, writes the JSON the Day 6 workflow parses. |
| Evaluation | `inference/evaluate.py` | Live mode measures and records every reply; replay mode recomputes every count from the recording, with no model. |
| Recording | `tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl` | 136 KB: the model, the prompt version, and each reply keyed by the hash of the masked prompt. |

## Design choices

- **The model reads; code decides.** A 0.5B model asked for a route would have to apply eight
  ordered rules, compare against plan limits and do arithmetic. It is asked instead for the length
  of prior treatment as written (number and unit), whether a red flag is reported, and whether
  supporting documents are attached. The rules, the plan, the spend, the cost and the urgency come
  from the system of record, as on Day 6.
- **Only ask when the answer matters.** Before calling the model, triage runs the gold rules twice
  on the record facts, with note facts that stop at missing documents and with note facts that
  pass every note rule. If both give the same routing, a record-only rule decided (no
  authorization needed, inactive member, excluded procedure, over the annual limit), and the model
  is not called. On the test split that is 437 of 1,200 requests.
- **Check only what the rules read.** A procedure that needs no prior treatment does not have its
  treatment length checked, so an invented length there cannot send it to a person.
- **Every answer the rules read is grounded in the note, except one.** The number and unit must
  appear together in the note ("10 weeks" cannot become "70 weeks", and "0 weeks" inside "10
  weeks" does not count). The documents status must be stated in the note as "documents attached"
  or "documents to follow", and the other phrase must be absent. The red flag cannot be grounded:
  a missing red flag has no text to point at.
- **So the ungrounded answer is not trusted where a miss is unsafe.** A red flag only changes the
  route on an urgent request, where it means expedited clinical review. On an urgent request the
  model's "no red flag" sends the request to a person. Its "red flag" is accepted: that can only
  send a request to clinical review.
- **The model never sees an identifier.** The note goes through the Day 5 proxy, which also
  refuses to call the model if anything identifier-shaped survives masking.
- **The model stays on this machine.** The client accepts `http://<loopback IP>:<port>` and
  nothing else, not even the name `localhost`, whose meaning depends on files and servers the code
  does not control.
- **The Day 6 gate is unchanged.** Triage produces only `request_id`, `route` and `reason`. The
  workflow still reads cost and authorization from the system of record.

## Traps, and how each is handled

| Trap | Handling | Test |
|---|---|---|
| The model converts weeks to days, or pairs one number with the other unit | The number and unit must appear together in the note; code converts | `TestTheModelCannotInventALength` |
| The model says documents are attached when they are to follow | The status phrase must be in the note and its opposite absent | `TestTheDocumentsStatusMustBeStated`, `test_a_model_that_claims_documents_that_are_to_follow` |
| The model misses a red flag on an urgent request | Its "no red flag" does not clear an urgent request | `TestUrgentRequests` |
| The model answers in another shape: prose, a list, `true` for a number, an unknown unit | Refused by type, before anything is read | `TestMalformed` |
| The model adds `route` or `requires_human_approval` to its answer | Never read | `test_extra_keys_are_ignored`, `test_the_output_carries_only_what_the_workflow_reads` |
| The model server is down, slow, crashes or returns junk | A code, an empty answer, and a case for a person | `TestChat`, `test_a_model_that_is_down` |
| A misconfigured URL, a proxy variable or a redirect sends the note off the machine | Refused at construction; `trust_env=False`; redirects not followed | `TestOnlyLoopback`, `test_proxy_settings_in_the_environment_are_ignored`, `test_a_redirect_is_not_followed` |
| The note carries an identifier the guard cannot mask | The model is not called | `test_text_the_guard_cannot_mask_is_never_sent` |
| The prompt changes but the recorded numbers stay | The recording carries a hash of the prompt and schema; a mismatch fails the test | `test_the_recording_is_of_this_prompt_and_this_model` |
| A worked example in the prompt leaks a real request | Both examples are invented (`PX-0000`, `PX-0001`), and no generated note is in the prompt | `test_the_worked_examples_are_not_generated_requests` |

## Measured on synthetic data

All numbers are on the synthetic Acme dataset (seed 42), never on a customer's data. The 1,500
requests are split by position: every fifth (300) is the development split I tuned on, the other
1,200 the test split, measured once after the design was frozen.

### How the design got here (development split, 300 requests)

| Design | Model answers used | Agree with gold | Wrong routes | Finding |
|---|---|---|---|---|
| First probe, first 40 requests: route facts as numbers and booleans | | | | Treatment length equal to the generator's value on 16 of 40 (an undercount: some notes state no length), documents right on 34 of 40, and five of the six misses say "attached" for documents to follow |
| Copy the sentences out, check each quote is in the note | 76 | 75 | 1 | The checks worked, but the model copies badly: 224 answers rejected |
| Name sentences by number, one worked example | 236 | 170 | 66 | Ten requests whose documents were to follow became approvals: the unsafe direction |
| Same, with a documents check and no example | 84 | 79 | 5 | Without an example the model reports a red flag on 76 of 84 |
| Same, with two examples | 50 | 48 | 2 | The model counts sentences wrongly; the checks reject it |
| Four values, each grounded in the note | 207 | 204 | 3 | Two requests the gold label sends to clinical review were approved |
| The same, and: skip the model when the record decides, check only what the rules read, the urgent guard | 120 (115 not asked) | 235 | 0 | Frozen here |

The probe used the first 40 requests, 32 of which are in the test split. Nothing from it survived:
the questions, the checks and the prompt were all replaced.

### Held out (test split, 1,200 requests, measured once)

| | Requests |
|---|---|
| Decided by record facts, model not called | 437 |
| Model called | 763 |
| Answer passed every check and was used | 551 |
| Sent to a person: the stated length is not in the note | 157 |
| Sent to a person: a number without a unit | 13 |
| Sent to a person: documents status not stated as claimed | 2 |
| Sent to a person: urgent, and the model says no red flag | 40 |
| **Route and reason agree with the gold label** | **988** (437 + 551) |
| **Wrong route or reason** | **0** |

Through the Day 6 workflow: 550 requests finished by rule (276 approved, 274 closed), none against
the gold label, none that the gold label sends to a person, and none at or above the 10,000
threshold. 650 wait for a person: 619 as reviews, 31 as sign-offs. The sign-off gate agrees with
the gold label on 1,198 of 1,200. The other two are sign-off requests the urgent guard sent to a
person as reviews, so a person still decides them.

Of the fields in the 551 answers used: documents status right on 551, treatment length on all 344
whose procedure needs one, red flag on 545. The six red-flag errors are all misses on routine
requests, where the rules do not read the red flag.

Timing on this machine (Apple M3), per model call including masking, 763 calls: median 0.466 s,
95th percentile 0.736 s, slowest 1.803 s, 102.8 generated tokens per second. On the development
split run earlier the same day: median 0.363 s, 95th percentile 0.493 s. These are one machine's
numbers, not a capacity claim.

The ceiling of this design, with a stand-in that reads every note perfectly: 1,445 of 1,500 agree
with the gold label, and the other 55 are urgent requests with no red flag, held for a person by the
guard (`test_a_model_that_reads_every_note_right_gives_every_gold_route`).

### Why the zero wrong routes is less impressive than it looks

I did not trust a zero, so I checked where it comes from before writing it down:

- **The checks do most of the work on these notes.** The notes are rendered from templates. "The
  documents status must be stated in the note" is, on this data, almost the whole answer: a keyword
  rule alone would get documents right every time. Likewise every note states at most one length (sometimes in two forms, days and weeks).
  So 551 of 551 on documents and 344 of 344 on length measure the checks, not the model's reading.
- **The cost is people's time.** 212 of the 763 requests the model was asked about went to a person
  instead. 131 of those are approvals below the threshold that a perfect reader would have
  finished by rule.
- **What it does show:** the model's errors (wrong lengths, invented lengths, wrong status, missed
  red flags) are caught or made harmless, and none reached an automated decision, on 1,200
  requests the design was not tuned on.

Day 14 puts the model to twenty notes that do not come from these templates, and no answer passes the
checks: see [evaluation.md](evaluation.md).

## What the tests found, and what I changed after seeing results

1. **Copying sentences failed, so the model stopped copying.** Measured on the development split:
   224 of 300 answers rejected because a quote was not in the note. The design moved to sentence
   numbers, which the model also got wrong, and then to four values grounded in the note.
2. **The model approved requests whose documents were to follow.** With sentence numbers and no
   documents check, 10 of 300 such requests became approvals. The documents status is now checked
   against the note.
3. **Missed red flags led to approvals.** With the grounded design, two requests that the gold
   label sends to clinical review became approvals, and the two urgent red-flag misses I inspected
   (in the first 120 development requests) were notes that state the finding plainly. The red flag cannot be
   grounded, so on urgent requests the model's "no red flag" now goes to a person. Measured cost
   with a perfect reader: 55 of 1,500 requests.
4. **Many rejections were about facts the rules never read.** In the first 120 development
   requests the model answered "12 weeks" 16 times on notes that state no length at all, probably
   from "12 sessions" in a procedure's name. The rules never read a length for a procedure that
   needs no prior treatment. Triage now skips the model when the record decides and checks a
   length only when the procedure needs one. (Missing documents also stop the rules before the
   length: see 5.)
5. **Found after the held-out run, not changed:** 36 requests whose documents are to follow went
   to a person because the model invented a length, which the rules never read once documents are
   missing (that rule comes first). Skipping the length check there would be the same principle as
   change 4, but I found it on the test split, so changing it now would be tuning on the test. It
   is left for a new development round.

Every one of changes 1 to 4 was made on the development split before the test split was run.

## Tests and mutation check

89 new tests in the default run, all needing nothing but Python, so they run in both Python jobs
of CI: the client against a real HTTP server on a loopback port, hostile model answers against the
checks, triage end to end with scripted models over all 1,500 requests, and every count above
replayed from the recording. Two more tests, marked `model`, run only where the model is served
(`pytest -m model`): the served model has the recorded digest, and live replies on the first 60
test-split requests equal the recorded ones, byte for byte. Both pass on this machine. CI has no
model, so CI proves the counts from the recording, not that the model gives those replies.

This day changes no database or identity code. The Keycloak, Postgres, deploy and air-gapped CI
jobs run unchanged and prove the earlier days still hold.

I broke the code in 39 ways and required `tests/inference` to fail for each: every loopback,
scheme, userinfo and path check removed, proxy variables honoured, redirects followed, no
timeout, a non-200 or a non-text reply accepted, sampling options or the schema dropped, the digest
read from the wrong model; the length check removed or loosened twice, weeks not converted, either
half of the documents check removed, therapy checked when the rules do not read it, booleans
accepted as numbers or flags, a number without a unit, no range checks after conversion, documents
always attached, red flags always absent, the note not squashed; the urgent guard removed, the
model always or never asked, the PII proxy bypassed, therapy always checked, the raw note checked
instead of the normalised one, the active-member date boundary moved, spend or urgency ignored;
the splits swapped, the replay accepting a changed prompt, and the expected facts ignoring what the
note states. The first run caught 37. One mutation did not apply (the pattern also matched a
comment) and was fixed in the script. One survived: checking answers against the raw note instead
of the normalised one, because every generated note is plain ASCII. A test with full-width digits
and a zero-width space now catches it. The second run caught all 39, and after each run the source
files were byte-for-byte what they were before it.

## Run it

```bash
pip install -e ".[dev]"
pytest tests/inference -q                                  # no model needed
python -m fde_lab.inference.evaluate --replay tests/inference/data/qwen2.5-0.5b-q4km-test.jsonl

# With the model served on 127.0.0.1:11434
REQUIRE_MODEL=1 pytest -m model -q
python -m fde_lab.inference.evaluate --split dev
```

## What this does not do

- **It is not wired into the deployment.** The Day 10 deploy and the Day 11 bundle do not start a
  model server or call triage; the evaluation and the tests do. Serving it means a model file in
  the bundle (about 400 MB) and Ollama, or another runtime, on the customer's host.
- **No comparison across quantizations.** Only the Q4_K_M build was on this machine, and the day
  downloads nothing. How much 4-bit costs against 8-bit or full precision on this task is not
  measured.
- **The model has not seen a real note.** Every note here is rendered from a template, and the
  twenty of Day 14 were written by a language model.
- **One machine, one process, one request at a time.** No batching, no concurrent load, no
  measurement of memory under load beyond the resident size `ollama ps` reported.
- **The urgent guard makes urgent requests manual.** That is a deployment choice made from a
  measured weakness, and Acme may prefer a second model call or a better model.
- **The red flag is never grounded.** A red flag the model invents on an urgent request sends it to
  expedited clinical review: a person, but with the wrong priority.
- **Greedy decoding is deterministic on this machine and runtime.** Another GPU, another Ollama
  version or another build of the weights may reply differently; the live test would show it.

## What is simulated

| In this lab | At a real customer |
|---|---|
| Notes rendered from templates by the generator | Free-text referral notes, faxes and scans (Day 7) |
| Record facts (plan, spend, status, urgency) from the generator | The claims platform and the member directory |
| Gold labels from the generator's own rules | Decisions by Acme's reviewers |
| Ollama on a laptop | The customer's inference host, inside their network |
