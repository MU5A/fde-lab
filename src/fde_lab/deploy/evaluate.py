"""Measure the deploy against a naive one, on this host: `python -m fde_lab.deploy.evaluate`.

The naive deploy is written here for comparison. It is the script most first deployments start
as: stop the process the pid file names, start the new one, poll `/healthz` until it answers 200,
report success. It runs the API only; the worker is left out of the comparison.

Every scenario starts from a fresh state directory with release r1 serving, deployed by the same
deployer. "What users get" is the smoke test run with tokens from the real (simulated) identity
provider against whatever answers on the service port afterwards, so a broken release shows up
as the checks a signed-in user would fail.

Simulated: the identity provider (`idp.py`), the host (one machine, plain processes), and the
releases, which differ only in configuration. Timings are from the machine the command runs on.
"""

from __future__ import annotations

import json
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import process
from .checks import http, smoke_results
from .config import DeployConfig, parse
from .deploy import DeployError, down, up
from .idp import SimulatedIdp
from .state import State


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class NaiveDeployer:
    """Stop what the pid file names, start, poll healthz. For comparison only."""

    def __init__(self, state: State):
        self.state = state
        self.pid_file = state.root / "naive.pid"

    def up(self, config: DeployConfig) -> str:
        self.state.prepare()
        self.state.save_release(config.release, config.spec())
        if self.pid_file.exists():
            pid = int(self.pid_file.read_text())
            try:
                os.kill(pid, signal.SIGTERM)  # whatever the pid is now, as `kill $(cat pid)` does
            except ProcessLookupError:
                pass
            time.sleep(1)
        started = process.start("api", self.state, config.release, config.port)
        self.pid_file.write_text(str(started.pid))
        deadline = time.monotonic() + config.ready_timeout_seconds
        while time.monotonic() < deadline:
            try:
                status, _ = http("GET", f"http://{config.host}:{config.port}/healthz", timeout=1)
            except OSError:
                status = None
            if status == 200:
                return "deployed"
            time.sleep(0.05)
        return "not_ready"

    def down(self) -> None:
        if self.pid_file.exists():
            pid = int(self.pid_file.read_text())
            if process.is_ours(pid, self.state, "api"):
                process.stop_pid(pid)
            self.pid_file.unlink()


@dataclass
class Result:
    scenario: str
    deployer: str
    reported: str
    serving: str | None
    user_failures: list[str]
    stranger_alive: bool | None = None

    def row(self) -> dict:
        return {
            "scenario": self.scenario,
            "deployer": self.deployer,
            "reported": self.reported,
            "serving": self.serving,
            "user_failures": len(self.user_failures),
            "stranger_alive": self.stranger_alive,
        }


def what_users_get(good: DeployConfig) -> tuple[str | None, list[str]]:
    try:
        status, body = http("GET", f"http://{good.host}:{good.port}/healthz", timeout=2)
    except OSError:
        return None, ["nothing_answers"]
    release = body.get("release") if status == 200 and isinstance(body, dict) else None
    _names, failed = smoke_results(good, good.port)
    return release, failed


def _stranger() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])


