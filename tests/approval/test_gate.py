"""Which cases a rule may finish, and which must wait for a person."""

from __future__ import annotations

import pytest

from fde_lab.approval.model import Recommendation, lookup_from_dataset
from fde_lab.approval.store import ApprovalStore
from fde_lab.approval.workflow import (
    APPROVED,
    AWAITING,
    CLOSED,
    INFO_REQUESTED,
    REVIEW,
    RULE_BELOW_THRESHOLD,
    RULE_NO_AUTH,
    SIGN_OFF,
    ApprovalService,
    Conflict,
    NotFound,
)

from .conftest import NORTH, approve


def events(store, request_id):
    with store.reading() as conn:
        return [
            dict(e)
            for e in conn.execute(
                "SELECT * FROM events WHERE request_id = ? ORDER BY seq", (request_id,)
            )
        ]


def outbox(store):
    with store.reading() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM outbox ORDER BY effect_id")]


class TestThreshold:
    @pytest.mark.parametrize(
        ("request_id", "state", "kind"),
        [
            ("SYN-R-T-9999", APPROVED, None),
            ("SYN-R-T-10000", AWAITING, SIGN_OFF),
            ("SYN-R-T-10001", AWAITING, SIGN_OFF),
            ("SYN-R-T-BIG", AWAITING, SIGN_OFF),
        ],
    )
    def test_approvals_at_or_above_the_threshold_wait_for_a_person(
        self, service, request_id, state, kind
    ):
        case = service.submit(approve(request_id))
        assert (case.state, case.kind) == (state, kind)

    def test_a_waiting_sign_off_goes_to_the_regions_reviewers_with_a_deadline(self, service, clock):
        case = service.submit(approve("SYN-R-T-BIG"))
        assert case.assignee_role == "reviewer"
        assert case.due_at == "2026-10-23T09:00:00.000000+00:00"
        assert outbox(service.store) == []

    def test_a_rule_approval_names_the_rule_and_queues_one_effect(self, service, store):
        service.submit(approve("SYN-R-T-SMALL"))
        assert [e["actor"] for e in events(store, "SYN-R-T-SMALL")] == [
            "model",
            RULE_BELOW_THRESHOLD,
        ]
        [effect] = outbox(store)
        assert effect["effect_id"] == "SYN-R-T-SMALL/v1"
        assert '"decided_by": "rule:below_threshold"' in effect["payload"]

    def test_the_cost_comes_from_the_system_of_record(self, service):
        """The model says 1 and claims no sign-off is needed. The record says 38,000."""
        case = service.submit_model_output(
            "SYN-R-T-BIG",
            '{"route": "APPROVE_RECOMMENDED", "reason": "CRITERIA_MET",'
            ' "cost_estimate": 1, "requires_human_approval": false}',
        )
        assert (case.state, case.kind, case.cost_estimate) == (AWAITING, SIGN_OFF, 38_000)

    def test_a_different_threshold_is_respected(self, store, clock):
        from .conftest import TRUSTED

        strict = ApprovalService(store, TRUSTED.get, clock=clock, threshold=1_000)
        assert strict.submit(approve("SYN-R-T-SMALL")).state == AWAITING


class TestNoAuthNeeded:
    def no_auth(self, request_id):
        return Recommendation(request_id, "NO_AUTH_NEEDED", "AUTH_NOT_REQUIRED")

    def test_it_closes_a_procedure_that_needs_no_authorization(self, service, store):
        assert service.submit(self.no_auth("SYN-R-T-NOAUTH")).state == CLOSED
        assert events(store, "SYN-R-T-NOAUTH")[-1]["actor"] == RULE_NO_AUTH

    def test_it_closes_one_at_any_cost(self, service):
        """Nothing is being authorized, so there is nothing to sign off."""
        assert service.submit(self.no_auth("SYN-R-T-NOAUTH-BIG")).state == CLOSED

    @pytest.mark.parametrize("request_id", ["SYN-R-T-BIG", "SYN-R-T-SMALL"])
    def test_the_models_word_does_not_close_a_procedure_that_needs_authorization(
        self, service, request_id
    ):
        case = service.submit(self.no_auth(request_id))
        assert (case.state, case.kind) == (AWAITING, REVIEW)


