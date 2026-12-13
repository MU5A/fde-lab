"""Every outcome docs/deploy.md reports from `python -m fde_lab.deploy.evaluate`.

Timings vary by machine, so only their shape is checked here; the doc gives the measured values
and says which machine they came from.
"""

from __future__ import annotations

import pytest

from fde_lab.deploy.evaluate import SCENARIOS, compare, timings

SIGNED_IN_CHECKS = 7  # every smoke check except the one that sends no token

EXPECTED = {
    # scenario: {deployer: (reported, serving, user failures, stranger alive)}
    "good_release": {
        "naive": ("deployed", "r2", 0, None),
        "ours": ("deployed", "r2", 0, None),
    },
    "wrong_audience": {
        "naive": ("deployed", "r2", SIGNED_IN_CHECKS, None),
        "ours": ("candidate_smoke_failed", "r1", 0, None),
    },
    "unreachable_keys": {
        "naive": ("deployed", "r2", SIGNED_IN_CHECKS, None),
        "ours": ("preflight_keys_unreachable", "r1", 0, None),
    },
    "old_process_not_recorded": {
        "naive": ("deployed", "r1", 0, None),
        "ours": ("preflight_port_in_use", "r1", 0, None),
    },
    "pid_file_names_a_stranger": {
        "naive": ("deployed", "r2", 0, False),
        "ours": ("deployed", "r2", 0, True),
    },
    "same_release_again": {
        "naive": ("deployed (restarted)", "r1", 0, None),
        "ours": ("unchanged (not restarted)", "r1", 0, None),
    },
}


@pytest.fixture(scope="module")
def results(idp, tmp_path_factory):
    return compare(idp, tmp_path_factory.mktemp("evaluate"))


def test_every_scenario_is_measured_for_both(results):
    assert [(r.scenario, r.deployer) for r in results] == [
        (s, d) for s in SCENARIOS for d in ("naive", "ours")
    ]
    assert set(EXPECTED) == set(SCENARIOS)


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("deployer", ["naive", "ours"])
def test_outcomes_are_as_reported(results, scenario, deployer):
    [result] = [r for r in results if (r.scenario, r.deployer) == (scenario, deployer)]
    got = (result.reported, result.serving, len(result.user_failures), result.stranger_alive)
    assert got == EXPECTED[scenario][deployer]


def test_the_naive_deploy_reported_success_every_time(results):
    naive = [r.reported.split(" ")[0] for r in results if r.deployer == "naive"]
    assert naive == ["deployed"] * len(SCENARIOS)


def test_ours_never_left_users_failing(results):
    assert [r for r in results if r.deployer == "ours" and r.user_failures] == []


def test_the_failures_users_get_from_the_naive_deploy_are_auth_failures(results):
    statuses = {
        r.scenario: {f.rsplit("(got ", 1)[1].rstrip(")") for f in r.user_failures}
        for r in results
        if r.deployer == "naive" and r.user_failures
    }
    assert statuses == {"wrong_audience": {"401"}, "unreachable_keys": {"503"}}


def test_timings_have_the_reported_shape(idp, tmp_path):
    t = timings(idp, tmp_path, swaps=2)
    assert t["swaps"] == 2
    assert 0 < t["downtime_median_s"] <= t["downtime_max_s"] < t["swap_total_max_s"]
    assert t["unchanged_rerun_s"] < t["first_deploy_s"]
