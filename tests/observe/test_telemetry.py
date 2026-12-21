"""What a telemetry row can hold, and what happens when it cannot be written."""

from __future__ import annotations

import sqlite3
import time
from datetime import timedelta

import pytest

from fde_lab.inference.client import ModelUnavailable, OllamaClient, Reply
from fde_lab.inference.triage import Outcome, Triage
from fde_lab.observe.telemetry import Telemetry, known_code

from .conftest import NOW


def rows(telemetry, table="model_calls"):
    with telemetry.reading() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


class TestWhatARowCanHold:
    def test_the_note_the_answer_and_the_raw_reply_are_not_stored(self, tmp_path):
        telemetry = Telemetry(tmp_path / "t.db")
        secret = "Amara Okafor, SSN 900-12-3456"
        outcome = Outcome("SYN-R-1", secret, secret, raw=secret, seconds=0.4)
        assert telemetry.record_triage(outcome, secret, NOW)
        [row] = rows(telemetry)
        assert (row["code"], row["tenant"]) == ("other", "unknown")
        for path in tmp_path.iterdir():
            assert b"Okafor" not in path.read_bytes(), path

    @pytest.mark.parametrize(
        ("code", "stored"),
        [
            ("", ""),
            ("timeout", "timeout"),
            ("http_503", "http_503"),
            ("http_999", "other"),
            ("http_503 Okafor", "other"),
            ("amount_not_in_note", "amount_not_in_note"),
            ("Timeout", "other"),
        ],
    )
    def test_codes_come_from_a_closed_list(self, code, stored):
        assert known_code(code) == stored

    def test_every_code_triage_can_give_is_known(self):
        """A new check in facts.py must be named here, or its refusals would count as failures."""
        import re
        from pathlib import Path

        from fde_lab.inference import client, facts, triage

        found = set()
        for module in (client, facts, triage):
            text = Path(module.__file__).read_text()
            found |= set(re.findall(r'(?:InvalidFacts|ModelUnavailable)\("([a-z_]+)"\)', text))
            found |= set(re.findall(r'Outcome\(request_id, "", "([a-z_]+)"', text))
        assert {"timeout", "amount_not_in_note", "pii_blocked", "unknown_request"} <= found
        assert {c for c in found if known_code(c) != c} == set()

    def test_a_missing_token_count_is_not_zero(self, tmp_path):
        telemetry = Telemetry(tmp_path / "t.db")
        telemetry.record_triage(Outcome("SYN-R-1", "{}"), "north", NOW)
        telemetry.record_triage(
            Outcome("SYN-R-2", "{}", eval_count=30, prompt_count=400), "north", NOW
        )
        assert [(r["prompt_tokens"], r["output_tokens"]) for r in rows(telemetry)] == [
            (None, None),
            (400, 30),
        ]

    @pytest.mark.parametrize("code", ["pii_blocked", "unknown_request"])
    def test_a_model_that_was_never_asked_is_not_a_call(self, tmp_path, code):
        telemetry = Telemetry(tmp_path / "t.db")
        telemetry.record_triage(Outcome("SYN-R-1", "", code), "north", NOW)
        telemetry.record_triage(Outcome("SYN-R-2", "{}", model_called=False), "north", NOW)
        telemetry.record_triage(Outcome("SYN-R-3", "", "timeout"), "north", NOW)
        assert [r["called"] for r in rows(telemetry)] == [0, 0, 1]


