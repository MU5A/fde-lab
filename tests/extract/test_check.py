"""The checks against the directory and the rest of the page, and the hand-off to the Day 6 gate."""

from __future__ import annotations

import pytest

from fde_lab.approval.model import TrustedRequest
from fde_lab.approval.store import ApprovalStore
from fde_lab.approval.workflow import AWAITING, SIGN_OFF, ApprovalService
from fde_lab.extract import check as check_module
from fde_lab.extract.check import (
    FEE_SCHEDULE,
    NEAR_THRESHOLD,
    NeedsVerification,
    extract,
    trusted_request,
)
from fde_lab.extract.evaluate import _swap as swap
from fde_lab.extract.evaluate import expected_values, read_values
from fde_lab.extract.form import render

OTHER_MEMBER = "SYN-M-001772"  # one digit from the base form's SYN-M-001722, and a real member


def reasons(page, directory, cross_checks=True):
    return extract(page, directory, cross_checks).reasons


def test_the_clean_base_form_is_accepted(page, directory):
    assert reasons(page, directory) == []


def test_every_generated_request_as_a_clean_form_is_accepted_with_every_value_right(
    dataset, directory
):
    truth = {g["request_id"]: g for g in dataset["truth"]}
    for request in dataset["requests"]:
        form = render(request, directory.members[request["member_id"]])
        ex = extract(form.text, directory)
        assert ex.reasons == [], request["request_id"]
        expected = expected_values(
            form.values, truth[request["request_id"]], request["procedure_code"]
        )
        assert read_values(ex) == expected, request["request_id"]


class TestLookups:
    def test_an_id_that_is_not_in_the_directory(self, page, directory):
        assert "member_unknown" in reasons(
            swap(page, "ID: SYN-M-001722", "ID: SYN-M-009722"), directory
        )

    def test_a_provider_that_is_not_in_the_directory(self, page, directory):
        text = swap(page, "provider: SYN-P-0019", "provider: SYN-P-0099")
        assert reasons(text, directory) == ["provider_unknown"]

    def test_a_procedure_that_is_not_in_the_catalogue(self, page, directory):
        assert "procedure_unknown" in reasons(
            swap(page, "code: PX-1003", "code: PX-1093"), directory
        )

    def test_lookups_stay_on_when_cross_checks_are_off(self, page, directory):
        text = swap(page, "ID: SYN-M-001722", "ID: SYN-M-009722")
        assert reasons(text, directory, cross_checks=False) == ["member_unknown"]


class TestTheMember:
    def test_another_real_member_one_digit_away_is_caught_by_name_and_birth_date(
        self, page, directory
    ):
        text = swap(page, "ID: SYN-M-001722", f"ID: {OTHER_MEMBER}")
        assert OTHER_MEMBER in directory.members
        assert reasons(text, directory) == ["member_name_mismatch", "member_dob_mismatch"]

    def test_without_the_cross_checks_it_is_accepted_as_the_wrong_member(self, page, directory):
        text = swap(page, "ID: SYN-M-001722", f"ID: {OTHER_MEMBER}")
        ex = extract(text, directory, cross_checks=False)
        assert ex.accepted and ex.value("member_id") == OTHER_MEMBER

    def test_a_birth_date_one_digit_off(self, page, directory):
        text = swap(page, "birth: 1996-02-14", "birth: 1996-02-19")
        assert reasons(text, directory) == ["member_dob_mismatch"]

    def test_another_persons_name(self, page, directory):
        text = swap(page, "name: Bola Nwosu", "name: Kofi Reyes")
        assert reasons(text, directory) == ["member_name_mismatch"]

    @pytest.mark.parametrize("name", ["B0la Nwosu", "Bola Nwosu.", "BOLA NWOSU", "Bola  Nwosu"])
    def test_ocr_damage_to_the_right_name_is_accepted(self, page, directory, name):
        assert reasons(swap(page, "name: Bola Nwosu", f"name: {name}"), directory) == []


class TestTheProcedure:
    def test_a_code_that_disagrees_with_the_note(self, page, directory):
        text = swap(page, "code: PX-1003", "code: PX-1008")
        assert "procedure_conflicts_with_note" in reasons(text, directory)

    def test_a_code_misread_the_same_way_in_the_note_is_caught_by_the_diagnosis(
        self, page, directory
    ):
        text = swap(swap(page, "code: PX-1003", "code: PX-1008"), "(PX-1003)", "(PX-1008)")
        found = reasons(text, directory)
        assert "procedure_conflicts_with_note" not in found
        assert "diagnosis_not_for_procedure" in found

    def test_a_note_without_the_code_is_confirmed_by_the_procedure_name(self, page, directory):
        assert reasons(swap(page, " (PX-1003)", ""), directory) == []

    def test_a_note_with_neither_is_unconfirmed(self, page, directory):
        text = swap(page, "Total knee replacement (PX-1003)", "the procedure")
        assert reasons(text, directory) == ["procedure_not_in_note"]

    def test_a_diagnosis_from_another_procedure(self, page, directory):
        text = swap(page, "code: DX-121", "code: DX-101")
        assert reasons(text, directory) == ["diagnosis_not_for_procedure"]


