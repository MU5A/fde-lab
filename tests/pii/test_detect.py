"""Finding identifiers: what each detector catches, and what it must leave alone."""

from __future__ import annotations

import pytest

from fde_lab.pii.detect import Roster, Span, find_spans
from fde_lab.pii.evaluate import MUST_SURVIVE

ROSTER = Roster(["Amara Okafor", "Grace Park", "Victor Hale"])


def found(text: str, roster: Roster = ROSTER) -> list[tuple[str, str]]:
    return [(s.kind, text[s.start : s.end]) for s in find_spans(text, roster)]


class TestPatterns:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("member id SYN-M-000019.", ("MEMBER_ID", "SYN-M-000019")),
            ("SSN on file: 970-85-5822.", ("SSN", "970-85-5822")),
            ("SSN 970 85 5822", ("SSN", "970 85 5822")),
            ("SSN 970855822", ("SSN", "970855822")),
            ("phone +1-202-555-0180.", ("PHONE", "+1-202-555-0180")),
            ("call (202) 555-0180", ("PHONE", "(202) 555-0180")),
            ("call 202.555.0180", ("PHONE", "202.555.0180")),
            ("call 2025550180", ("PHONE", "2025550180")),
            ("call +1 202 555 0180", ("PHONE", "+1 202 555 0180")),
            ("mail idris.n.19@mail.acme.test now", ("EMAIL", "idris.n.19@mail.acme.test")),
        ],
    )
    def test_each_shape_is_found_exactly(self, text, expected):
        assert found(text) == [expected]

    def test_ssn_separators_must_agree(self):
        """123-45 6789 is not an SSN to the detector. The residue check catches it instead."""
        assert found("SSN 970-85 5822") == []

    def test_digits_inside_longer_tokens_are_not_identifiers(self):
        assert found("SYN-R-970855822 and v970-85-5822x") == []

    @pytest.mark.parametrize("text", MUST_SURVIVE)
    def test_what_the_model_needs_is_left_alone(self, text):
        assert found(text) == []


class TestRoster:
    @pytest.mark.parametrize(
        "text",
        [
            "Amara Okafor",
            "amara okafor",
            "AMARA OKAFOR",
            "Amara   Okafor",
            "Amara\n Okafor",
            "Amara\tOkafor",
        ],
    )
    def test_full_names_in_any_case_or_spacing(self, text):
        assert found(f"Seen: {text} today") == [("PERSON", text)]

    def test_a_possessive_masks_the_name_and_keeps_the_s(self):
        assert found("Is Amara Okafor's MRI approved?") == [("PERSON", "Amara Okafor")]

    def test_surname_first_with_a_comma(self):
        assert found("Okafor, Amara: knee MRI") == [("PERSON", "Okafor, Amara")]

    @pytest.mark.parametrize(
        "text", ["the grace period", "Park the request", "Victor called", "Okafor sent it"]
    )
    def test_a_single_name_is_never_matched(self, text):
        assert found(text) == []

    @pytest.mark.parametrize("gap", [".", "-", ". ", "_"])
    def test_names_joined_by_punctuation_are_not_matched_here(self, gap):
        """Left to the residue check, which ignores punctuation between names."""
        assert found(f"file Amara{gap}Okafor pending") == []

    def test_only_full_names_enter_the_roster(self):
        roster = Roster(["Amara Okafor", "Cher", "", "Mary Ann Okafor"])
        assert len(roster) == 2
        assert "amara  OKAFOR" in roster and "Mary Okafor" in roster
        assert "Cher" not in roster

    def test_built_from_members_and_staff(self, dataset, roster):
        assert dataset["members"][0]["name"] in roster
        assert dataset["users"][0]["display_name"] in roster


class TestHonorific:
    @pytest.mark.parametrize(
        ("text", "name"),
        [
            ("Referred by Dr. Helen Brooks.", "Helen Brooks"),
            ("Mrs Brooks called.", "Brooks"),
            ("Patient Helen Brooks, member id", "Helen Brooks"),
            ("the patient Helen was seen", "Helen"),
        ],
    )
    def test_names_after_a_title_need_no_roster(self, text, name):
        assert found(text, Roster([])) == [("PERSON", name)]

    @pytest.mark.parametrize(
        "text",
        [
            "Patient completed 6 weeks of therapy.",
            "Seen by the patient. Presenting with knee pain.",
            "Dr. visit notes are attached.",
        ],
    )
    def test_a_title_followed_by_an_ordinary_word_is_not_a_name(self, text):
        assert found(text, Roster([])) == []


class TestOverlap:
    def test_an_email_containing_a_name_is_masked_once_as_an_email(self):
        roster = Roster(["Amara Okafor"])
        assert found("amara.okafor@mail.acme.test", roster) == [
            ("EMAIL", "amara.okafor@mail.acme.test")
        ]

    def test_overlapping_spans_are_merged_so_no_part_is_left_and_the_longest_names_it(self):
        """The first version kept only the longest span here, and "Amara" went to the model."""
        text = "write to Amara Okafor.19@mail.acme.test"
        assert found(text) == [("EMAIL", "Amara Okafor.19@mail.acme.test")]
        assert found("Patient Helen Amara Okafor", ROSTER) == [("PERSON", "Helen Amara Okafor")]

    def test_a_span_inside_another_does_not_cut_the_merged_span_short(self):
        text = "SYN-M-000019@mail.acme.test"
        assert found(text) == [("EMAIL", text)]

    def test_the_longest_span_wins_and_spans_never_overlap(self):
        text = "Patient Amara Okafor, SYN-M-000019, +1-202-555-0180, amara.okafor.19@mail.acme.test"
        spans = find_spans(text, ROSTER)
        assert [s.kind for s in spans] == ["PERSON", "MEMBER_ID", "PHONE", "EMAIL"]
        assert all(a.end <= b.start for a, b in zip(spans, spans[1:], strict=False))

    def test_spans_are_in_text_order(self):
        assert find_spans("970-85-5822 then Amara Okafor", ROSTER) == [
            Span(0, 11, "SSN"),
            Span(17, 29, "PERSON"),
        ]
