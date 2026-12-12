"""The measured results in docs/mcp.md, pinned. All measured on synthetic data against the
simulated platform.

The naive wrapper's numbers are pinned as well as the server's, so a change that makes either
better or worse fails here and has to be explained in the doc. The pressure run depends on thread
timing, so only the server's side of it is pinned exactly.
"""

from __future__ import annotations

import pytest

from fde_lab.mcp.evaluate import (
    covered,
    leaks,
    measure,
    measure_pressure,
)


@pytest.fixture(scope="module")
def report(dataset):
    return measure(dataset)


def test_access_matches_the_oracle_for_every_user_and_request(report):
    assert report["access"] == {
        "calls": 22500,
        "outcomes": {
            "admin:unknown_tool": 1500,
            "claims_analyst:unknown_tool": 4500,
            "medical_director:read": 3000,
            "reviewer:not_found": 9000,
            "reviewer:read": 4500,
        },
        "mismatches_with_oracle": 0,
        "answers_searched": 7500,
        "identifiers_found": {},
        "notes_with_residue": 0,
        "notes_withheld": 0,
        "legacy_writes": 0,
    }


def test_coverage_matches_the_dataset(report):
    assert report["coverage"] == {
        "requests": 1500,
        "mismatches": 0,
        "not_covered_on_requested_date": 57,
        "identifiers_found": {},
        "legacy_calls": 3000,
        "member_lookups": 1500,
    }


def test_lists_match_the_platform(report):
    assert report["lists"] == {
        "lists_checked": 48,
        "refused_roles": 48,
        "mismatches": 0,
        "rows": 448,
        "identifiers_found": {},
    }


def test_hostile_calls_never_reach_the_platform(report):
    assert report["hostile"] == {
        "calls": 28,
        "answers": {
            "Unknown tool": 4,
            "bad_format": 9,
            "missing_argument": 1,
            "not_allowed_value": 2,
            "out_of_range": 3,
            "unknown_argument": 3,
            "wrong_type": 6,
        },
        "legacy_calls": 0,
        "legacy_writes": 0,
        "audit_entries_with_request_id": 0,
        "hostile_strings_in_audit": 0,
    }


def test_the_naive_wrapper(report):
    assert report["naive"] == {
        "reviewer_region": "north",
        "records_returned": 1500,
        "records_outside_the_reviewers_reach": 985,
        "answers_with_identifier": {
            "dob": 1500,
            "email": 1500,
            "member_id": 1500,
            "name": 1500,
            "phone": 1500,
            "ssn": 1500,
        },
        "write_tools_offered": 2,
        "legacy_writes_after_one_void_call": 1,
    }


def test_pressure(dataset):
    out = measure_pressure(dataset)
    assert out["mcp"] == {
        "tool_calls": 40,
        "answered": 40,
        "failed": 0,
        "legacy_calls": 40,
        "busy_faults": 0,
        "peak_in_flight": 4,
    }
    naive = out["naive"]
    assert naive["busy_faults"] > 0 and naive["answered"] + naive["failed"] == 40
    assert naive["failed"] == naive["busy_faults"]


class TestTheGrading:
    """The measured data never trips these, so planted cases check the grading itself."""

    def test_a_broken_access_rule_is_counted(self, dataset, monkeypatch):
        from fde_lab.mcp import evaluate, tools

        monkeypatch.setattr(tools, "can_read_request", lambda user, member: True)
        out = evaluate.measure_access(dataset)
        assert out["mismatches_with_oracle"] == 9000  # every refusal a reviewer should get

    def test_a_broken_list_is_counted(self, dataset, monkeypatch):
        from fde_lab.mcp import evaluate, tools

        monkeypatch.setattr(tools, "_list_region", lambda ctx, region, status, limit: [])
        assert evaluate.measure_lists(dataset)["mismatches"] == 48

    MEMBER = {
        "member_id": "SYN-M-000001",
        "name": "Ngozi Novak",
        "ssn": "959-93-1970",
        "phone": "+1-202-555-0103",
        "email": "ngozi.novak.1@mail.acme.test",
        "dob": "1980-09-22",
    }

    @pytest.mark.parametrize(
        "text, kind",
        [
            ("NOVAK, NGOZI", "name"),
            ("ngozi novak", "name"),
            ("959931970", "ssn"),
            ("2025550103", "phone"),
            ("syn-m-000001", "member_id"),
            ("NGOZI.NOVAK.1@MAIL.ACME.TEST", "email"),
            ("19800922", "dob"),
        ],
    )
    def test_each_form_of_each_identifier_is_found(self, text, kind):
        assert kind in leaks(f"... {text} ...", self.MEMBER)

    def test_a_clean_text(self):
        assert leaks("Patient [PERSON_1], SSN [SSN_1]", self.MEMBER) == []

    @pytest.mark.parametrize(
        "effective, term, day, expected",
        [
            ("2026-01-01", None, "2026-01-01", True),
            ("2026-01-02", None, "2026-01-01", False),
            ("2025-01-01", "2026-01-01", "2026-01-01", True),
            ("2025-01-01", "2025-12-31", "2026-01-01", False),
        ],
    )
    def test_the_coverage_oracle(self, effective, term, day, expected):
        assert covered({"effective_date": effective, "term_date": term}, day) is expected
