# Day 10: one-command deployment

The assistant has been a set of libraries, a server and a worker function that nothing ran on a
schedule. Today it becomes something an operator installs with one command, runs again safely,
and upgrades without a bad release reaching users:

```bash
python -m fde_lab.deploy up --config deploy/local.toml --release r1
```

**What is simulated.** The host is one machine and the services are plain processes, not pods
or units under a supervisor. A release differs from another only in its configuration, since the
code is the installed package at one commit; there is no image and no registry. Where Keycloak is
not running, a stand-in identity provider (`fde_lab.deploy.idp`) serves discovery, keys and a
password grant for the synthetic users. CI runs the same command against real Keycloak and real
Postgres in its fifth job, "One-command deploy". Day 10 in the original plan says "into a local
cluster"; a kind cluster cannot run on this machine or be checked by the mutation run, so today is
one host, and what a cluster changes is listed under "What it does not do".

## What the command does

| Step | What happens | Why |
|---|---|---|
| Lock | `deploy.lock` with `flock`, non-blocking | Two deploys would stop each other's processes. A second one fails at once with `deploy_in_progress`. |
| Check the configuration | Unknown keys, wrong types, secrets, bad ports, ids and URLs are refused | `prot = 9000` would otherwise deploy on the default port and report success. |
| Secrets | Generated on the first run into `secrets.json`, owner-only, reused after | The Day 3 database password was a constant in the source. |
| Preflight | The issuer answers and names itself exactly as configured, it publishes a signing key, the ports are free or ours, the database admin URL is set | Each of these lets the server start and report healthy while every request fails. |
| Database | `pg.install`: create and load once, keep after, refuse a schema it did not make | `rebuild`, the reset path, drops the schema and every decision with it. |
| Unchanged? | Same release and configuration, API and worker ours and running, smoke test passes: stop here | Running the command twice must be safe, and a second run must repair a broken first. |
| Candidate | Start the new release on the candidate port and smoke-test it while the old one serves | Most bad releases stop here, at no cost to users. |
| Swap | Stop the old worker and API, start the new API on the service port, check it, start the new worker and wait for its first round | One host, one port: this is the downtime, measured below. |
| Roll back | Any failure after the old release stopped starts the old release again and checks it | The operator is told `rolled_back` and what serves, or `rollback_failed` and that nothing does. |
| Record | `current.json` moves to the new release last, written whole or not at all; one line in `history.jsonl` per run | A kill before this point leaves the pointer on the old release, and the next run redoes the swap. |

Exit code 0 means deployed or unchanged. 1 means refused or rolled back, and a release still
serves, or the state directory itself was refused before anything ran. 2 means nothing serves.
The last line printed is JSON and never carries a secret.

Since Day 11 a release's configuration also records the interpreter it runs on, resolved through
the install's `current` link, so a new offline bundle is a new release and a rollback runs the
earlier bundle's code (see [airgap.md](airgap.md)).

The worker is the Day 6 promise kept: `deliver_pending` and `escalate_due` now run every
`worker_interval_seconds`, and a heartbeat file names the release and pid that wrote it. The
deploy waits for the new worker's first round before it moves the pointer.

Since Day 15 a run on a release that already serves restarts only the worker if only the worker is
dead or silent (`worker_restarted`), and `worker_failed` leaves the API serving. A rollback whose
worker cannot start keeps the API (`rolled_back_without_worker`). A refusal in preflight now says what
still serves. The chaos test found the need for each, see [handoff.md](handoff.md).

## Readiness is not `/healthz` answering

Before writing any of this I measured what a plain health check proves, on the Day 9 code:

- With the issuer set to an address nothing listens on, the server started and `/healthz`
  answered 200. A request with a token got 401.
- With the port already taken, a second server exited with code 3 while the first kept answering
  `/healthz` with 200. A deploy that polls the port would have reported the new release as up.

So `/healthz` now names the release (`{"status": "ok", "release": "r2"}`), and readiness needs
three things: our process is still alive, the answer names this release, and the smoke test
passes. An answer naming another release is `another_server_answers`, at once, not a timeout.
Our process exiting is `process_exited`, at once, with its exit code.

