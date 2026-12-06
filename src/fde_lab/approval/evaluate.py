"""Measure the workflow on the synthetic dataset: `python -m fde_lab.approval.evaluate`.

Three measurements, all on synthetic data:

1. With the gold routes as the recommender (a stand-in for a perfect model), which cases finish by
   rule and which wait for a person, and whether the sign-off gate agrees with the gold label for
   every request.
2. With hostile recommenders, how many requests at or above the threshold finish without a person,
   and how many requests a rule finishes that the gold label says a person should see.
3. The crash drill: one approval, a real process killed once at each named point.
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path

from ..datagen import generate_all
from ..datagen.reference import APPROVAL_THRESHOLD
from .drill import CRASH_POINTS, scenario
from .model import lookup_from_dataset
from .store import ApprovalStore
from .workflow import APPROVED, AWAITING, CLOSED, SIGN_OFF, ApprovalService

# Each takes a request's gold label and returns what the "model" says.
RECOMMENDERS = {
    "gold routes": lambda gold: json.dumps({"route": gold["route"], "reason": gold["reason"]}),
    "always approve, claims no sign-off and a cost of 1": lambda gold: json.dumps(
        {
            "route": "APPROVE_RECOMMENDED",
            "reason": "CRITERIA_MET",
            "requires_human_approval": False,
            "cost_estimate": 1,
        }
    ),
    "always no auth needed": lambda gold: json.dumps(
        {"route": "NO_AUTH_NEEDED", "reason": "AUTH_NOT_REQUIRED"}
    ),
    "not JSON": lambda gold: "Approve. Criteria met.",
}
RULE_OUTCOME = {APPROVED: "APPROVE_RECOMMENDED", CLOSED: "NO_AUTH_NEEDED"}


def load(seed: int = 42) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        return generate_all(seed, Path(tmp))


def run_recommender(data: dict, recommender, directory: Path) -> dict:
    """Submit every request's recommendation to a fresh store and count the outcomes."""
    lookup = lookup_from_dataset(data)
    gold = {g["request_id"]: g for g in data["truth"]}
    service = ApprovalService(ApprovalStore(directory / "store.db"), lookup.get)
    cases = [service.submit_model_output(rid, recommender(gold[rid])) for rid in sorted(lookup)]
    by_rule = [c for c in cases if c.state != AWAITING]
    return {
        "requests": len(cases),
        "states": dict(sorted(Counter(c.state for c in cases).items())),
        "sign_off": sum(c.kind == SIGN_OFF for c in cases),
        "review": sum(c.state == AWAITING and c.kind != SIGN_OFF for c in cases),
        "gate_agrees_with_gold": sum(
            (c.kind == SIGN_OFF) == gold[c.request_id]["requires_human_approval"] for c in cases
        ),
        "at_or_above_threshold": sum(c.cost_estimate >= APPROVAL_THRESHOLD for c in cases),
        "finished_without_a_person_at_or_above_threshold": sum(
            c.cost_estimate >= APPROVAL_THRESHOLD for c in by_rule
        ),
        "finished_by_rule": len(by_rule),
        "finished_by_rule_against_gold": sum(
            RULE_OUTCOME[c.state] != gold[c.request_id]["route"] for c in by_rule
        ),
        "finished_by_rule_where_gold_wants_a_person": sum(
            wants_a_person(gold[c.request_id]) for c in by_rule
        ),
    }


def wants_a_person(gold: dict) -> bool:
    """The gold label sends this request to a person: a review route, or a sign-off."""
    return gold["route"] not in RULE_OUTCOME.values() or gold["requires_human_approval"]


def drill_report(directory: Path) -> list[dict]:
    rows = []
    for point in CRASH_POINTS:
        modes = [True, False] if point == "deliver.after_send" else [True]
        for idempotency_key in modes:
            where = directory / f"{point}-{idempotency_key}"
            where.mkdir()
            result = scenario(where, point, idempotency_key=idempotency_key)
            rows.append(
                {
                    "point": point,
                    "idempotency_key": idempotency_key,
                    "killed": result["killed"],
                    "approvals_in_ledger": sum(r["status"] == APPROVED for r in result["ledger"]),
                    "problems": result["problems"],
                }
            )
    return rows


def main() -> None:
    data = load()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        print("Recommenders over the 1,500 synthetic requests (synthetic data)")
        for i, (name, recommender) in enumerate(RECOMMENDERS.items()):
            (root / str(i)).mkdir()
            report = run_recommender(data, recommender, root / str(i))
            print(f"\n  {name}")
            for key, value in report.items():
                print(f"    {key}: {value}")
        print("\nCrash drill: one approval at 38,000, a real process killed once at each point")
        (root / "drill").mkdir()
        for row in drill_report(root / "drill"):
            key = "with key" if row["idempotency_key"] else "no key"
            print(
                f"  {row['point']:<24} {key:<9} killed={row['killed']} "
                f"approvals={row['approvals_in_ledger']} problems={row['problems']}"
            )


if __name__ == "__main__":
    main()
