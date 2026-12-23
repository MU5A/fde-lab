# Runbook: the pre-authorization assistant

For the IT operations team at Acme Health Plan (fictional). It covers one host, installed by
`python -m fde_lab.deploy`. Every command here is run by a test, and the entries marked
**Drilled** were used to repair a deployment that was broken on purpose (see docs/handoff.md).

Set these first. `RELEASE` is the release that should serve: `status` shows it as `current`, and
`history.jsonl` in the state directory holds the last ones if `current` is empty.

```
CONFIG=/path/to/the/deployment.toml
STATE=/the/state_dir/named/in/that/file
RELEASE=r1
```

Use the same `python` every time. On an installed bundle that is `current/venv/bin/python` under
the install folder. A release records its interpreter, so another one is refused as
`release_changed`.

## What is wrong?

Three commands. None of them changes anything, and none needs a token.

```bash
python -m fde_lab.deploy status --config "$CONFIG"
python -m fde_lab.observe health --config "$CONFIG"
python -m fde_lab.handoff runbook
```

1. `status`: `api` and `worker` should both name the release. `null` means not running. A name means
   the process exists, not that it works: a frozen process still has a name here.
2. `health`: exit code 0 is ok, 1 a warning, 2 critical, 3 too little data or records that cannot be
   read. Look for signals whose status is `warn` or `critical`.
3. `runbook <code>` prints the entry for a signal or an error code from any of these commands.

An answer from `/healthz` proves only that the API process answers. Do not use it alone. An
administrator can also open `/admin` on the service and paste a token, which shows the same signals
with the entries that apply. It is served by the API, so when the API is down use the commands.

**Before you run `up` as a repair, read the entry.** For some faults the cause has to be fixed first.

## Incidents

### api-down: The API does not answer

Shows as: `api`, `api_null`, `http_errors`

**Drilled**, for a killed API and for a frozen one. Users get no answer, or errors. Recorded decisions
are safe. A person whose decision got no answer should look at the case again: it may have been saved.

```bash
python -m fde_lab.deploy up --config "$CONFIG" --release "$RELEASE"
```

Then: `result` is `deployed`. A frozen API takes longer to replace than a dead one, because it is
given time to stop. If it happens again, read the API's log (see `read-logs`).

### worker-stopped: The worker has stopped or hangs

Shows as: `worker_null`, `worker`, `undelivered`, `not_escalated`

**Drilled**, for a killed worker and for a frozen one. Reviewers can still decide. Decisions are saved
but do not reach the claims system, and overdue cases are not passed to the medical directors.

If the worker's log names the claims system, use `claims-unreachable` instead.

```bash
tail -n 20 "$STATE/logs/worker-$RELEASE.log"
python -m fde_lab.deploy up --config "$CONFIG" --release "$RELEASE"
```

Then: `result` is `worker_restarted`, the API was not touched, and `health` no longer lists
`worker`. Waiting decisions are sent within a few rounds, once each.

### claims-unreachable: The claims system cannot be written to

Shows as: `worker_failed`, `rolled_back_without_worker`

**Drilled.** The worker stops when it cannot deliver. **First** restore access to the claims system
(in this lab, the ledger file in `$STATE/data`). Until then this command answers `worker_failed` and
the API carries on without a worker. An upgrade started now would end in `rolled_back_without_worker`:
do not upgrade until this is fixed.

```bash
python -m fde_lab.deploy up --config "$CONFIG" --release "$RELEASE"
```

Then: `health` lists neither `worker` nor `undelivered`. Nothing is lost while it is down.

### sign-in-down: Users cannot sign in

Shows as: `preflight_issuer_unreachable`, `preflight_issuer_blocked_by_egress_policy`, `preflight_issuer_mismatch`, `preflight_keys_unreachable`, `preflight_keys_blocked_by_egress_policy`, `preflight_no_signing_keys`, `candidate_no_token`, `identity_provider_unavailable`

**Drilled**, for an identity provider that is down. **No health signal shows this.** People already
signed in may carry on until their token expires, so the first sign is a call from a user.

This command tells you what the deployment sees, and refuses to change anything while the identity
provider is wrong:

```bash
python -m fde_lab.deploy up --config "$CONFIG" --release "$RELEASE"
```

Then: hand `preflight_issuer_unreachable` or `preflight_keys_unreachable` to the identity team.
`issuer_mismatch` means the `issuer` in the configuration is not exactly what the provider calls
itself. `blocked_by_egress_policy` means the host is missing from the install's `--allow` list.

### records-unreadable: Health cannot read its records

Shows as: `records_unreadable`, `health_unavailable`

`health` prints `file`, and each file has its own entry. Moving the wrong one aside loses decisions.

| `file` | Entry |
|---|---|
| telemetry | telemetry-damaged |
| claims-ledger | claims-unreachable |
| approvals | approvals-damaged |

```bash
python -m fde_lab.observe health --config "$CONFIG" || true
```

### telemetry-damaged: The measurements are damaged, but users can work

Shows as: `telemetry_dropped`

**Drilled.** Use this only when `health` says `"file": "telemetry"`. Requests are still answered and
decisions still saved. This moves the measurements aside, and new ones start with the next request.

A few dropped rows on their own mean a full or slow disk: check the disk, and move nothing.

