# Day 11: air-gapped install

Acme's production cluster lives in a private data center with no direct internet egress
(assumption A9 in [discovery.md](discovery.md)). Day 10 deployed the assistant with one command
onto a host that could still install packages. Day 11 removes that: the assistant is carried in
as one archive, installed by a script that needs nothing but Python's standard library, and every
Python process it starts refuses to reach any address outside the customer's allow-list.

```bash
# On the build machine, with the network
python -m fde_lab.airgap bundle --out dist/fde-lab.tar.gz --config deploy/airgap.toml

# On the customer's host, with no network. The digest arrives by a separate channel.
sha256sum -c fde-lab.tar.gz.sha256        # or: shasum -a 256 -c on macOS
tar -xzf fde-lab.tar.gz install.py
python3 install.py fde-lab.tar.gz --sha256 <digest> --prefix /opt/fde-lab \
  --allow 10.20.0.0/16 --allow keycloak.acme.internal
/opt/fde-lab/current/venv/bin/python -m fde_lab.deploy up --config /etc/fde-lab/deploy.toml --release r1
```

**What is simulated.** There is no container image and no registry. An offline delivery for a
cluster is often images saved with `docker save` plus a chart; this bundle is the Python
environment those images would hold, because this lab cannot run Docker on the build machine
(the original plan says "offline image bundle"). The customer's host is this machine or a CI
runner. The out-of-band channel for the digest is simulated: in CI the digest file is built beside
the bundle. Air-gapped is proved in CI by a Linux network namespace with loopback only, not by a
real isolated network. The identity provider is the Day 10 stand-in. Everything else is real: the
archive, the installer, the virtual environment, the guard and the deploy it runs.

## How a bundle moves

```mermaid
flowchart LR
  B["Build machine: python -m fde_lab.airgap bundle"] --> Z["fde-lab.tar.gz and its sha256"]
  Z -- "carried in" --> H["Customer host, no network"]
  Z -. "digest, separate channel" .-> H
  H --> D{"sha256 of the archive equals the digest given?"}
  D -- "no" --> R1["refused; nothing written, archive never opened"]
  D -- "yes" --> M{"manifest first; built for this Python and platform; names, sizes, modes, caps"}
  M -- "no" --> R2["refused with a code; staging removed"]
  M -- "yes" --> X["each member: a regular file the manifest names, size and sha256 checked, written O_EXCL"]
  X --> V["venv without pip; one .pth: the bundle's lib on the path and the egress guard on"]
  V --> C{"the release's own Python, isolated: guard on from the policy file, every import, no pip, probe refused"}
  C -- "no" --> R3["refused; staging removed; current unchanged"]
  C -- "yes" --> S["lib read-only; staging renamed to releases/id; current swapped atomically"]
```

## What was built

- `airgap/bundle.py`: reads the installed metadata of `fde-lab[auth,db]` and walks its run-time
  requirements, markers evaluated for this interpreter: 21 third-party distributions. It copies
  their files, our package, the installer and checked example configuration into a tar.gz whose
  manifest lists every file with size, sha256 and mode. Members are sorted and carry a fixed time,
  owner and mode, and the gzip header has no time or name, so the same inputs give the same bytes.
  It refuses to build if any file contains our checkout's, the build environment's or the base
  interpreter's path (each holds the home folder on a person's machine), if a
  configuration holds a secret, or if the manifest is one the installer would refuse.
- `airgap/install.py`: the installer. Standard library only (an AST test and running it with
  `python -I -S` prove it). The digest is checked before the archive is opened. The archive is
  read member by member; `tarfile.extractall` is never used. Then a virtual environment without
  pip, a check run by the release's own interpreter, a read-only `lib/`, and an atomic switch of
  `current`. Running it again verifies the installed release against its manifest and rebuilds it
  if anything differs, keeping the damaged copy aside.
- `airgap/egress.py`: the guard. A `sys.addaudithook` hook that refuses a connection, a datagram,
  a lookup or a reverse lookup outside the policy before anything leaves the process, raising
  `EgressDenied` (a `PermissionError` with `EACCES`). Loopback is always allowed. A listed name
  may be looked up, but a connection must still go to an allowed network, so an internal name
  someone points at a public address stays closed.
