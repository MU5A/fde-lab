"""Each signal at its limit, what is refused a judgement, and who may read the report."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from fde_lab.observe.health import (
    CRITICAL,
    OK,
    UNKNOWN,
    WARN,
    NotPermitted,
    overall,
    override_signal,
    percentile,
    visible,
    wilson_low,
    worst,
)

from .conftest import NOW

DAY = timedelta(days=1)


class TestTheArithmetic:
    def test_nearest_rank(self):
        values = [float(v) for v in range(1, 21)]
        assert percentile(values, 0.95) == 19.0
        assert percentile(values, 0.96) == 20.0
        assert percentile(values, 0.5) == 10.0
        assert percentile([7.0], 0.95) == 7.0

    def test_wilson_against_a_hand_worked_value(self):
        # p = 0.5, n = 10, z = 1.96: centre 0.69208, spread 0.36487, divided by 1.38416.
        assert wilson_low(5, 10) == pytest.approx(0.23659, abs=1e-4)
        assert wilson_low(0, 10) == pytest.approx(0.0, abs=1e-9)
        assert wilson_low(0, 0) == 0.0

    def test_not_enough_data_never_hides_a_problem_or_becomes_ok(self):
        assert worst([OK, UNKNOWN]) == OK
        assert worst([UNKNOWN, WARN, OK]) == WARN
        assert worst([UNKNOWN, CRITICAL, WARN]) == CRITICAL
        assert worst([UNKNOWN, UNKNOWN]) == UNKNOWN
        assert overall([OK, UNKNOWN, OK]) == UNKNOWN
        assert overall([UNKNOWN, WARN]) == WARN


class TestOverrides:
    def test_the_limits(self):
        assert override_signal(9, 9).status == UNKNOWN
        assert override_signal(3, 10).status == OK
        assert override_signal(4, 10).status == WARN
        assert override_signal(6, 10).status == WARN  # lower bound 0.313
        assert override_signal(7, 10).status == CRITICAL  # lower bound 0.397
        assert override_signal(4, 12).status == OK  # exactly a third is not more than a third

    def test_only_a_decision_against_a_recommended_outcome_counts(self, world):
        for i, (route, decision) in enumerate(
            [
                ("APPROVE_RECOMMENDED", "approve"),
                ("APPROVE_RECOMMENDED", "reject"),
                ("NEEDS_INFO", "request_info"),
                ("NEEDS_INFO", "approve"),
                ("CLINICAL_REVIEW", "reject"),
                ("CLINICAL_REVIEW", "approve"),
            ]
        ):
            world.submit(f"north-{i}", route, cost=20_000)
            world.decide(f"north-{i}", decision)
        signal = world.signal("overrides")
        assert (signal["n"], signal["status"]) == (4, UNKNOWN)
        for i in range(10, 18):
            world.submit(f"north-{i}", cost=20_000)
            world.decide(f"north-{i}", "approve")
        assert world.signal("overrides")["value"] == pytest.approx(2 / 12, abs=1e-4)

    def test_the_route_is_the_one_the_person_was_shown(self, world):
        """Info asked for as recommended, then reopened with a new route: still an agreement."""
        for i in range(10):
            world.submit(f"north-{i}", "NEEDS_INFO", ago=timedelta(hours=3))
            world.decide(f"north-{i}", "request_info", ago=timedelta(hours=2))
            world.submit(f"north-{i}", "APPROVE_RECOMMENDED", ago=timedelta(hours=1), cost=20_000)
        signal = world.signal("overrides")
        assert (signal["n"], signal["value"]) == (10, 0.0)

    def test_a_recommendation_replaced_before_the_decision_is_not_the_one_judged(self, world):
        for i in range(10):
            world.submit(f"north-{i}", "NEEDS_INFO", ago=timedelta(hours=3), cost=20_000)
            world.submit(f"north-{i}", "APPROVE_RECOMMENDED", ago=timedelta(hours=2))
            world.decide(f"north-{i}", "approve")
        signal = world.signal("overrides")
        assert (signal["n"], signal["value"]) == (10, 0.0)

    def test_decisions_before_the_window_do_not_count(self, world):
        for i in range(10):
            world.submit(f"north-{i}", ago=20 * DAY, cost=20_000)
            world.decide(f"north-{i}", "reject", ago=15 * DAY)
        assert world.signal("overrides")["n"] == 0


class TestTraffic:
    def test_a_tenant_that_went_silent_is_critical(self, world):
        for i in range(20):
            world.handled(f"north-{i}", ago=15 * DAY)
        assert world.signal("traffic")["status"] == CRITICAL
        assert world.tenant()["status"] == CRITICAL

    def test_a_tenant_that_never_had_traffic_is_not_called_healthy(self, world):
        tenant = world.tenant()
        assert tenant["status"] == UNKNOWN
        assert "traffic" in tenant["not_judged"]
        assert world.report()["status"] == UNKNOWN

    def test_less_than_half_is_a_warning_and_half_is_not(self, world):
        for i in range(20):
            world.submit(f"north-old-{i}", ago=15 * DAY)
        for i in range(9):
            world.submit(f"north-{i}")
        assert world.signal("traffic")["status"] == WARN
        world.submit("north-9")
        assert world.signal("traffic")["status"] == OK


class TestTheModel:
    def test_failures_at_the_limits(self, world):
        for i in range(19):
            world.call(f"north-{i}")
        assert world.signal("model_failures")["status"] == UNKNOWN
        world.call("north-19", "unreachable")
        assert world.signal("model_failures")["status"] == OK  # 1 in 20 is the limit, not above it
        world.call("north-20", "http_503")
        assert world.signal("model_failures")["status"] == WARN
        for i in range(21, 25):
            world.call(f"north-{i}", "pii_blocked")
        signal = world.signal("model_failures")
        assert (signal["status"], signal["n"]) == (CRITICAL, 25)

    def test_an_outage_does_not_hide_refused_answers(self, world):
        for i in range(20):
            world.call(f"north-ok-{i}", "" if i < 7 else "amount_not_in_note")
        for i in range(60):
            world.call(f"north-down-{i}", "unreachable")
        signal = world.signal("answers_rejected")
        assert (signal["value"], signal["n"], signal["status"]) == (0.65, 20, CRITICAL)

    def test_timeouts_count_towards_latency(self, world):
        for i in range(18):
            world.call(f"north-{i}")
        for i in range(2):
            world.call(f"north-t{i}", "timeout", seconds=30.0)
        signal = world.signal("latency_p95")
        assert (signal["value"], signal["status"]) == (30.0, CRITICAL)

    def test_requests_the_model_was_not_asked_about_do_not_make_it_look_fast(self, world):
        for i in range(20):
            world.call(f"north-{i}", seconds=3.0)
        for i in range(400):
            world.call(f"north-n{i}", seconds=0.0, model_called=False)
        signal = world.signal("latency_p95")
        assert (signal["value"], signal["n"], signal["status"]) == (3.0, 20, WARN)
        assert world.signal("model_failures")["n"] == 20


class TestTelemetryAgainstTheWorkflow:
    def test_cases_with_no_telemetry_are_found(self, world):
        for i in range(20):
            world.handled(f"north-{i}")
        assert world.signal("unmeasured_cases")["status"] == OK
        world.submit("north-20")
        assert world.signal("unmeasured_cases")["status"] == WARN
        world.submit("north-21")
        assert world.signal("unmeasured_cases")["status"] == CRITICAL

    def test_dropped_rows_are_a_warning(self, world):
        with world.telemetry.reading() as conn:
            conn.execute("INSERT INTO dropped VALUES (?, 4)", ("2026-10-28T00:00:00.000000+00:00",))
            conn.execute("COMMIT")
        signal = world.shared("telemetry_dropped")
        assert (signal["status"], signal["value"]) == (WARN, 4)


class TestBacklogs:
    def test_a_case_nobody_escalated_is_found_however_old(self, world):
        world.submit("north-1", cost=20_000, ago=40 * DAY)
        assert world.signal("not_escalated")["status"] == CRITICAL
        world.service.escalate_due()
        assert world.signal("not_escalated")["status"] == OK
        assert world.signal("overdue_with_directors")["status"] == WARN

    def test_the_escalation_gets_a_few_minutes(self, world):
        world.submit("north-1", cost=20_000, ago=timedelta(hours=48, minutes=4))
        assert world.signal("not_escalated")["status"] == OK
        world.submit("north-2", cost=20_000, ago=timedelta(hours=48, minutes=6))
        assert world.signal("not_escalated")["value"] == 1

    def test_a_decision_never_sent_is_found_in_its_own_region(self, world):
        world.submit("coast-1", ago=timedelta(minutes=9))
        assert world.signal("undelivered", "coast")["status"] == OK
        world.submit("coast-2", ago=40 * DAY)
        assert world.signal("undelivered", "coast")["value"] == 1
        assert world.signal("undelivered", "north")["status"] == OK


class TestTheAudit:
    def test_an_approval_without_a_person_is_critical_in_its_region_only(self, world):
        world.handled("coast-1", cost=20_000)
        with world.store.transaction() as conn:
            conn.execute("UPDATE cases SET state = 'APPROVED'")
        assert world.signal("audit_problems", "coast")["status"] == CRITICAL
        assert world.signal("audit_problems", "north")["status"] == OK

    def test_a_ledger_entry_for_a_request_nobody_knows_is_not_lost(self, world):
        forged = {
            "effect_id": "SYN-R-GHOST/v1",
            "request_id": "SYN-R-GHOST",
            "status": "APPROVED",
            "decided_by": "nobody",
        }
        signal = world.shared("audit_unattributed", ledger=[forged])
        assert (signal["status"], signal["value"]) == (CRITICAL, 1)


class TestThePlatform:
    def test_the_worker(self, world):
        beat = {"at": NOW.timestamp() - 29}
        assert world.shared("worker", heartbeat=beat, worker_interval=2.0)["status"] == OK
        beat = {"at": NOW.timestamp() - 31}
        assert world.shared("worker", heartbeat=beat, worker_interval=2.0)["status"] == CRITICAL
        assert world.shared("worker", heartbeat=beat, worker_interval=60.0)["status"] == OK
        assert world.shared("worker", worker_interval=2.0)["status"] == CRITICAL

    def test_server_errors(self, world):
        for i in range(100):
            status = 503 if i < 6 else 404
            world.telemetry.record_http(NOW, "north", "GET", "/requests/{id}", status, 0.1)
        signal = world.shared("http_errors")
        assert (signal["status"], signal["value"]) == (CRITICAL, 0.06)


class TestWhoSeesWhat:
    @pytest.fixture
    def report(self, world):
        for i in range(20):
            world.handled(f"north-{i}")
            world.submit(f"coast-{i}")  # no telemetry: critical
        return world.report()

    @pytest.mark.parametrize("role", ["admin", "medical_director"])
    def test_every_region_for_those_who_answer_for_every_region(self, report, role):
        assert visible(report, role, "*") == report
        assert report["status"] == CRITICAL

    def test_a_reviewer_sees_their_region_and_no_hint_of_another(self, report):
        mine = visible(report, "reviewer", "north")
        assert [t["tenant"] for t in mine["tenants"]] == ["north"]
        assert mine["status"] == OK
        assert "coast" not in json.dumps(mine) and "platform" not in mine

    @pytest.mark.parametrize(
        ("role", "region"),
        [
            ("claims_analyst", "north"),
            ("reviewer", "*"),
            ("reviewer", "west"),
            ("admin", "north"),
            ("medical_director", "coast"),
        ],
    )
    def test_everyone_else_is_refused(self, report, role, region):
        with pytest.raises(NotPermitted):
            visible(report, role, region)

    def test_no_request_id_is_in_the_report(self, report):
        assert "north-1" not in json.dumps(report)


def test_one_broken_region_does_not_colour_another(world):
    for i in range(20):
        world.handled(f"north-{i}")
        world.submit(f"coast-{i}")
        world.call(f"coast-{i}", "unreachable")
    assert world.tenant("north")["status"] == OK
    assert world.tenant("coast")["status"] == CRITICAL
