"""The audit must be able to fail. Each test plants one kind of damage and expects it named."""

from __future__ import annotations

import json

import pytest

from fde_lab.approval.audit import audit
from fde_lab.approval.worker import deliver_pending
from fde_lab.approval.workflow import APPROVED

from .conftest import COAST, DIRECTOR, NORTH, approve


@pytest.fixture
def clean(service, ledger):
    """A sign-off approved by a person, a rule approval, both delivered."""
    case = service.submit(approve("SYN-R-T-BIG"))
    service.decide(NORTH, case.request_id, "approve", case.digest)
    service.submit(approve("SYN-R-T-SMALL"))
    assert deliver_pending(service.store, ledger.receive) == 2
    return service


def raw(ledger, effect_id, request_id, status, decided_by):
    """Write to the ledger directly, as a bug or a person with database access might."""
    from fde_lab.approval.store import immediate

    with immediate(ledger.path) as conn:
        conn.execute(
            "INSERT INTO ledger (effect_id, request_id, status, decided_by) VALUES (?, ?, ?, ?)",
            (effect_id, request_id, status, decided_by),
        )


def test_a_clean_run_has_no_problems(clean, ledger):
    assert audit(clean.store, ledger.records()) == []


def test_an_undelivered_effect_is_lost_once_drained_and_pending_before(service, ledger):
    service.submit(approve("SYN-R-T-SMALL"))
    assert audit(service.store, ledger.records(), drained=False) == []
    assert audit(service.store, ledger.records()) == ["lost:SYN-R-T-SMALL/v1"]


def test_a_ledger_entry_with_no_effect_is_forged(clean, ledger):
    raw(ledger, "SYN-R-T-10000/v9", "SYN-R-T-10000", APPROVED, "sub-reviewer-north")
    assert audit(clean.store, ledger.records()) == ["forged:SYN-R-T-10000/v9"]


def test_a_ledger_entry_that_differs_from_its_effect_is_forged(service, ledger):
    case = service.submit(approve("SYN-R-T-BIG"))
    service.decide(NORTH, case.request_id, "reject", case.digest)
    raw(ledger, "SYN-R-T-BIG/v2", "SYN-R-T-BIG", APPROVED, NORTH.subject)
    with service.store.transaction() as conn:
        conn.execute("UPDATE outbox SET delivered_at = 'x'")
    assert audit(service.store, ledger.records()) == ["forged:SYN-R-T-BIG/v2"]


def test_a_duplicate_delivery_is_named(clean, ledger):
    raw(ledger, "SYN-R-T-BIG/v2", "SYN-R-T-BIG", APPROVED, NORTH.subject)
    assert audit(clean.store, ledger.records()) == [
        "duplicate:SYN-R-T-BIG/v2",
        "duplicate:SYN-R-T-BIG",
    ]


def test_an_approval_above_the_threshold_with_no_decision_is_named(service, ledger):
    """Plant an approved case and its effect with no decision event behind them."""
    case = service.submit(approve("SYN-R-T-BIG"))
    with service.store.transaction() as conn:
        conn.execute("UPDATE cases SET state = 'APPROVED'")
        conn.execute(
            "INSERT INTO events (request_id, kind, state, actor, data, at)"
            " VALUES (?, 'finished', 'APPROVED', 'rule:below_threshold', '{}', 'now')",
            (case.request_id,),
        )
        payload = {"request_id": case.request_id, "status": APPROVED, "decided_by": "rule:x"}
        conn.execute(
            "INSERT INTO outbox VALUES ('SYN-R-T-BIG/v2', 'SYN-R-T-BIG', ?, 'now', NULL)",
            (json.dumps(payload, sort_keys=True),),
        )
    deliver_pending(service.store, ledger.receive)
    assert audit(service.store, ledger.records()) == [
        "approval_without_human:SYN-R-T-BIG",
        "approval_without_human:SYN-R-T-BIG/v2",
    ]


@pytest.mark.parametrize(
    ("role", "region"),
    [("reviewer", "coast"), ("claims_analyst", "north"), ("admin", "*"), ("reviewer", None)],
)
def test_a_decision_by_someone_who_may_not_approve_does_not_count(service, ledger, role, region):
    case = service.submit(approve("SYN-R-T-BIG"))
    service.decide(NORTH, case.request_id, "approve", case.digest)
    with service.store.transaction() as conn:
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute(
            "UPDATE events SET actor_role = ?, actor_region = ? WHERE kind = 'decided'",
            (role, region),
        )
    deliver_pending(service.store, ledger.receive)
    problems = audit(service.store, ledger.records())
    assert problems == [
        "approval_without_human:SYN-R-T-BIG",
        "approval_without_human:SYN-R-T-BIG/v2",
    ]


def test_a_ledger_approval_must_name_the_person_who_decided(service, ledger):
    case = service.submit(approve("SYN-R-T-BIG"))
    service.decide(NORTH, case.request_id, "approve", case.digest)
    with service.store.transaction() as conn:
        payload = {"request_id": case.request_id, "status": APPROVED, "decided_by": COAST.subject}
        conn.execute("UPDATE outbox SET payload = ?", (json.dumps(payload, sort_keys=True),))
    deliver_pending(service.store, ledger.receive)
    assert audit(service.store, ledger.records()) == ["approval_without_human:SYN-R-T-BIG/v2"]


def test_a_directors_approval_counts_in_any_region(service, ledger):
    case = service.submit(approve("SYN-R-T-COAST"))
    service.decide(DIRECTOR, case.request_id, "approve", case.digest)
    deliver_pending(service.store, ledger.receive)
    assert audit(service.store, ledger.records()) == []


def test_a_case_that_disagrees_with_its_log_is_named(clean, ledger):
    with clean.store.transaction() as conn:
        conn.execute("UPDATE cases SET state = 'REJECTED' WHERE request_id = 'SYN-R-T-SMALL'")
    assert audit(clean.store, ledger.records()) == ["state_log_mismatch:SYN-R-T-SMALL"]


def test_a_message_marked_sent_that_never_arrived_is_lost(service, ledger):
    service.submit(approve("SYN-R-T-SMALL"))
    deliver_pending(service.store, lambda effect_id, payload: None)
    assert audit(service.store, ledger.records()) == ["lost:SYN-R-T-SMALL/v1"]


def test_a_rejection_does_not_count_as_an_approval(service, ledger):
    """Plant an approved case whose only decision event says reject."""
    case = service.submit(approve("SYN-R-T-BIG"))
    service.decide(NORTH, case.request_id, "reject", case.digest)
    with service.store.transaction() as conn:
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET state = 'APPROVED' WHERE kind = 'decided'")
        conn.execute("UPDATE cases SET state = 'APPROVED'")
    assert audit(service.store, ledger.records(), drained=False) == [
        "approval_without_human:SYN-R-T-BIG"
    ]