```bash
mkdir -p "$STATE/damaged"
mv "$STATE"/data/telemetry.sqlite* "$STATE/damaged/"
```

Then: `health` prints a report again, and it will not be green. `telemetry_dropped` and
`unmeasured_cases` stay until the cases from before the damage are older than the 14-day window. That
is the truth: those cases can no longer be measured.

### approvals-damaged: The approvals file is damaged

Shows as: `candidate_process_exited`

**Drilled, and there is no repair.** `health` says `"file": "approvals"`. The approvals file holds every case and every person's decision,
and nothing backs it up. Do not delete it and do not start with an empty one: that would hide which
decisions were lost. Stop the service, keep the files, and call the vendor and the medical director.

`candidate_process_exited` has other causes. Read the candidate's log first
(`$STATE/logs/api-candidate-$RELEASE.log`); this entry is for `file is not a database` or
`malformed`.

```bash
python -m fde_lab.deploy down --config "$CONFIG"
mkdir -p "$STATE/damaged"
cp -p "$STATE"/data/approvals.sqlite* "$STATE"/data/claims-ledger.sqlite* "$STATE/damaged/"
```

Then: the claims ledger still holds every decision that was delivered.

### release-refused: A new release was refused

Shows as: `candidate_smoke_failed`, `candidate_not_ready`, `candidate_another_server_answers`, `rolled_back`, `release_changed`

The old release still serves, so there is no hurry. `candidate_smoke_failed` names each check that
failed. `release_changed` means the release id was already used with another configuration or
another interpreter: choose a new id.

```bash
python -m fde_lab.deploy status --config "$CONFIG"
```

Then: fix the configuration and run `up` again with the same new id.

### nothing-serves: A deploy left nothing running

Shows as: `rollback_failed`, `failed_nothing_serves`

The most urgent entry. The new release failed and the old one could not come back. The usual cause is
another program on the service port.

```bash
tail -n 5 "$STATE/history.jsonl"
python -m fde_lab.deploy up --config "$CONFIG" --release "$RELEASE"
```

Then: if it says `preflight_port_in_use`, find out what holds the port before trying again.

### deploy-blocked: The deploy refuses to start

Shows as: `config_refused`, `deploy_in_progress`, `preflight_port_in_use`, `state_dir_writable_by_others`, `secrets_readable_by_others`, `secrets_owned_by_someone_else`, `secrets_unreadable`, `secrets_too_weak`, `admin_dsn_missing`, `database_unreachable`, `schema_unrecognised`, `schema_other_version`

Nothing was changed, and what served still serves. `config_refused` names the key. `deploy_in_progress` means another `up` or
`down` is running: wait for it. `admin_dsn_missing` names the environment variable to set. The
codes that start with `secrets` mean the file was opened to others or damaged: never delete it to get past this,
because the database has the password that is in it. The codes that start with `schema` mean the database was not made
by this version: call the vendor.

```bash
python -m fde_lab.deploy status --config "$CONFIG"
```

Then: run `up` again once the named cause is fixed.

### audit-problem: The audit found a decision that does not add up

Shows as: `audit_problems`, `audit_unattributed`

Treat it as a security incident, not a fault. It can mean an approval at or above the threshold with
no person behind it, or a ledger entry with no decision. Do not repair anything. Keep the state
directory as it is, and call the medical director and the security contact.

```bash
python -m fde_lab.observe health --config "$CONFIG" || true
```

### people-not-machines: A signal about the work, not the service

Shows as: `traffic`, `overrides`, `overdue_with_directors`, `answers_rejected`, `model_failures`, `latency_p95`, `unmeasured_cases`

Restarting will not help. `traffic`: ask the region whether requests stopped at their end. `overrides`
and `overdue_with_directors`: tell the reviewer team lead. The model signals: call the vendor. In
this version triage is not deployed, so cases created by hand count as `unmeasured_cases`.

```bash
python -m fde_lab.observe health --config "$CONFIG" || true
```

## Routine tasks

### upgrade: Install or upgrade a release

Give every release a new id. A bad release is refused while the old one serves. A good one costs a
short gap in service.

```bash
python -m fde_lab.deploy up --config "$CONFIG" --release "$RELEASE"
```

To go back, run the same command with the old id and the old configuration.

### stop: Stop the service

Data, secrets and releases are kept. `up` starts it again.

```bash
python -m fde_lab.deploy down --config "$CONFIG"
```

### read-logs: Collect logs for the vendor

The logs carry no secret, note or question. Read them before sending them anyway.

```bash
tail -n 50 "$STATE"/logs/*.log
tail -n 20 "$STATE/history.jsonl"
```

### user-access: Give or remove access

Access comes from groups in your identity provider. Nothing is stored here. A user needs exactly one of
these; with two that disagree they are refused.

| Group | Role |
|---|---|
| `acme-um-reviewers-north`, `-coast`, `-central` | Reviewer for that region |
| `acme-medical-directors` | Medical director, every region |
| `acme-claims-analysts-north`, `-coast`, `-central` | Claims analyst for that region |
| `acme-it-admins` | Administrator: this page, health and users, no clinical records |

A change takes effect when the user's current token expires.

### change-the-prompt: Change what the model is asked

Not possible from this runbook. The prompt is part of the code, so a change is a new bundle from the
vendor, installed as a new release.
