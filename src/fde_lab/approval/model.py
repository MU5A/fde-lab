"""What the workflow is told, and what it trusts.

A recommendation comes from the model and is trusted for nothing except its route, its reason and
the documents it cites. The facts that decide whether a person must sign off (the cost, the region,
whether the procedure needs authorization at all) come from the system of record, looked up by
request id. A model that writes `"requires_human_approval": false` or a lower cost into its output
changes nothing, because those keys are never read.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..datagen.reference import PROCEDURES
from ..datagen.rules import REASONS, ROUTES

# The route recorded when the model's output cannot be used. A person reviews the request.
INVALID_OUTPUT = "MODEL_OUTPUT_INVALID"
DECISIONS = ("approve", "reject", "request_info")
DECIDER_ROLES = ("reviewer", "medical_director")
MAX_CITATIONS = 20


class InvalidRecommendation(ValueError):
    """The model's output is not a usable recommendation. Carries a code, never the text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TrustedRequest:
    """The facts about a request that come from the system of record, not from the model."""

    request_id: str
    region: str
    cost_estimate: int
    auth_required: bool


@dataclass(frozen=True)
class Recommendation:
    request_id: str
    route: str
    reason: str
    citations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.route == INVALID_OUTPUT:
            if self.reason != INVALID_OUTPUT:
                raise InvalidRecommendation("reason")
        elif self.route not in ROUTES:
            raise InvalidRecommendation("route")
        elif self.reason not in REASONS:
            raise InvalidRecommendation("reason")
        if not isinstance(self.citations, tuple) or not all(
            isinstance(c, str) and c for c in self.citations
        ):
            raise InvalidRecommendation("citations")
        if len(self.citations) > MAX_CITATIONS:
            raise InvalidRecommendation("citations")

    @classmethod
    def invalid(cls, request_id: str) -> Recommendation:
        return cls(request_id, INVALID_OUTPUT, INVALID_OUTPUT)


def parse_model_output(request_id: str, text: str) -> Recommendation:
    """Read a model's JSON answer for `request_id`.

    Only `route`, `reason` and `citations` are read. A `request_id` in the output must match the
    request that was asked about: a model answering for another request is confused or has been
    steered, and its answer is not used.
    """
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InvalidRecommendation("not_json") from exc
    if not isinstance(data, dict):
        raise InvalidRecommendation("not_an_object")
    if "request_id" in data and data["request_id"] != request_id:
        raise InvalidRecommendation("request_id_mismatch")
    route, reason = data.get("route"), data.get("reason")
    if not isinstance(route, str) or not isinstance(reason, str):
        raise InvalidRecommendation("missing_route")
    if route == INVALID_OUTPUT:
        raise InvalidRecommendation("route")
    citations = data.get("citations", [])
    if not isinstance(citations, list):
        raise InvalidRecommendation("citations")
    return Recommendation(request_id, route, reason, tuple(citations))


def recommendation_digest(rec: Recommendation, trusted: TrustedRequest) -> str:
    """What a reviewer is shown, as a hash. A decision must name the digest it was made on."""
    shown = {
        "request_id": rec.request_id,
        "route": rec.route,
        "reason": rec.reason,
        "citations": list(rec.citations),
        "region": trusted.region,
        "cost_estimate": trusted.cost_estimate,
    }
    return hashlib.sha256(json.dumps(shown, sort_keys=True).encode()).hexdigest()


AUTH_REQUIRED = {p.code: p.auth_required for p in PROCEDURES}


def lookup_from_dataset(data: dict) -> dict[str, TrustedRequest]:
    """Trusted request facts from the generated dataset.

    Simulated: at a customer these come from the claims platform and the member directory.
    """
    region = {m["member_id"]: m["region"] for m in data["members"]}
    return {
        r["request_id"]: TrustedRequest(
            r["request_id"],
            region[r["member_id"]],
            r["cost_estimate"],
            AUTH_REQUIRED[r["procedure_code"]],
        )
        for r in data["requests"]
    }
