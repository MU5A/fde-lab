"""One command: `python -m fde_lab.deploy up --config deploy/local.toml --release r1`.

The order, and why:

1. Take the lock. Two deploys interleaving would each stop the other's processes.
2. Check the configuration, the state directory and the identity provider before touching
   anything that runs.
3. Install the database without dropping anything (`pg.install`), if the release has one.
4. If this release already serves, with the same configuration, passes readiness and the smoke
   test, and its worker is beating: change nothing. If only the worker is not, restart the worker
   and leave the API alone. Running the command twice is safe, and a second run repairs whatever
   the first left half done.
5. Start the new release on the candidate port and smoke-test it there, while the old release
   keeps serving. Most bad releases stop here, at no cost to users.
6. Swap: stop the old release, start the new one on the service port, check it again. The gap
   between the two is downtime, and it is measured and recorded.
7. If anything fails after the old release stopped, start the old release again and check it.
8. Start the worker, wait for its first round, then move the pointer to the new release.

Every step that can be interrupted is safe to repeat, and the drill in tests/deploy kills the
deploy at each of them.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import process
from .checks import (
    CheckFailed,
    answers,
    heartbeat_fresh,
    identity_provider,
    smoke,
    wait_heartbeat,
    wait_ready,
)
from .config import DeployConfig
from .state import State, StateError

Fault = Callable[[str], None]


def no_fault(_point: str) -> None:
    return None


def kill_at_from_env(point: str) -> None:
    """For the drill: SIGKILL this process at the named point, as a power cut or OOM kill would."""
    if os.environ.get("FDE_DEPLOY_KILL_AT") == point:
        os.kill(os.getpid(), 9)


class DeployError(RuntimeError):
    """The deploy did not finish. `code` says how it ended; `serving` says what serves now."""

    def __init__(self, code: str, detail: str = "", serving: str | None = None):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.serving = serving


@dataclass
class Outcome:
    release: str
    result: str  # "deployed" | "unchanged" | "worker_restarted"
    previous: str | None = None
    database: str | None = None
    timings: dict = field(default_factory=dict)


def _admin_dsn(config: DeployConfig) -> str:
    assert config.database is not None
    value = os.environ.get(config.database.admin_url_env)
    if not value:
        raise DeployError("admin_dsn_missing", config.database.admin_url_env)
    return value


def preflight(config: DeployConfig, state: State) -> None:
    try:
        identity_provider(config)
    except CheckFailed as exc:
        raise DeployError(f"preflight_{exc.code}", exc.detail) from exc
    if config.database is not None:
        _admin_dsn(config)
    live = state.running("api")
    live_is_ours = live is not None and process.is_ours(live["pid"], state, "api")
    if not live_is_ours and not process.port_free(config.host, config.port):
        raise DeployError("preflight_port_in_use", f"port {config.port} is held by another process")
    # A candidate left by an interrupted deploy is ours to clear; anything else on the port is not.
    process.stop(state, "api", slot="candidate")
    if not process.port_free(config.host, config.candidate_port):
        raise DeployError("preflight_port_in_use", f"port {config.candidate_port} is held")


def _api_unchanged(config: DeployConfig, state: State) -> bool:
    current = state.current()
    if current != {"release": config.release, "digest": config.digest()}:
        return False
    if process.running_release(state, "api") != config.release:
        return False
    # One quick question first. A frozen API answers nothing, and the smoke test would wait out
    # its timeout once per check while users wait too.
    if not answers(config, config.port):
        return False
    try:
        smoke(config, config.port)
    except CheckFailed:
        return False
    return True


def _worker_beating(config: DeployConfig, state: State) -> bool:
    """A process that exists is not a worker that works: a frozen one keeps its pid."""
    if process.running_release(state, "worker") != config.release:
        return False
    return heartbeat_fresh(config, state)


def _start_api(config: DeployConfig, state: State, port: int, slot: str) -> float:
    """Start the API, wait until it answers as this release, smoke-test it. Returns when it
    first answered (monotonic), which is when users could reach it again."""
    admin_env = config.database.admin_url_env if config.database else None
    started = process.start(
        "api", state, config.release, port, slot=slot, admin_url_env=admin_env, python=config.python
    )
    try:
        wait_ready(config, started, port)
        ready_at = time.monotonic()
        smoke(config, port)
    except CheckFailed:
        process.stop(state, "api", slot=slot)
        raise
    return ready_at


def _start_worker(config: DeployConfig, state: State) -> None:
    if not config.approvals:
        return
    admin_env = config.database.admin_url_env if config.database else None
    started = process.start(
        "worker", state, config.release, None, admin_url_env=admin_env, python=config.python
    )
    try:
        wait_heartbeat(config, state.heartbeat(), started)
    except CheckFailed:
        process.stop(state, "worker")
        raise


def _bring_back(previous: DeployConfig | None, state: State) -> tuple[str | None, str]:
    """Start the previous release again on the service port. Returns what serves, if anything, and
    how the rollback ended. An API whose worker cannot start is kept: decisions are saved and wait
    for a worker, which is better for users than no answer at all."""
    if previous is None:
        return None, "failed_nothing_serves"
    try:
        _start_api(previous, state, previous.port, "live")
    except (CheckFailed, OSError):
        process.stop(state, "api")
        return None, "rollback_failed"
    try:
        _start_worker(previous, state)
    except (CheckFailed, OSError):
        process.stop(state, "worker")
        return previous.release, "rolled_back_without_worker"
    return previous.release, "rolled_back"


def up(config: DeployConfig, *, fault: Fault = kill_at_from_env) -> Outcome:
    state = State(config.state_dir)
    state.prepare()
    with state.lock():
        begin = time.monotonic()
        try:
            outcome = _up(config, state, fault)
        except DeployError as exc:
            state.append_history(
                {"release": config.release, "outcome": exc.code, "serving": exc.serving}
            )
            raise
        outcome.timings["total_s"] = round(time.monotonic() - begin, 3)
        state.append_history(
            {
                "release": config.release,
                "outcome": outcome.result,
                "serving": config.release,
                "timings": outcome.timings,
            }
        )
        return outcome


def _up(config: DeployConfig, state: State, fault: Fault) -> Outcome:
    # Nothing below this line until the swap stops what serves, so a refusal must say it still does.
    before = process.running_release(state, "api")
    try:
        secrets = state.secrets()
    except StateError as exc:
        raise DeployError(exc.code, serving=before) from exc
    fault("after_secrets")
    try:
        preflight(config, state)
    except DeployError as exc:
        raise DeployError(exc.code, exc.detail, serving=before) from exc
    current = state.current()
    previous_spec = state.release_spec(current["release"]) if current else None
    previous = DeployConfig.from_spec(previous_spec) if previous_spec else None
    serving = process.running_release(state, "api")

    database = None
    if config.database is not None:
        from .pg import DatabaseRefused, install

        try:
            database = install(_admin_dsn(config), config.seed, secrets["db_app_password"])
        except DatabaseRefused as exc:
            raise DeployError(exc.code, serving=serving) from exc
    fault("after_database")

    if _api_unchanged(config, state):
        if not config.approvals or _worker_beating(config, state):
            return Outcome(config.release, "unchanged", config.release, database)
        # The API serves its users, so a repair must not take it from them. If what stops the
        # worker is still wrong, the swap below would fail and leave nothing serving.
        process.stop(state, "worker")
        try:
            _start_worker(config, state)
        except CheckFailed as exc:
            raise DeployError(
                "worker_failed", f"{exc.code}: {exc.detail}", serving=config.release
            ) from exc
        return Outcome(config.release, "worker_restarted", config.release, database)

    # A release id names one configuration. Reusing the id of the release that serves, or the
    # one a rollback would return to, for a different configuration would overwrite the record
    # the rollback starts from.
    stored = state.release_spec(config.release)
    in_use = {serving, current["release"] if current else None}
    if (
        stored is not None
        and config.release in in_use
        and DeployConfig.from_spec(stored).digest() != config.digest()
    ):
        raise DeployError("release_changed", config.release, serving=serving)

    state.save_release(config.release, config.spec())
    timings: dict = {}

    # 5. The candidate, beside the release that serves.
    t = time.monotonic()
    try:
        _start_api(config, state, config.candidate_port, "candidate")
    except CheckFailed as exc:
        raise DeployError(f"candidate_{exc.code}", exc.detail, serving=serving) from exc
    fault("after_candidate")
    process.stop(state, "api", slot="candidate")
    timings["candidate_s"] = round(time.monotonic() - t, 3)

    # 6. The swap. From here a failure means bringing the previous release back.
    down_at = time.monotonic()
    process.stop(state, "worker")
    process.stop(state, "api")
    fault("after_old_stopped")
    try:
        answered_at = _start_api(config, state, config.port, "live")
        # From stopping the old API to the new one answering: nobody could be served.
        timings["downtime_s"] = round(answered_at - down_at, 3)
        fault("after_new_api")
        _start_worker(config, state)
        fault("after_new_worker")
    except CheckFailed as exc:
        process.stop(state, "api")
        process.stop(state, "worker")
        back, code = _bring_back(previous, state)
        if back is None:
            state.clear_current()
        raise DeployError(code, f"{exc.code}: {exc.detail}", serving=back) from exc

    state.set_current(config.release, config.digest())
    return Outcome(
        config.release,
        "deployed",
        previous.release if previous else None,
        database,
        timings,
    )


def down(config: DeployConfig) -> list[str]:
    """Stop everything this state directory runs. Data, secrets and releases are kept."""
    state = State(config.state_dir)
    state.prepare()
    stopped = []
    with state.lock():
        for service, slot in (("worker", "live"), ("api", "live"), ("api", "candidate")):
            if process.stop(state, service, slot=slot):
                stopped.append(process.run_name(service, slot))
        state.clear_current()
    return stopped


def status(config: DeployConfig) -> dict:
    state = State(config.state_dir)
    return {
        "current": (state.current() or {}).get("release"),
        "api": process.running_release(state, "api"),
        "worker": process.running_release(state, "worker"),
        "candidate": process.running_release(state, "api", slot="candidate"),
    }
