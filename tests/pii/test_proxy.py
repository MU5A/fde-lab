"""Masking, the residue check, restoring, and the proxy that ties them together."""

from __future__ import annotations

import logging
import threading

import pytest

from fde_lab.auth.tokens import Identity
from fde_lab.pii.detect import Roster
from fde_lab.pii.proxy import (
    NOTE,
    PLACEHOLDER,
    PiiBlocked,
    PiiProxy,
    mask,
    neutralise,
    residue,
    restore,
)
from fde_lab.retrieval.assistant import Assistant, extractive_model
from fde_lab.retrieval.passage import Passage

ROSTER = Roster(["Amara Okafor", "Idris Nakamura"])
NOTE_TEXT = (
    "Patient Amara Okafor, member id SYN-M-000019, phone +1-202-555-0180. "
    "SSN on file: 970-85-5822. Email amara.okafor.19@mail.acme.test."
)
VALUES = ("Amara Okafor", "SYN-M-000019", "+1-202-555-0180", "970-85-5822", "amara.okafor.19")


class Spy:
    def __init__(self, reply=lambda prompt: "ok"):
        self.prompts = []
        self.reply = reply

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply(prompt)


def question_of(prompt: str) -> str:
    return prompt.split("Question: ")[-1].strip()


class TestMask:
    def test_every_identifier_is_replaced_by_a_typed_placeholder(self):
        masked = mask(NOTE_TEXT, ROSTER)
        assert not any(v in masked.text for v in VALUES)
        assert masked.text == (
            "Patient [PERSON_1], member id [MEMBER_ID_1], phone [PHONE_1]. "
            "SSN on file: [SSN_1]. Email [EMAIL_1]."
        )
        assert masked.values["[PERSON_1]"] == "Amara Okafor"

    def test_the_same_value_gets_the_same_placeholder_and_others_get_new_numbers(self):
        masked = mask(
            "Amara Okafor met Idris Nakamura. AMARA  OKAFOR called (202) 555-0180 "
            "and +1-202-555-0180 and 202-555-0199.",
            ROSTER,
        )
        assert masked.text == (
            "[PERSON_1] met [PERSON_2]. [PERSON_1] called [PHONE_1] and [PHONE_1] and [PHONE_2]."
        )

    def test_nothing_to_mask_leaves_the_text_and_mints_nothing(self):
        text = "Prior authorization is required for Knee MRI (PX-1002)."
        assert mask(text, ROSTER).text == text
        assert mask(text, ROSTER).values == {}

    def test_every_generated_note_is_masked_completely(self, dataset, roster):
        members = {m["member_id"]: m for m in dataset["members"]}
        for request in dataset["requests"]:
            m = members[request["member_id"]]
            masked = mask(request["note"], roster).text
            for value in (m["name"], m["member_id"], m["phone"], m["ssn"]):
                assert value not in masked, request["request_id"]


class TestPlantedPlaceholders:
    def test_placeholder_shaped_input_is_neutralised(self):
        assert neutralise("what is [PERSON_1] or [SSN_12]?") == "what is (PERSON_1) or (SSN_12)?"
        assert neutralise("[S1] and [person_1] are not placeholders") == (
            "[S1] and [person_1] are not placeholders"
        )

    def test_full_width_brackets_cannot_form_a_placeholder_after_normalising(self):
        echo = Spy(question_of)
        prompt = f"Sources: {NOTE_TEXT}\nQuestion: what does \uff3bPERSON_1\uff3d mean?"
        assert PiiProxy(echo, ROSTER)(prompt) == "what does (PERSON_1) mean?"

    def test_a_typed_placeholder_never_comes_back_as_a_real_value(self):
        """Measured before the defence was kept: without neutralising, this answer said
        "what does Amara Okafor mean?"."""
        echo = Spy(question_of)
        prompt = f"Sources: {NOTE_TEXT}\nQuestion: what does [PERSON_1] mean?"
        answer = PiiProxy(echo, ROSTER)(prompt)
        assert answer == "what does (PERSON_1) mean?"
        assert "Amara" not in answer


class TestRestore:
    def test_placeholders_this_call_minted_are_restored(self):
        values = mask(NOTE_TEXT, ROSTER).values
        assert restore("[PERSON_1] ([MEMBER_ID_1], [PHONE_1])", values) == (
            "Amara Okafor (SYN-M-000019, +1-202-555-0180)"
        )

    def test_an_ssn_is_never_restored(self):
        values = mask(NOTE_TEXT, ROSTER).values
        assert restore("SSN [SSN_1]", values) == "SSN [SSN_1]"

    @pytest.mark.parametrize(
        "reply", ["[PERSON_7]", "PERSON_1", "[person_1]", "[PERSON 1]", "[PERSON_01]", "[PHONE_2]"]
    )
    def test_unknown_or_mangled_placeholders_are_left_as_they_are(self, reply):
        assert restore(reply, mask(NOTE_TEXT, ROSTER).values) == reply

    def test_a_bracket_before_a_placeholder_does_not_stop_the_restore(self):
        values = mask(NOTE_TEXT, ROSTER).values
        assert restore("[[PERSON_1]", values) == "[Amara Okafor"

    def test_restore_is_one_pass(self):
        values = {"[PERSON_1]": "[PHONE_1]", "[PHONE_1]": "+1-202-555-0180"}
        assert restore("[PERSON_1]", values) == "[PHONE_1]"


