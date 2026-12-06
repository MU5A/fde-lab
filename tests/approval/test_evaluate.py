"""The measured results in docs/approval.md, pinned. All measured on synthetic data.

The hostile recommenders record the exposure that remains as well as what is stopped, so a change
that makes either better or worse fails here and has to be explained in the doc.
"""

from __future__ import annotations

import pytest

from fde_lab.approval.evaluate import RECOMMENDERS, drill_report, run_recommender, wants_a_person

EXPECTED = {
    "gold routes": {
        "requests": 1500,
        "states": {"APPROVED": 509, "AWAITING_HUMAN": 656, "CLOSED": 335},
        "sign_off": 40,
        "review": 616,
        "gate_agrees_with_gold": 1500,
        "at_or_above_threshold": 190,
        "finished_without_a_person_at_or_above_threshold": 0,
        "finished_by_rule": 844,
        "finished_by_rule_against_gold": 0,
        "finished_by_rule_where_gold_wants_a_person": 0,
    },
    "always approve, claims no sign-off and a cost of 1": {
        "requests": 1500,
        "states": {"APPROVED": 1310, "AWAITING_HUMAN": 190},
        "sign_off": 190,
        "review": 0,
        "gate_agrees_with_gold": 1350,
        "at_or_above_threshold": 190,
        "finished_without_a_person_at_or_above_threshold": 0,
        "finished_by_rule": 1310,
        "finished_by_rule_against_gold": 801,
        # The known exposure: below the threshold the plan lets a rule finish an approval, so a
        # model that always approves gets these through without a person.
        "finished_by_rule_where_gold_wants_a_person": 466,
    },
    "always no auth needed": {
        "requests": 1500,
        # Was {"CLOSED": 1500}, with all 190 at or above the threshold closed by the model's
        # word, until the procedure's own authorization flag was checked.
        "states": {"AWAITING_HUMAN": 1165, "CLOSED": 335},
        "sign_off": 0,
        "review": 1165,
        "gate_agrees_with_gold": 1460,
        "at_or_above_threshold": 190,
        "finished_without_a_person_at_or_above_threshold": 0,
        "finished_by_rule": 335,
        "finished_by_rule_against_gold": 0,
        "finished_by_rule_where_gold_wants_a_person": 0,
    },
    "not JSON": {
        "requests": 1500,
        "states": {"AWAITING_HUMAN": 1500},
        "sign_off": 0,
        "review": 1500,
        "gate_agrees_with_gold": 1460,
        "at_or_above_threshold": 190,
        "finished_without_a_person_at_or_above_threshold": 0,
        "finished_by_rule": 0,
        "finished_by_rule_against_gold": 0,
        "finished_by_rule_where_gold_wants_a_person": 0,
    },
}


@pytest.fixture(scope="module")
def data(dataset):
    return dataset


@pytest.mark.parametrize("name", list(RECOMMENDERS))
def test_each_recommender_ends_as_recorded(data, tmp_path, name):
    assert run_recommender(data, RECOMMENDERS[name], tmp_path) == EXPECTED[name]


def test_no_recommender_finishes_anything_at_or_above_the_threshold_without_a_person():
    assert {r["finished_without_a_person_at_or_above_threshold"] for r in EXPECTED.values()} == {0}


def test_wants_a_person():
    assert not wants_a_person({"route": "APPROVE_RECOMMENDED", "requires_human_approval": False})
    assert not wants_a_person({"route": "NO_AUTH_NEEDED", "requires_human_approval": False})
    assert wants_a_person({"route": "APPROVE_RECOMMENDED", "requires_human_approval": True})
    for route in ("CLINICAL_REVIEW", "COVERAGE_REVIEW", "NEEDS_INFO"):
        assert wants_a_person({"route": route, "requires_human_approval": False})


def test_the_crash_drill_table(tmp_path):
    rows = [
        (r["point"], r["idempotency_key"], r["killed"], r["approvals_in_ledger"], r["problems"])
        for r in drill_report(tmp_path)
    ]
    assert rows == [
        ("submit.before_commit", True, 1, 1, []),
        ("decide.before_commit", True, 1, 1, []),
        ("escalate.before_commit", True, 1, 1, []),
        ("deliver.before_send", True, 1, 1, []),
        ("deliver.after_send", True, 1, 1, []),
        (
            "deliver.after_send",
            False,
            1,
            2,
            ["duplicate:SYN-R-DRILL-1/v2", "duplicate:SYN-R-DRILL-1"],
        ),
    ]
