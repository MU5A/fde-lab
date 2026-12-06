"""Kill a real process at each named point and check what the restart finds.

Each drill step runs in its own Python process and kills itself with SIGKILL at the point under
test. The assertions after the kill check that a change is all there or not there at all; the
assertions after the restart check that the approval ends up in the ledger exactly once, under
the person who made it.
"""

from __future__ import annotations

import json
import signal

import pytest

from fde_lab.approval.audit import audit
from fde_lab.approval.claims import ClaimsLedger
from fde_lab.approval.drill import CRASH_POINTS, PEOPLE, REQUEST, scenario, step
from fde_lab.approval.store import ApprovalStore
from fde_lab.approval.workflow import APPROVED, AWAITING

KILLED = -signal.SIGKILL
RID = REQUEST.request_id


@pytest.fixture
def paths(tmp_path):
    return str(tmp_path / "store.db"), str(tmp_path / "ledger.db")


def tables(store_path):
    with ApprovalStore(store_path).reading() as conn:
        return {
            "cases": [dict(r) for r in conn.execute("SELECT * FROM cases")],
            "events": [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY seq")],
            "outbox": [dict(r) for r in conn.execute("SELECT * FROM outbox")],
        }


def ok(result):
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip()


def killed(result):
    assert result.returncode == KILLED, (result.returncode, result.stderr[-2000:])


@pytest.mark.parametrize("point", CRASH_POINTS)
def test_one_kill_at_any_point_still_ends_in_exactly_one_approval_by_a_person(tmp_path, point):
    result = scenario(tmp_path, point)
    assert result["killed"] == 1
    assert result["problems"] == []
    [record] = result["ledger"]
    who = "director" if point.startswith("escalate") else "reviewer"
    assert (record["status"], record["decided_by"]) == (APPROVED, PEOPLE[who].subject)


class TestAKillLeavesAllOrNothing:
    def test_a_kill_before_the_submit_commits_leaves_nothing(self, paths):
        killed(step("submit", *paths, "--crash-at", "submit.before_commit"))
        assert tables(paths[0]) == {"cases": [], "events": [], "outbox": []}
        assert ok(step("submit", *paths)) == AWAITING

    def test_a_kill_before_the_decision_commits_leaves_the_case_waiting(self, paths):
        ok(step("submit", *paths))
        before = tables(paths[0])
        killed(step("decide", *paths, "--crash-at", "decide.before_commit"))
        assert tables(paths[0]) == before
        assert ok(step("decide", *paths)) == APPROVED

    def test_a_kill_before_escalation_commits_leaves_the_assignee(self, paths):
        ok(step("submit", *paths))
        before = tables(paths[0])
        killed(step("escalate", *paths, "--crash-at", "escalate.before_commit"))
        assert tables(paths[0]) == before
        assert ok(step("escalate", *paths)) == RID

    def test_a_kill_after_sending_sends_again_and_the_ledger_keeps_one(self, paths):
        ok(step("submit", *paths))
        ok(step("decide", *paths))
        killed(step("deliver", *paths, "--crash-at", "deliver.after_send"))
        [effect] = tables(paths[0])["outbox"]
        assert effect["delivered_at"] is None
        assert len(ClaimsLedger(paths[1]).records()) == 1
        assert ok(step("deliver", *paths)) == "sent 1"
        assert len(ClaimsLedger(paths[1]).records()) == 1
        assert tables(paths[0])["outbox"][0]["delivered_at"] is not None
        assert ok(step("deliver", *paths)) == "sent 0"

    def test_a_kill_before_sending_sends_nothing(self, paths):
        ok(step("submit", *paths))
        ok(step("decide", *paths))
        killed(step("deliver", *paths, "--crash-at", "deliver.before_send"))
        assert ClaimsLedger(paths[1]).records() == []
        assert ok(step("deliver", *paths)) == "sent 1"


def test_a_case_waits_across_restarts_and_a_later_process_decides_it(paths):
    """Three processes: one opens the case and exits, one finds nothing due, one decides."""
    assert ok(step("submit", *paths)) == AWAITING
    assert ok(step("deliver", *paths)) == "sent 0"
    assert ok(step("decide", *paths)) == APPROVED
    assert ok(step("deliver", *paths)) == "sent 1"
    assert audit(ApprovalStore(paths[0]), ClaimsLedger(paths[1]).records()) == []


def test_a_decision_retried_after_it_committed_is_refused_not_repeated(paths):
    ok(step("submit", *paths))
    assert ok(step("decide", *paths)) == APPROVED
    assert ok(step("decide", *paths)) == "already_decided"
    assert len(tables(paths[0])["outbox"]) == 1


def test_without_an_idempotency_key_the_same_kill_duplicates_the_approval(tmp_path):
    """The negative control: the receiver, not the worker, is what makes delivery safe."""
    result = scenario(tmp_path, "deliver.after_send", idempotency_key=False)
    assert result["killed"] == 1
    assert [r["status"] for r in result["ledger"]] == [APPROVED, APPROVED]
    assert result["problems"] == [f"duplicate:{RID}/v2", f"duplicate:{RID}"]


def test_the_effect_payload_names_the_person_not_the_process(paths):
    ok(step("submit", *paths))
    ok(step("decide", *paths, "--as", "director"))
    [effect] = tables(paths[0])["outbox"]
    assert json.loads(effect["payload"])["decided_by"] == PEOPLE["director"].subject