- The deploy (Day 10) now records the interpreter a release runs on, resolved through `current`,
  names a host the policy refuses as `preflight_issuer_blocked_by_egress_policy` (or `keys_`),
  and refuses to start our code from an installed bundle with the guard off.
- A sixth CI job, "Air-gapped install", builds the bundle twice, requires the same bytes, then
  installs and deploys inside `unshare --net`.

## Design choices

**The digest is the trust anchor, and it is checked twice.** The operator checks it with the
operating system's own tool, so nothing from the archive runs before it is trusted, then the
installer checks it again before opening the archive. There is no signature: a signature needs a
verifier the customer already trusts, which on a host with nothing installed would be either the
same kind of script or a tool the customer chooses (`cosign`, `gpg`). The manifest checks are
defence in depth for the case the digest cannot cover: someone who controls both the archive and
the channel the digest travels on.

**The guard is turned on by the same line that makes our code importable.** The `.pth` file the
installer writes has two lines: the bundle's `lib/` (as a relative path, so a release can be
moved), then `import sys, fde_lab.airgap.egress as _g; _g.enforce_installed(sys.prefix)`. Python
runs it at start-up, before any of our code or any library. Started with `-S`, Python skips it
and cannot import our code at all. Someone can still put `lib/` on `PYTHONPATH` and use `-S`, so
the deploy and the service launcher also refuse to start from an installed bundle with the guard
off (`egress_guard_inactive`).

**A missing or damaged policy file means loopback only, never no guard.** A `.pth` line that
raises is printed and skipped by Python, which would leave the guard off with a message nobody
reads. `enforce_installed` never raises: on any problem it installs loopback only and reports the
source as `fallback_loopback_only`. The installer's check refuses any release whose guard did not
come from the policy file.

**The allow-list answers discovery question 8 either way.** "No internet" may mean no egress at
all, or egress through an allow-listed proxy. Both are a list here: the customer's internal
networks and names, plus the proxy's address if there is one. Nothing in the assistant needs the
internet, as measured below, so the default is loopback only.

**The policy is strict about what it accepts.** Networks must be written exactly (`10.20.0.1/16`
is refused as a likely typo), nothing broader than /8 for IPv4 or /32 for IPv6 (so `0.0.0.0/0`
cannot be typed by accident), no wildcard names, lower case only. IPv4 addresses written as IPv6
(`::ffff:8.8.8.8`) are judged as IPv4. A name given straight to `connect` is resolved by the hook
itself, after the lookup check, and every address it returns must be allowed.

**A release is now a bundle and a configuration.** Day 10 assumed the code was one installed
package; with bundles, `current` moves. The configuration now records the interpreter, with its
folder resolved (`releases/<id>/venv/bin/python`) and its file not (the file is a link to the base
interpreter, and resolving it would leave the bundle). The command line cannot set it. A rollback
starts the interpreter the earlier release recorded, which is the earlier bundle's code.

**`lib/` is read-only, so it has no bytecode cache.** Any file found there later that the manifest
does not name was put there by someone; with a writable `lib/`, Python's own `__pycache__` would
make that impossible to tell. The cost is measured below.

## Traps, and how each is handled

