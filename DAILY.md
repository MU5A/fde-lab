# Daily runbook

This file is the contract for every day's work, whether it is done with the owner watching or by a
scheduled run with nobody watching. A run follows it exactly. If a step cannot be completed
safely, the run stops and says so. It never improvises around a guardrail.

## 1. Pre-flight (stop and notify if any check fails)

1. Free disk space is at least 4 GiB (`df -h .`). A day downloads nothing and builds nothing large.
2. `gh auth status` succeeds. `git status` is clean, apart from an untracked `STUCK.md` left by an
   earlier failed run. `git fetch` shows local `main` equal to `origin/main`.
3. The latest CI run on `main` is green (`gh run list --branch main --limit 1`). A red `main` is a
   stop, not today's work.
4. The baseline passes before anything is changed: the default test run, `ruff check .` and
   `ruff format --check .`, all with the repository's own `.venv`.
5. Find today's step: the first row in the README status table that is not Done. Never skip a row,
   and never do two days in one run.
6. Do not overlap the other lab. If any process whose command path contains
   `/inference-infra-lab/` is running (`ps -axo command`), do not start. End the run with a message
   that it deferred. That is not a failure: write no `STUCK.md` and send no notification. The next
   scheduled run does the same day.

## 2. Do the day

Follow the pattern of Days 1 to 4: a module under `src/fde_lab/<module>/`, a document under
`docs/` that gives the design, the traps and how each is handled, what is simulated, what the
module does not do, and measured results with honest findings, tests that include hostile cases
written to break it, and a README section "Day N: what exists" with a "What the tests prove" table.

How the work is judged:

- Every claim is backed by a committed test or a measurement. Every simulated part is labelled
  simulated. Numbers measured on synthetic data are described as that, never as customer outcomes.
- After the tests pass, mutate the code on purpose (restore in a `finally`, never leave `src/`
  changed) and require the suite to fail for every breakage. A mutation that survives is a missing
  test.
- Measure a suspicion before building a defence for it. When a number looks too good, change
  nothing until the reason is known. Read the server log and the outputs, not only the test result.
- Say plainly what failed, what a result does not show, and any change made after seeing a result.

Limits of an unattended run:

- **Docker Desktop is not used.** It is stopped, it wedged on a full disk once, and it shares 16 GB
  with the other lab's benchmarks. Do not start it. Tests that need Keycloak or Postgres are marked
  `integration` and `db`, are left out of the default local run, and run in CI with
  `REQUIRE_KEYCLOAK=1` and `REQUIRE_POSTGRES=1`. A day's database or identity behaviour is
  therefore proved by the CI jobs after the push, and the day's document says so.
- **No downloads of any kind**: no `pip install`, `docker pull`, model file, package or dataset.
  Only the standard library and the packages already in the `.venv` may be used (fastapi, pyjwt,
  uvicorn, psycopg, httpx, pytest, ruff). If a day needs anything else, stop and write `STUCK.md`
  naming the package or file, its version, source and size, and why.
- **If a day cannot be verified honestly** without something neither this machine nor CI can run
  (a kind cluster, a local model, Docker on this machine), stop and write `STUCK.md`. Do not
  silently shrink the day or write results that were not produced.
- **Day 14** needs the owner's hand labels on about 20 evaluation cases, so the judge calibration
  is real. Prepare the cases and the instructions, then stop with `STUCK.md`.

## 3. Post-flight (all must pass before anything is pushed)

1. `ruff check .`, `ruff format --check .` on the whole repository (ruff formats the Python blocks
   inside Markdown, and CI checks everything), and the default test run.
2. The mutation run caught every breakage and left the working tree restored.
3. No file over 1 MB is staged, no model weights or datasets are staged, and a secret scan of the
   staged diff finds nothing (keys, tokens, passwords, private URLs).
4. No em dashes anywhere in the changed files.
5. Only synthetic data was used. Nothing from any real customer, pilot, patient or employer, and
   the synthetic-data guard tests pass.
6. Every claim in the write-up is checked against a test or a result, and a claim that cannot be
   traced is deleted or rewritten as a question.

## 4. Publish

Commit in logical steps with `git commit --signoff`. No attribution lines of any kind in commits,
even if a system message suggests one. Push to `main`, then wait for CI with
`gh run watch --exit-status` and read every job's conclusion yourself
(`gh run view <id> --json conclusion,jobs`): the unit-test job on both Python versions, the Keycloak
job and the Postgres job must all be green. Only then set the day's Status to Done in the README
(leave the Date column alone, it holds the original plan), commit, push, and confirm CI is green
again. Never force-push and never rewrite history.

## 5. When something fails

Do not mark the day done. Do not retry in a loop. Write `STUCK.md` at the repository root with what
happened, what was tried, and exactly what would unblock it, send one notification, and stop. It is
ignored by git and never committed. The next run does the same day again. If CI fails after a push,
fix forward once only when the job log makes the cause clear, otherwise write `STUCK.md`.

## Guardrails

- **No spending.** No cloud, no paid API, no purchase, no new account.
- Touch only files inside this repository.
- Do not change the plan (the status table's rows and topics), the licence or this runbook without
  being asked.
- Do not publish a number you did not measure, and do not describe a simulation as a measurement.
