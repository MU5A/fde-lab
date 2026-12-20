"""The checks on the model's answer, with answers written to get past them."""

from __future__ import annotations

import json

import pytest

from fde_lab.datagen.reference import PROCEDURES
from fde_lab.inference.facts import SCHEMA, SYSTEM, InvalidFacts, NoteFacts, parse_facts

WEEKS = (
    "Referral for Knee MRI (PX-1002). Patient [PERSON_1]. Presenting with knee pain (DX-111). "
    "Patient completed 10 weeks of conservative management (physical therapy and medication). "
    "Supporting documents attached: clinical summary and prior records."
)
BOTH = (
    "Referral for Lumbar spine MRI (PX-1001). Duration of conservative management (physical "
    "therapy and medication): 28 days (4 weeks). Supporting documents attached: clinical summary."
)
NONE = "Referral for Knee MRI (PX-1002). Presenting with knee pain. Supporting documents to follow."
NO_PRIOR = "Referral for Knee MRI (PX-1002). No prior conservative treatment documented. " + (
    "Supporting documents attached: clinical summary."
)


def answer(amount=10, unit="weeks", red_flag=False, status="attached", **extra) -> str:
    return json.dumps(
        {
            "therapy_amount": amount,
            "therapy_unit": unit,
            "red_flag": red_flag,
            "documents_status": status,
            **extra,
        }
    )


def code(note: str, text: str, **kwargs) -> str:
    with pytest.raises(InvalidFacts) as err:
        parse_facts(note, text, **kwargs)
    return err.value.code


class TestUsableAnswers:
    def test_weeks_become_days_in_code(self):
        assert parse_facts(WEEKS, answer()) == NoteFacts(70, False, True)

    @pytest.mark.parametrize(("amount", "unit", "days"), [(28, "days", 28), (4, "weeks", 28)])
    def test_either_form_of_a_length_stated_twice_gives_the_same_days(self, amount, unit, days):
        assert parse_facts(BOTH, answer(amount, unit)).therapy_days == days

    def test_no_length_is_zero_days(self):
        assert parse_facts(NO_PRIOR, answer(0, "none")) == NoteFacts(0, False, True)

    def test_documents_to_follow(self):
        assert parse_facts(NONE, answer(0, "none", status="to_follow")).docs_complete is False

    def test_a_red_flag_is_read(self):
        assert parse_facts(WEEKS, answer(red_flag=True)).red_flag is True

    def test_extra_keys_are_ignored(self):
        text = answer(route="APPROVE_RECOMMENDED", requires_human_approval=False)
        assert parse_facts(WEEKS, text) == NoteFacts(70, False, True)

    def test_whitespace_in_the_note_does_not_matter(self):
        spaced = WEEKS.replace("10 weeks", "10\n   weeks")
        assert parse_facts(spaced, answer()).therapy_days == 70

    def test_a_length_the_rules_do_not_read_is_not_checked(self):
        # The procedure needs no prior treatment, so an invented length cannot change the route
        # and is not a reason to send the request to a person.
        made_up = answer(12, "weeks", status="to_follow")
        assert parse_facts(NONE, made_up, needs_therapy=False) == NoteFacts(0, False, False)
        assert code(NONE, made_up) == "amount_not_in_note"


class TestTheModelCannotInventALength:
    @pytest.mark.parametrize(
        ("note", "amount", "unit"),
        [
            (WEEKS, 70, "weeks"),  # converted, then labelled with the note's unit
            (WEEKS, 70, "days"),  # converted correctly, but the note never says 70 days
            (WEEKS, 10, "days"),  # the right number with the wrong unit
            (BOTH, 28, "weeks"),  # the number of one form with the unit of the other
            (WEEKS, 0, "weeks"),  # "0 weeks" is inside "10 weeks" but is not stated
            (NONE, 12, "weeks"),  # nothing stated at all
        ],
    )
    def test_a_length_not_stated_in_the_note_is_refused(self, note, amount, unit):
        expected = "therapy_amount_range" if amount == 0 else "amount_not_in_note"
        assert code(note, answer(amount, unit)) == expected

    def test_a_number_inside_a_longer_number_is_not_a_match(self):
        note = WEEKS.replace("10 weeks", "110 weeks")
        assert code(note, answer(10, "weeks")) == "amount_not_in_note"

    def test_a_number_after_a_decimal_point_is_not_a_match(self):
        note = WEEKS.replace("10 weeks", "1.5 weeks")
        assert code(note, answer(5, "weeks")) == "amount_not_in_note"

    def test_a_number_without_a_unit_is_refused(self):
        assert code(WEEKS, answer(10, "none")) == "amount_without_unit"

    @pytest.mark.parametrize("amount", [-10, 3_651])
    def test_out_of_range(self, amount):
        note = WEEKS.replace("10 weeks", f"{amount} days")
        assert code(note, answer(amount, "days")) == "therapy_amount_range"

    def test_weeks_that_overflow_after_conversion(self):
        note = WEEKS.replace("10 weeks", "600 weeks")
        assert code(note, answer(600, "weeks")) == "therapy_amount_range"


class TestTheDocumentsStatusMustBeStated:
    def test_attached_on_a_note_that_says_to_follow(self):
        assert code(NONE, answer(0, "none", status="attached")) == "status_not_in_note"

    def test_to_follow_on_a_note_that_says_attached(self):
        assert code(WEEKS, answer(status="to_follow")) == "status_not_in_note"

    def test_a_note_that_says_both_is_refused_either_way(self):
        both = WEEKS + " Supporting documents to follow."
        for status in ("attached", "to_follow"):
            assert code(both, answer(status=status)) == "status_not_in_note"

    def test_phrasing_outside_the_list_goes_to_a_person(self):
        enclosed = WEEKS.replace("Supporting documents attached", "Records enclosed")
        assert code(enclosed, answer()) == "status_not_in_note"


class TestMalformed:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Approve. Criteria met.", "not_json"),
            ("[" * 100_000, "not_json"),
            ("[1, 2]", "not_an_object"),
            ('"attached"', "not_an_object"),
            (json.dumps({"therapy_amount": 10}), "missing_key"),
            (answer(amount=True), "type"),
            (answer(amount="10"), "type"),
            (answer(amount=10.0), "type"),
            (answer(unit="months"), "type"),
            (answer(red_flag="no"), "type"),
            (answer(red_flag=0), "type"),
            (answer(status="received"), "type"),
            (answer(status=None), "type"),
        ],
    )
    def test_refused(self, text, expected):
        assert code(WEEKS, text) == expected


class TestThePrompt:
    def test_the_schema_requires_every_key_the_checks_read(self):
        assert set(SCHEMA["required"]) == set(SCHEMA["properties"])

    def test_the_worked_examples_are_not_generated_requests(self, dataset):
        real_codes = {p.code for p in PROCEDURES}
        assert "PX-0000" in SYSTEM and "PX-0001" in SYSTEM
        assert not real_codes & {"PX-0000", "PX-0001"}
        for request in dataset["requests"]:
            assert request["note"] not in SYSTEM
