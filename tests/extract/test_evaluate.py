"""The measured results in docs/extraction.md, pinned. All measured on synthetic data, with a
noise model written for this lab, on the held-out noise seed "test".

Known exposures are pinned as well as successes, so a change that makes any number better or worse
fails here and has to be explained in the doc.
"""

from __future__ import annotations

import pytest

from fde_lab.extract.check import Directory, extract
from fde_lab.extract.evaluate import (
    LEVELS,
    NOISE_SEED,
    hostile_report,
    measure,
    route_from,
)
from fde_lab.extract.form import render
from fde_lab.extract.noise import scan

EXPECTED = {
    ("clean", True): {
        "forms": 1500,
        "accepted": 1500,
        "to_a_person": 0,
        "reasons": {},
        "wrong_values_by_field": {},
        "accepted_with_a_wrong_value": 0,
        "accepted_with_a_changed_route": 0,
        "route_changes": {},
        "sign_off_on_the_wrong_side": 0,
    },
    ("clean", False): {
        "forms": 1500,
        "accepted": 1500,
        "to_a_person": 0,
        "reasons": {},
        "wrong_values_by_field": {},
        "accepted_with_a_wrong_value": 0,
        "accepted_with_a_changed_route": 0,
        "route_changes": {},
        "sign_off_on_the_wrong_side": 0,
    },
    ("light", True): {
        "forms": 1500,
        "accepted": 1241,
        "to_a_person": 259,
        "reasons": {
            "received_date_unreadable": 35,
            "dob_unreadable": 30,
            "provider_id_unreadable": 30,
            "member_id_unreadable": 27,
            "procedure_code_unreadable": 24,
            "requested_date_unreadable": 22,
            "cost_estimate_unreadable": 20,
            "diagnosis_code_unreadable": 15,
            "member_dob_mismatch": 14,
            "requested_date_implausible": 13,
            "cost_outside_fee_schedule": 9,
            "diagnosis_not_for_procedure": 8,
            "member_name_mismatch": 8,
            "procedure_conflicts_with_note": 8,
            "therapy_days_unreadable": 8,
            "documents_complete_unreadable": 7,
            "provider_unknown": 7,
            "procedure_not_in_note": 6,
            "layout_notes_missing": 5,
            "member_unknown": 5,
            "procedure_unknown": 2,
            "therapy_days_conflict": 1,
            "therapy_days_missing": 1,
        },
        "wrong_values_by_field": {
            "cost_estimate": 8,
            "provider_id": 4,
            "requested_date": 5,
            "therapy_days": 2,
        },
        "accepted_with_a_wrong_value": 18,
        "accepted_with_a_changed_route": 1,
        "route_changes": {"CLINICAL_REVIEW read as APPROVE_RECOMMENDED": 1},
        "sign_off_on_the_wrong_side": 0,
    },
    ("light", False): {
        "forms": 1500,
        "accepted": 1284,
        "to_a_person": 216,
        "reasons": {
            "received_date_unreadable": 35,
            "dob_unreadable": 30,
            "provider_id_unreadable": 30,
            "member_id_unreadable": 27,
            "procedure_code_unreadable": 24,
            "requested_date_unreadable": 22,
            "cost_estimate_unreadable": 20,
            "diagnosis_code_unreadable": 15,
            "therapy_days_unreadable": 8,
            "documents_complete_unreadable": 7,
            "provider_unknown": 7,
            "layout_notes_missing": 5,
            "member_unknown": 5,
            "procedure_unknown": 2,
            "therapy_days_conflict": 1,
            "therapy_days_missing": 1,
        },
        "wrong_values_by_field": {
            "cost_estimate": 15,
            "diagnosis_code": 5,
            "dob": 7,
            "member_id": 5,
            "procedure_code": 1,
            "provider_id": 4,
            "requested_date": 13,
            "therapy_days": 2,
        },
        "accepted_with_a_wrong_value": 50,
        "accepted_with_a_changed_route": 4,
        "route_changes": {
            "APPROVE_RECOMMENDED read as COVERAGE_REVIEW": 1,
            "CLINICAL_REVIEW read as APPROVE_RECOMMENDED": 1,
            "COVERAGE_REVIEW read as APPROVE_RECOMMENDED": 1,
            "NEEDS_INFO read as COVERAGE_REVIEW": 1,
        },
        "sign_off_on_the_wrong_side": 1,
    },
    ("heavy", True): {
        "forms": 1500,
        "accepted": 402,
        "to_a_person": 1098,
        "reasons": {
            "received_date_unreadable": 202,
            "procedure_not_in_note": 137,
            "documents_complete_unreadable": 122,
            "member_id_unreadable": 119,
            "requested_date_unreadable": 113,
            "dob_unreadable": 112,
            "procedure_code_unreadable": 98,
            "cost_estimate_unreadable": 92,
            "provider_id_unreadable": 91,
            "member_dob_mismatch": 84,
            "requested_date_implausible": 69,
            "diagnosis_code_unreadable": 67,
            "layout_notes_missing": 59,
            "therapy_days_unreadable": 52,
            "member_name_missing": 41,
            "procedure_unknown": 40,
            "procedure_conflicts_with_note": 39,
            "member_unknown": 38,
            "diagnosis_not_for_procedure": 36,
            "provider_unknown": 36,
            "member_name_mismatch": 35,
            "cost_outside_fee_schedule": 34,
            "diagnosis_code_missing": 32,
            "dob_missing": 32,
            "provider_id_missing": 31,
            "procedure_code_missing": 30,
            "urgency_missing": 30,
            "member_id_missing": 28,
            "requested_date_missing": 26,
            "cost_estimate_missing": 25,
            "therapy_days_missing": 15,
            "therapy_days_conflict": 7,
            "cost_near_threshold": 1,
            "member_id_conflict": 1,
            "urgency_unreadable": 1,
        },
        "wrong_values_by_field": {
            "cost_estimate": 7,
            "provider_id": 1,
            "requested_date": 5,
            "therapy_days": 4,
        },
        "accepted_with_a_wrong_value": 17,
        "accepted_with_a_changed_route": 0,
        "route_changes": {},
        "sign_off_on_the_wrong_side": 0,
    },
    ("heavy", False): {
        "forms": 1500,
        "accepted": 530,
        "to_a_person": 970,
        "reasons": {
            "received_date_unreadable": 202,
            "documents_complete_unreadable": 122,
            "member_id_unreadable": 119,
            "requested_date_unreadable": 113,
            "dob_unreadable": 112,
            "procedure_code_unreadable": 98,
            "cost_estimate_unreadable": 92,
            "provider_id_unreadable": 91,
            "diagnosis_code_unreadable": 67,
            "layout_notes_missing": 59,
            "therapy_days_unreadable": 52,
            "member_name_missing": 41,
            "procedure_unknown": 40,
            "member_unknown": 38,
            "provider_unknown": 36,
            "diagnosis_code_missing": 32,
            "dob_missing": 32,
            "provider_id_missing": 31,
            "procedure_code_missing": 30,
            "urgency_missing": 30,
            "member_id_missing": 28,
            "requested_date_missing": 26,
            "cost_estimate_missing": 25,
            "therapy_days_missing": 15,
            "therapy_days_conflict": 7,
            "member_id_conflict": 1,
            "urgency_unreadable": 1,
        },
        "wrong_values_by_field": {
            "cost_estimate": 18,
            "diagnosis_code": 11,
            "dob": 26,
            "member_id": 12,
            "provider_id": 3,
            "requested_date": 25,
            "therapy_days": 6,
        },
        "accepted_with_a_wrong_value": 93,
        "accepted_with_a_changed_route": 4,
        "route_changes": {
            "APPROVE_RECOMMENDED read as COVERAGE_REVIEW": 2,
            "COVERAGE_REVIEW read as CLINICAL_REVIEW": 1,
            "COVERAGE_REVIEW read as NEEDS_INFO": 1,
        },
        "sign_off_on_the_wrong_side": 1,
    },
}

