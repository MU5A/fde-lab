"""Fixtures for the approval workflow tests. Token fixtures live in tests/support.py."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from fde_lab.approval.claims import ClaimsLedger
from fde_lab.approval.model import Recommendation, TrustedRequest
from fde_lab.approval.store import ApprovalStore
from fde_lab.approval.workflow import ApprovalService
from support import (  # noqa: F401  (fixtures are registered by importing them)
    bearer,
    mint,
    signing_key,
    verifier,
)

START = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)

# Hand-built requests, so each boundary is exact. The generated dataset has no cost between
# 9,000 and 11,000, so it cannot test the threshold on its own.
TRUSTED = {
    t.request_id: t
    for t in (
        TrustedRequest("SYN-R-T-BIG", "north", 38_000, True),
        TrustedRequest("SYN-R-T-9999", "north", 9_999, True),
        TrustedRequest("SYN-R-T-10000", "north", 10_000, True),
        TrustedRequest("SYN-R-T-10001", "north", 10_001, True),
        TrustedRequest("SYN-R-T-SMALL", "north", 1_400, True),
        TrustedRequest("SYN-R-T-COAST", "coast", 38_000, True),
        TrustedRequest("SYN-R-T-NOAUTH", "north", 900, False),
        TrustedRequest("SYN-R-T-NOAUTH-BIG", "north", 12_000, False),
    )
}


@dataclass(frozen=True)
class Person:
    subject: str
    role: str
    region: str


NORTH = Person("sub-reviewer-north", "reviewer", "north")
NORTH_2 = Person("sub-reviewer-north-2", "reviewer", "north")
COAST = Person("sub-reviewer-coast", "reviewer", "coast")
DIRECTOR = Person("sub-medical-director", "medical_director", "*")
ANALYST = Person("sub-analyst-north", "claims_analyst", "north")
ADMIN = Person("sub-admin", "admin", "*")


class Clock:
    def __init__(self, now: datetime = START):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


def approve(request_id: str) -> Recommendation:
    return Recommendation(request_id, "APPROVE_RECOMMENDED", "CRITERIA_MET", ("POL-1",))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path):
    return ApprovalStore(tmp_path / "store.db")


@pytest.fixture
def ledger(tmp_path):
    return ClaimsLedger(tmp_path / "ledger.db")


@pytest.fixture
def service(store, clock):
    return ApprovalService(store, TRUSTED.get, clock=clock)
