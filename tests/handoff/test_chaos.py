"""The chaos test: eight faults in real deployments, each repaired with the runbook's commands."""

from __future__ import annotations

import pytest

from fde_lab.handoff import chaos
from fde_lab.handoff.runbook import find

# fault: (/healthz answers, status shows, health shows, what the repair said)
EXPECTED = {
    "api_killed": (False, ["api_null"], ["api"], "deployed"),
    "api_frozen": (False, [], ["api"], "deployed"),
    "worker_killed": (True, ["worker_null"], ["worker"], "worker_restarted"),
    "worker_frozen": (True, [], ["worker"], "worker_restarted"),
    "claims_blocked": (
        True,
        ["worker_null"],
        ["records_unreadable (claims-ledger)"],
        "worker_restarted",
    ),
    "idp_down": (True, [], [], "unchanged"),
    "telemetry_damaged": (True, [], ["records_unreadable (telemetry)"], ""),
    "approvals_damaged": (
        True,
        ["worker_null"],
        ["records_unreadable (approvals)"],
        "stopped",
    ),
}
REPAIRED = [name for name in EXPECTED if name != "approvals_damaged"]


@pytest.fixture(scope="module")
def results():
    return {r.fault: r for r in chaos.run_all(list(EXPECTED))}


def test_every_fault_is_expected_here():
    assert set(chaos.FAULTS) == set(EXPECTED)


@pytest.mark.parametrize("name", EXPECTED)
def test_what_notices_the_fault(results, name):
    r = results[name]
    healthz, status, health, _said = EXPECTED[name]
    assert (r.healthz_ok, r.status_shows, r.health_shows) == (healthz, status, health)


@pytest.mark.parametrize("name", REPAIRED)
def test_the_runbook_repairs_it_and_loses_no_decision(results, name):
    r = results[name]
    assert (r.repair_exit, r.repair_said) == (0, EXPECTED[name][3])
    assert (r.serves, r.smoke_failed) == ("r1", [])
    # The rows from before the damage are gone, and health goes on saying so.
    lasting = ["telemetry_dropped", "unmeasured_cases"] if name == "telemetry_damaged" else []
    assert r.still_shows == lasting
    # Every case ends up decided, whether or not the first answer reached the person.
    assert r.saved + r.unanswered_but_saved == chaos.CASES
    assert (r.lost, r.twice, r.audit) == (0, 0, [])


def test_reviewers_can_decide_while_the_worker_the_ledger_or_sign_in_is_down(results):
    for name in ("worker_killed", "worker_frozen", "claims_blocked", "idp_down"):
        assert results[name].during == [200, 200, 200], name
    assert results["telemetry_damaged"].during == [200, 200, 200]


def test_repairing_before_the_cause_is_fixed_does_no_harm(results):
    """Before Day 15 this took the API down with the worker, and reported a serving release as
    not serving."""
    assert results["claims_blocked"].too_early == {
        "exit": 1,
        "result": "worker_failed",
        "serving": "r1",
        "answers": "r1",
    }
    assert results["idp_down"].too_early == {
        "exit": 1,
        "result": "preflight_issuer_unreachable",
        "serving": "r1",
        "answers": "r1",
    }


def test_damaged_approvals_end_stopped_and_not_repaired(results):
    r = results["approvals_damaged"]
    assert r.during == [500, 500, 500]
    assert (r.repair_exit, r.serves) == (0, None)
    assert (r.saved, r.lost) == (4, 0)  # decided and delivered before the damage


def test_a_frozen_api_is_not_waited_on_once_per_check(results):
    """It took 51.7 seconds when the smoke test met the frozen API first."""
    assert results["api_frozen"].repair_seconds < 40


def test_every_fault_uses_an_entry_marked_as_drilled():
    drilled = {f.entry for f in chaos.FAULTS.values()}
    for entry in chaos.FAULTS.values():
        assert "**Drilled" in find(entry.entry).text
    from fde_lab.handoff.runbook import entries

    assert {e.id for e in entries() if "**Drilled" in e.text} == drilled
