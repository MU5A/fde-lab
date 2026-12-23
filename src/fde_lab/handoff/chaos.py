"""Break a real deployment on purpose, see what notices, and repair it with the runbook.

    python -m fde_lab.handoff.chaos [--only FAULT ...]

Each fault gets its own deployment: real processes, the stand-in identity provider, synthetic
requests. A medical director decides cases over HTTP before, during and after the fault. Then the
bash commands of the runbook entry are run as they stand in the Markdown, and four things are
checked: the release serves and passes the smoke test, health raises nothing new, the Day 6 audit is
clean, and every decision the API said it saved reached the claims ledger once.

Simulated: the faults are planted, the person is a script, the identity provider and claims ledger
are the Day 10 and Day 6 stand-ins. Health calls a worker dead after 30 silent seconds; instead of
waiting, a heartbeat that has stopped changing is made 31 seconds older.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..approval.audit import audit
from ..approval.claims import ClaimsLedger
from ..approval.model import AUTH_REQUIRED, Recommendation
from ..approval.workflow import APPROVED
from ..datagen import generate_all
from ..datagen.reference import APPROVAL_THRESHOLD
from ..deploy import process
from ..deploy.checks import CheckFailed, http, smoke_results, token_for
from ..deploy.config import load
from ..deploy.deploy import down
from ..deploy.idp import SimulatedIdp
from ..deploy.state import State, read_json, write_atomic
from ..inference.triage import Outcome
from ..observe.telemetry import Telemetry
from .runbook import find

INTERVAL = 0.5
AGED = 31.0
CASES = 36


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(predicate: Callable[[], bool], timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class World:
    """One deployment and the people using it."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.idp = SimulatedIdp().start()
        self.config_path = self.root / "deployment.toml"
        self.config_path.write_text(
            f'state_dir = "{self.root / "state"}"\n'
            f'issuer = "{self.idp.issuer}"\n'
            f"port = {free_port()}\ncandidate_port = {free_port()}\n"
            f"worker_interval_seconds = {INTERVAL}\nready_timeout_seconds = 20\n"
        )
        self.config = load(self.config_path, "r1")
        self.state = State(self.config.state_dir)
        self.base = f"http://{self.config.host}:{self.config.port}"
        self.saved: dict[str, str] = {}  # request id -> what the API said it recorded
        self._lock = threading.Lock()

    # -- the operator -------------------------------------------------------------------------

    def bash(self, commands: str) -> subprocess.CompletedProcess:
        """Run commands as the operator would: a shell, the runbook's three variables, `python`."""
        env = {
            **os.environ,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
            "CONFIG": str(self.config_path),
            "STATE": str(self.state.root),
            "RELEASE": "r1",
        }
        return subprocess.run(
            ["bash", "-euc", commands], env=env, capture_output=True, text=True, timeout=180
        )

    def runbook(self, entry: str) -> subprocess.CompletedProcess:
        found = find(entry)
        assert found is not None and found.commands, entry
        return self.bash(found.commands)

    # -- the reviewers ------------------------------------------------------------------------

    def open_cases(self) -> None:
        """Synthetic requests that need a person's signature, with a telemetry row for each."""
        from ..auth.__main__ import approval_service

        with tempfile.TemporaryDirectory() as tmp:
            data = generate_all(self.config.seed, Path(tmp))
        region = {m["member_id"]: m["region"] for m in data["members"]}
        chosen = [
            r
            for r in data["requests"]
            if AUTH_REQUIRED[r["procedure_code"]] and r["cost_estimate"] >= APPROVAL_THRESHOLD
        ][:CASES]
        self.director = next(u for u in data["users"] if u["role"] == "medical_director")
        self.service = approval_service(str(self.state.approvals_db), self.config.seed)
        telemetry = Telemetry(self.state.telemetry_db)
        self.todo: list[tuple[str, str]] = []
        for r in chosen:
            case = self.service.submit(
                Recommendation(r["request_id"], "APPROVE_RECOMMENDED", "CRITERIA_MET")
            )
            outcome = Outcome(r["request_id"], "{}", "", seconds=0.5)
            telemetry.record_triage(outcome, region[r["member_id"]], datetime.now(UTC))
            self.todo.append((case.request_id, case.digest))
        self.token = token_for(self.config, self.director)

    def decide(self, request_id: str, digest: str, timeout: float = 5.0) -> int | None:
        """Approve one case. Returns the status, or None if no answer came back."""
        try:
            code, _ = http(
                "POST",
                f"{self.base}/approvals/{request_id}/decision",
                token=self.token,
                body={"decision": "approve", "digest": digest},
                timeout=timeout,
            )
        except OSError:
            return None
        if code == 200:
            with self._lock:
                self.saved[request_id] = APPROVED
        return code

    def decide_next(self, n: int) -> list[int | None]:
        """Try the next `n` cases once each. The ones that were not saved stay on the list."""
        batch, self.todo = self.todo[:n], self.todo[n:]
        codes = [self.decide(*case) for case in batch]
        self.todo = [c for c in batch if c[0] not in self.saved] + self.todo
        return codes

    # -- what can be seen ---------------------------------------------------------------------

    def pid(self, service: str) -> int:
        record = self.state.running(service)
        assert record is not None
        return record["pid"]

    def healthz(self) -> bool:
        try:
            return http("GET", f"{self.base}/healthz", timeout=3)[0] == 200
        except OSError:
            return False

    def missing(self) -> list[str]:
        """What `status` shows as not running."""
        return [
            f"{s}_null" for s in ("api", "worker") if not process.running_release(self.state, s)
        ]

    def health_signals(self) -> set[str]:
        """What `observe health` calls warn or critical, or the error it gives instead."""
        report = json.loads(
            self.bash('python -m fde_lab.observe health --config "$CONFIG" || true').stdout
        )
        if "error" in report:
            return {f"{report['error']} ({report.get('file', '?')})"}
        blocks = [report["platform"], *report["tenants"]]
        return {
            s["name"] for b in blocks for s in b["signals"] if s["status"] in ("warn", "critical")
        }

    def age_a_silent_heartbeat(self) -> None:
        before = read_json(self.state.heartbeat())
        time.sleep(3 * INTERVAL)
        after = read_json(self.state.heartbeat())
        if before is not None and before == after:
            write_atomic(self.state.heartbeat(), {**after, "at": after["at"] - AGED})

    def delivered(self) -> list[dict]:
        return ClaimsLedger(self.state.ledger_db).records()

    def close(self) -> None:
        for pid, _service in process.ours_on_this_host(self.state):
            os.kill(pid, signal.SIGCONT)
        down(self.config)
        left = process.ours_on_this_host(self.state)
        self.idp.stop()
        if left:
            raise RuntimeError(f"processes outlived the drill: {left}")