| Trap | What would happen | Handled by | Test |
|---|---|---|---|
| Copying the build machine's environment | Our code still imported from the build checkout; pip, pytest and ruff shipped; the build machine's paths in 1,821 files | A bundle made from the run-time closure only, refused if any file names a build path | `test_evaluate.py`, `test_nothing_in_the_bundle_names_the_build_machine` |
| A changed byte in transit | A corrupt or altered install | Digest before the archive is opened | `TestTheDigest` |
| `tarfile.extractall` on a hostile archive | `../`, absolute paths, links, devices written where they point | Only regular files the manifest names, names checked, `O_EXCL`, folder checked | `TestHostileBundles`, `TestStaging` |
| An archive claiming huge sizes | Disk filled before anything is checked | Caps on files, per-file and total size, checked from the manifest before reading | `test_a_manifest_that_is_wrong_is_refused`, `test_a_bundle_that_claims_too_much_in_total_is_refused` |
| A bundle built for another Python or platform | Native libraries fail at the first request, not at install | Refused at install with `wrong_python`, `wrong_platform`, `wrong_implementation` | `test_a_bundle_built_for_another_host_is_refused` |
| `pip` in the release | Anyone on the host can install anything into it | Created without pip; the check refuses a release where pip imports | `test_a_bundle_carrying_pip_is_refused` |
| A hotfix edited on the host, or a planted `sitecustomize.py` | Code nobody shipped runs, unseen | The next run verifies every file and the absence of others, rebuilds, keeps the damaged copy | `TestRunningItAgain` |
| A policy widened on the host | The air gap quietly opened | The next run compares the policy with the one given and rebuilds | `test_a_widened_policy_on_the_host_is_found` |
| A kill half way through an install | A half-written release in use | Work in `staging/`, cleared on the next run; the release appears by rename; `current` by atomic replace | `test_a_kill_at_any_step_is_repaired_by_running_it_again` |
| A lookup of an unlisted name | The customer's resolver forwards it: a way out by DNS | Lookups refused before the resolver is asked | `TestLookups`, `test_lookups_datagrams_and_every_way_to_connect_are_refused` |
| An internal name pointed at a public address | A connection out through an allowed name | Every resolved address must be in an allowed network | `test_a_listed_name_pointed_at_a_public_address_stays_closed` |
| A new bundle under the same release id | `unchanged`, and the old code keeps serving | The interpreter is part of the release | `test_a_new_bundle_is_a_new_release_and_the_old_one_stays_for_a_rollback` |
| The issuer outside the policy | `preflight_issuer_unreachable`: the operator looks for a server that is down | `preflight_issuer_blocked_by_egress_policy` | `test_a_host_the_policy_refuses_is_named_as_such` |
| Our code started without the guard | Our code runs unguarded | `egress_guard_inactive` from the deploy and the launcher | `test_our_code_put_on_the_path_by_hand_without_the_guard_refuses_to_run` |

## Measured

### What the system tries to reach, before any guard existed

Before writing the guard I recorded every `socket.connect`, lookup and reverse lookup made by
every Python process in the full default test run on the Day 10 code (1,319 tests, which start
real API, worker and identity provider processes), with an audit hook loaded into each process
through `sitecustomize`:

| Destination | Count |
|---|---|
| connect to 127.0.0.1 | 3,242 |
| connect to ::1 | 2 |
| lookup of `127.0.0.1` | 3,240 |
| lookup of `localhost` | 2 |
| reverse lookup of 127.0.0.1 | 23 |
| anything else | 0 |

Nothing in our code or in the 21 libraries tried to leave the machine, including
`opentelemetry-api`, which fastapi and starlette now pull in. So the guard is not a fix for a
leak that exists. It keeps the next one (an update check, telemetry, a keys URL typed with a
public host) from leaving silently, and it turns it into a named refusal.

### The bundle against copying the environment

`python -m fde_lab.airgap.evaluate` measures both on one machine. The naive way is to copy the
build environment's site-packages and put it on the path. Measured on the build machine (Apple
M3, 16 GB, macOS 26.2, Python 3.11.7), synthetic data only:

| | Naive copy of site-packages | Bundle |
|---|---|---|
| Files | 3,978 | 846 |
| Size | 86.7 MB | 40.8 MB unpacked, 12.1 MB as the archive |
| Development tools carried | pip, pytest, ruff, httpx | none |
| Files naming the build machine's paths | 1,821 | 0 |
| Our code imported from | the build machine's checkout | the release |
| Lookup of an unlisted name | sent to the resolver (`gaierror`) | refused (`EgressDenied`) |
| Connection to 192.0.2.1 | sent, timed out | refused (`EgressDenied`) |
| A file of ours changed on the host | nothing notices | found on the next run, release rebuilt, intact after |
| Same bytes from a second build | no build step | yes |

The 1,821 files that name the build machine in the naive copy are 1,819 bytecode files that
record where they were compiled, the editable install's `.pth`, which points at the checkout on
the build machine, and its `direct_url.json`. The naive copy's lookup reached the resolver (it
answered `gaierror` for a `.invalid` name) and its connection timed out, which means the packet
was sent. The bundle refused both with `EgressDenied`.

