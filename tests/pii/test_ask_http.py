"""POST /ask through the PII proxy, over HTTP. No database: the retriever returns fixed passages."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from fde_lab.auth.app import create_app
from fde_lab.pii.detect import Roster
from fde_lab.pii.proxy import PiiProxy
from fde_lab.retrieval.assistant import Assistant, extractive_model
from fde_lab.retrieval.passage import Passage

ROSTER = Roster(["Amara Okafor"])
CLEAN = "Patient Amara Okafor, phone +1-202-555-0180. Knee pain for six weeks."
HIDDEN = "Patient Ama\u200bra Okafor, phone +1-202-555-0180. Knee pain."
MIXED_SSN = "Patient Amara Okafor, SSN 970-85 5822. Knee pain."


def note(text: str) -> Passage:
    return Passage(
        "N#1", "N", "clinical_note", "Clinical note", text, "north",
        ("reviewer", "medical_director"),
    )  # fmt: skip


class Fixed:
    def __init__(self, passages):
        self.passages = passages

    def search(self, user, question, k=5):
        return list(self.passages)


class Spy:
    def __init__(self):
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return extractive_model(prompt)


@pytest.fixture
def wired(verifier, mint, bearer):
    def _wired(text):
        model = Spy()
        assistant = Assistant(Fixed([note(text)]), PiiProxy(model, ROSTER))
        client = TestClient(create_app(verifier, store=None, assistant=assistant))
        return client, model, bearer(mint(["acme-um-reviewers-north"]))

    return _wired


def test_the_reviewer_gets_real_values_and_the_model_saw_none(wired):
    client, model, headers = wired(CLEAN)
    response = client.post(
        "/ask", json={"question": "How do I reach Amara Okafor?"}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["answer"] == ("Patient Amara Okafor, phone +1-202-555-0180. [S1]")
    [seen] = model.prompts
    assert "Okafor" not in seen and "555-0180" not in seen
    assert "How do I reach [PERSON_1]?" in seen


def test_a_name_split_by_an_invisible_character_after_a_title_is_still_masked(wired):
    """The bug this test found: the title rule masked "Ama" and "ra Okafor" went to the model."""
    client, model, headers = wired(HIDDEN)
    response = client.post("/ask", json={"question": "knee"}, headers=headers)
    assert response.json()["answer"] == "Patient Amara Okafor, phone +1-202-555-0180. [S1]"
    assert "Okafor" not in model.prompts[0]


def test_an_identifier_the_masker_misses_fails_closed_without_calling_the_model(wired, caplog):
    client, model, headers = wired(MIXED_SSN)
    with caplog.at_level(logging.INFO):
        response = client.post("/ask", json={"question": "knee"}, headers=headers)
    assert (response.status_code, response.json()) == (500, {"detail": "pii_guard_failed_closed"})
    assert model.prompts == []
    assert "Okafor" not in response.text and "5822" not in response.text
    assert "['NUMBER']" in caplog.text
    assert "Okafor" not in caplog.text and "5822" not in caplog.text


def test_search_is_not_a_model_call_and_returns_what_the_reviewer_may_read(wired):
    """/search shows passages to a person who may read them. Nothing is sent to a model."""
    client, model, headers = wired(CLEAN)
    response = client.post("/search", json={"question": "knee"}, headers=headers)
    assert response.json()[0]["text"] == CLEAN
    assert model.prompts == []


def test_the_server_puts_every_model_call_behind_the_proxy(dataset):
    """The wiring in `python -m fde_lab.auth`, which otherwise runs only with a database."""
    from fde_lab.auth.__main__ import guarded_model

    members = {m["member_id"]: m for m in dataset["members"]}
    spy = Spy()
    model = guarded_model(42, spy)
    for request in dataset["requests"][:200]:
        member = members[request["member_id"]]
        prompt = f"[S1] Clinical note (N)\nSeen today: {member['name']}.\n\nQuestion: q\n"
        assert model(prompt) == f"Seen today: {member['name']}. [S1]"
        assert member["name"] not in spy.prompts[-1]
    assert guarded_model(42)("[S1] T (N)\nPatient Grace Park.\n") == "Patient Grace Park. [S1]"