def run_scenario(name: str, deployer: str, idp: SimulatedIdp, root: Path) -> Result:
    state_dir = root / f"{name}-{deployer}"
    raw = {
        "state_dir": str(state_dir),
        "issuer": idp.issuer,
        "port": free_port(),
        "candidate_port": free_port(),
        "worker_interval_seconds": 0.2,
        "ready_timeout_seconds": 20,
    }
    good = parse(raw, "r1", root)
    # The config resolves the path (on macOS /var is /private/var). Ownership checks compare the
    # resolved path, so the evaluation must use it too, or its own processes look foreign.
    state = State(good.state_dir)
    naive = NaiveDeployer(state)
    extra: list = []

    def deploy(cfg: DeployConfig) -> str:
        if deployer == "naive":
            return naive.up(cfg)
        try:
            return up(cfg).result
        except DeployError as exc:
            return exc.code

    try:
        deploy(good)
        stranger_alive = None
        if name == "good_release":
            reported = deploy(good.with_release("r2"))
        elif name == "wrong_audience":
            reported = deploy(parse({**raw, "audience": "not-this-api"}, "r2", root))
        elif name == "unreachable_keys":
            keys = f"http://127.0.0.1:{free_port()}/certs"
            reported = deploy(parse({**raw, "jwks_url": keys}, "r2", root))
        elif name == "old_process_not_recorded":
            # The old release runs, but the record of it is gone (a lost pid file, a host
            # restored from backup): the deployer does not know it is there.
            planted = (state.running("api") or {}).get("pid") or int(naive.pid_file.read_text())
            extra.append(("planted", planted))
            naive.pid_file.unlink(missing_ok=True)
            state.forget_running("api")
            reported = deploy(good.with_release("r2"))
        elif name == "pid_file_names_a_stranger":
            stranger = _stranger()
            extra.append(("stranger", stranger))
            time.sleep(0.2)
            # The old release is gone and its pid now belongs to someone else.
            if deployer == "naive":
                process.stop_pid(int(naive.pid_file.read_text()))
                naive.pid_file.write_text(str(stranger.pid))
            else:
                process.stop(state, "api")
                process.stop(state, "worker")
                state.record_running("api", stranger.pid, "r1", good.port)
            reported = deploy(good.with_release("r2"))
            stranger_alive = stranger.poll() is None
        elif name == "same_release_again":
            before = (state.running("api") or {}).get("pid") or naive.pid_file.read_text()
            reported = deploy(good)
            after = (state.running("api") or {}).get("pid") or naive.pid_file.read_text()
            reported = f"{reported} ({'restarted' if before != after else 'not restarted'})"
        else:
            raise ValueError(name)
        serving, failures = what_users_get(good)
        return Result(name, deployer, reported, serving, failures, stranger_alive)
    finally:
        naive.down()
        down(good)
        for kind, thing in extra:
            if kind == "stranger":
                thing.kill()
                thing.wait()
            elif kind == "planted":
                process.stop_pid(thing)
        leftovers = process.ours_on_this_host(state)
        for pid, _service in leftovers:
            process.stop_pid(pid)
        if leftovers:
            raise RuntimeError(f"{name}/{deployer} left processes running: {leftovers}")


SCENARIOS = (
    "good_release",
    "wrong_audience",
    "unreachable_keys",
    "old_process_not_recorded",
    "pid_file_names_a_stranger",
    "same_release_again",
)


def compare(idp: SimulatedIdp, root: Path) -> list[Result]:
    return [run_scenario(s, d, idp, root) for s in SCENARIOS for d in ("naive", "ours")]


def timings(idp: SimulatedIdp, root: Path, swaps: int = 10) -> dict:
    """Deploy r0, then `swaps` new releases, then the last one again. Seconds, this host."""
    raw = {
        "state_dir": str(root / "timings"),
        "issuer": idp.issuer,
        "port": free_port(),
        "candidate_port": free_port(),
        "worker_interval_seconds": 0.2,
        "ready_timeout_seconds": 20,
    }
    cfg = parse(raw, "r0", root)
    try:
        first = up(cfg).timings
        outcomes = [up(cfg.with_release(f"r{i}")).timings for i in range(1, swaps + 1)]
        again = up(cfg.with_release(f"r{swaps}")).timings
    finally:
        down(cfg)
    downtime = [o["downtime_s"] for o in outcomes]
    total = [o["total_s"] for o in outcomes]
    return {
        "first_deploy_s": first["total_s"],
        "swaps": swaps,
        "swap_total_median_s": round(statistics.median(total), 3),
        "swap_total_max_s": max(total),
        "downtime_median_s": round(statistics.median(downtime), 3),
        "downtime_max_s": max(downtime),
        "unchanged_rerun_s": again["total_s"],
    }


def main() -> None:
    idp = SimulatedIdp().start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for result in compare(idp, root):
                print(json.dumps(result.row()))
                if result.user_failures:
                    print("   users fail:", "; ".join(result.user_failures))
            print(json.dumps(timings(idp, root)))
    finally:
        idp.stop()


if __name__ == "__main__":
    main()
