"""The crash drill: kill a real process at a named point and check what survives.

Each step runs in its own process, so a restart is a real restart: nothing is shared but the two
SQLite files. With `--crash-at`, the process kills itself with SIGKILL when it reaches that point,
which skips every cleanup handler, as an out-of-memory kill or a node loss would.

    python -m fde_lab.approval.drill submit  --store S --ledger L [--crash-at POINT]
    python -m fde_lab.approval.drill decide  --store S --ledger L [--as reviewer|director]
    python -m fde_lab.approval.drill escalate --store S --ledger L
    python -m fde_lab.approval.drill deliver --store S --ledger L [--no-idempotency-key]

Simulated: one synthetic request, `SYN-R-DRILL-1`, in the north region at 38,000, which is above
the approval threshold, recommended for approval.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .audit import audit
from .claims import ClaimsLedger
from .model import Recommendation, TrustedRequest
from .store import ApprovalStore
from .worker import deliver_pending
from .workflow import ApprovalService, Conflict

CRASH_POINTS = (
    "submit.before_commit",
    "decide.before_commit",
    "escalate.before_commit",
    "deliver.before_send",
    "deliver.after_send",
)
REQUEST = TrustedRequest("SYN-R-DRILL-1", "north", 38_000, True)
RECOMMENDATION = Recommendation(REQUEST.request_id, "APPROVE_RECOMMENDED", "CRITERIA_MET")


@dataclass(frozen=True)
class Person:
    subject: str
    role: str
    region: str


PEOPLE = {
    "reviewer": Person("drill-reviewer-north", "reviewer", "north"),
    "director": Person("drill-medical-director", "medical_director", "*"),
}


def kill_at(point: str | None):
    def fault(reached: str) -> None:
        if reached == point:
            os.kill(os.getpid(), signal.SIGKILL)

    return fault


def run(argv: list[str]) -> str:
    parser = argparse.ArgumentParser(prog="python -m fde_lab.approval.drill")
    parser.add_argument("step", choices=("submit", "decide", "escalate", "deliver"))
    parser.add_argument("--store", required=True)
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--crash-at", choices=CRASH_POINTS)
    parser.add_argument("--as", dest="person", choices=tuple(PEOPLE), default="reviewer")
    parser.add_argument("--no-idempotency-key", action="store_true")
    args = parser.parse_args(argv)

    fault = kill_at(args.crash_at)
    store = ApprovalStore(args.store)
    # Escalation is checked a day past the SLA, so the drill does not have to wait two days.
    late = datetime.now(UTC) + timedelta(hours=72)
    service = ApprovalService(
        store,
        {REQUEST.request_id: REQUEST}.get,
        fault=fault,
        clock=(lambda: late) if args.step == "escalate" else (lambda: datetime.now(UTC)),
    )
    if args.step == "submit":
        return service.submit(RECOMMENDATION).state
    if args.step == "decide":
        case = service.get(PEOPLE[args.person], REQUEST.request_id)
        try:
            return service.decide(
                PEOPLE[args.person], case.request_id, "approve", case.digest
            ).state
        except Conflict as exc:
            return exc.code
    if args.step == "escalate":
        return ",".join(service.escalate_due()) or "nothing due"
    ledger = ClaimsLedger(args.ledger, accepts_idempotency_key=not args.no_idempotency_key)
    return f"sent {deliver_pending(store, ledger.receive, fault=fault)}"


def step(name: str, store: str, ledger: str, *extra: str) -> subprocess.CompletedProcess:
    """Run one drill step in a fresh Python process."""
    command = [sys.executable, "-m", "fde_lab.approval.drill", name, "--store", store]
    return subprocess.run(
        [*command, "--ledger", ledger, *extra], capture_output=True, text=True, timeout=60
    )


def scenario(directory: Path, crash_at: str, *, idempotency_key: bool = True) -> dict:
    """Submit, decide and deliver one approval, killing the process once at `crash_at`.

    The step that was killed is run again in a new process, as a supervisor would restart it,
    and the rest of the scenario carries on. Escalation scenarios are decided by a medical
    director, because escalation takes the case away from the reviewers.
    """
    store, ledger = str(directory / "store.db"), str(directory / "ledger.db")
    escalating = crash_at.startswith("escalate")
    plan = [("submit", ())]
    plan += [("escalate", ()), ("decide", ("--as", "director"))] if escalating else [("decide", ())]
    plan += [("deliver", () if idempotency_key else ("--no-idempotency-key",))]
    killed = 0
    for name, extra in plan:
        if crash_at.startswith(name + "."):
            first = step(name, store, ledger, *extra, "--crash-at", crash_at)
            killed += first.returncode == -signal.SIGKILL
        result = step(name, store, ledger, *extra)
        if result.returncode != 0:
            raise RuntimeError(f"{name} failed after restart: {result.stderr[-500:]}")
    records = ClaimsLedger(ledger).records()
    return {
        "killed": killed,
        "ledger": records,
        "problems": audit(ApprovalStore(store), records),
    }


if __name__ == "__main__":
    print(run(sys.argv[1:]))
