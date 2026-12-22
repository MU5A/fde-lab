"""The cases for hand labelling: chosen by rule, synthetic, unlike the templates, shown blind."""

from __future__ import annotations

import json
import re
from collections import Counter

import pytest

from fde_lab.evaluation.__main__ import CASES
from fde_lab.evaluation.cases import load_cases, select
from fde_lab.evaluation.labels import QUESTIONS, show
from fde_lab.inference.evaluate import split
from fde_lab.inference.facts import STATUS_WORDS
from fde_lab.inference.triage import decided_by_record, record_facts_from_dataset


@pytest.fixture(scope="module")
def cases(dataset):
    return load_cases(dataset, CASES)


def rows():
    return [json.loads(line) for line in CASES.read_text().splitlines()]


def write(path, notes):
    path.write_text("\n".join(json.dumps(r) for r in notes) + "\n")
    return path


class TestSelection:
    def test_twenty_held_out_requests_whose_route_depends_on_the_note(self, dataset, cases):
        held_out = {r["request_id"] for r in split(dataset["requests"], "test")}
        records = record_facts_from_dataset(dataset)
        assert len({c.request_id for c in cases}) == 20
        for c in cases:
            assert c.request_id in held_out
            assert not decided_by_record(records[c.request_id])

    def test_five_for_each_reason_a_note_can_lead_to(self, dataset, cases):
        reasons = {g["request_id"]: g["reason"] for g in dataset["truth"]}
        assert Counter(reasons[c.request_id] for c in cases) == {
            "CRITERIA_MET": 5,
            "CONSERVATIVE_THERAPY_NOT_MET": 5,
            "MISSING_DOCUMENTATION": 5,
            "RED_FLAG_EXPEDITE": 5,
        }

    def test_the_order_does_not_group_the_reasons(self, dataset, cases):
        reasons = {g["request_id"]: g["reason"] for g in dataset["truth"]}
        order = [reasons[c.request_id] for c in cases]
        longest = run = 1
        for a, b in zip(order, order[1:], strict=False):
            run = run + 1 if a == b else 1
            longest = max(longest, run)
        assert longest < 5

    def test_the_choice_does_not_depend_on_the_order_of_the_requests(self, dataset):
        records = {**dataset, "truth": dataset["truth"][::-1]}
        assert select(records) == select(dataset)

    def test_a_missing_an_extra_or_a_second_note_is_an_error(self, dataset, tmp_path):
        good = rows()
        extra = {"request_id": "SYN-R-000001", "note": "x"}
        for bad in (good[1:], [*good, extra], [*good, good[0]]):
            with pytest.raises(ValueError):
                load_cases(dataset, write(tmp_path / "cases.jsonl", bad))


class TestTheNotes:
    def test_each_note_carries_its_own_patient_and_clinic(self, dataset, cases):
        requests = {r["request_id"]: r for r in dataset["requests"]}
        members = {m["member_id"]: m for m in dataset["members"]}
        providers = {p["provider_id"]: p for p in dataset["providers"]}
        for c in cases:
            r = requests[c.request_id]
            m = members[r["member_id"]]
            assert m["name"] in c.note
            assert re.findall(r"SYN-M-\d+", c.note) == [m["member_id"]]
            assert providers[r["provider_id"]]["name"] in c.note
            assert set(re.findall(r"\+?\d[\d-]{9,}", c.note)) <= {m["phone"], m["ssn"]}

    def test_nothing_in_them_could_be_real(self, cases):
        for c in cases:
            assert "@" not in c.note
            assert re.fullmatch(r"SYN-R-\d{6}", c.request_id)
            for ssn in re.findall(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", c.note):
                assert ssn.startswith("9")
            for phone in re.findall(r"\+1-[\d-]+", c.note):
                assert re.fullmatch(r"\+1-202-555-01\d\d", phone)

    def test_they_do_not_use_the_templates_sentences(self, dataset, cases):
        generated = " ".join(r["note"] for r in dataset["requests"])
        sentences = {s for s in re.split(r"(?<=\.) ", generated)}
        for c in cases:
            assert not {s for s in re.split(r"(?<=\.) ", c.note)} & sentences
            assert not any(p.search(c.note) for p in STATUS_WORDS.values())

    def test_the_labeller_is_shown_no_request_id_route_or_reason(self, dataset, cases):
        gold = {g["request_id"]: g for g in dataset["truth"]}
        shown_fields = {"case_id", "request_id", "procedure", "urgency", "note"}
        for n, c in enumerate(cases, 1):
            assert set(vars(c)) == shown_fields
            screen = show(c, n, len(cases)) + "".join(q[1] for q in QUESTIONS)
            g = gold[c.request_id]
            for secret in (c.request_id, g["route"], g["reason"], g["plan_id"]):
                assert secret not in screen
            assert c.urgency in screen and c.procedure in screen
            assert " ".join(c.note.split()) in " ".join(screen.split())