# -- the faults -----------------------------------------------------------------------------------


def _damage(state: State, name: str) -> None:
    for path in state.data.glob(f"{name}.sqlite*"):
        path.write_bytes(b"not a database " * 600)


def kill_api_under_load(w: World) -> None:
    """Three people deciding when the API is killed. Each case is tried once here."""
    batch = [w.todo.pop(0) for _ in range(24)]
    started = len(w.saved)
    with ThreadPoolExecutor(3) as pool:
        tries = [pool.submit(w.decide, *case) for case in batch]
        wait_for(lambda: len(w.saved) >= started + 6)
        os.kill(w.pid("api"), signal.SIGKILL)
        for t in tries:
            t.result()
    w.todo = [case for case in batch if case[0] not in w.saved] + w.todo


def freeze_worker(w: World) -> None:
    """SIGSTOP just after a round, so it does not stop while it holds a file's write lock."""
    beat = read_json(w.state.heartbeat())
    wait_for(lambda: read_json(w.state.heartbeat()) != beat)
    os.kill(w.pid("worker"), signal.SIGSTOP)


def block_ledger(w: World) -> None:
    for path in w.state.data.glob("claims-ledger.sqlite*"):
        path.chmod(0)


def unblock_ledger(w: World) -> None:
    for path in w.state.data.glob("claims-ledger.sqlite*"):
        path.chmod(0o600)


def restart_idp(w: World) -> None:
    old = w.idp
    w.idp = SimulatedIdp(port=old.port)
    w.idp._key = old._key  # the same provider, back again: not a key rotation
    w.idp.start()


@dataclass(frozen=True)
class Fault:
    title: str
    entry: str
    inject: Callable[[World], None]
    fix: Callable[[World], None] | None = None  # what the entry says to put right first
    repairable: bool = True


FAULTS: dict[str, Fault] = {
    "api_killed": Fault("API killed under load", "api-down", kill_api_under_load),
    "api_frozen": Fault("API frozen", "api-down", lambda w: os.kill(w.pid("api"), signal.SIGSTOP)),
    "worker_killed": Fault(
        "Worker killed", "worker-stopped", lambda w: os.kill(w.pid("worker"), signal.SIGKILL)
    ),
    "worker_frozen": Fault("Worker frozen", "worker-stopped", freeze_worker),
    "claims_blocked": Fault(
        "Claims system refuses writes", "claims-unreachable", block_ledger, unblock_ledger
    ),
    "idp_down": Fault(
        "Identity provider down", "sign-in-down", lambda w: w.idp.stop(), restart_idp
    ),
    "telemetry_damaged": Fault(
        "Telemetry file damaged", "telemetry-damaged", lambda w: _damage(w.state, "telemetry")
    ),
    "approvals_damaged": Fault(
        "Approvals file damaged",
        "approvals-damaged",
        lambda w: _damage(w.state, "approvals"),
        repairable=False,
    ),
}


