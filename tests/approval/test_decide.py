"""Who may decide, on what, and what a decision records."""

from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from fde_lab.approval.model import Recommendation
from fde_lab.approval.workflow import (
    APPROVED,
    AWAITING,
    INFO_REQUESTED,
    REJECTED,
    RULE_SLA,
    Conflict,
    NotAllowed,
    NotFound,
)

from .conftest import ADMIN, ANALYST, COAST, DIRECTOR, NORTH, NORTH_2, Person, approve


@pytest.fixture
def big(service):
    """A sign-off case in the north region."""
    return service.submit(approve("SYN-R-T-BIG"))


def last_event(store, request_id):
    with store.reading() as conn:
        return dict(
            conn.execute(
                "SELECT * FROM events WHERE request_id = ? ORDER BY seq DESC LIMIT 1", (request_id,)
            ).fetchone()
        )


def error(call):
    try:
        call()
    except Exception as exc:  # noqa: BLE001  (the type and code are what is compared)
        return type(exc), getattr(exc, "code", None)
    return None


class TestWhoMayDecide:
    def test_a_reviewer_in_the_region_may(self, service, big):
        assert service.decide(NORTH, big.request_id, "approve", big.digest).state == APPROVED

    def test_a_medical_director_may_in_any_region(self, service):
        case = service.submit(approve("SYN-R-T-COAST"))
        assert service.decide(DIRECTOR, case.request_id, "approve", case.digest).state == APPROVED

    def test_a_reviewer_from_another_region_gets_not_found(self, service, big):
        with pytest.raises(NotFound):
            service.decide(COAST, big.request_id, "approve", big.digest)
        assert service.get(NORTH, big.request_id).state == AWAITING

    @pytest.mark.parametrize("person", [ANALYST, ADMIN])
    def test_roles_that_never_decide_are_refused_before_anything_is_read(
        self, service, big, person
    ):
        with pytest.raises(NotAllowed):
            service.decide(person, big.request_id, "approve", big.digest)
        with pytest.raises(NotAllowed):
            service.queue(person)
        with pytest.raises(NotAllowed):
            service.get(person, big.request_id)

    @pytest.mark.parametrize(
        "person",
        [
            Person("sub-x", "reviewer", "*"),
            Person("sub-x", "reviewer", ""),
            Person("sub-x", "Reviewer", "north"),
            Person("sub-x", "medical_director ", "*"),
            Person("sub-x", "medical_director", "north"),
        ],
    )
    def test_near_miss_identities_decide_nothing(self, service, big, person):
        assert error(lambda: service.decide(person, big.request_id, "approve", big.digest)) in {
            (NotFound, "not_found"),
            (NotAllowed, "forbidden"),
        }
        assert service.get(NORTH, big.request_id).state == AWAITING

    def test_a_hidden_case_answers_exactly_like_a_missing_one(self, service, big):
        decided = service.submit(approve("SYN-R-T-COAST"))
        service.decide(DIRECTOR, decided.request_id, "approve", decided.digest)
        hidden_open = error(lambda: service.decide(COAST, big.request_id, "approve", "0" * 64))
        hidden_decided = error(
            lambda: service.decide(NORTH, decided.request_id, "approve", decided.digest)
        )
        missing = error(lambda: service.decide(COAST, "SYN-R-NOPE", "approve", "0" * 64))
        assert hidden_open == hidden_decided == missing == (NotFound, "not_found")

    def test_an_unknown_decision_is_refused(self, service, big):
        with pytest.raises(ValueError):
            service.decide(NORTH, big.request_id, "deny", big.digest)
        assert service.get(NORTH, big.request_id).state == AWAITING


class TestWhatADecisionMustMatch:
    def test_a_decision_on_a_replaced_recommendation_is_stale(self, service, big):
        newer = service.submit(
            Recommendation(big.request_id, "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE")
        )
        with pytest.raises(Conflict) as raised:
            service.decide(NORTH, big.request_id, "approve", big.digest)
        assert raised.value.code == "stale_recommendation"
        assert service.decide(NORTH, big.request_id, "approve", newer.digest).state == APPROVED

    @pytest.mark.parametrize("digest", ["", "0" * 64, "x"])
    def test_a_made_up_digest_is_stale(self, service, big, digest):
        with pytest.raises(Conflict) as raised:
            service.decide(NORTH, big.request_id, "approve", digest)
        assert raised.value.code == "stale_recommendation"

    def test_a_case_is_decided_once(self, service, big):
        service.decide(NORTH, big.request_id, "reject", big.digest)
        for person in (NORTH, NORTH_2, DIRECTOR):
            with pytest.raises(Conflict) as raised:
                service.decide(person, big.request_id, "approve", big.digest)
            assert raised.value.code == "already_decided"
        assert service.get(NORTH, big.request_id).state == REJECTED

    def test_a_rule_finished_case_cannot_be_decided(self, service):
        case = service.submit(approve("SYN-R-T-SMALL"))
        with pytest.raises(Conflict):
            service.decide(NORTH, case.request_id, "reject", case.digest)