The smoke test signs in through the identity provider as three synthetic users and checks what
each must and must not be able to do, with the expectations taken from the Day 1 access oracle:
no token is 401; the administrator and a reviewer get their roles from `/whoami`; the reviewer
reads a request in their region and gets 404 for one outside it; the claims analyst gets 404 for a
request; only the administrator lists users; the reviewer's approval queue is served; and with a
database, `/search` answers. An API that signs people in but lets them read everything fails three
of these (`test_smoke_catches_an_api_that_signs_people_in_but_lets_them_read_everything`).

## Traps, and how each is handled

| Trap | What would happen | Handled by | Test |
|---|---|---|---|
| Health check passes, every signed-in request fails | Wrong audience: all 7 signed-in checks 401; unreachable keys: all 7 503 | Candidate smoke test; preflight of issuer and keys | `TestBadReleasesNeverReachUsers`, `test_evaluate.py` |
| Another process answers on the port | The deploy reports the new release while the old one serves | Release in `/healthz`; preflight refuses a port that is not ours | `test_readiness_refuses_another_server_on_the_port`, `test_a_port_held_by_someone_else_is_refused_and_left_alone` |
| A pid file names someone else's process | `kill $(cat pid)` kills it | A pid is ours only if its command line is our launcher for this service and this state directory | `test_a_pid_file_naming_a_stranger_never_gets_it_killed` |
| A process ignores SIGTERM | The deploy waits forever, or two versions run | SIGTERM to the process group, SIGKILL after a grace period | `test_stop_pid_escalates_to_sigkill` |
| Running the command twice | Restart, downtime, or a second schema load | The unchanged path; `install` keeps a marked schema | `TestRunningItAgain`, `test_running_it_again_changes_nothing_and_keeps_decisions` (CI) |
| The deploy is killed half way | Orphans, two APIs, or a pointer to a release that is not running | Each step safe to repeat; orphan candidates cleared; pointer last | `test_drill.py`, six kill points |
| Two deploys at once | Each stops the other's processes | `flock` | `TestOneAtATime` |
| Approvals stored with the release | The new release starts with an empty queue | Data lives in `data/`, outside every release | `test_the_queue_and_the_ledger_outlive_the_release` |
| A release id reused for a different configuration | The rollback record is overwritten, and a rollback starts the wrong thing | `release_changed` for the release that serves or would be rolled back to | `test_a_release_id_cannot_be_reused_for_another_configuration` |
| A typo in the configuration | Silent default | Unknown keys and wrong types refused, `true` is not a port | `test_config.py` |
| A secret in the committed configuration | Credentials in git | Secret-like keys and `user:password@` in any value refused | `test_a_secret_in_the_file_is_refused` |
| A release id with `../` | Files written outside the state directory | Release ids are `[a-z0-9][a-z0-9._-]{0,63}`, checked again by the launcher | `test_release_ids_that_could_escape_a_folder_are_refused`, `test_the_launcher_refuses_a_path_as_a_release` |
| The admin database URL reaches the API | A process that can drop the schema serves the internet | The launcher's environment drops it, and every `DATABASE_`, `PG`, `OIDC_` and `DEPLOY_` variable | `test_the_children_do_not_inherit_credentials` |
| A secret on a command line | Readable by any user with `ps` | The launcher reads the secrets file itself; its arguments are service, state directory, release, port | `test_no_secret_leaves_the_secrets_file` |
| Secrets readable by others, or damaged | Leak, or a regenerated password under a running release | Refused with a code, never regenerated | `test_secrets_anyone_else_can_reach_are_refused`, `test_damaged_secrets_are_refused_not_regenerated` |
| The reset path on a live database | Every review decision deleted | `install` never drops; it refuses a schema without its mark | `test_install_refuses_a_schema_it_did_not_make` (CI) |

## Measured results

