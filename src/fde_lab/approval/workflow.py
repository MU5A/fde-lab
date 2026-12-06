"""The approval workflow: who finishes a case, a rule or a person.

The rules, in order:

1. A recommendation to approve at or above the threshold waits for a person to sign off. The cost
   is the system of record's, never the model's.
2. A recommendation to approve below the threshold is approved by rule.
3. `NO_AUTH_NEEDED` closes the case by rule, but only for a procedure that the system of record
   says needs no authorization.
4. Everything else, including output the model got wrong, waits for a person to review.
5. Once a person owns a case, no recommendation finishes it. A new recommendation replaces what
   the reviewer is shown, and a decision made on the old one is refused as stale.
6. A case nobody decides within the SLA is escalated to the medical directors. Time never
   approves anything.

Decisions come only from reviewers in the case's region and from medical directors, the same
rule as the database policy on `fde.review_decisions` (Day 3).
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ..datagen.acl import can_read_request
from ..datagen.pools import REGIONS
from ..datagen.reference import APPROVAL_THRESHOLD
from .model import (
    DECIDER_ROLES,
    DECISIONS,
    InvalidRecommendation,
    Recommendation,
    TrustedRequest,
    parse_model_output,
    recommendation_digest,
)
from .store import ApprovalStore

AWAITING = "AWAITING_HUMAN"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
INFO_REQUESTED = "INFO_REQUESTED"
CLOSED = "CLOSED"
FINAL = (APPROVED, REJECTED, INFO_REQUESTED, CLOSED)

SIGN_OFF = "sign_off"
REVIEW = "review"

RULE_BELOW_THRESHOLD = "rule:below_threshold"
RULE_NO_AUTH = "rule:no_auth_needed"
RULE_SLA = "rule:sla"

OUTCOME = {"approve": APPROVED, "reject": REJECTED, "request_info": INFO_REQUESTED}

Lookup = Callable[[str], TrustedRequest | None]
Fault = Callable[[str], None]


def no_fault(_point: str) -> None:
    """The default fault hook. The crash drill replaces it with one that kills the process."""


class Principal(Protocol):
    subject: str
    role: str
    region: str


class WorkflowError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class NotFound(WorkflowError):
    """Missing, or hidden from the caller. The two are deliberately the same."""


class NotAllowed(WorkflowError):
    """The caller's role never decides cases."""


class Conflict(WorkflowError):
    """The case is not in a state this action applies to."""


@dataclass(frozen=True)
class Case:
    request_id: str
    region: str
    cost_estimate: int
    route: str
    reason: str
    citations: tuple[str, ...]
    digest: str
    state: str
    kind: str | None
    assignee_role: str | None
    opened_at: str
    due_at: str | None
    version: int

    @classmethod
    def from_row(cls, row) -> Case:
        values = dict(row)
        values["citations"] = tuple(json.loads(values["citations"]))
        return cls(**values)

    def public(self) -> dict:
        return {
            "request_id": self.request_id,
            "region": self.region,
            "cost_estimate": self.cost_estimate,
            "route": self.route,
            "reason": self.reason,
            "citations": list(self.citations),
            "digest": self.digest,
            "state": self.state,
            "kind": self.kind,
            "assignee_role": self.assignee_role,
            "due_at": self.due_at,
        }


