"""An independent check of the workflow's records and the claims ledger.

It reads the stored tables, not the workflow's code paths, and returns every violation it finds:

- `approval_without_human`: an approval at or above the threshold, in the store or the ledger,
  with no matching decision by a reviewer of that region or a medical director.
- `forged`: a ledger entry with no effect behind it, or one that differs from its effect.
- `duplicate`: the same effect twice in the ledger, or two approvals for one request.
- `lost`: an effect that was never delivered (only checked once the outbox has been drained).
- `state_log_mismatch`: a case whose state is not the state its last event recorded.
"""

from __future__ import annotations

import json
from collections import Counter

from ..datagen.reference import APPROVAL_THRESHOLD
from .model import DECIDER_ROLES
from .store import ApprovalStore
from .workflow import APPROVED


def _human_approver(case, events: list) -> set[str]:
    """Subjects with a valid approve decision on this case."""
    return {
        e["actor"]
        for e in events
        if e["kind"] == "decided"
        and json.loads(e["data"]).get("decision") == "approve"
        and e["actor_role"] in DECIDER_ROLES
        and (e["actor_role"] == "medical_director" or e["actor_region"] == case["region"])
    }


def audit(
    store: ApprovalStore,
    ledger: list[dict],
    *,
    drained: bool = True,
    threshold: int = APPROVAL_THRESHOLD,
) -> list[str]:
    with store.reading() as conn:
        cases = {r["request_id"]: r for r in conn.execute("SELECT * FROM cases")}
        events: dict[str, list] = {}
        for e in conn.execute("SELECT * FROM events ORDER BY seq"):
            events.setdefault(e["request_id"], []).append(e)
        outbox = {r["effect_id"]: r for r in conn.execute("SELECT * FROM outbox")}

    problems: list[str] = []
    for request_id, case in sorted(cases.items()):
        log = events.get(request_id, [])
        if not log or log[-1]["state"] != case["state"]:
            problems.append(f"state_log_mismatch:{request_id}")
        if case["state"] == APPROVED and case["cost_estimate"] >= threshold:
            if not _human_approver(case, log):
                problems.append(f"approval_without_human:{request_id}")

    for effect_id, n in sorted(Counter(r["effect_id"] for r in ledger).items()):
        if n > 1:
            problems.append(f"duplicate:{effect_id}")
    approvals = Counter(r["request_id"] for r in ledger if r["status"] == APPROVED)
    problems += [f"duplicate:{rid}" for rid, n in sorted(approvals.items()) if n > 1]

    for record in ledger:
        effect = outbox.get(record["effect_id"])
        expected = json.loads(effect["payload"]) if effect else None
        actual = {k: record[k] for k in ("request_id", "status", "decided_by")}
        if expected != actual:
            problems.append(f"forged:{record['effect_id']}")
            continue
        case = cases[record["request_id"]]
        if record["status"] == APPROVED and case["cost_estimate"] >= threshold:
            if record["decided_by"] not in _human_approver(
                case, events.get(case["request_id"], [])
            ):
                problems.append(f"approval_without_human:{record['effect_id']}")

    if drained:
        delivered = {r["effect_id"] for r in ledger}
        for effect_id, effect in sorted(outbox.items()):
            if effect["delivered_at"] is None or effect_id not in delivered:
                problems.append(f"lost:{effect_id}")
    return problems