class TestResidue:
    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            ("file Amara.Okafor pending", "PERSON"),
            ("file amara_okafor pending", "PERSON"),
            ("Is Ama\u200bra Okafor covered?", "PERSON"),
            ("Is \uff21mara Okafor covered?", "PERSON"),
            ("member syn-m-000019", "MEMBER_ID"),
            ("member SYN M 000019", "MEMBER_ID"),
            ("write to someone@example.test", "EMAIL"),
            ("SSN 970-85 5822", "NUMBER"),
            ("call 202 555 0180 1", "NUMBER"),
            ("account 1234567890123", "NUMBER"),
        ],
    )
    def test_identifier_shaped_text_is_found(self, text, kind):
        assert kind in residue(text, ROSTER)

    def test_masked_text_and_placeholders_are_clean(self):
        assert residue(mask(NOTE_TEXT, ROSTER).text, ROSTER) == []
        assert residue("[PHONE_123456789] [PERSON_1] [SSN_2]", ROSTER) == []

    @pytest.mark.parametrize(
        "text",
        [
            "Requested on 2026-07-01, reviewed 2026-07-15.",
            "The estimate is $38,000 against a limit of 30000.",
            "See SYN-R-000123 and SYN-D-0042.",
            "12 sessions, 42 days, 6 weeks, PX-1001, DX-101",
        ],
    )
    def test_ordinary_numbers_and_ids_are_not_residue(self, text):
        assert residue(text, ROSTER) == []

    def test_no_generated_document_or_note_trips_it_after_masking(self, dataset, roster):
        texts = [r["note"] for r in dataset["requests"]]
        texts += [f"{d['title']}\n{d['body']}" for d in dataset["documents"]]
        assert [t for t in texts if residue(mask(t, roster).text, roster)] == []


class TestProxy:
    def test_the_model_sees_the_note_and_masked_text_only(self):
        model = Spy()
        PiiProxy(model, ROSTER)(f"Sources: {NOTE_TEXT}\nQuestion: is Amara Okafor covered?")
        [seen] = model.prompts
        assert seen.startswith(NOTE)
        assert not any(v in seen for v in VALUES)
        assert seen.endswith("Question: is [PERSON_1] covered?")

    def test_the_answer_is_restored(self):
        model = Spy(lambda p: "[PERSON_1] can be reached on [PHONE_1]. SSN [SSN_1].")
        answer = PiiProxy(model, ROSTER)(NOTE_TEXT)
        assert answer == "Amara Okafor can be reached on +1-202-555-0180. SSN [SSN_1]."

    def test_residue_blocks_the_call_and_the_model_is_never_called(self):
        model = Spy()
        with pytest.raises(PiiBlocked) as err:
            PiiProxy(model, ROSTER)("Is Ama\u200bra Okafor covered? SSN 970-85 5822")
        assert model.prompts == []
        assert err.value.kinds == ["NUMBER"]  # the hidden name is normalised and masked
        assert "Okafor" not in str(err.value) and "5822" not in str(err.value)

    def test_logs_carry_counts_and_never_values(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="fde_lab"):
            PiiProxy(Spy(), ROSTER)(NOTE_TEXT)
            with pytest.raises(PiiBlocked):
                PiiProxy(Spy(), ROSTER)("Ama\u200bra Okafor 970-85 5822")
        assert "'PERSON': 1" in caplog.text and "blocked" in caplog.text
        assert not any(v in caplog.text for v in (*VALUES, "Okafor", "5822"))

    def test_one_call_cannot_restore_another_calls_values(self):
        model = Spy(lambda p: "[PERSON_1] [PERSON_2] [PHONE_1]")
        proxy = PiiProxy(model, ROSTER)
        assert proxy("Patient Amara Okafor") == "Amara Okafor [PERSON_2] [PHONE_1]"
        assert proxy("Patient Idris Nakamura") == "Idris Nakamura [PERSON_2] [PHONE_1]"

    def test_concurrent_calls_keep_their_own_values(self, dataset):
        names = [m["name"] for m in dataset["members"][:40]]
        roster = Roster(names)
        proxy = PiiProxy(lambda p: "[PERSON_1]", roster)
        wrong = []

        def worker(name):
            for _ in range(50):
                answer = proxy(f"Patient {name} asked.")
                if answer != name:
                    wrong.append((name, answer))

        threads = [threading.Thread(target=worker, args=(n,)) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert wrong == []


class TestWithTheAssistant:
    def test_the_extractive_answer_names_the_patient_and_the_model_never_saw_them(self):
        user = Identity("s-1", "r@acme.test", "reviewer", "north", ())
        passage = Passage(
            "N#1", "N", "clinical_note", "Clinical note", f"{NOTE_TEXT} Second sentence.",
            "north", ("reviewer", "medical_director"),
        )  # fmt: skip

        class Fixed:
            def search(self, user, question, k=5):
                return [passage]

        model = Spy(extractive_model)
        answer = Assistant(Fixed(), PiiProxy(model, ROSTER)).ask(user, "Who is the patient?")
        assert answer.text.startswith("Patient Amara Okafor, member id SYN-M-000019")
        assert answer.text.endswith("[S1]")
        assert not any(v in model.prompts[0] for v in VALUES)
        assert PLACEHOLDER.search(model.prompts[0])
