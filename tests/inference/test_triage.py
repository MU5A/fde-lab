"""Triage end to end with scripted models: what is asked, what is trusted, where failures go."""

from __future__ import annotations

import json

import pytest

from fde_lab.approval.model import INVALID_OUTPUT, lookup_from_dataset
from fde_lab.approval.store import ApprovalStore
from fde_lab.approval.workflow import AWAITING, ApprovalService
from fde_lab.datagen.reference import PROCEDURES
from fde_lab.inference.client import ModelUnavailable, Reply
from fde_lab.inference.evaluate import expected_note_facts
from fde_lab.inference.facts import SCHEMA, SYSTEM
from fde_lab.inference.triage import Triage, decided_by_record

# With a model that reads every note right: (gold routes matched, urgent requests held for a
# person because the model reported no red flag). Measured by the test below.
URGENT_PERFECT = (1_445, 55)
NEEDS_THERAPY = {p.code: p.therapy_days_required > 0 for p in PROCEDURES}


class Scripted:
    """A stand-in model. Answers with whatever `answer` is set to, and keeps every prompt."""

    def __init__(self):
        self.prompts: list[str] = []
        self.answer = "{}"

    def __call__(self, system: str, user: str, schema: dict) -> Reply:
        assert system == SYSTEM and schema == SCHEMA
        self.prompts.append(user)
        if isinstance(self.answer, Exception):
            raise self.answer
        return Reply(self.answer)


def perfect_answer(gold: dict, request: dict) -> str:
    """What a model that reads the note exactly right would say, in the note's own terms."""
    want = expected_note_facts(gold, NEEDS_THERAPY[request["procedure_code"]])
    days = want["therapy_days"]
    stated = f"{days // 7} weeks" if f"{days // 7} weeks" in request["note"] else f"{days} days"
    amount, unit = (0, "none") if days == 0 else (int(stated.split()[0]), stated.split()[1])
    return json.dumps(
        {
            "therapy_amount": amount,
            "therapy_unit": unit,
            "red_flag": want["red_flag"],
            "documents_status": "attached" if want["docs_complete"] else "to_follow",
        }
    )


@pytest.fixture
def scripted():
    return Scripted()


@pytest.fixture
def triage(scripted, roster, records):
    return Triage(scripted, roster, records)


def by_kind(dataset, *, urgent=None, docs=None, record_decides=False, records=None):
    gold = {g["request_id"]: g for g in dataset["truth"]}
    for r in dataset["requests"]:
        g = gold[r["request_id"]]
        if decided_by_record(records[r["request_id"]]) != record_decides:
            continue
        if urgent is not None and (r["urgency"] == "urgent") != urgent:
            continue
        if docs is not None and g["truth"]["docs_complete"] != docs:
            continue
        yield r, g


class TestTheComposition:
    def test_a_model_that_reads_every_note_right_gives_every_gold_route(
        self, dataset, triage, scripted
    ):
        # The rules, the record facts and the checks compose to the gold labels, so any
        # disagreement measured with the real model is the model's. The one exception is by
        # design: an urgent request the model says has no red flag waits for a person.
        gold = {g["request_id"]: g for g in dataset["truth"]}
        results = {"agree": 0, "urgent_red_flag_unconfirmed": 0}
        for request in dataset["requests"]:
            g = gold[request["request_id"]]
            scripted.answer = perfect_answer(g, request)
            outcome = triage(request["request_id"], request["note"])
            if outcome.error:
                assert outcome.error == "urgent_red_flag_unconfirmed"
                assert request["urgency"] == "urgent" and not g["truth"]["red_flag"]
                results[outcome.error] += 1
                continue
            got = json.loads(outcome.output)
            assert (got["route"], got["reason"]) == (g["route"], g["reason"])
            results["agree"] += 1
        assert results == {
            "agree": URGENT_PERFECT[0],
            "urgent_red_flag_unconfirmed": URGENT_PERFECT[1],
        }

    def test_the_model_is_not_asked_when_the_record_decides(
        self, dataset, records, triage, scripted
    ):
        decided = 0
        gold = {g["request_id"]: g for g in dataset["truth"]}
        for request in dataset["requests"]:
            if not decided_by_record(records[request["request_id"]]):
                continue
            decided += 1
            outcome = triage(request["request_id"], request["note"])
            assert not outcome.model_called
            got = json.loads(outcome.output)
            g = gold[request["request_id"]]
            assert (got["route"], got["reason"]) == (g["route"], g["reason"])
            assert g["route"] in ("NO_AUTH_NEEDED", "COVERAGE_REVIEW")
        assert scripted.prompts == []
        # Every NO_AUTH_NEEDED (335) and COVERAGE_REVIEW (217) request, and nothing else.
        assert decided == 552

    def test_the_output_carries_only_what_the_workflow_reads(
        self, dataset, records, triage, scripted
    ):
        request, gold = next(by_kind(dataset, urgent=False, records=records))
        scripted.answer = perfect_answer(gold, request)
        out = json.loads(triage(request["request_id"], request["note"]).output)
        assert set(out) == {"request_id", "route", "reason"}
        assert out["request_id"] == request["request_id"]