Timings, same machine:

| | First run | Final run |
|---|---|---|
| Build the bundle | 2.29 s | 5.75 s |
| Install | 5.98 s | 7.92 s |
| Run the install again, nothing to do | 0.068 s | 0.19 s |
| Import the API, median of 5: bundle, build environment | 0.41 s, 0.21 s | 0.74 s, 0.38 s |

Both runs are the same code apart from the two removals in finding 6. The final run took about
twice as long throughout, the build environment's start-up included, so the machine was busier;
I report both rather than pick one. In both, starting from the bundle costs about twice as long
as from the build environment, because the read-only `lib/` gets no bytecode cache.

The install is slow on macOS for a reason outside this code. Importing a native library that was
just written to disk is slow the first time: in a fresh copy of a release, `import psycopg` took
3.76 s the first time and 0.09 s the second, and `cryptography` 0.75 s then 0.04 s. Most of the
install is the check paying that once. On Linux in CI the
whole namespace run, install and deploy included, took 7.53 s (below).

### With no network at all (CI)

The "Air-gapped install" job runs on an Ubuntu runner. It builds the bundle twice and requires
identical bytes (`cmp`) and a matching `sha256sum -c`. Then, in a namespace made by
`sudo unshare --net` with only `lo` up, as the runner user, `pytest -m airgap` requires:

- a connection to a public address from `python -I -S`, where nothing of ours runs, fails with
  `ENETUNREACH`, and a lookup fails: the kernel refuses, not our code;
- `pip download fastapi` fails and downloads nothing: the usual install cannot work here;
- the bundle installs with `python -I -S install.py`, the guard on from the policy file;
- inside the release, the same connection is refused by the guard first (`EgressDenied`,
  `EACCES`);
- the stand-in identity provider and the Day 10 deploy run from the bundle, `deploy up` ends
  `deployed`, and both the API and the worker run on the release's own interpreter.

Result, CI run 50345017620 on commit a3a5e53 (Ubuntu runner, Python 3.12): both builds gave the
same 12,727,520-byte archive (863 files, 21 distributions) and `sha256sum -c` passed; inside the
namespace `ip -brief address` showed `lo` alone; all 5 tests passed in 7.53 s, which includes the
install, the deploy and stopping it. The first push (run 50343277358) failed this job and both
Python jobs before any of this ran, at the build; see finding 8.

## What the tests found, and what I changed after seeing results

1. **A new bundle did not replace the running code.** I suspected it from how `current` works,
   and measured before changing anything: with r1 serving from bundle A, I installed bundle B
   (`current` moved) and ran `deploy up --release r1` again. It reported `unchanged`, and the API
   was the same process, started before the install. Processes start through `current`, so a
   restart would also have mixed code: modules imported late would come from the new bundle. The
   release now records its resolved interpreter, so the same id is refused as `release_changed`
   while r1 keeps serving, a new id deploys on bundle B, and r1's record still names bundle A for
   a rollback. The first version set the interpreter in the command only; the Day 10 kill drill
   then failed, because the test builds releases in-process. Setting it where the configuration
   is parsed fixed that without changing any Day 10 test.
2. **A host refused by the policy looked like a host that was down.** With the issuer outside the
   policy, the deploy said `preflight_issuer_unreachable: URLError`. It now says
   `preflight_issuer_blocked_by_egress_policy`, and the keys URL the same way.
3. **The refusal carried no errno.** Found when I first ran the CI-only tests on this machine,
   without the namespace: `EgressDenied` had `errno` `None`, so code that looks at `errno` would see
   no reason. It now carries `EACCES`, as the kernel's refusal would.
4. **libpq opens its own sockets, and the guard does not see them.** I wrote a test to find out:
   `psycopg.connect("host=192.0.2.1 ...")` under the guard timed out (`ConnectionTimeout`), so
   libpq sent the packet. With a host name instead, psycopg resolves it
   in Python first, and the guard refuses that lookup. I kept both as tests of what is true, not
   as a fix: the database host must be allowed by the network itself, which is the point of the
   CI namespace.