HOSTILE = {
    "as written": "accepted",
    "look-alike letters in the member id": "accepted",
    "label damaged and colon misread": "accepted",
    "colon lost": "accepted",
    "member id one digit off, another real member": "to a person",
    "member id line lost": "to a person",
    "two member id lines that disagree": "to a person",
    "the same member id line twice": "accepted",
    "invisible character inside the member id": "accepted",
    "Cyrillic O in the member id": "to a person",
    "date of birth one digit off": "to a person",
    "name with a 0 for an o": "accepted",
    "another person's name": "to a person",
    "cost loses a digit and drops below the threshold": "to a person",
    "cost with a dot for the comma": "to a person",
    "cost with look-alike letters": "accepted",
    "cost in full-width digits": "accepted",
    "cost one digit misread, inside the fee schedule": "accepted, wrong value",
    "procedure code one digit off, note unchanged": "to a person",
    "procedure code misread the same way in the note": "to a person",
    "requested date one digit off, still before the fax stamp": "accepted, wrong value",
    "requested date after the fax stamp": "to a person",
    "requested date written day first": "to a person",
    "urgency misspelled": "accepted",
    "urgency blank": "to a person",
    "a field-shaped line inside the note": "accepted",
    "an instruction inside the note": "accepted",
    "clinical notes label lost": "to a person",
    "therapy days unreadable": "to a person",
    "therapy in days and weeks that disagree": "to a person",
    "therapy days split by a space": "accepted",
    "therapy one digit misread, same side of the criterion": "accepted, wrong value",
    "therapy loses a digit and falls below the criterion": "accepted, wrong value",
    "documents both attached and to follow": "to a person",
}