def stamp(moment: datetime) -> str:
    """One fixed format, so stored times compare correctly as text."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


class ApprovalService:
    def __init__(
        self,
        store: ApprovalStore,
        lookup: Lookup,
        *,
        threshold: int = APPROVAL_THRESHOLD,
        sla: timedelta = timedelta(hours=48),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        fault: Fault = no_fault,
    ):
        self.store = store
        self.lookup = lookup
        self.threshold = threshold
        self.sla = sla
        self.clock = clock
        self.fault = fault

    # -- rules --------------------------------------------------------------------------------

    def needs_sign_off(self, route: str, trusted: TrustedRequest) -> bool:
        return route == "APPROVE_RECOMMENDED" and trusted.cost_estimate >= self.threshold

    def _finish_by_rule(self, rec: Recommendation, trusted: TrustedRequest) -> tuple[str, str]:
        """(state, actor) when a rule may finish the case, otherwise (AWAITING, "")."""
        if self.needs_sign_off(rec.route, trusted):
            return AWAITING, ""
        if rec.route == "APPROVE_RECOMMENDED":
            return APPROVED, RULE_BELOW_THRESHOLD
        # The model's word is not enough: closing a case that needs authorization lets the
        # procedure go ahead with nobody's approval, at any cost. Measured before this check
        # existed: a model that always said NO_AUTH_NEEDED closed all 190 requests at or above
        # the threshold. Whether a procedure needs authorization is a fact of the system of record.
        if rec.route == "NO_AUTH_NEEDED" and not trusted.auth_required:
            return CLOSED, RULE_NO_AUTH
        return AWAITING, ""

    def _kind(self, rec: Recommendation, trusted: TrustedRequest) -> str:
        return SIGN_OFF if self.needs_sign_off(rec.route, trusted) else REVIEW

    # -- writes -------------------------------------------------------------------------------

    def submit(self, rec: Recommendation) -> Case:
        """Record a recommendation. Submitting the same one again changes nothing."""
        trusted = self.lookup(rec.request_id)
        if trusted is None:
            raise NotFound("unknown_request")
        digest = recommendation_digest(rec, trusted)
        now = self.clock()
        with self.store.transaction() as conn:
            row = _case_row(conn, rec.request_id)
            if row is None:
                state, actor = self._finish_by_rule(rec, trusted)
                waiting = state == AWAITING
                conn.execute(
                    "INSERT INTO cases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        rec.request_id,
                        trusted.region,
                        trusted.cost_estimate,
                        rec.route,
                        rec.reason,
                        json.dumps(list(rec.citations)),
                        digest,
                        state,
                        self._kind(rec, trusted) if waiting else None,
                        "reviewer" if waiting else None,
                        stamp(now),
                        stamp(now + self.sla) if waiting else None,
                    ),
                )
                _event(conn, rec.request_id, "opened", AWAITING, "model", now, route=rec.route)
                if not waiting:
                    _event(conn, rec.request_id, "finished", state, actor, now, digest=digest)
                    _effect(conn, rec.request_id, 1, state, actor, now)
            elif row["digest"] == digest:
                return Case.from_row(row)
            elif row["state"] in (AWAITING, INFO_REQUESTED):
                # A person owns this case. The new recommendation is what they will now see, and
                # the case keeps waiting for them whatever the model now says.
                reopened = row["state"] == INFO_REQUESTED
                conn.execute(
                    "UPDATE cases SET route = ?, reason = ?, citations = ?, digest = ?, state = ?,"
                    " kind = ?, assignee_role = ?, due_at = ?, version = version + 1"
                    " WHERE request_id = ?",
                    (
                        rec.route,
                        rec.reason,
                        json.dumps(list(rec.citations)),
                        digest,
                        AWAITING,
                        self._kind(rec, trusted),
                        "reviewer" if reopened else row["assignee_role"],
                        stamp(now + self.sla) if reopened else row["due_at"],
                        rec.request_id,
                    ),
                )
                kind = "reopened" if reopened else "superseded"
                _event(conn, rec.request_id, kind, AWAITING, "model", now, route=rec.route)
            else:
                raise Conflict("case_closed")
            self.fault("submit.before_commit")
            return Case.from_row(_case_row(conn, rec.request_id))

    def submit_model_output(self, request_id: str, text: str) -> Case:
        """Parse and record a model's answer. Output that cannot be used goes to a person."""
        try:
            rec = parse_model_output(request_id, text)
        except InvalidRecommendation:
            rec = Recommendation.invalid(request_id)
        return self.submit(rec)

    def decide(
        self,
        user: Principal,
        request_id: str,
        decision: str,
        digest: str,
        note: str | None = None,
    ) -> Case:
        if user.role not in DECIDER_ROLES:
            raise NotAllowed("forbidden")
        if decision not in DECISIONS:
            raise ValueError("unknown decision")
        now = self.clock()
        with self.store.transaction() as conn:
            row = _case_row(conn, request_id)
            # Visibility first, so a hidden case answers exactly like a missing one.
            if row is None or not _can_see(user, row["region"]):
                raise NotFound("not_found")
            if row["state"] != AWAITING:
                raise Conflict("already_decided")
            if row["assignee_role"] == "medical_director" and user.role != "medical_director":
                raise Conflict("reassigned")
            if not hmac.compare_digest(row["digest"].encode(), digest.encode()):
                raise Conflict("stale_recommendation")
            state = OUTCOME[decision]
            version = row["version"] + 1
            conn.execute(
                "UPDATE cases SET state = ?, version = ? WHERE request_id = ?",
                (state, version, request_id),
            )
            _event(
                conn,
                request_id,
                "decided",
                state,
                user.subject,
                now,
                role=user.role,
                region=user.region,
                decision=decision,
                digest=digest,
                note=note,
            )
            _effect(conn, request_id, version, state, user.subject, now)
            self.fault("decide.before_commit")
            return Case.from_row(_case_row(conn, request_id))

    def escalate_due(self) -> list[str]:
        """Hand overdue cases to the medical directors. Never changes what a case decides."""
        now = self.clock()
        with self.store.transaction() as conn:
            due = [
                r["request_id"]
                for r in conn.execute(
                    "SELECT request_id FROM cases WHERE state = ? AND assignee_role = 'reviewer'"
                    " AND due_at <= ? ORDER BY request_id",
                    (AWAITING, stamp(now)),
                )
            ]
            for request_id in due:
                conn.execute(
                    "UPDATE cases SET assignee_role = 'medical_director', version = version + 1"
                    " WHERE request_id = ?",
                    (request_id,),
                )
                _event(conn, request_id, "escalated", AWAITING, RULE_SLA, now)
            self.fault("escalate.before_commit")
        return due

    # -- reads --------------------------------------------------------------------------------

    def queue(self, user: Principal) -> list[Case]:
        """The cases this caller may decide now, oldest deadline first."""
        if user.role not in DECIDER_ROLES:
            raise NotAllowed("forbidden")
        with self.store.reading() as conn:
            rows = conn.execute(
                "SELECT * FROM cases WHERE state = ? ORDER BY due_at, request_id", (AWAITING,)
            ).fetchall()
        return [
            Case.from_row(r)
            for r in rows
            if _can_see(user, r["region"])
            and (r["assignee_role"] == "reviewer" or user.role == "medical_director")
        ]

    def get(self, user: Principal, request_id: str) -> Case:
        if user.role not in DECIDER_ROLES:
            raise NotAllowed("forbidden")
        with self.store.reading() as conn:
            row = _case_row(conn, request_id)
        if row is None or not _can_see(user, row["region"]):
            raise NotFound("not_found")
        return Case.from_row(row)