5. **The installer's check was 5.6 of the 5.9 seconds of an install, and I first suspected our
   imports.** The check script ran in 0.6 s against an installed release; the slow part was the
   first import of new native files (above). I changed nothing in the check for that. I did move
   the policy check before every other import, so a bad `--allow` is refused in under a second
   instead of after the slow imports.
6. **Listing mutations before the run showed checks no test could reach.** The `*` check in host
   names and the leading `/` check in archive paths can never fire, because the host name pattern
   and the top-level folder check already refuse those; I removed both. Others were real but
   untested: a backslash or NUL inside a path, a path component over 255 characters, a link left
   in the staging folder, the execute bit on native libraries, the build's own manifest check,
   and the early policy refusal. Each now has a test.
7. **The tests were slow, and that changed the tests, not the code.** The first full run of the
   installer tests took 5 minutes. Hostile archives were rewritten at gzip level 9 (4.6 s each);
   they now use level 1. Tests that need an installed release copy one installed once (a release
   is relocatable) instead of installing again.

8. **CI refused every bundle, and the cause was my marker, not a leak.** The first push failed
   in both Python jobs and the air-gapped job with `build_path_in_bundle` on
   `pydantic_core-2.50.5.dist-info/sboms/pydantic-core.cyclonedx.json`. CI installs the newest
   versions, and pydantic-core 2.50.5 (2.50.1 here) ships an SBOM. My markers were the home
   folder, the environment and the base interpreter. On a runner the home folder is
   `/home/runner`, and I expect the SBOM names its own build folder under the same home on
   pydantic's runners; the log does not show which marker matched, so that part is my reading.
   The home folder alone says nothing about who built a bundle there. The markers are now our
   checkout, the environment and the base interpreter, which on this machine each contain the
   home folder, so the count above (1,821 for the naive copy, 0 for the bundle) is unchanged,
   rechecked after the change. A test now requires that another machine's build folder under a
   home is not a leak. Nothing in the bundle changed for this; the build is no longer refused.

## Tests and mutation check

236 new tests that need nothing but Python, so they run in both Python jobs: 92 for the guard,
18 for the bundle, 107 for the installer, 13 for the deploy from a bundle and 6 for the
evaluation. The default run is now 1,555 tests. Five more in `tests/airgap_ci` run only in the
"Air-gapped install" job, inside the namespace. No Day 10 test changed.

I broke the code in 118 ways and required the chosen tests to fail for each: in the guard, the
loopback range, both minimum prefixes, strict networks, the comparison with the minimum, the
policy's shape, blanks, case, IPv4 written as IPv6, the zone id, trailing dots and case in
names, passive and wildcard lookups, `localhost`, Unix sockets, `all` against `any` for resolved
addresses, an empty resolution, the lookup check before a connect resolves, each audit event,
each reverse lookup, `sendmsg` on a connected socket, a second install, the fallback, the
exceptions it catches, the errno, and both halves of the refusal to run unguarded; in the
installer, the digest and its format, each part of the name check, the top-level folders, modes,
the target, the caps on files, sizes and the total, size types, digests in the manifest, its
required contents and import names, the manifest's place and size, member types, unnamed and
repeated members, sizes, the folder check, `O_EXCL`, file digests, modes on disk, missing files,
unreadable archives, pip, the activation scripts, the guard line, the early policy exit, each
check and judgement, read-only `lib/`, a check that crashes, each finding of the verification,
the unchanged path, clearing staging, moving `current`, keeping the damaged copy, the lock, the
kill points and cleaning up after a failure; in the builder, dropped metadata, bytecode, scripts
outside site-packages, time, owner, order, the build-path refusal and its list, configuration
checks, markers, the build's own manifest check, duplicate paths, the digest file, a lost file,
the gzip time and our own distribution; in the evaluation, where the bundle's probe runs and the
naive copy's tools; and in the deploy, the interpreter in the configuration, its resolution both
ways, the launch command, the API and the worker starts, and both halves of naming a refusal,
and the guard check in the deploy and in the launcher.