`python -m fde_lab.deploy.evaluate` runs six scenarios against the deploy and against a naive one
written for comparison: stop what the pid file names with `kill`, start, poll `/healthz` until it
answers 200, report success. The naive one runs the API only. Each scenario starts from a fresh
state directory with r1 serving. "Users fail" is the smoke test run afterwards, with tokens from
the identity provider, against whatever answers on the service port. Measured on synthetic data
and the simulated identity provider, on one machine:

| Scenario | Naive reports | Naive: what serves, users fail | This deploy reports | This deploy: what serves, users fail |
|---|---|---|---|---|
| A good release r2 | deployed | r2, 0 | deployed | r2, 0 |
| r2 with the wrong audience | deployed | r2, 7 of 7 signed-in checks (401) | `candidate_smoke_failed` | r1, 0 |
| r2 with a keys URL nothing answers | deployed | r2, 7 of 7 (503) | `preflight_keys_unreachable` | r1, 0 |
| The old process runs but its record is lost | deployed | **r1**, 0 | `preflight_port_in_use` | r1, 0 |
| The pid file names an unrelated process | deployed, **that process killed** | r2, 0 | deployed, that process alive | r2, 0 |
| The same release again | deployed, restarted | r1, 0 | unchanged, not restarted | r1, 0 |

The naive deploy reported success in all six. In two, users could not sign in at all; in one, the
release it reported was not the one serving.

Timings on the build machine (Apple M3, 16 GB, macOS 26.2), from the same run, ten swaps:

| | Seconds |
|---|---|
| First deploy (candidate, start, worker) | 1.19 |
| A swap, whole command, median and slowest of 10 | 1.48, 1.57 |
| Downtime in a swap, median and slowest of 10 | 0.63, 0.70 |
| Running the command again with nothing to change | 0.023 |

The downtime is from stopping the old API to the new one answering as its release. It is real:
one host with one service port has no second instance to serve meanwhile, and nothing listens on
the port in that window.

The kill drill (`test_drill.py`) runs the deploy as a real process and kills it with SIGKILL at
six points while replacing r1 with r2. What serves between the kill and the next run:

| Killed after | Serves until the command runs again |
|---|---|
| secrets, database, candidate checked | r1 (after the candidate, an orphaned candidate also runs) |
| old release stopped | nothing |
| new API checked, new worker started | r2, with the pointer still on r1 |

In every case, running the same command again ended with r2 serving and passing the smoke test,
exactly one API and one worker of ours, no candidate, and the pointer on r2. A kill during a first
deploy is repaired the same way.

## Proved in CI, not on this machine

The database half and real Keycloak cannot run here (Docker is not used on this machine). CI's
"One-command deploy" job starts Keycloak and Postgres from `infra/compose.yaml`, runs the one
command with the compose superuser's URL in `DEPLOY_ADMIN_DSN`, and then runs `tests/deploy_ci`
against what it deployed:

- the release serves, the schema carries its mark, and the smoke test passes including `/search`;
- all 15 synthetic users, with real Keycloak tokens, get their role from `/whoami` and exactly the
  requests the Day 1 oracle allows, for 20 requests each;
- the application role's password is the generated one; the Day 3 constant is refused;
- a review decision written as a reviewer survives running the command again (`unchanged`,
  `kept`) and a new release (`deployed`, `kept`);
- a release with the wrong audience is refused against real Keycloak, and the old one serves;
- last, `rebuild`, the reset path, deletes that decision, and both `install` and the deploy then
  refuse the schema it leaves (`schema_unrecognised`), with the old release still serving.

The mutation run below is local, so `pg.py` was not mutated: its SQL is held in place by the CI job
alone.

## What I changed after seeing results

1. **My evaluation's first run blamed the deploy for its own bug.** It reported that this deploy
   refused a new release because the port was taken, with r1 still serving after the scenario had
   stopped it, and two processes were left running after the run (I stopped them by pid). The
   evaluation built its state from the temporary path as given, `/var/folders/...`, while the
   configuration resolves it to `/private/var/folders/...`. The ownership check compares resolved
   paths, so the evaluation's own stop was correctly refused and did nothing. I fixed the
   evaluation, and it now raises if any scenario leaves a process behind. For real use the same
   rule means a state directory reached through a different symlink looks foreign: the deploy
   refuses with `preflight_port_in_use` rather than stopping anything.
