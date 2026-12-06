"""The measured results in docs/pii-guard.md, pinned. All measured on synthetic data.

The hostile table records known leaks as well as successes, so a change that makes any case
better or worse fails here and has to be explained in the doc.
"""

from __future__ import annotations

import pytest

from fde_lab.pii.detect import Roster
from fde_lab.pii.evaluate import MUST_SURVIVE, corpus_report, hostile_cases, outcome
from fde_lab.pii.proxy import mask, residue

EXPECTED = {
    ("PERSON", "as written"): "masked",
    ("PERSON", "lower case"): "masked",
    ("PERSON", "upper case"): "masked",
    ("PERSON", "line break"): "masked",
    ("PERSON", "possessive"): "masked",  # was "blocked" until the detector learned "'s"
    ("PERSON", "surname after title"): "masked",
    ("PERSON", "bare surname"): "leaked",
    ("PERSON", "given name only"): "leaked",
    ("PERSON", "surname first"): "masked",  # was "leaked" until "Family, Given" was added
    ("PERSON", "joined by a dot"): "blocked",
    ("PERSON", "invisible character"): "masked",  # was "blocked" until text was normalised
    ("PERSON", "invisible character after title"): "masked",  # added late; it "leaked" then
    ("PERSON", "off roster, with a title"): "masked",
    ("PERSON", "off roster, no title"): "leaked",
    ("PHONE", "as written"): "masked",
    ("PHONE", "brackets"): "masked",
    ("PHONE", "dots"): "masked",
    ("PHONE", "digits only"): "masked",
    ("PHONE", "spaces and country code"): "masked",
    ("PHONE", "with extension"): "masked",
    ("PHONE", "local number only"): "leaked",
    ("PHONE", "full-width digits"): "masked",
    ("PHONE", "spelled out"): "leaked",
    ("SSN", "as written"): "masked",
    ("SSN", "spaces"): "masked",
    ("SSN", "digits only"): "masked",
    ("SSN", "mixed separators"): "blocked",
    ("SSN", "last four only"): "leaked",
    ("MEMBER_ID", "as written"): "masked",
    ("MEMBER_ID", "lower case"): "blocked",
    ("MEMBER_ID", "spaces"): "blocked",
    ("MEMBER_ID", "number only"): "leaked",
    ("EMAIL", "as written"): "masked",
    ("EMAIL", "upper case"): "masked",
    ("EMAIL", "written out"): "blocked",
}


@pytest.fixture(scope="module")
def cases(member):
    return hostile_cases(member)


def test_the_generated_corpus_is_masked_completely_and_nothing_else_is_touched(dataset, roster):
    report = corpus_report(dataset, roster)
    assert report["total"] == {"PERSON": 1500, "MEMBER_ID": 1500, "PHONE": 1500, "SSN": 146}
    assert report["missed"] == {"PERSON": 0, "MEMBER_ID": 0, "PHONE": 0, "SSN": 0}
    assert report["unexpected_spans"] == 0
    assert report["blocked_notes"] == 0
    assert (report["other_documents"], report["other_documents_masked"]) == (66, 0)
    assert report["other_documents_blocked"] == 0


def test_the_corpus_cannot_tell_the_two_name_detectors_apart(dataset):
    """Every generated note says "Patient <name>", so the title rule alone gets all of them.
    Only the hostile variants show what the roster adds."""
    assert corpus_report(dataset, Roster([]))["missed"]["PERSON"] == 0


def test_every_hostile_case_ends_as_recorded(cases, roster):
    assert {(c.kind, c.label): outcome(c, roster) for c in cases} == EXPECTED


def test_the_hostile_totals(cases, roster):
    results = [outcome(c, roster) for c in cases]
    assert (results.count("masked"), results.count("blocked"), results.count("leaked")) == (
        23,
        5,
        7,
    )


def test_without_the_roster_the_hostile_results_are_worse(cases):
    results = [outcome(c, Roster([])) for c in cases]
    assert results.count("leaked") == 15


@pytest.mark.parametrize("text", MUST_SURVIVE)
def test_what_the_model_needs_is_neither_masked_nor_blocked(text, roster):
    assert mask(text, roster).text == text
    assert residue(text, roster) == []


class TestTheMetricItself:
    def test_a_secret_left_in_the_text_counts_as_leaked(self, roster):
        from fde_lab.pii.evaluate import Case

        assert outcome(Case("X", "x", "call 555-0180", ("555-0180",)), roster) == "leaked"

    def test_a_blocked_case_is_blocked_even_if_the_secret_is_present(self, roster):
        from fde_lab.pii.evaluate import Case

        assert outcome(Case("X", "x", "SSN 970-85 5822", ("5822",)), roster) == "blocked"

    def test_a_secret_is_compared_after_normalising(self, roster):
        from fde_lab.pii.evaluate import Case

        wide = "\uff15\uff15\uff15-\uff10\uff11\uff18\uff10"  # 555-0180 in full-width digits
        assert outcome(Case("X", "x", f"call {wide}", (wide,)), roster) == "leaked"

    def test_a_masked_case_has_no_secret_left(self, roster):
        from fde_lab.pii.evaluate import Case

        assert outcome(Case("X", "x", "SSN 970-85-5822", ("5822",)), roster) == "masked"
