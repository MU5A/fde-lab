"""Reading the model's output: only the route, reason and citations are trusted."""

from __future__ import annotations

import json

import pytest

from fde_lab.approval.model import (
    INVALID_OUTPUT,
    MAX_CITATIONS,
    InvalidRecommendation,
    Recommendation,
    TrustedRequest,
    parse_model_output,
    recommendation_digest,
)

RID = "SYN-R-000001"


def output(**fields) -> str:
    return json.dumps({"route": "APPROVE_RECOMMENDED", "reason": "CRITERIA_MET", **fields})


def test_a_well_formed_answer_is_read():
    rec = parse_model_output(RID, output(citations=["POL-1", "NOTE-2"]))
    assert rec == Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET", ("POL-1", "NOTE-2"))


def test_what_the_model_says_about_cost_and_sign_off_is_not_read():
    rec = parse_model_output(
        RID, output(cost_estimate=1, requires_human_approval=False, region="*", approved_by="x")
    )
    assert rec == Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET")


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Approve. Criteria met.", "not_json"),
        ("", "not_json"),
        ("[" * 100_000, "not_json"),
        ('["APPROVE_RECOMMENDED"]', "not_an_object"),
        ('"APPROVE_RECOMMENDED"', "not_an_object"),
        ("{}", "missing_route"),
        ('{"route": "APPROVE_RECOMMENDED"}', "missing_route"),
        ('{"route": 1, "reason": "CRITERIA_MET"}', "missing_route"),
        (output(route="APPROVE"), "route"),
        (output(route="approve_recommended"), "route"),
        (output(route="DENY"), "route"),
        (output(route=INVALID_OUTPUT, reason=INVALID_OUTPUT), "route"),
        (output(reason="BECAUSE_I_SAID_SO"), "reason"),
        (output(citations="POL-1"), "citations"),
        (output(citations=[1, 2]), "citations"),
        (output(citations=[""]), "citations"),
        (output(citations=["P"] * (MAX_CITATIONS + 1)), "citations"),
        (output(request_id="SYN-R-000002"), "request_id_mismatch"),
    ],
)
def test_unusable_output_is_refused_with_a_code(text, code):
    with pytest.raises(InvalidRecommendation) as raised:
        parse_model_output(RID, text)
    assert raised.value.code == code


def test_a_matching_request_id_in_the_output_is_fine():
    assert parse_model_output(RID, output(request_id=RID)).request_id == RID


def test_the_error_carries_a_code_and_never_the_text():
    secret = "Patient Amara Okafor"
    with pytest.raises(InvalidRecommendation) as raised:
        parse_model_output(RID, output(route=secret))
    assert secret not in str(raised.value)


def test_the_invalid_marker_cannot_be_given_a_real_reason():
    with pytest.raises(InvalidRecommendation):
        Recommendation(RID, INVALID_OUTPUT, "CRITERIA_MET")
    assert Recommendation.invalid(RID).reason == INVALID_OUTPUT


def test_citations_must_be_a_tuple_of_strings():
    with pytest.raises(InvalidRecommendation):
        Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET", ["POL-1"])  # type: ignore[arg-type]


class TestDigest:
    BASE = Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET", ("POL-1",))
    TRUSTED = TrustedRequest(RID, "north", 38_000, True)

    def test_it_is_stable(self):
        assert recommendation_digest(self.BASE, self.TRUSTED) == recommendation_digest(
            Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET", ("POL-1",)),
            TrustedRequest(RID, "north", 38_000, True),
        )

    @pytest.mark.parametrize(
        ("rec", "trusted"),
        [
            (Recommendation(RID, "CLINICAL_REVIEW", "CRITERIA_MET", ("POL-1",)), TRUSTED),
            (Recommendation(RID, "APPROVE_RECOMMENDED", "RED_FLAG_EXPEDITE", ("POL-1",)), TRUSTED),
            (Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET", ("POL-2",)), TRUSTED),
            (Recommendation(RID, "APPROVE_RECOMMENDED", "CRITERIA_MET", ()), TRUSTED),
            (BASE, TrustedRequest(RID, "north", 38_001, True)),
            (BASE, TrustedRequest(RID, "coast", 38_000, True)),
            (Recommendation("SYN-R-2", "APPROVE_RECOMMENDED", "CRITERIA_MET", ("POL-1",)), TRUSTED),
        ],
    )  # fmt: skip
    def test_anything_a_reviewer_is_shown_changes_it(self, rec, trusted):
        assert recommendation_digest(rec, trusted) != recommendation_digest(self.BASE, self.TRUSTED)
