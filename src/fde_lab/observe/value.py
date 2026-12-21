"""Usage, cost and time saved per tenant: what was counted, kept apart from what was assumed.

Counts come from the workflow and telemetry. Money and hours need two numbers nobody at Acme has
measured: what the inference host costs, and how long a person takes over a request. Without them
the report says `not_computed`. With them it repeats them beside the result, as assumptions.

Time saved is claimed for one thing only: a request approved by rule because the model read its
note. Not credited:

- requests the system of record decides alone. The model was never asked; a rule engine without
  any AI would finish them.
- requests a person decided. Whether the evidence reached them faster needs a baseline of how long
  it took before (metric M7 in the discovery document), and there is none.
- retries. A request is finished once, however many times it was tried.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from ..approval.store import ApprovalStore
from ..approval.workflow import RULE_BELOW_THRESHOLD, RULE_NO_AUTH, stamp
from ..datagen.pools import REGIONS
from .telemetry import Telemetry

NOT_COMPUTED = "not_computed"
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Assumptions:
    """Supplied by whoever reads the report. None of these has a default on purpose."""

    minutes_per_review: tuple[Decimal, Decimal] | None = None  # low and high
    host_cost_per_hour: Decimal | None = None

    def __post_init__(self) -> None:
        if self.minutes_per_review is not None:
            low, high = self.minutes_per_review
            if not 0 < low <= high:
                raise ValueError("minutes_per_review")
        if self.host_cost_per_hour is not None and not self.host_cost_per_hour > 0:
            raise ValueError("host_cost_per_hour")


def allocate(total: Decimal, weights: dict[str, int]) -> dict[str, Decimal]:
    """Split `total` by weight, in whole cents that add up to it exactly (largest remainder)."""
    cents = int((total / CENT).to_integral_value())
    weight = sum(weights.values())
    if weight == 0:
        return dict.fromkeys(weights, Decimal("0.00"))
    parts = {k: divmod(cents * w, weight) for k, w in weights.items()}
    out = {k: whole for k, (whole, _) in parts.items()}
    left = cents - sum(out.values())
    for k in sorted(parts, key=lambda k: (-parts[k][1], k))[:left]:
        out[k] += 1
    return {k: Decimal(v) * CENT for k, v in out.items()}


def _finished_by(store: ApprovalStore, since: str, until: str) -> dict[str, list]:
    """Requests opened in the window: tenant -> [(request id, the actor that finished it)]."""
    out: dict[str, list] = {t: [] for t in REGIONS}
    with store.reading() as conn:
        rows = conn.execute(
            "SELECT c.request_id, c.region, (SELECT actor FROM events e"
            "  WHERE e.request_id = c.request_id AND e.kind = 'finished') AS actor"
            " FROM cases c WHERE c.opened_at >= ? AND c.opened_at <= ?",
            (since, until),
        )
        for r in rows:
            out[r["region"]].append((r["request_id"], r["actor"]))
    return out


def usage(
    store: ApprovalStore,
    telemetry: Telemetry,
    now: datetime,
    window: timedelta,
    assumptions: Assumptions | None = None,
) -> dict:
    assumptions = assumptions or Assumptions()
    since, until = stamp(now - window), stamp(now)
    cases = _finished_by(store, since, until)
    calls: dict[str, list] = {t: [] for t in REGIONS}
    used: set[str] = set()  # requests where a model answer passed every check
    with telemetry.reading() as conn:
        for r in conn.execute("SELECT * FROM model_calls WHERE called = 1"):
            if r["code"] == "":
                used.add(r["request_id"])
            if since <= r["at"] <= until and r["tenant"] in calls:
                calls[r["tenant"]].append(r)

    tenants = {}
    for tenant in REGIONS:
        actors: Counter = Counter()
        for request_id, actor in cases[tenant]:
            if actor == RULE_BELOW_THRESHOLD and request_id in used:
                actors["approved_because_the_model_read_the_note"] += 1
            elif actor in (RULE_BELOW_THRESHOLD, RULE_NO_AUTH):
                actors["finished_by_rule_without_the_model"] += 1
            else:
                actors["for_a_person"] += 1
        rows = calls[tenant]
        tenants[tenant] = {
            "requests": len(cases[tenant]),
            "approved_because_the_model_read_the_note": actors[
                "approved_because_the_model_read_the_note"
            ],
            "finished_by_rule_without_the_model": actors["finished_by_rule_without_the_model"],
            "for_a_person": actors["for_a_person"],
            "model_calls": len(rows),
            "model_seconds": round(sum(r["seconds"] for r in rows), 3),
            "prompt_tokens": _tokens(rows, "prompt_tokens"),
            "output_tokens": _tokens(rows, "output_tokens"),
        }
    return {
        "window_days": window.total_seconds() / 86400,
        "tenants": tenants,
        "time_saved": _time_saved(tenants, assumptions),
        "cost": _cost(tenants, assumptions, window),
    }


def _tokens(rows: list, column: str) -> dict:
    """The sum over calls that reported a count, and how many did not."""
    known = [r[column] for r in rows if r[column] is not None]
    return {"counted": sum(known) if known else None, "calls_not_measured": len(rows) - len(known)}


def _time_saved(tenants: dict, assumptions: Assumptions) -> dict | str:
    if assumptions.minutes_per_review is None:
        return NOT_COMPUTED
    low, high = assumptions.minutes_per_review
    counted = "approved_because_the_model_read_the_note"
    return {
        "assumed_minutes_per_review": [str(low), str(high)],
        "hours": {
            t: [str((v[counted] * m / 60).quantize(Decimal("0.1"))) for m in (low, high)]
            for t, v in tenants.items()
        },
    }


def _cost(tenants: dict, assumptions: Assumptions, window: timedelta) -> dict | str:
    """The host is paid for by the hour whether or not it is busy, so all of it is shared out."""
    if assumptions.host_cost_per_hour is None:
        return NOT_COMPUTED
    hours = Decimal(str(window.total_seconds())) / 3600
    total = (hours * assumptions.host_cost_per_hour).quantize(CENT)
    busy = Decimal(str(sum(v["model_seconds"] for v in tenants.values()))) / 3600
    requests = {t: v["requests"] for t, v in tenants.items()}
    shares = allocate(total, requests)
    asked = sum(requests.values())
    return {
        "assumed_host_cost_per_hour": str(assumptions.host_cost_per_hour),
        "total": str(total),
        "by_tenant": {t: str(v) for t, v in shares.items()} if asked else NOT_COMPUTED,
        "per_request": str((total / asked).quantize(Decimal("0.0001"))) if asked else NOT_COMPUTED,
        "host_busy_share": float(round(busy / hours, 6)),
        "busy_time_only": str((busy * assumptions.host_cost_per_hour).quantize(Decimal("0.0001"))),
    }
