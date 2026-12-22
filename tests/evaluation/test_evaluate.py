"""Every count in docs/evaluation.md, recomputed from the recorded replies of the real model."""

from __future__ import annotations

import json
import shutil

import pytest

from fde_lab.evaluation.__main__ import CASES
from fde_lab.evaluation.cases import load_cases
from fde_lab.evaluation.evaluate import DATA, REFERENCE, TRIAGE, reading, replay
from fde_lab.evaluation.labels import Label, load_labels, treatment_days
from fde_lab.inference.evaluate import Replayer, expected_note_facts

DIGEST = "a8b0c51577010a279d933d14c2a8ab4b268079d44c5c8830c0a93900f1827c67"


@pytest.fixture(scope="module")
def report(dataset):
    return replay(dataset, DATA)


def test_the_recordings_are_of_the_day_12_model():
    files = sorted(DATA.glob("*-replies.jsonl"))
    assert len(files) == 3
    assert {Replayer(f).header["model"]["digest"] for f in files} == {DIGEST}


def test_the_reference_matches_the_facts_the_notes_were_written_from(dataset):
    """Consistency only: the same assistant wrote the notes from these facts and read them back."""
    cases = load_cases(dataset, CASES)
    labels = load_labels(REFERENCE, cases)
    gold = {g["request_id"]: g for g in dataset["truth"]}
    needs = {"Lumbar spine MRI", "Knee MRI", "Biologic infusion, rheumatoid arthritis"}
    assert len(labels) == 20
    for c in cases:
        want = expected_note_facts(gold[c.request_id], c.procedure in needs)
        label = labels[c.case_id]
        assert treatment_days(label.treatment) == want["therapy_days"]
        assert (label.red_flag == "yes") == want["red_flag"]
        assert (label.documents == "attached") == want["docs_complete"]


def test_triage_sends_every_case_to_a_person(report):
    assert report["triage"] == {
        "cases": 20,
        "answer_used": 0,
        "used_and_agrees_with_gold": 0,
        "to_a_person_because": {
            "amount_not_in_note": 4,
            "amount_without_unit": 1,
            "status_not_in_note": 15,
        },
    }


def test_what_the_model_answered_before_the_checks(report):
    raw = report["model_answers_before_the_checks"]
    assert raw["right"] == {"all_three": 7, "documents": 15, "red_flag": 17, "treatment": 13}
    assert len(raw["misses"]) == 5 + 3 + 7


def test_the_model_says_attached_for_every_note_and_misses_three_of_five_red_flags(dataset):
    replies = [json.loads(r) for r in Replayer(DATA / TRIAGE).replies.values()]
    assert [r["documents_status"] for r in replies] == ["attached"] * 20
    assert sum(r["red_flag"] for r in replies) == 2
    labels = load_labels(REFERENCE, load_cases(dataset, CASES))
    assert sum(x.red_flag == "yes" for x in labels.values()) == 5
    assert sum(x.documents == "attached" for x in labels.values()) == 15
    assert sum(x.treatment == "not stated" for x in labels.values()) == 8


def test_what_the_checks_prevented(report):
    assert report["routes_without_the_checks"] == {
        "right": 9,
        "wrong": {
            "CONSERVATIVE_THERAPY_NOT_MET -> CRITERIA_MET": 1,
            "CRITERIA_MET -> CONSERVATIVE_THERAPY_NOT_MET": 2,
            "MISSING_DOCUMENTATION -> CONSERVATIVE_THERAPY_NOT_MET": 3,
            "MISSING_DOCUMENTATION -> CRITERIA_MET": 2,
            "RED_FLAG_EXPEDITE -> CONSERVATIVE_THERAPY_NOT_MET": 1,
            "RED_FLAG_EXPEDITE -> CRITERIA_MET": 2,
        },
        "wrong_approvals": 5,
    }


def test_the_judge_passes_almost_everything(report):
    ours, templates = report["judge_on_these_notes"], report["judge_on_template_notes"]
    assert (ours["wrong_readings_passed"], ours["wrong_readings"]) == (60, 60)
    assert (templates["wrong_readings_passed"], templates["wrong_readings"]) == (59, 60)
    for r in (ours, templates):
        assert (r["right_readings_failed"], r["no_verdict"], r["proposals"]) == (0, 0, 80)
        assert r["always_saying_wrong_would_get"] == 60
    assert (ours["verdicts_correct"], templates["verdicts_correct"]) == (20, 21)


def test_the_judges_verdict_follows_the_wording_of_the_prompt(report):
    swapped = report["judge_on_template_notes_verdicts_swapped_in_prompt"]
    assert set(swapped["passed_by_kind"].values()) == {"9 of 20"}
    assert swapped["no_verdict"] == 0


def test_lengths_that_were_added_up_are_shown_as_their_sum():
    label = Label("C01", "", "3 weeks + 4 weeks", "no", "attached")
    assert reading(label).treatment == "7 weeks"
    with pytest.raises(ValueError):
        reading(Label("C01", "", "3 weeks + 4 days", "no", "attached"))


def test_a_recording_of_another_prompt_is_refused(dataset, tmp_path, monkeypatch):
    from fde_lab.evaluation import judge

    shutil.copytree(DATA, tmp_path / "d")
    path = tmp_path / "d" / TRIAGE
    lines = path.read_text().splitlines()
    path.write_text("\n".join([json.dumps({"model": {}, "prompt_version": "x"}), *lines[1:]]))
    with pytest.raises(SystemExit):
        replay(dataset, tmp_path / "d")
    replayer_system = judge.SYSTEM
    monkeypatch.setattr(judge, "SCHEMA", {"type": "object"})
    from fde_lab.evaluation.evaluate import JUDGE, JudgeReplayer

    chat = JudgeReplayer(DATA / JUDGE, replayer_system)
    with pytest.raises(SystemExit):
        chat("another prompt", "", judge.SCHEMA)
