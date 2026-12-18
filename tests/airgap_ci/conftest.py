"""Tests that run inside CI's "Air-gapped install" job, in a network namespace with loopback only.

The job builds the bundle on the runner, with the network, then runs:

    sudo unshare --net -- bash -c 'ip link set lo up && exec sudo -u runner env ... \\
        REQUIRE_AIRGAP=1 AIRGAP_BUNDLE=dist/a/fde-lab.tar.gz pytest -m airgap -q'

A namespace made by `unshare --net` has no interface but `lo`, so nothing in it can reach any
other host whatever any program does: libpq, curl and `python -S` included. That is the network
being the control, which the in-process guard cannot be. Without the namespace these tests skip,
unless REQUIRE_AIRGAP=1, in which case they fail so a broken job cannot pass as green.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

HERE = Path(__file__).parent


def pytest_collection_modifyitems(items):
    """Everything here needs the namespace, so it is excluded unless `-m airgap` is given."""
    for item in items:
        if HERE in item.path.parents:
            item.add_marker(pytest.mark.airgap)


@pytest.fixture(scope="session")
def bundle_path() -> Path:
    value = os.environ.get("AIRGAP_BUNDLE")
    if not value or not Path(value).is_file():
        message = "AIRGAP_BUNDLE does not name a built bundle"
        if os.environ.get("REQUIRE_AIRGAP") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return Path(value).resolve()
