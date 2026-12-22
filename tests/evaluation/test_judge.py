"""The judge's test: known verdicts, and judges that are perfect, lazy, broken or down."""

from __future__ import annotations

import pytest

from fde_lab.evaluation import judge
from fde_lab.evaluation.judge import Reading, proposals, score, verdict
from fde_lab.inference.client import ModelUnavailable, Reply
from fde_lab.pii.detect import Roster

RIGHT = Reading("7 weeks", "no", "attached")


@pytest.fixture(scope="module")
def roster(dataset):
    return Roster.from_dataset(dataset["members"], dataset["users"])


def says(text):
    return lambda system, user, schema: Reply(text)


def test_each_proposal_changes_exactly_one_answer():
    for right in (RIGHT, Reading("not stated", "yes", "to follow")):
        by_kind = {p.kind: p.reading for p in proposals("C01", "note", right)}
        assert by_kind.pop("right") == right
        assert set(by_kind) == {"treatment", "red_flag", "documents"}
        for kind, reading in by_kind.items():
            assert [k for k in vars(right) if getattr(reading, k) != getattr(right, k)] == [kind]


def test_the_judge_sees_the_reading_and_a_masked_note(dataset, roster):
    member = dataset["members"][0]
    seen = []

    def chat(system, user, schema):
        seen.append((system, user, schema))
        return Reply('{"correct": true}')

    p = proposals("C01", f"{member['name']} {member['member_id']} did physio", RIGHT)[0]
    assert verdict(chat, roster, p) is True
    system, user, schema = seen[0]
    assert (system, schema) == (judge.SYSTEM, judge.SCHEMA)
    assert member["name"] not in user and member["member_id"] not in user
    for line in ("treatment tried: 7 weeks", "red flag: no", "documents: attached", "did physio"):
        assert line in user


@pytest.mark.parametrize("text", ["", "[]", "{}", "true", '{"correct": "true"}', '{"correct": 1}'])
def test_an_answer_that_is_not_a_verdict_is_none(roster, text):
    assert verdict(says(text), roster, proposals("C01", "note", RIGHT)[0]) is None


def test_a_judge_that_is_down_gives_no_verdict(roster):
    def down(*_):
        raise ModelUnavailable("timeout")

    assert verdict(down, roster, proposals("C01", "note", RIGHT)[0]) is None


def test_scores_of_judges_whose_quality_is_known():
    ps = proposals("C01", "note", RIGHT)
    perfect = score([(p, p.kind == "right") for p in ps])
    assert (perfect["verdicts_correct"], perfect["wrong_readings_passed"]) == (4, 0)
    lazy = score([(p, True) for p in ps])
    assert (lazy["verdicts_correct"], lazy["wrong_readings_passed"]) == (1, 3)
    assert lazy["passed_by_kind"]["documents"] == "1 of 1"
    harsh = score([(p, False) for p in ps])
    assert (harsh["right_readings_failed"], harsh["always_saying_wrong_would_get"]) == (1, 3)
    silent = score([(p, None) for p in ps])
    assert (silent["no_verdict"], silent["verdicts_correct"]) == (4, 0)
    assert (silent["right_readings_failed"], silent["proposals"]) == (0, 4)


def test_the_swapped_prompt_differs_only_in_the_order_of_the_verdicts():
    a, b = judge.SYSTEM, judge.FALSE_FIRST
    assert a.index('"correct": true') < a.index('"correct": false')
    assert b.index('"correct": false') < b.index('"correct": true')
    assert a.split("\n- ")[1:] == b.split("\n- ")[1:]
