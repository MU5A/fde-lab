"""Tests against the release CI's "One-command deploy" job has just deployed.

The job starts Keycloak and Postgres from infra/compose.yaml, then runs the one command:

    DEPLOY_ADMIN_DSN=postgresql://postgres:postgres@localhost:5432/fdelab \\
        python -m fde_lab.deploy up --config deploy/ci.toml --release ci-1

and then `REQUIRE_DEPLOY=1 pytest -m deploy`. Without a deployment these tests skip, unless
REQUIRE_DEPLOY=1, in which case they fail so a broken deploy cannot pass as green.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fde_lab.deploy.config import load
from fde_lab.deploy.deploy import status

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
FIRST_RELEASE = "ci-1"


def pytest_collection_modifyitems(items):
    """Everything here needs the deployment, so it is excluded unless `-m deploy` is given."""
    for item in items:
        if HERE in item.path.parents:
            item.add_marker(pytest.mark.deploy)


@pytest.fixture(scope="session")
def config():
    cfg = load(ROOT / "deploy" / "ci.toml", FIRST_RELEASE)
    if status(cfg)["current"] != FIRST_RELEASE:
        message = f"nothing deployed from deploy/ci.toml as {FIRST_RELEASE}"
        if os.environ.get("REQUIRE_DEPLOY") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return cfg


@pytest.fixture(scope="session")
def admin_dsn(config):
    return os.environ[config.database.admin_url_env]