@dataclass
class Result:
    fault: str
    healthz_ok: bool = False  # what a monitor that polls /healthz would say
    status_shows: list[str] = field(default_factory=list)
    health_shows: list[str] = field(default_factory=list)
    during: list[int | None] = field(default_factory=list)  # decisions tried during the fault
    too_early: dict | None = None  # the runbook's `up` before the cause is fixed
    repair_exit: int | None = None
    repair_said: str = ""
    repair_seconds: float = 0.0
    serves: str | None = None
    smoke_failed: list[str] = field(default_factory=list)
    still_shows: list[str] = field(default_factory=list)
    saved: int = 0
    lost: int = 0  # said to be saved, and not in the claims ledger afterwards
    twice: int = 0
    unanswered_but_saved: int = 0
    audit: list[str] = field(default_factory=list)


def _last_json(text: str) -> dict:
    lines = [line for line in text.splitlines() if line.startswith("{")]
    return json.loads(lines[-1]) if lines else {}


def _serves(w: World) -> str | None:
    try:
        code, body = http("GET", f"{w.base}/healthz", timeout=3)
    except OSError:
        return None
    return body.get("release") if code == 200 and isinstance(body, dict) else None


def run(name: str) -> Result:
    fault = FAULTS[name]
    out = Result(name)
    with tempfile.TemporaryDirectory(prefix="fde-chaos-") as tmp:
        w = World(Path(tmp))
        try:
            first = w.runbook("upgrade")
            if first.returncode != 0:
                raise RuntimeError(f"the first deploy failed: {first.stdout}{first.stderr}")
            w.open_cases()
            if w.decide_next(4) != [200] * 4 or not wait_for(lambda: len(w.delivered()) == 4):
                raise RuntimeError("the deployment did not work before the fault")
            normal = w.health_signals()

            fault.inject(w)
            if name != "api_killed":
                out.during = w.decide_next(3)
            w.age_a_silent_heartbeat()
            out.healthz_ok = w.healthz()
            out.status_shows = w.missing()
            out.health_shows = sorted(w.health_signals() - normal)

            if fault.fix is not None:
                early = w.runbook(fault.entry)
                out.too_early = {
                    "exit": early.returncode,
                    **{k: _last_json(early.stdout).get(k) for k in ("result", "serving")},
                    "answers": _serves(w),
                }
                fault.fix(w)
            begin = time.monotonic()
            repair = w.runbook(fault.entry)
            out.repair_seconds = round(time.monotonic() - begin, 1)
            out.repair_exit = repair.returncode
            out.repair_said = _last_json(repair.stdout).get("result", "")
            out.serves = _serves(w)
            if not fault.repairable:
                out.saved = len(w.saved)
                ledger = [r["request_id"] for r in w.delivered()]
                out.lost = len(set(w.saved) - set(ledger))
                return out

            try:
                out.smoke_failed = smoke_results(w.config, w.config.port)[1]
            except (CheckFailed, OSError) as exc:
                out.smoke_failed = [type(exc).__name__]
            # Everyone tries again what got no answer. "Already decided" means it had been saved.
            w.token = token_for(w.config, w.director)
            open_now = {c.request_id for c in w.service.queue(_Director())}
            out.unanswered_but_saved = sum(rid not in open_now for rid, _ in w.todo)
            w.decide_next(len(w.todo))
            decided = CASES - len(w.service.queue(_Director()))
            wait_for(lambda: len(w.delivered()) >= decided)
            wait_for(lambda: not w.health_signals() - normal, timeout=5)
            out.still_shows = sorted(w.health_signals() - normal)
            ledger = [r["request_id"] for r in w.delivered()]
            out.saved = len(w.saved)
            out.lost = len(set(w.saved) - set(ledger))
            out.twice = len(ledger) - len(set(ledger))
            out.audit = audit(w.service.store, w.delivered())
            return out
        finally:
            w.close()


class _Director:
    subject, role, region = "chaos-director", "medical_director", "*"


def run_all(names: list[str], workers: int = 4) -> list[Result]:
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(run, names))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fde_lab.handoff.chaos")
    parser.add_argument("--only", nargs="+", choices=tuple(FAULTS), default=list(FAULTS))
    args = parser.parse_args(argv)
    for result in run_all(args.only):
        print(json.dumps(asdict(result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