2. **My first naive deploy was not naive enough.** It stopped the pid file's process with this
   module's own stop, which signals a process group. The unrelated process was not a group leader,
   so it survived, and the naive deploy looked safe. A script's `kill $(cat pid)` signals the pid.
   I changed the naive deploy to do that, and the unrelated process was killed.
3. **Damaged secrets raised a JSON error instead of a named refusal.** Found by the first run of
   `test_damaged_secrets_are_refused_not_regenerated`; now `secrets_unreadable`, and the file is
   left as it was.
4. **My first "release that cannot start" did start.** I used a negative seed, which the generator
   accepts. The test now takes the candidate port after preflight, so the candidate exits on bind.
   On macOS that needed `SO_REUSEADDR` (the earlier candidate leaves connections in `TIME_WAIT`),
   and the socket listens, because on Linux two sockets with that option may share a port nobody
   listens on. The Linux half was reasoned, not run here; CI runs it.
5. **When someone takes the port during a swap, which failure is reported depends on a race.**
   Either the new process exits on bind first (`process_exited`) or the stranger answers first
   (`another_server_answers`). Both refuse and both roll back; the test accepts either.
6. **The smoke test had no test that it catches missing authorisation.** Listing mutations before
   the run, I saw that removing the cross-region check would break nothing. I added a stand-in API
   that signs people in and lets everyone read everything, and the smoke test fails it on three
   checks.

7. **CI found that on Linux every process of ours looked foreign.** The first push failed in
   both Python jobs and the deploy job, each time with `preflight_port_in_use` while our own API
   held the port. Linux's `ps` (procps) cuts piped output to 80 columns, so the command line that
   proves a process is ours lost its state directory; and its `-a` leaves out session leaders,
   which our processes are, so the drill's process count saw none. macOS does neither, so nothing
   failed here. The deploy failed safe: it refused rather than stopping anything. Both `ps` calls
   now ask for unlimited width (`-ww`) and every process (`-A`, the same on both systems, unlike
   `-e`, which on macOS shows the environment), and a test now uses a 250-character state path.
   That test passes on macOS with or without the fix; only CI's Linux jobs hold the fix in place.
8. **One of my tests raced the worker.** Rerunning the suite after that fix, the data-survives
   test failed 2 times in 6 on its own: it read the heartbeat as soon as the ledger showed the
   second delivery, but the worker writes its heartbeat after the round. The test now waits for
   the heartbeat as well, and passed 8 times in 8. Nothing in the deploy changed.

## What it does not do

- **No cluster.** One host, plain processes, one service port, and the downtime above. A cluster
  gives a rolling update behind a service with no gap, restarts on crash (here a crashed API stays
  down until the command runs again, which repairs it), and resource limits. Day 11 builds the
  offline bundle; a cluster install needs kind or a real cluster to verify.
- **No image.** A release is a configuration over the installed code. Two releases with different
  code would need two installed versions side by side, and nothing here builds or pins them.
- **No schema migrations.** One schema version. `install` creates or keeps; a change to a table
  under a running release, the expand-and-contract problem, is not solved here.
- **Nothing supervises the processes.** No restart on crash, no log rotation, no alert. (Day 13:
  health and a stopped worker can now be read from `/ops/health` or a command, see
  [observability.md](observability.md). Still nothing restarts them or tells anyone.)
- **The approvals store is still SQLite on the host** (a Day 6 limit), and the claims ledger is
  the Day 6 stand-in. The worker's escalation runs on the host's clock.
- **The smoke test uses the password grant** with synthetic passwords. A real identity provider
  would give the deploy a client of its own with the client-credentials grant, or test users
  provisioned for the purpose.
- **The secrets file is a file.** Owner-only and never copied, but not a secrets manager, not
  encrypted at rest, and not rotated. Rotating the database password means a new value, `install`,
  and a restart, and nothing here does that.