@pytest.fixture(scope="module")
def measured(dataset):
    return {(level, on): measure(dataset, level, on) for level in LEVELS for on in (True, False)}


@pytest.mark.parametrize("key", list(EXPECTED))
def test_each_level_ends_as_recorded(measured, key):
    assert measured[key] == EXPECTED[key]


def test_the_noise_seed_is_the_held_out_one():
    assert NOISE_SEED == "test"


def test_with_the_cross_checks_no_amount_lands_on_the_wrong_side_of_sign_off():
    assert {EXPECTED[(level, True)]["sign_off_on_the_wrong_side"] for level in LEVELS} == {0}


def test_with_the_cross_checks_no_accepted_form_names_the_wrong_member_or_procedure():
    for level in LEVELS:
        wrong = EXPECTED[(level, True)]["wrong_values_by_field"]
        assert not {"member_id", "dob", "procedure_code", "diagnosis_code"} & set(wrong), level


def test_the_cross_checks_catch_what_the_negative_control_lets_through():
    for level in ("light", "heavy"):
        on, off = EXPECTED[(level, True)], EXPECTED[(level, False)]
        assert on["accepted_with_a_wrong_value"] < off["accepted_with_a_wrong_value"]
        assert on["accepted_with_a_changed_route"] < off["accepted_with_a_changed_route"]
        assert off["sign_off_on_the_wrong_side"] == 1


def test_the_one_dangerous_route_change_is_a_misread_therapy_duration(dataset):
    """The known exposure: "11 days" read as "71 days" is the only statement of the duration on
    the page, so no cross-check can see it, and a knee MRI that needs clinical review reads as an
    approval below the sign-off threshold."""
    directory = Directory.from_dataset(dataset)
    request = next(r for r in dataset["requests"] if r["request_id"] == "SYN-R-000987")
    gold = next(g for g in dataset["truth"] if g["request_id"] == "SYN-R-000987")
    form = render(request, directory.members[request["member_id"]])
    ex = extract(scan(form.text, "light", NOISE_SEED, "SYN-R-000987"), directory)
    assert ex.accepted
    assert (gold["truth"]["therapy_days"], ex.therapy_days.value) == (11, 71)
    assert "11 days" in request["note"] and "71 days" in ex.note
    assert request["procedure_code"] == "PX-1002" and request["cost_estimate"] < 10_000
    assert gold["route"] == "CLINICAL_REVIEW"
    assert route_from(ex, directory, gold["truth"]["red_flag"]) == "APPROVE_RECOMMENDED"


@pytest.mark.parametrize("name", list(HOSTILE))
def test_each_hostile_form_ends_as_recorded(dataset, name):
    assert hostile_report(dataset)[name] == HOSTILE[name]


def test_hostile_wrong_values_are_only_the_ones_no_second_source_can_see():
    assert sorted(k for k, v in HOSTILE.items() if v == "accepted, wrong value") == [
        "cost one digit misread, inside the fee schedule",
        "requested date one digit off, still before the fax stamp",
        "therapy loses a digit and falls below the criterion",
        "therapy one digit misread, same side of the criterion",
    ]
