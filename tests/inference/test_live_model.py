"""Against the real local model. Left out of the default run and CI: CI has no model.

Run on the machine that serves it with `pytest -m model`. `REQUIRE_MODEL=1` turns an unreachable
model into a failure instead of a skip.
"""

from __future__ import annotations

import os

import pytest

from fde_lab.inference.client import ModelUnavailable, OllamaClient
from fde_lab.inference.evaluate import Recorder, Replayer, split
from fde_lab.inference.triage import Triage

from .conftest import RECORDING

pytestmark = pytest.mark.model


@pytest.fixture(scope="module")
def client():
    client = OllamaClient()
    try:
        info = client.describe()
    except ModelUnavailable:
        if os.environ.get("REQUIRE_MODEL") == "1":
            pytest.fail("REQUIRE_MODEL=1 but no model is served on 127.0.0.1:11434")
        pytest.skip("no local model")
    if not info["digest"]:
        pytest.fail(f"{client.model} is not pulled on this machine")
    return client


def test_the_served_model_is_the_one_recorded(client):
    recorded = Replayer(RECORDING).header["model"]
    assert client.describe() == recorded


def test_live_replies_match_the_recording(client, dataset, roster, records):
    # Greedy decoding with a fixed seed: the same prompt gets the same reply on this machine.
    # Checked on the first 60 test-split requests.
    replayer = Replayer(RECORDING)
    recorder = Recorder(client.chat)
    triage = Triage(recorder, roster, records)
    for request in split(dataset["requests"], "test")[:60]:
        triage(request["request_id"], request["note"])
    assert len(recorder.replies) > 20
    for prompt, reply in recorder.replies.items():
        assert replayer.replies[prompt] == reply
