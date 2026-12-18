"""Every outcome docs/airgap.md reports from `python -m fde_lab.airgap.evaluate`.

Sizes and timings vary by machine and by the dependency versions CI installs, so only their shape
is checked here; the doc gives the measured values and says which machine they came from.
"""

from __future__ import annotations

import pytest

from fde_lab.airgap.evaluate import compare

from .conftest import make_writable


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    workdir = tmp_path_factory.mktemp("evaluate")
    yield compare(workdir)
    make_writable(workdir)


def test_the_naive_copy_carries_the_build_machine(results):
    naive = results["naive"]
    assert {"pip", "pytest", "ruff"} <= set(naive["dev_tools"])
    assert naive["naming_build_machine"] > 0
    assert naive["code_inside_copy"] is False  # an editable install points at the checkout
    assert naive["changed_file_noticed"] is False


def test_the_naive_copy_lets_a_lookup_and_a_connection_out(results):
    naive = results["naive"]
    assert naive["lookup"] in ("gaierror", "resolved")  # the resolver was asked
    assert naive["connect"] in ("TimeoutError", "OSError")  # the packet was sent


def test_the_bundle_carries_only_what_runs(results):
    bundle = results["bundle"]
    assert bundle["dev_tools"] == []
    assert bundle["naming_build_machine"] == 0
    assert bundle["code_inside_copy"] is True
    assert bundle["files"] < results["naive"]["files"]
    assert bundle["unpacked_bytes"] < results["naive"]["bytes"]


def test_the_bundle_refuses_the_lookup_and_the_connection(results):
    assert (results["bundle"]["lookup"], results["bundle"]["connect"]) == (
        "EgressDenied",
        "EgressDenied",
    )


def test_the_bundle_is_reproducible_and_a_changed_file_is_noticed_and_repaired(results):
    bundle = results["bundle"]
    assert bundle["same_bytes_twice"] is True
    assert bundle["results"] == ["installed", "unchanged", "repaired"]
    assert bundle["changed_file_noticed"] is True
    assert bundle["intact_after_repair"] is True


def test_timings_have_their_shape(results):
    timings = results["bundle"]["timings"]
    assert timings["unchanged_s"] < timings["install_s"]
    assert results["startup_s"]["bundle"] > 0 and results["startup_s"]["build_environment"] > 0
