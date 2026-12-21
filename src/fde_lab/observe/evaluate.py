"""Measure the health report and the savings report: `python -m fde_lab.observe.evaluate`.

Everything here is synthetic. The model's answers are the ones qwen2.5:0.5b really gave on Day 12,
replayed. What is simulated on top of them, and labelled so in the output: when each request
arrived, how long each call took (the recording holds no times, so each call gets Day 12's
measured median), what the reviewers decided, and every fault.

1. Ten scenarios, one healthy and nine with a planted fault, read by this module and by a naive
   dashboard that averages every region together and trusts whatever telemetry it has.
2. How often the override alarm is wrong or silent, worked out exactly from the binomial
   distribution, for three ways of deciding.
3. What a naive savings figure credits to the model, against what the records support.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..approval.claims import ClaimsLedger
from ..approval.evaluate import load
from ..approval.model import lookup_from_dataset
from ..approval.store import ApprovalStore, connect
from ..approval.worker import deliver_pending
from ..approval.workflow import AWAITING, ApprovalService, stamp
from ..datagen.reference import APPROVAL_THRESHOLD as LARGE
from ..inference.evaluate import Replayer, run
from ..inference.triage import Outcome
from .health import (
    AGREES,
    CRITICAL,
    FAILURES,
    LATENCY_P95,
    OK,
    OVERRIDE_LIMIT,
    REJECTED,
    WARN,
    WINDOW,
    health,
    override_signal,
    percentile,
    worst,
)
from .telemetry import Telemetry, is_failure
from .value import Assumptions, usage

START = datetime(2026, 10, 1, tzinfo=UTC)
SPAN = 2 * WINDOW  # the window reported on, and the one before it to compare with
NOW = START + SPAN
MEDIAN_CALL_S = 0.466  # measured on Day 12 (docs/inference.md), applied to every replayed call
TIMEOUT_S = 30.0  # the Day 12 client's limit
DECIDED_AFTER = timedelta(hours=6)
MONTHLY_REQUESTS = 6_500  # assumption A2 in docs/discovery.md
SICK = "coast"  # the region every fault is planted in


@dataclass(frozen=True)
class Reviewer:
    subject: str
    role: str
    region: str


class Clock:
    now = START

    def __call__(self) -> datetime:
        return self.now


def share(key: str) -> float:
    """A fixed number in [0, 1) for a key, so a scenario picks the same requests every run."""
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:6]) / 2**48


@dataclass(frozen=True)
class Fault:
    """What goes wrong in the sick region during the reported window."""

    name: str
    outcome: Callable[[Outcome], Outcome] = lambda o: o
    arrives: bool = True
    measured: bool = True
    override_share: float = 0.0
    reviewers_stop_after: timedelta | None = None
    worker_stops_after: timedelta | None = None
    bypass: bool = False


def _fails(code: str, seconds: float, of_calls: float) -> Callable[[Outcome], Outcome]:
    def change(o: Outcome) -> Outcome:
        if not o.model_called or share(f"fail/{o.request_id}") >= of_calls:
            return o
        return dataclasses.replace(o, output="", error=code, facts=None, seconds=seconds)

    return change


HEALTHY = Fault("healthy")
FAULTS = (
    Fault("a third of calls unreachable", _fails("unreachable", 0.01, 1 / 3)),
    Fault("one call in ten times out", _fails("timeout", TIMEOUT_S, 0.10)),
    Fault("answers get worse", _fails("amount_not_in_note", MEDIAN_CALL_S, 0.60)),
    Fault("no requests arrive", arrives=False),
    Fault("telemetry is lost", measured=False),
    Fault("reviewers overrule four in five", override_share=0.8),
    Fault("reviewers stop for the last 5 days", reviewers_stop_after=SPAN - timedelta(days=5)),
    Fault("the worker stops for the last day", worker_stops_after=SPAN - timedelta(days=1)),
    Fault("one large approval with no person", bypass=True),
)


def replay(data: dict, recording: Path) -> list[Outcome]:
    outcomes, _ = run(data, Replayer(recording), "test")
    return [
        dataclasses.replace(o, seconds=MEDIAN_CALL_S if o.model_called else 0.0) for o in outcomes
    ]


@dataclass(frozen=True)
class Deployment:
    store: ApprovalStore
    telemetry: Telemetry
    ledger: ClaimsLedger
    worker_seen: datetime

    def health(self) -> dict:
        return health(
            self.store,
            self.telemetry,
            NOW,
            ledger=self.ledger.records(),
            heartbeat={"at": self.worker_seen.timestamp()},
            worker_interval=2.0,
        )


def simulate(data: dict, outcomes: list[Outcome], fault: Fault, where: Path) -> Deployment:
    """Four weeks of requests through the real workflow, in time order, with one fault."""
    lookup = lookup_from_dataset(data)
    clock = Clock()
    store = ApprovalStore(where / "approvals.db")
    service = ApprovalService(store, lookup.get, clock=clock)
    telemetry = Telemetry(where / "telemetry.db")
    ledger = ClaimsLedger(where / "ledger.db")
    worker_stops = START + (fault.worker_stops_after or SPAN)
    reviewers_stop = START + (fault.reviewers_stop_after or SPAN)

    todo: list[tuple[datetime, str]] = []  # decisions waiting for their time
    bypassed: list[str] = []

    def decide_until(moment: datetime) -> None:
        while todo and todo[0][0] <= moment:
            at, request_id = todo.pop(0)
            region = lookup[request_id].region
            if region == SICK and at >= reviewers_stop:
                continue
            clock.now = at
            who = Reviewer(f"sim-reviewer-{region}", "reviewer", region)
            case = service.get(who, request_id)
            decision = AGREES.get(case.route, "approve")
            sick = region == SICK and at >= NOW - WINDOW
            if case.route in AGREES and sick and share(f"no/{request_id}") < fault.override_share:
                decision = "reject"
            service.decide(who, request_id, decision, case.digest)

    def work(moment: datetime) -> None:
        clock.now = min(moment, worker_stops)
        if moment <= worker_stops:
            deliver_pending(store, ledger.receive, clock=clock)
            service.escalate_due()

    step = SPAN / len(outcomes)
    # A connection held open on each file. Without one, SQLite folds its log back into the file
    # and deletes it whenever a write closes, which was most of this simulation's time.
    with _held(store.path, telemetry.path, ledger.path):
        for i, outcome in enumerate(outcomes):
            at = START + step * i
            region = lookup[outcome.request_id].region
            sick = region == SICK and at >= NOW - WINDOW
            decide_until(at)
            if i % 20 == 0:
                work(at)
            if sick and not fault.arrives:
                continue
            if sick:
                outcome = fault.outcome(outcome)
            clock.now = at
            case = service.submit_model_output(outcome.request_id, outcome.output)
            if not sick or fault.measured:
                telemetry.record_triage(outcome, region, at)
            if case.state == AWAITING:
                if fault.bypass and sick and not bypassed and case.cost_estimate >= LARGE:
                    _approve_without_a_person(store, case.request_id, at)
                    bypassed.append(case.request_id)
                else:
                    todo.append((at + DECIDED_AFTER, outcome.request_id))
        decide_until(NOW)
        work(NOW)
    return Deployment(store, telemetry, ledger, min(NOW, worker_stops))


@contextmanager
def _held(*paths: str) -> Iterator[None]:
    connections = [connect(path) for path in paths]
    try:
        for conn in connections:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        yield
    finally:
        for conn in connections:
            conn.close()


def _approve_without_a_person(store: ApprovalStore, request_id: str, at: datetime) -> None:
    """Damage the workflow itself cannot do: an approval written straight into the tables."""
    with store.transaction() as conn:
        conn.execute("UPDATE cases SET state = 'APPROVED' WHERE request_id = ?", (request_id,))
        conn.execute(
            "INSERT INTO events (request_id, kind, state, actor, data, at)"
            " VALUES (?, 'finished', 'APPROVED', 'rule:below_threshold', '{}', ?)",
            (request_id, stamp(at)),
        )


def naive_dashboard(d: Deployment) -> str:
    """The page a team builds first, with the same limits as ours.

    One number per chart for the whole customer, latency of the calls that succeeded, a missing
    row counted as nothing, and no chart for things that did not happen.
    """
    since = stamp(NOW - WINDOW)
    with d.telemetry.reading() as conn:
        rows = conn.execute(
            "SELECT * FROM model_calls WHERE called = 1 AND at >= ?", (since,)
        ).fetchall()
    with d.store.reading() as conn:
        decided = [
            json.loads(e["data"])["decision"]
            for e in conn.execute(
                "SELECT data FROM events WHERE kind='decided' AND at>=?", (since,)
            )
        ]
    good = [r["seconds"] for r in rows if not is_failure(r["code"])]
    failed = (len(rows) - len(good)) / len(rows)
    rejected = sum(r["code"] != "" and not is_failure(r["code"]) for r in rows) / len(good)
    rejects = decided.count("reject") / len(decided)
    return worst(
        [
            _grade(failed, FAILURES),
            _grade(rejected, REJECTED),
            _grade(percentile(good, 0.95), LATENCY_P95),
            CRITICAL if rejects > OVERRIDE_LIMIT else OK,
        ]
    )


def _grade(value: float, limits: tuple[float, float]) -> str:
    return CRITICAL if value > limits[1] else WARN if value > limits[0] else OK


def findings(block: dict) -> dict[str, str]:
    return {s["name"]: s["status"] for s in block["signals"] if s["status"] in (WARN, CRITICAL)}


def detection(data: dict, outcomes: list[Outcome], root: Path) -> list[dict]:
    rows = []
    for i, fault in enumerate((HEALTHY, *FAULTS)):
        where = root / str(i)
        where.mkdir()
        d = simulate(data, outcomes, fault, where)
        report = d.health()
        tenants = {t["tenant"]: t for t in report["tenants"]}
        rows.append(
            {
                "scenario": fault.name,
                "naive": naive_dashboard(d),
                "status": {k: t["status"] for k, t in tenants.items()},
                "platform": findings(report["platform"]),
                "sick_region": findings(tenants[SICK]),
                "other_regions": {
                    k: findings(t) for k, t in tenants.items() if k != SICK and findings(t)
                },
            }
        )
    return rows


# -- the override alarm ---------------------------------------------------------------------------


def binomial(k: int, n: int, p: float) -> float:
    return math.comb(n, k) * p**k * (1 - p) ** (n - k)


def alarm_rules() -> dict[str, Callable[[int, int], bool]]:
    return {
        "rate above a third, any sample": lambda k, n: k / n > OVERRIDE_LIMIT,
        "this module: warn or critical": lambda k, n: (
            override_signal(k, n).status in (WARN, CRITICAL)
        ),
        "this module: critical": lambda k, n: override_signal(k, n).status == CRITICAL,
    }


def alarm_rates(sizes=(5, 10, 26, 100), true_rates=(0.20, 0.60)) -> list[dict]:
    """The chance each rule fires, for a tenant whose true override rate is known. Exact."""
    return [
        {
            "rule": name,
            "decisions": n,
            "true_rate": p,
            "fires": round(sum(binomial(k, n, p) for k in range(n + 1) if fires(k, n)), 4),
        }
        for name, fires in alarm_rules().items()
        for p in true_rates
        for n in sizes
    ]


# -- value ----------------------------------------------------------------------------------------


def value_report(d: Deployment) -> dict:
    """The savings and cost over all four weeks, beside the figure a naive report would give."""
    minutes = (Decimal(10), Decimal(30))
    rate = Decimal("1.00")
    report = usage(d.store, d.telemetry, NOW, SPAN, Assumptions(minutes, rate))
    totals = {
        key: sum(t[key] for t in report["tenants"].values())
        for key in (
            "requests",
            "approved_because_the_model_read_the_note",
            "finished_by_rule_without_the_model",
            "for_a_person",
            "model_calls",
            "model_seconds",
        )
    }
    calls_a_month = MONTHLY_REQUESTS * totals["model_calls"] / totals["requests"]
    busy_s = calls_a_month * MEDIAN_CALL_S
    return {
        "per_tenant": report,
        "totals": totals,
        "naive_credits_every_request": totals["requests"],
        "extrapolated_busy_minutes_a_month": round(busy_s / 60, 1),
        "extrapolated_busy_share_of_a_month": round(busy_s / (730 * 3600), 6),
    }


def judged_decisions(d: Deployment) -> dict[str, int]:
    """Decisions that can agree with or override a recommendation, per tenant, in the window."""
    return {
        t["tenant"]: next(s["n"] for s in t["signals"] if s["name"] == "overrides")
        for t in d.health()["tenants"]
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--replay", type=Path, required=True, help="the Day 12 recording")
    args = parser.parse_args(argv)
    data = load()
    outcomes = replay(data, args.replay)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        print("Scenarios (synthetic requests, replayed model answers, simulated times and faults)")
        for row in detection(data, outcomes, root):
            print(json.dumps(row))
        print("\nHow often each override alarm fires (exact binomial)")
        for row in alarm_rates():
            print(json.dumps(row))
        (root / "value").mkdir()
        healthy = simulate(data, outcomes, HEALTHY, root / "value")
        print("\nDecisions that can be judged, per region, in 14 days:", judged_decisions(healthy))
        print("\nUsage and value (minutes and host cost are made-up inputs)")
        print(json.dumps(value_report(healthy), indent=2))


if __name__ == "__main__":
    main()
