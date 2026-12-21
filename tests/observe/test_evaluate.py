"""Every measured outcome in docs/observability.md, recomputed from the Day 12 recording.

The requests are synthetic, the model's answers are the recorded ones, and the arrival times, call
durations, reviewers and faults are simulated (see `fde_lab.observe.evaluate`).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fde_lab.observe import evaluate
from fde_lab.observe.health import CRITICAL, OK, WARN

RECORDING = Path(__file__).parents[1] / "inference" / "data" / "qwen2.5-0.5b-q4km-test.jsonl"


@pytest.fixture(scope="module")
def outcomes(dataset):
    return evaluate.replay(dataset, RECORDING)


@pytest.fixture(scope="module")
def healthy(dataset, outcomes, tmp_path_factory):
    where = tmp_path_factory.mktemp("healthy")
    return evaluate.simulate(dataset, outcomes, evaluate.HEALTHY, where)


# scenario -> (naive dashboard, the sick region's status, the signals that say why)
EXPECTED = {
    "a third of calls unreachable": (WARN, CRITICAL, {"model_failures": CRITICAL}),
    "one call in ten times out": (
        OK,
        CRITICAL,
        {"model_failures": WARN, "latency_p95": CRITICAL},
    ),
    "answers get worse": (WARN, CRITICAL, {"answers_rejected": CRITICAL}),
    "no requests arrive": (OK, CRITICAL, {"traffic": CRITICAL}),
    "telemetry is lost": (OK, CRITICAL, {"unmeasured_cases": CRITICAL}),
    "reviewers overrule four in five": (OK, CRITICAL, {"overrides": CRITICAL}),
    "reviewers stop for the last 5 days": (OK, WARN, {"overdue_with_directors": WARN}),
    "the worker stops for the last day": (OK, CRITICAL, {"undelivered": CRITICAL}),
    "one large approval with no person": (OK, CRITICAL, {"audit_problems": CRITICAL}),
}


def test_every_fault_has_an_expected_outcome():
    assert [f.name for f in evaluate.FAULTS] == list(EXPECTED)


@pytest.mark.parametrize("fault", evaluate.FAULTS, ids=lambda f: f.name.replace(" ", "-"))
def test_each_planted_fault(dataset, outcomes, tmp_path, fault):
    d = evaluate.simulate(dataset, outcomes, fault, tmp_path)
    report = d.health()
    tenants = {t["tenant"]: t for t in report["tenants"]}
    naive, status, why = EXPECTED[fault.name]
    assert evaluate.naive_dashboard(d) == naive
    assert tenants["coast"]["status"] == status
    assert evaluate.findings(tenants["coast"]) == why
    if fault.worker_stops_after is None:
        assert {tenants["north"]["status"], tenants["central"]["status"]} == {OK}
        assert evaluate.findings(report["platform"]) == {}
    else:  # the worker is shared, so every region feels it
        assert {t["status"] for t in report["tenants"]} == {CRITICAL}
        assert evaluate.findings(report["platform"]) == {"worker": CRITICAL}


def test_a_healthy_deployment_raises_nothing(healthy):
    report = healthy.health()
    assert [t["status"] for t in report["tenants"]] == [OK, OK, OK]
    assert evaluate.findings(report["platform"]) == {}
    assert evaluate.naive_dashboard(healthy) == OK


def test_two_of_three_regions_have_too_few_decisions_to_judge(healthy):
    assert evaluate.judged_decisions(healthy) == {"north": 9, "coast": 15, "central": 8}
    unjudged = {t["tenant"]: t["not_judged"] for t in healthy.health()["tenants"]}
    assert unjudged == {"north": ["overrides"], "coast": [], "central": ["overrides"]}


def test_how_often_each_override_alarm_fires():
    fires = {
        (r["rule"], r["true_rate"], r["decisions"]): r["fires"] for r in evaluate.alarm_rates()
    }
    naive, ours = "rate above a third, any sample", "this module: critical"
    assert [fires[naive, 0.2, n] for n in (5, 10, 26, 100)] == [0.2627, 0.1209, 0.0592, 0.0007]
    assert [fires[ours, 0.2, n] for n in (5, 10, 26, 100)] == [0, 0.0009, 0.0001, 0.0]
    assert [fires[ours, 0.6, n] for n in (5, 10, 26, 100)] == [0, 0.3823, 0.8007, 0.9998]


def test_what_the_model_is_credited_with(healthy):
    report = evaluate.value_report(healthy)
    assert report["totals"] == {
        "requests": 1200,
        "approved_because_the_model_read_the_note": 276,
        "finished_by_rule_without_the_model": 274,
        "for_a_person": 650,
        "model_calls": 763,
        "model_seconds": 355.558,
    }
    assert report["naive_credits_every_request"] == 1200
    assert report["per_tenant"]["time_saved"]["hours"] == {
        "north": ["15.5", "46.5"],
        "coast": ["15.0", "45.0"],
        "central": ["15.5", "46.5"],
    }


def test_the_cost_is_the_host_and_the_host_is_idle(healthy):
    report = evaluate.value_report(healthy)
    cost = report["per_tenant"]["cost"]
    assert (cost["total"], cost["busy_time_only"], cost["per_request"]) == (
        "672.00",
        "0.0988",
        "0.5600",
    )
    assert cost["by_tenant"] == {"north": "229.04", "coast": "234.08", "central": "208.88"}
    assert report["extrapolated_busy_minutes_a_month"] == 32.1


def test_the_recording_has_no_token_counts_and_the_report_says_so(healthy):
    report = evaluate.value_report(healthy)["per_tenant"]
    for tenant in report["tenants"].values():
        want = {"counted": None, "calls_not_measured": tenant["model_calls"]}
        assert tenant["prompt_tokens"] == tenant["output_tokens"] == want