class TestWhatIsRecorded:
    @pytest.mark.parametrize(
        ("decision", "state"),
        [("approve", APPROVED), ("reject", REJECTED), ("request_info", INFO_REQUESTED)],
    )
    def test_the_decision_names_the_person_their_role_region_and_what_they_saw(
        self, service, store, big, decision, state
    ):
        service.decide(NORTH, big.request_id, decision, big.digest, note="seen the MRI")
        event = last_event(store, big.request_id)
        assert (event["kind"], event["state"], event["actor"]) == ("decided", state, NORTH.subject)
        assert (event["actor_role"], event["actor_region"]) == ("reviewer", "north")
        data = json.loads(event["data"])
        assert data == {"decision": decision, "digest": big.digest, "note": "seen the MRI"}
        with store.reading() as conn:
            effect = conn.execute("SELECT * FROM outbox").fetchone()
        assert effect["effect_id"] == f"{big.request_id}/v2"
        assert json.loads(effect["payload"]) == {
            "request_id": big.request_id,
            "status": state,
            "decided_by": NORTH.subject,
        }

    @pytest.mark.parametrize(
        "statement", ["UPDATE events SET actor = 'someone-else'", "DELETE FROM events"]
    )
    def test_the_event_log_cannot_be_rewritten(self, service, store, big, statement):
        service.decide(NORTH, big.request_id, "approve", big.digest)
        with (
            store.transaction() as conn,
            pytest.raises(sqlite3.IntegrityError, match="append-only"),
        ):
            conn.execute(statement)
        assert last_event(store, big.request_id)["actor"] == NORTH.subject


class TestTwoPeopleAtOnce:
    def test_exactly_one_of_twenty_simultaneous_decisions_wins(self, service, big):
        barrier = threading.Barrier(20)
        outcomes = []

        def decide(i):
            person = Person(f"sub-{i}", "reviewer", "north")
            barrier.wait()
            outcomes.append(
                error(lambda: service.decide(person, big.request_id, "approve", big.digest))
            )

        threads = [threading.Thread(target=decide, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count(None) == 1
        assert outcomes.count((Conflict, "already_decided")) == 19
        with service.store.reading() as conn:
            assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
            decided = conn.execute("SELECT count(*) FROM events WHERE kind = 'decided'")
            assert decided.fetchone()[0] == 1


class TestEscalation:
    def test_nothing_is_due_one_second_before_the_deadline(self, service, clock, big):
        clock.advance(hours=48, seconds=-1)
        assert service.escalate_due() == []

    def test_at_the_deadline_the_case_goes_to_the_medical_directors(
        self, service, store, clock, big
    ):
        clock.advance(hours=48)
        assert service.escalate_due() == [big.request_id]
        case = service.get(DIRECTOR, big.request_id)
        assert (case.state, case.assignee_role) == (AWAITING, "medical_director")
        assert last_event(store, big.request_id)["actor"] == RULE_SLA

    def test_escalation_never_decides_and_never_queues_an_effect(self, service, store, clock, big):
        clock.advance(days=30)
        service.escalate_due()
        clock.advance(days=30)
        assert service.escalate_due() == []
        with store.reading() as conn:
            assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
        assert service.get(NORTH, big.request_id).state == AWAITING

    def test_after_escalation_reviewers_cannot_decide_and_directors_can(self, service, clock, big):
        clock.advance(hours=48)
        service.escalate_due()
        with pytest.raises(Conflict) as raised:
            service.decide(NORTH, big.request_id, "approve", big.digest)
        assert raised.value.code == "reassigned"
        assert big.request_id not in [c.request_id for c in service.queue(NORTH)]
        assert big.request_id in [c.request_id for c in service.queue(DIRECTOR)]
        assert service.decide(DIRECTOR, big.request_id, "approve", big.digest).state == APPROVED

    def test_a_decided_case_is_never_escalated(self, service, clock, big):
        service.decide(NORTH, big.request_id, "approve", big.digest)
        clock.advance(days=3)
        assert service.escalate_due() == []


class TestQueue:
    def test_each_person_sees_what_they_may_decide_oldest_deadline_first(self, service, clock):
        service.submit(approve("SYN-R-T-BIG"))
        clock.advance(hours=1)
        service.submit(approve("SYN-R-T-COAST"))
        clock.advance(hours=1)
        service.submit(approve("SYN-R-T-10000"))
        service.submit(approve("SYN-R-T-SMALL"))  # finished by rule, so in nobody's queue
        assert [c.request_id for c in service.queue(NORTH)] == ["SYN-R-T-BIG", "SYN-R-T-10000"]
        assert [c.request_id for c in service.queue(COAST)] == ["SYN-R-T-COAST"]
        assert [c.request_id for c in service.queue(DIRECTOR)] == [
            "SYN-R-T-BIG",
            "SYN-R-T-COAST",
            "SYN-R-T-10000",
        ]

    def test_a_decided_case_leaves_the_queue(self, service, big):
        service.decide(NORTH, big.request_id, "approve", big.digest)
        assert service.queue(NORTH) == []


class TestAFailureInsideAChangeLeavesNothing:
    """An exception before commit (not a kill) must roll back, not commit half a change."""

    def boom(self, point):
        def fault(reached):
            if reached == point:
                raise RuntimeError("injected")

        return fault

    def test_a_failed_decision_leaves_the_case_waiting(self, store, clock):
        from fde_lab.approval.workflow import ApprovalService

        from .conftest import TRUSTED

        case = ApprovalService(store, TRUSTED.get, clock=clock).submit(approve("SYN-R-T-BIG"))
        failing = ApprovalService(
            store, TRUSTED.get, clock=clock, fault=self.boom("decide.before_commit")
        )
        with pytest.raises(RuntimeError):
            failing.decide(NORTH, case.request_id, "approve", case.digest)
        with store.reading() as conn:
            assert conn.execute("SELECT state FROM cases").fetchone()[0] == AWAITING
            assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 1

    def test_a_failed_submit_leaves_nothing(self, store, clock):
        from fde_lab.approval.workflow import ApprovalService

        from .conftest import TRUSTED

        failing = ApprovalService(
            store, TRUSTED.get, clock=clock, fault=self.boom("submit.before_commit")
        )
        with pytest.raises(RuntimeError):
            failing.submit(approve("SYN-R-T-SMALL"))
        with store.reading() as conn:
            for table in ("cases", "events", "outbox"):
                assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