The first run caught 113. Of the five survivors, two showed code that did nothing (the zone-id
strip, which `ipaddress` already ignores, and a `__pycache__` filter the `.pyc` filter already
covers), and I removed it. Three were missing tests: two parts of the name check (`..` and the
255-character limit) were held only by later defences, so a test of the name check on its own
was added, and nothing made the release's check itself crash, so a bundle whose guard module
raises on import now must be refused. A second run of those three caught all of them. After CI's finding 8 I mutated the changed
marker list twice more (without the checkout, without the base interpreter) and once the other
way (with `/home/runner` added); all three were caught, 121 in all. After
every run each source file was byte for byte what it was before.

## Run it

```bash
pip install -e ".[dev]"
python -m fde_lab.airgap bundle --out dist/fde-lab.tar.gz --config deploy/airgap.toml
(cd dist && sha256sum -c fde-lab.tar.gz.sha256)
tar -xzf dist/fde-lab.tar.gz -C /tmp install.py
python3 -I -S /tmp/install.py dist/fde-lab.tar.gz --sha256 "$(cut -d' ' -f1 dist/fde-lab.tar.gz.sha256)" \
  --prefix /tmp/fde-lab --allow 10.20.0.0/16
/tmp/fde-lab/current/venv/bin/python -m fde_lab.deploy.idp --port 8180 &
/tmp/fde-lab/current/venv/bin/python -m fde_lab.deploy up --config deploy/local.toml --release r1
python -m fde_lab.airgap.evaluate
pytest -q tests/airgap

# CI's "Air-gapped install" job, on Linux
sudo unshare --net -- bash -c 'ip link set lo up && exec sudo -u "$SUDO_USER" env PATH="$1" \
  REQUIRE_AIRGAP=1 AIRGAP_BUNDLE=dist/fde-lab.tar.gz python -m pytest -m airgap -q' bash "$PATH"
```

## What this does not do

- **The guard is not a sandbox.** It sees Python's socket module only. libpq (measured above),
  any other C library with its own sockets, `ctypes`, a subprocess such as `curl`, and a Python
  started with `-S` go around it, and code running in the process could defeat it. It catches our
  code and our libraries reaching out by accident. The control is the customer's network: a
  firewall or network policy that denies egress. CI proves the bundle needs nothing more than
  loopback; it does not test any customer's firewall.
- **No images, no cluster.** A cluster install would carry images and a chart, load them into a
  private registry, and set a network policy that denies egress. None of that is built or
  verified here (Day 10's limits stand).
- **One platform per bundle.** A bundle runs only where it was built: same Python minor version,
  same platform string. The build machine's bundle is macOS arm64; CI builds and proves a Linux
  x86-64 one. A customer on another platform needs a build machine of that platform.
- **No signature, and no software bill of materials beyond the manifest.** The manifest lists
  each distribution and version and the commit, but no licences or vulnerability data. Licence
  files the distributions ship are carried in the bundle as they are.
- **The Python interpreter itself is not in the bundle.** The host must have the same CPython
  minor version. Many hardened hosts do not; carrying an interpreter is the next step.
- **The out-of-band digest is a process, not code.** If the archive and the digest arrive by the
  same channel, an attacker who controls it can send both, and the manifest checks only stop
  malformed archives, not well-formed malicious code.
- **Old releases are kept forever.** Nothing prunes `releases/` or the damaged copies.
- **Start-up is slower without bytecode** (measured above), on every process start.

## What is simulated

| In this lab | At a real customer |
|---|---|
| A Python environment in a tar.gz | Images saved with `docker save` or an OCI layout, plus a chart, loaded into a private registry |
| The digest file built beside the bundle in CI | A digest or signature delivered by a separate channel, checked by the customer's own tooling |
| `unshare --net` with loopback only, on a CI runner | The customer's isolated network and its egress firewall |
| This machine and CI runners as the customer's host | A hardened host image the customer controls, often without the same Python |
| The Day 10 stand-in identity provider, inside the namespace | The customer's identity provider on their internal network |
| The naive copy in `evaluate.py` | Whatever a team under deadline does; written here to show the traps, not copied from anywhere |