class TestAWriteThatFails:
    def test_it_does_not_raise_and_the_loss_is_written_later(self, tmp_path):
        telemetry = Telemetry(tmp_path / "missing" / "t.db")
        for _ in range(3):
            assert telemetry.record_triage(Outcome("SYN-R-1", "{}"), "north", NOW) is False
        (tmp_path / "missing").mkdir()
        assert telemetry.record_triage(Outcome("SYN-R-2", "{}"), "north", NOW)
        assert telemetry.record_triage(Outcome("SYN-R-3", "{}"), "north", NOW)
        assert len(rows(telemetry)) == 2
        assert [r["rows"] for r in rows(telemetry, "dropped")] == [3]

    def test_a_locked_file_gives_up_quickly(self, tmp_path):
        telemetry = Telemetry(tmp_path / "t.db", timeout=0.05)
        telemetry.record_triage(Outcome("SYN-R-1", "{}"), "north", NOW)
        holder = sqlite3.connect(tmp_path / "t.db", isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        begin = time.monotonic()
        assert telemetry.record_triage(Outcome("SYN-R-2", "{}"), "north", NOW) is False
        assert telemetry.prune(NOW) is False
        assert time.monotonic() - begin < 3
        holder.execute("ROLLBACK")
        holder.close()
        assert telemetry.record_triage(Outcome("SYN-R-3", "{}"), "north", NOW)
        assert [r["rows"] for r in rows(telemetry, "dropped")] == [1]

    def test_reading_a_damaged_file_raises(self, tmp_path):
        (tmp_path / "t.db").write_bytes(b"not a database, not a database, not a database" * 40)
        telemetry = Telemetry(tmp_path / "t.db")
        assert telemetry.record_triage(Outcome("SYN-R-1", "{}"), "north", NOW) is False
        with pytest.raises(sqlite3.Error), telemetry.reading():
            pass


def test_prune_deletes_only_what_is_old(tmp_path):
    telemetry = Telemetry(tmp_path / "t.db")
    for days in (91, 89):
        at = NOW - timedelta(days=days)
        telemetry.record_triage(Outcome(f"SYN-R-{days}", "{}"), "north", at)
        telemetry.record_http(at, "north", "GET", f"/{days}", 200, 0.1)
    assert telemetry.prune(NOW - timedelta(days=90))
    assert [r["request_id"] for r in rows(telemetry)] == ["SYN-R-89"]
    assert [r["route"] for r in rows(telemetry, "http_requests")] == ["/89"]


class TestTokenCountsReachTelemetry:
    ANSWERS = (
        '{"therapy_amount": 0, "therapy_unit": "none", "red_flag": false, '
        '"documents_status": "attached"}',
        "not json",
    )

    @pytest.mark.parametrize("answer", ANSWERS)
    def test_triage_carries_both_counts(self, dataset, answer):
        from fde_lab.inference.triage import decided_by_record, record_facts_from_dataset
        from fde_lab.pii.detect import Roster

        records = record_facts_from_dataset(dataset)
        request = next(
            r for r in dataset["requests"] if not decided_by_record(records[r["request_id"]])
        )
        triage = Triage(
            lambda *_: Reply(answer, eval_count=31, prompt_count=412),
            Roster.from_dataset(dataset["members"], dataset["users"]),
            records,
        )
        outcome = triage(request["request_id"], request["note"])
        assert (outcome.prompt_count, outcome.eval_count) == (412, 31)

    def test_the_client_reads_the_count_the_server_reports(self):
        import httpx

        body = {"message": {"content": "{}"}, "eval_count": 9, "prompt_eval_count": 77}
        transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=body))
        assert OllamaClient(transport=transport).chat("s", "u", {}).prompt_count == 77
        del body["prompt_eval_count"]
        assert OllamaClient(transport=transport).chat("s", "u", {}).prompt_count == 0

    def test_a_model_that_is_down_still_costs_its_time(self, dataset):
        from fde_lab.inference.triage import decided_by_record, record_facts_from_dataset
        from fde_lab.pii.detect import Roster

        def down(*_):
            raise ModelUnavailable("timeout")

        records = record_facts_from_dataset(dataset)
        request = next(
            r for r in dataset["requests"] if not decided_by_record(records[r["request_id"]])
        )
        roster = Roster.from_dataset(dataset["members"], dataset["users"])
        outcome = Triage(down, roster, records)(request["request_id"], request["note"])
        assert outcome.model_called and outcome.error == "timeout" and outcome.seconds > 0
