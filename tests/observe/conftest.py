"""Fixtures for the observability tests: a small workflow whose clock the test controls."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from fde_lab.approval.model import Recommendation, TrustedRequest
from fde_lab.approval.store import ApprovalStore
from fde_lab.approval.worker import deliver_pending
from fde_lab.approval.workflow import ApprovalService
from fde_lab.inference.triage import Outcome
from fde_lab.observe.health import health
from fde_lab.observe.telemetry import Telemetry
from support import (  # noqa: F401  (fixtures are registered by importing them)
    bearer,
    mint,
    signing_key,
    verifier,
)

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
ROUTES = {
    "APPROVE_RECOMMENDED": "CRITERIA_MET",
    "NEEDS_INFO": "MISSING_DOCUMENTATION",
    "CLINICAL_REVIEW": "CONSERVATIVE_THERAPY_NOT_MET",
    "NO_AUTH_NEEDED": "AUTH_NOT_REQUIRED",
}


class Person:
    def __init__(self, role: str, region: str):
        self.subject, self.role, self.region = f"sub-{role}-{region}", role, region


class World:
    """Requests named `<region>-<n>`, a workflow, telemetry, and one clock for all of it."""

    def __init__(self, root):
        self.now = NOW
        self.costs: dict[str, int] = {}
        self.no_auth: set[str] = set()
        self.store = ApprovalStore(root / "approvals.db")
        self.telemetry = Telemetry(root / "telemetry.db")
        self.service = ApprovalService(self.store, self._lookup, clock=lambda: self.now)

    def _lookup(self, request_id: str) -> TrustedRequest:
        return TrustedRequest(
            request_id,
            request_id.split("-")[0],
            self.costs.get(request_id, 1_400),
            request_id not in self.no_auth,
        )

    def submit(
        self, request_id: str, route="APPROVE_RECOMMENDED", ago=timedelta(hours=1), cost=None
    ):
        if cost is not None:
            self.costs[request_id] = cost
        if route == "NO_AUTH_NEEDED":
            self.no_auth.add(request_id)
        self.now = NOW - ago
        try:
            return self.service.submit(Recommendation(request_id, route, ROUTES[route]))
        finally:
            self.now = NOW

    def decide(self, request_id: str, decision: str, ago=timedelta(minutes=30)):
        director = Person("medical_director", "*")
        digest = self.service.get(director, request_id).digest
        self.now = NOW - ago
        try:
            return self.service.decide(director, request_id, decision, digest)
        finally:
            self.now = NOW

    def call(self, request_id: str, code="", seconds=0.5, ago=timedelta(hours=1), **kwargs):
        outcome = Outcome(request_id, "" if code else "{}", code, seconds=seconds, **kwargs)
        assert self.telemetry.record_triage(outcome, request_id.split("-")[0], NOW - ago)

    def handled(self, request_id: str, **kwargs):
        """A request the workflow recorded, telemetry measured and the worker delivered."""
        self.submit(request_id, **kwargs)
        self.call(request_id)
        deliver_pending(self.store, lambda *_: None, clock=lambda: NOW)

    def report(self, **kwargs) -> dict:
        return health(self.store, self.telemetry, NOW, **kwargs)

    def tenant(self, name="north", **kwargs) -> dict:
        return next(t for t in self.report(**kwargs)["tenants"] if t["tenant"] == name)

    def signal(self, signal: str, tenant="north", **kwargs) -> dict:
        return next(s for s in self.tenant(tenant, **kwargs)["signals"] if s["name"] == signal)

    def shared(self, signal: str, **kwargs) -> dict:
        signals = self.report(**kwargs)["platform"]["signals"]
        return next(s for s in signals if s["name"] == signal)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)