def _consistent(user: Principal) -> bool:
    """The same pairing rule as `fde.app_role()` in the database (Day 3).

    The token layer never produces a reviewer with region `*`, but the access oracle would let
    one see every region, and the first version of this module trusted the caller to be well
    formed. A test written to break it found that, so the pairing is checked here too.
    """
    if user.role == "medical_director":
        return user.region == "*"
    return user.role == "reviewer" and user.region in REGIONS


def _can_see(user: Principal, region: str) -> bool:
    return _consistent(user) and can_read_request(
        {"role": user.role, "region": user.region}, {"region": region}
    )


def _case_row(conn, request_id: str):
    return conn.execute("SELECT * FROM cases WHERE request_id = ?", (request_id,)).fetchone()


def _event(conn, request_id, kind, state, actor, now, *, role=None, region=None, **data) -> None:
    conn.execute(
        "INSERT INTO events (request_id, kind, state, actor, actor_role, actor_region, data, at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            request_id,
            kind,
            state,
            actor,
            role,
            region,
            json.dumps(data, sort_keys=True),
            stamp(now),
        ),
    )


def _effect(conn, request_id: str, version: int, state: str, actor: str, now: datetime) -> None:
    """Queue the message for the claims system in the same transaction as the decision."""
    payload = {"request_id": request_id, "status": state, "decided_by": actor}
    conn.execute(
        "INSERT INTO outbox (effect_id, request_id, payload, created_at) VALUES (?, ?, ?, ?)",
        (f"{request_id}/v{version}", request_id, json.dumps(payload, sort_keys=True), stamp(now)),
    )