class TestTheAmount:
    def test_a_lost_digit_that_drops_below_the_threshold_is_outside_the_fee_schedule(
        self, page, directory
    ):
        text = swap(page, "cost: 40,560", "cost: 4,560")
        assert reasons(text, directory) == ["cost_outside_fee_schedule"]

    @pytest.mark.parametrize("cost", ["28,499", "57,001"])
    def test_just_outside_the_schedule(self, page, directory, cost):
        assert FEE_SCHEDULE["PX-1003"] == (28_500, 57_000)
        assert reasons(swap(page, "cost: 40,560", f"cost: {cost}"), directory) == [
            "cost_outside_fee_schedule"
        ]

    @pytest.mark.parametrize("cost", ["28,500", "57,000"])
    def test_just_inside_the_schedule(self, page, directory, cost):
        assert reasons(swap(page, "cost: 40,560", f"cost: {cost}"), directory) == []

    def test_no_procedure_in_the_catalogue_has_a_schedule_that_reaches_the_threshold_band(self):
        low, high = NEAR_THRESHOLD
        for code, (a, b) in FEE_SCHEDULE.items():
            assert b < low or a >= high, code

    @pytest.mark.parametrize("cost,near", [(7_999, False), (8_000, True), (12_499, True),
                                           (12_500, False)])  # fmt: skip
    def test_an_amount_near_the_threshold_goes_to_a_person_whatever_the_schedule(
        self, page, directory, monkeypatch, cost, near
    ):
        # No real procedure costs this much, so the schedule is widened to let only this rule act.
        monkeypatch.setitem(check_module.FEE_SCHEDULE, "PX-1003", (0, 10**9))
        found = reasons(swap(page, "cost: 40,560", f"cost: {cost:,}"), directory)
        assert found == (["cost_near_threshold"] if near else [])


class TestTheDates:
    def test_a_requested_date_after_the_fax_stamp(self, page, directory):
        text = swap(page, "date: 2026-07-03", "date: 2026-07-04")
        assert reasons(text, directory) == ["requested_date_implausible"]

    @pytest.mark.parametrize("requested,ok", [("2026-06-03", True), ("2026-06-02", False)])
    def test_thirty_days_before_the_stamp_is_the_limit(self, page, directory, requested, ok):
        found = reasons(swap(page, "date: 2026-07-03", f"date: {requested}"), directory)
        assert found == ([] if ok else ["requested_date_implausible"])

    def test_an_unreadable_stamp_is_a_reason(self, page, directory):
        text = swap(page, "FAX RECEIVED 2026-07-03", "FAX RECEIVED ????-07-03")
        assert reasons(text, directory) == ["received_date_unreadable"]


class TestTheNote:
    def test_therapy_that_cannot_be_found_when_documents_are_attached(self, page, directory):
        text = swap(page, ": 104\ndays", ": many\nmonths")
        assert reasons(text, directory) == ["therapy_days_missing"]

    def test_therapy_that_cannot_be_read(self, page, directory):
        assert reasons(swap(page, "104\ndays", "1?4\ndays"), directory) == [
            "therapy_days_unreadable"
        ]

    def test_therapy_that_disagrees_with_itself(self, page, directory):
        text = swap(page, "104\ndays.", "104\ndays (13 weeks).")
        assert reasons(text, directory) == ["therapy_days_conflict"]

    def test_documents_that_cannot_be_read(self, page, directory):
        text = swap(
            page, "Supporting documents attached", "Supporting documents attached, rest to follow"
        )
        assert reasons(text, directory) == ["documents_complete_unreadable"]

    def test_no_therapy_is_needed_when_documents_are_to_follow(self, dataset, directory):
        request = next(
            r for r in dataset["requests"]
            if r["procedure_code"] == "PX-1003" and "to follow" in r["note"]
        )  # fmt: skip
        ex = extract(render(request, directory.members[request["member_id"]]).text, directory)
        assert ex.accepted
        assert (ex.therapy_days.value, ex.documents_complete.value) == (None, False)


class TestTheGate:
    def test_an_accepted_form_gives_the_gate_its_facts(self, page, directory):
        ex = extract(page, directory)
        assert trusted_request(ex, directory, "SYN-R-000066") == TrustedRequest(
            "SYN-R-000066", directory.members["SYN-M-001722"]["region"], 40_560, True
        )

    def test_a_form_with_any_reason_never_reaches_the_gate(self, page, directory):
        ex = extract(swap(page, "cost: 40,560", "cost: 4,560"), directory)
        with pytest.raises(NeedsVerification) as caught:
            trusted_request(ex, directory, "SYN-R-000066")
        assert caught.value.reasons == ["cost_outside_fee_schedule"]

    def test_an_accepted_form_at_40560_waits_for_sign_off(self, page, directory, tmp_path):
        trusted = trusted_request(extract(page, directory), directory, "SYN-R-000066")
        service = ApprovalService(ApprovalStore(tmp_path / "s.db"), {"SYN-R-000066": trusted}.get)
        case = service.submit_model_output(
            "SYN-R-000066", '{"route": "APPROVE_RECOMMENDED", "reason": "CRITERIA_MET"}'
        )
        assert (case.state, case.kind) == (AWAITING, SIGN_OFF)

    def test_the_reasons_carry_codes_and_never_values(self, page, directory):
        ex = extract(swap(page, "ID: SYN-M-001722", f"ID: {OTHER_MEMBER}"), directory)
        with pytest.raises(NeedsVerification) as caught:
            trusted_request(ex, directory, "SYN-R-000066")
        message = str(caught.value)
        for value in ("SYN-M", "Bola", "Nwosu", "1996", "40"):
            assert value not in message