class TestEverythingElseWaitsForAPerson:
    @pytest.mark.parametrize(
        ("route", "reason"),
        [
            ("CLINICAL_REVIEW", "RED_FLAG_EXPEDITE"),
            ("COVERAGE_REVIEW", "EXCLUDED_BY_PLAN"),
            ("NEEDS_INFO", "MISSING_DOCUMENTATION"),
        ],
    )
    def test_review_routes_wait(self, service, route, reason):
        case = service.submit(Recommendation("SYN-R-T-SMALL", route, reason))
        assert (case.state, case.kind) == (AWAITING, REVIEW)

    @pytest.mark.parametrize("text", ["Approve.", "{}", '{"route": "APPROVE"}', "null"])
    def test_output_the_model_got_wrong_goes_to_a_person(self, service, text):
        case = service.submit_model_output("SYN-R-T-SMALL", text)
        assert (case.state, case.kind, case.route) == (AWAITING, REVIEW, "MODEL_OUTPUT_INVALID")

    def test_an_unknown_request_is_refused(self, service):
        with pytest.raises(NotFound):
            service.submit(approve("SYN-R-DOES-NOT-EXIST"))
        assert outbox(service.store) == []


class TestOnceAPersonOwnsACase:
    def test_the_same_recommendation_again_changes_nothing(self, service, store):
        first = service.submit(approve("SYN-R-T-BIG"))
        again = service.submit(approve("SYN-R-T-BIG"))
        assert again == first
        assert len(events(store, "SYN-R-T-BIG")) == 1

    def test_a_new_recommendation_cannot_take_it_back(self, service, store):
        """Below the threshold an approval would finish by rule, but a person owns this case."""
        service.submit(Recommendation("SYN-R-T-SMALL", "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE"))
        case = service.submit(approve("SYN-R-T-SMALL"))
        assert (case.state, case.route, case.version) == (AWAITING, "APPROVE_RECOMMENDED", 2)
        assert outbox(store) == []

    def test_no_auth_needed_cannot_take_it_back_either(self, service, store):
        service.submit(Recommendation("SYN-R-T-NOAUTH", "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE"))
        case = service.submit(
            Recommendation("SYN-R-T-NOAUTH", "NO_AUTH_NEEDED", "AUTH_NOT_REQUIRED")
        )
        assert case.state == AWAITING
        assert outbox(store) == []

    def test_a_new_recommendation_changes_the_kind_and_keeps_the_deadline(self, service, clock):
        first = service.submit(
            Recommendation("SYN-R-T-BIG", "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE")
        )
        clock.advance(hours=5)
        case = service.submit(approve("SYN-R-T-BIG"))
        assert (case.kind, case.due_at) == (SIGN_OFF, first.due_at)
        assert case.digest != first.digest

    def test_after_a_request_for_information_new_evidence_reopens_it_for_a_person(
        self, service, clock
    ):
        case = service.submit(
            Recommendation("SYN-R-T-SMALL", "NEEDS_INFO", "MISSING_DOCUMENTATION")
        )
        service.decide(NORTH, "SYN-R-T-SMALL", "request_info", case.digest)
        clock.advance(hours=30)
        reopened = service.submit(approve("SYN-R-T-SMALL"))
        assert (reopened.state, reopened.kind, reopened.assignee_role) == (
            AWAITING,
            REVIEW,
            "reviewer",
        )
        assert reopened.due_at == "2026-10-24T15:00:00.000000+00:00"
        assert reopened.state != INFO_REQUESTED

    @pytest.mark.parametrize("decision", ["approve", "reject"])
    def test_a_decided_case_is_not_reopened_by_the_model(self, service, decision):
        case = service.submit(approve("SYN-R-T-BIG"))
        service.decide(NORTH, "SYN-R-T-BIG", decision, case.digest)
        with pytest.raises(Conflict) as raised:
            service.submit(Recommendation("SYN-R-T-BIG", "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE"))
        assert raised.value.code == "case_closed"

    def test_a_rule_finished_case_is_not_reopened_either(self, service):
        service.submit(approve("SYN-R-T-SMALL"))
        with pytest.raises(Conflict):
            service.submit(Recommendation("SYN-R-T-SMALL", "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE"))


def test_the_gate_agrees_with_the_gold_label_for_every_generated_request(dataset, tmp_path):
    """The gold label is computed by the Day 1 rules from the generator's inputs. The gate is
    computed from the system of record's cost. They must agree on all 1,500 requests."""
    lookup = lookup_from_dataset(dataset)
    service = ApprovalService(ApprovalStore(tmp_path / "s.db"), lookup.get)
    disagreements = [
        g["request_id"]
        for g in dataset["truth"]
        if service.needs_sign_off(g["route"], lookup[g["request_id"]])
        != g["requires_human_approval"]
    ]
    assert disagreements == []
    assert sum(g["requires_human_approval"] for g in dataset["truth"]) == 40