- **The extractor (Day 7), the loader (Day 8) and the MCP server (Day 9) are not deployed.** They
  remain libraries with evaluations. Each needs a schedule or a port of its own, and the same
  checks as the API before it could be.
- **Downtime and timings are from one machine.** On a slower host every number above grows; the
  tests pin only their shape.

## What is simulated

| In this lab | At a real customer |
|---|---|
| Plain processes on one host, started by the deploy | Pods, units or services under a supervisor, behind a load balancer |
| A release is a configuration of the installed code | An image or package with a version, from a registry or an offline bundle (Day 11) |
| The stand-in identity provider, password grant for synthetic users | Okta or Azure AD; a deploy client of its own |
| Keycloak and Postgres from `infra/compose.yaml` in CI | The customer's identity provider and database, reached over their network |
| A secrets file in the state directory | The customer's secrets manager |
| The naive deploy in `evaluate.py` | Whatever script the customer runs today; it is written here to show the traps, not copied from anywhere |

## Tests and mutation check

175 new tests that need nothing but Python, so they run in both Python jobs: 174 in `tests/deploy`
and one for `/healthz` naming the release. The default run is now 1,319 tests. They start real
processes; the whole default run took 4 minutes on the build machine (2 before today). Seven more in
`tests/deploy_ci` run only in the "One-command deploy" job.

I broke the module in 84 ways and required `tests/deploy` and the auth API tests to fail for each:
in the configuration, unknown keys, each secret check, the words and the exceptions, types and
`true` as a number, both port bounds, ports that must differ, the URL rules, the release pattern,
the database section's checks, the environment name, the digest, ranges and relative paths; in
the state, the secrets file's mode when written and when read, its strength and type, the lock,
the state directory's mode and the check of it, and the temporary file's cleanup; in process
control, each part of the ownership check, the environment scrubbing, stopping without the
ownership check, zombies, the session, the port check, recording the pid, and the SIGKILL
escalation; in the checks, the release in readiness, failing fast on exit, the heartbeat's pid,
the issuer and the keys, each smoke check, the role check, the oracle's choice of request, the
token status and the raise; in the deploy, the candidate, the rollback, the unchanged path's smoke
test, worker and digest, the release-id guard, the port preflight, the orphan candidate, the
pointer, the lock, the history, stopping the old worker and API and the failed new one, and
`down`; in the launcher and worker, the data path, the heartbeat, delivery, the release id, the
release check, the audience and SIGTERM; `/healthz` and its environment variable; the stand-in
identity provider's password and client checks; and the evaluation's naive kill and users' view.

All 84 are caught. The first run caught 80. The four survivors were missing tests: a heartbeat
left by another process of the same release was accepted; a key published only for encryption
counted as a signing key; `down` was never shown to stop a candidate an interrupted deploy left;
and nothing showed that the worker finishes its round on SIGTERM and exits with 0 rather than
dying by the signal. Each now has a test, and a second run of those four caught all of them.
After each run every source file was byte for byte what it was before. `pg.py` was not mutated
(see "Proved in CI").

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.deploy.idp --port 8180 &          # the stand-in identity provider
python -m fde_lab.deploy up --config deploy/local.toml --release r1
python -m fde_lab.deploy status --config deploy/local.toml
python -m fde_lab.deploy up --config deploy/local.toml --release r2
python -m fde_lab.deploy down --config deploy/local.toml
python -m fde_lab.deploy.evaluate
pytest -q tests/deploy

# With Keycloak and Postgres (CI's "One-command deploy" job)
docker compose -f infra/compose.yaml up -d --wait postgres
docker compose -f infra/compose.yaml up -d keycloak    # then wait for the realm, as CI does
DEPLOY_ADMIN_DSN=postgresql://postgres:postgres@localhost:5432/fdelab \
  python -m fde_lab.deploy up --config deploy/ci.toml --release ci-1
DEPLOY_ADMIN_DSN=postgresql://postgres:postgres@localhost:5432/fdelab \
  REQUIRE_DEPLOY=1 pytest -m deploy -q
```