class TestTheModelSeesNoIdentifiers:
    def test_no_identifier_of_any_note_reaches_the_model(self, dataset, triage, scripted):
        members = {m["member_id"]: m for m in dataset["members"]}
        scripted.answer = ModelUnavailable("stop")
        asked = 0
        for request in dataset["requests"]:
            before = len(scripted.prompts)
            triage(request["request_id"], request["note"])
            if len(scripted.prompts) == before:
                continue
            asked += 1
            prompt = scripted.prompts[-1]
            m = members[request["member_id"]]
            for value in (m["name"], m["member_id"], m["phone"], m["ssn"]):
                assert value not in prompt
            assert "[PERSON_1]" in prompt and "[MEMBER_ID_1]" in prompt
        assert asked == 1_500 - 552

    def test_text_the_guard_cannot_mask_is_never_sent(self, dataset, triage, scripted, records):
        request, _ = next(by_kind(dataset, records=records))
        note = request["note"] + " Account 123456789012 on file."
        outcome = triage(request["request_id"], note)
        assert (outcome.output, outcome.error) == ("", "pii_blocked")
        assert scripted.prompts == []


class TestFailuresGoToAPerson:
    @pytest.fixture
    def service(self, dataset, tmp_path):
        lookup = lookup_from_dataset(dataset)
        return ApprovalService(ApprovalStore(tmp_path / "store.db"), lookup.get)

    @pytest.mark.parametrize("code", ["timeout", "unreachable", "http_500", "bad_envelope"])
    def test_a_model_that_is_down(self, dataset, records, triage, scripted, service, code):
        request, _ = next(by_kind(dataset, records=records))
        scripted.answer = ModelUnavailable(code)
        outcome = triage(request["request_id"], request["note"])
        assert (outcome.output, outcome.error) == ("", code)
        case = service.submit_model_output(request["request_id"], outcome.output)
        assert (case.state, case.route) == (AWAITING, INVALID_OUTPUT)

    def test_a_model_that_claims_documents_that_are_to_follow(
        self, dataset, records, triage, scripted, service
    ):
        request, gold = next(by_kind(dataset, docs=False, urgent=False, records=records))
        lie = json.loads(perfect_answer(gold, request))
        lie["documents_status"] = "attached"
        scripted.answer = json.dumps(lie)
        outcome = triage(request["request_id"], request["note"])
        assert outcome.error == "status_not_in_note"
        case = service.submit_model_output(request["request_id"], outcome.output)
        assert case.state == AWAITING

    def test_an_unknown_request_is_not_sent_to_the_model(self, triage, scripted):
        outcome = triage("SYN-R-999999", "Referral for Knee MRI. Supporting documents attached.")
        assert (outcome.output, outcome.error) == ("", "unknown_request")
        assert scripted.prompts == []


class TestUrgentRequests:
    def test_no_red_flag_from_the_model_does_not_clear_an_urgent_request(
        self, dataset, records, triage, scripted
    ):
        checked = 0
        for request, gold in by_kind(dataset, urgent=True, records=records):
            answer = json.loads(perfect_answer(gold, request))
            answer["red_flag"] = False
            scripted.answer = json.dumps(answer)
            outcome = triage(request["request_id"], request["note"])
            assert (outcome.output, outcome.error) == ("", "urgent_red_flag_unconfirmed")
            checked += 1
        assert checked > 0

    def test_a_red_flag_on_an_urgent_request_is_expedited(self, dataset, records, triage, scripted):
        expedited = 0
        for request, gold in by_kind(dataset, urgent=True, docs=True, records=records):
            answer = json.loads(perfect_answer(gold, request))
            answer["red_flag"] = True
            scripted.answer = json.dumps(answer)
            out = json.loads(triage(request["request_id"], request["note"]).output)
            assert (out["route"], out["reason"]) == ("CLINICAL_REVIEW", "RED_FLAG_EXPEDITE")
            expedited += 1
        assert expedited > 0

    def test_on_a_routine_request_no_red_flag_is_trusted(self, dataset, records, triage, scripted):
        request, gold = next(
            (r, g)
            for r, g in by_kind(dataset, urgent=False, docs=True, records=records)
            if g["route"] == "APPROVE_RECOMMENDED"
        )
        scripted.answer = perfect_answer(gold, request)
        out = json.loads(triage(request["request_id"], request["note"]).output)
        assert out["route"] == "APPROVE_RECOMMENDED"


class TestLookAlikeCharacters:
    def test_the_answer_is_checked_against_the_note_the_model_saw(
        self, dataset, records, triage, scripted
    ):
        # The proxy folds full-width digits and drops zero-width characters before the model sees
        # the note. The model's "10 weeks" must be checked against that text, not the raw one.
        request, gold = next(
            (r, g)
            for r, g in by_kind(dataset, urgent=False, docs=True, records=records)
            if " weeks of " in r["note"] and g["route"] == "APPROVE_RECOMMENDED"
        )
        answer = perfect_answer(gold, request)
        amount = str(json.loads(answer)["therapy_amount"])
        wide = "".join(chr(ord(c) + 0xFEE0) for c in amount)
        note = request["note"].replace(f"{amount} weeks", f"{wide}\u200b weeks")
        assert note != request["note"]
        scripted.answer = answer
        outcome = triage(request["request_id"], note)
        assert outcome.error == ""
        assert f"{amount} weeks" in scripted.prompts[-1]
        assert json.loads(outcome.output)["route"] == "APPROVE_RECOMMENDED"
