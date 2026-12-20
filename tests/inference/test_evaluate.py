"""Every count in docs/inference.md, recomputed in CI from the recorded replies of the real model.

The recording holds each reply qwen2.5:0.5b (Q4_K_M) gave on the 1,200-request test split, keyed
by the hash of the masked prompt. Replaying it runs the same checks, rules and workflow as the live
run. Latency is not here: it exists only on the machine that measured it.
"""

from __future__ import annotations

import pytest

from fde_lab.inference.client import ModelUnavailable
from fde_lab.inference.evaluate import Replayer, prompt_version, run, split
from fde_lab.inference.facts import SCHEMA, SYSTEM

from .conftest import RECORDING

DIGEST = "a8b0c51577010a279d933d14c2a8ab4b268079d44c5c8830c0a93900f1827c67"


@pytest.fixture(scope="module")
def replayer():
    return Replayer(RECORDING)


@pytest.fixture(scope="module")
def report(dataset, replayer):
    return run(dataset, replayer, "test")[1]


def test_the_splits_are_disjoint_and_cover_every_request(dataset):
    dev = {r["request_id"] for r in split(dataset["requests"], "dev")}
    test = {r["request_id"] for r in split(dataset["requests"], "test")}
    assert (len(dev), len(test)) == (300, 1_200)
    assert not dev & test


def test_the_recording_is_of_this_prompt_and_this_model(replayer):
    # Changing the prompt or the schema makes the recording stale, and this fails until the
    # test split is measured again.
    assert replayer.header["prompt_version"] == prompt_version()
    assert replayer.header["split"] == "test"
    assert replayer.header["model"] == {
        "model": "qwen2.5:0.5b",
        "digest": DIGEST,
        "quantization": "Q4_K_M",
        "parameters": "494.03M",
        "format": "gguf",
    }


def test_a_prompt_the_recording_never_saw_is_an_error(replayer):
    with pytest.raises(ModelUnavailable) as err:
        replayer(SYSTEM, "a prompt nobody recorded", SCHEMA)
    assert err.value.code == "not_recorded"
    with pytest.raises(ModelUnavailable) as err:
        replayer(SYSTEM + " ", "anything", SCHEMA)
    assert err.value.code == "prompt_changed"


def test_every_reply_needed_was_recorded(report):
    assert "not_recorded" not in report["to_a_person_because"]
    assert "prompt_changed" not in report["to_a_person_because"]


def test_the_counts_in_the_doc(report):
    assert {k: v for k, v in report.items() if k != "workflow"} == EXPECTED
    assert (
        report["route_and_reason_agree_with_gold"] + sum(report["to_a_person_because"].values())
        == report["requests"]
    )


def test_the_workflow_counts_in_the_doc(report):
    assert report["workflow"] == EXPECTED_WORKFLOW


EXPECTED = {
    "decided_by_record_without_the_model": 437,
    "fields_right_when_used": {
        "docs_complete": 551,
        "red_flag": 545,
        "therapy_checked": 344,
        "therapy_days": 344,
    },
    "model_answer_used": 551,
    "model_called": 763,
    "requests": 1200,
    "route_and_reason_agree_with_gold": 988,
    "to_a_person_because": {
        "amount_not_in_note": 157,
        "amount_without_unit": 13,
        "status_not_in_note": 2,
        "urgent_red_flag_unconfirmed": 40,
    },
    "wrong_route_or_reason": {},
}
EXPECTED_WORKFLOW = {
    "at_or_above_threshold": 147,
    "finished_by_rule": 550,
    "finished_by_rule_against_gold": 0,
    "finished_by_rule_where_gold_wants_a_person": 0,
    "finished_without_a_person_at_or_above_threshold": 0,
    "gate_agrees_with_gold": 1198,
    "requests": 1200,
    "review": 619,
    "sign_off": 31,
    "states": {"APPROVED": 276, "AWAITING_HUMAN": 650, "CLOSED": 274},
}
