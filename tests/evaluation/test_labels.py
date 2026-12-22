"""The labelling tool: what it accepts, what it saves, and what it refuses to load."""

from __future__ import annotations

import json
import os

import pytest

from fde_lab.evaluation import __main__ as cli
from fde_lab.evaluation.cases import Case
from fde_lab.evaluation.labels import (
    NOT_STATED,
    QUESTIONS,
    UNCLEAR,
    BadLabel,
    Label,
    label_all,
    load_labels,
    note_hash,
    read_treatment,
    save_labels,
    treatment_days,
)

CASES = [Case(f"C0{n}", f"SYN-R-00000{n}", "Knee MRI", "routine", f"note {n}") for n in (1, 2, 3)]


class Person:
    """Types the given answers in order, then presses Ctrl-C."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.said = []

    def ask(self, prompt):
        if not self.answers:
            raise KeyboardInterrupt
        return self.answers.pop(0)

    def label(self, path, **kw):
        return label_all(CASES, path, ask=self.ask, say=self.said.append, **kw)


def good(case=CASES[0], **changes):
    fields = {"treatment": "6 weeks", "red_flag": "no", "documents": "attached"} | changes
    return Label(case.case_id, note_hash(case.note), **fields)


class TestTreatment:
    @pytest.mark.parametrize(
        ("typed", "saved", "days"),
        [
            ("6 weeks", "6 weeks", 42),
            ("  1 Week ", "1 week", 7),
            ("10days", "10days", 10),
            ("2 months", "2 months", 60),
            ("1 year", "1 year", 365),
            ("3 weeks + 10 days", "3 weeks + 10 days", 31),
            ("n", NOT_STATED, 0),
            ("U", UNCLEAR, None),
        ],
    )
    def test_accepted(self, typed, saved, days):
        assert read_treatment(typed) == saved
        assert treatment_days(saved) == days

    @pytest.mark.parametrize(
        "typed", ["", "6", "weeks", "0 weeks", "-3 days", "6 weeks +", "6/52", "6 weeks or so", "y"]
    )
    def test_refused(self, typed):
        with pytest.raises(BadLabel):
            read_treatment(typed)


def test_the_question_shows_no_length_that_could_pass_for_a_common_answer():
    prompt = QUESTIONS[0][1]
    for length in ("6 weeks", "3 weeks", "10 days"):
        assert length not in prompt


class TestLabelling:
    def test_answers_are_saved_with_the_note_they_were_given_for(self, tmp_path):
        path = tmp_path / "labels.jsonl"
        Person("6 weeks", "n", "a", "", "n", "y", "f", "odd", "u", "u", "u", "").label(path)
        labels = load_labels(path, CASES)
        assert labels["C01"] == good()
        assert labels["C02"] == good(
            CASES[1], treatment=NOT_STATED, red_flag="yes", documents="to follow", comment="odd"
        )
        third = labels["C03"]
        assert (third.treatment, third.red_flag, third.documents) == (UNCLEAR,) * 3

    def test_a_bad_answer_is_asked_again_and_never_guessed(self, tmp_path):
        person = Person("six", "6 weeks", "", "maybe", "n", "x", "a", "")
        with pytest.raises(KeyboardInterrupt):
            person.label(tmp_path / "labels.jsonl")
        assert load_labels(tmp_path / "labels.jsonl", CASES) == {"C01": good()}
        assert sum("Not saved" in s for s in person.said) == 4

    def test_stopping_keeps_finished_cases_and_going_on_skips_them(self, tmp_path):
        path = tmp_path / "labels.jsonl"
        with pytest.raises(KeyboardInterrupt):
            Person("6 weeks", "n", "a", "", "n", "y").label(path)
        assert set(load_labels(path, CASES)) == {"C01"}
        person = Person(*["n", "n", "a", ""] * 2)
        assert set(person.label(path)) == {"C01", "C02", "C03"}
        assert not any("C01" in s for s in person.said)
        assert load_labels(path, CASES)["C01"] == good()

    def test_redo_replaces_one_label_only(self, tmp_path):
        path = tmp_path / "labels.jsonl"
        Person(*["n", "n", "a", ""] * 3).label(path)
        before = load_labels(path, CASES)
        after = Person("2 weeks", "y", "f", "").label(path, redo="C02")
        assert after["C02"].treatment == "2 weeks"
        assert {k: v for k, v in after.items() if k != "C02"} == {
            k: v for k, v in before.items() if k != "C02"
        }
        with pytest.raises(BadLabel):
            Person().label(path, redo="C99")

    def test_a_crash_while_saving_keeps_the_old_file(self, tmp_path, monkeypatch):
        path = tmp_path / "labels.jsonl"
        save_labels(path, {"C01": good()})

        def crash(*_):
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", crash)
        with pytest.raises(OSError):
            save_labels(path, {"C01": good(), "C02": good(CASES[1])})
        assert load_labels(path, CASES) == {"C01": good()}


class TestLoading:
    @pytest.mark.parametrize(
        "label",
        [
            good(red_flag=""),
            good(documents="yes"),
            good(treatment="a while"),
            Label("C09", note_hash("note 1"), "6 weeks", "no", "attached"),
            Label("C01", note_hash("another note"), "6 weeks", "no", "attached"),
        ],
    )
    def test_a_label_that_is_not_an_answer_to_this_note_is_refused(self, tmp_path, label):
        save_labels(tmp_path / "labels.jsonl", {label.case_id: label})
        with pytest.raises(BadLabel):
            load_labels(tmp_path / "labels.jsonl", CASES)

    @pytest.mark.parametrize("line", ["not json", "[]", "{}", '{"case_id": "C01", "gold": 1}'])
    def test_a_broken_line_is_refused(self, tmp_path, line):
        (tmp_path / "labels.jsonl").write_text(line + "\n")
        with pytest.raises(BadLabel):
            load_labels(tmp_path / "labels.jsonl", CASES)

    def test_a_case_labelled_twice_is_refused(self, tmp_path):
        path = tmp_path / "labels.jsonl"
        save_labels(path, {"C01": good()})
        path.write_text(path.read_text() * 2)
        with pytest.raises(BadLabel):
            load_labels(path, CASES)


class TestCommand:
    def test_label_stop_status_and_finish(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "labels.jsonl"
        args = ["--labels", str(path)]
        assert cli.main(["status", *args]) == 1
        assert "0 of 20" in capsys.readouterr().out

        person = Person("n", "n", "a", "", "n")
        # label_all binds input at import, so the command is driven through it explicitly.
        monkeypatch.setattr(
            cli, "label_all", lambda cases, p, redo: label_all(cases, p, ask=person.ask, redo=redo)
        )
        assert cli.main(["label", *args]) == 1
        assert "1 of 20" in capsys.readouterr().out
        person.answers = ["n", "n", "a", ""] * 19
        assert cli.main(["label", *args]) == 0
        assert "20 of 20" in capsys.readouterr().out
        assert len(path.read_text().splitlines()) == 20

    def test_a_damaged_file_is_reported_and_left_alone(self, tmp_path, capsys):
        path = tmp_path / "labels.jsonl"
        path.write_text(json.dumps({"case_id": "C01"}) + "\n")
        assert cli.main(["label", "--labels", str(path)]) == 2
        assert "Stopped" in capsys.readouterr().err
        assert path.read_text() == json.dumps({"case_id": "C01"}) + "\n"
