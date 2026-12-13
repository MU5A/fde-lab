"""The deployed release, with real Keycloak tokens and a real Postgres. Runs only in CI.

The tests run in file order and build on each other: the release the job deployed, then a
re-run, a new release, a bad release, and last a measurement of the old reset path, which drops
the schema and so has to come after everything else.
"""

from __future__ import annotations

import dataclasses
import stat

import psycopg
import pytest

from fde_lab.datagen.acl import can_read_request
from fde_lab.db.migrate import APP_PASSWORD, rebuild
from fde_lab.db.session import principal_tx
from fde_lab.deploy.checks import http, smoke, smoke_plan, token_for
from fde_lab.deploy.deploy import DeployError, status, up
from fde_lab.deploy.pg import DatabaseRefused, current_mark, install, mark
from fde_lab.deploy.serve import app_database_url
from fde_lab.deploy.state import State

INSERT = (
    "INSERT INTO fde.review_decisions (request_id, region, decided_by, decision) "
    "VALUES (%s, %s, %s, %s)"
)


def decisions(admin_dsn: str) -> int:
    with psycopg.connect(admin_dsn) as conn:
        return conn.execute("SELECT count(*) FROM fde.review_decisions").fetchone()[0]


def test_the_one_command_deployed_the_first_release(config, admin_dsn):
    assert status(config) == {"current": "ci-1", "api": "ci-1", "worker": "ci-1", "candidate": None}
    code, body = http("GET", f"http://{config.host}:{config.port}/healthz")
    assert (code, body) == (200, {"status": "ok", "release": "ci-1"})
    with psycopg.connect(admin_dsn) as conn:
        assert current_mark(conn) == (True, mark(config.seed))
    assert "search_served" in smoke(config, config.port)


def test_every_user_gets_their_role_and_only_their_requests(config, dataset):
    """All 15 synthetic users, with tokens from real Keycloak, against the deployed API."""
    members = {m["member_id"]: m for m in dataset["members"]}
    sample = dataset["requests"][:: len(dataset["requests"]) // 20][:20]
    base = f"http://{config.host}:{config.port}"
    for user in dataset["users"]:
        token = token_for(config, user)
        code, body = http("GET", f"{base}/whoami", token=token)
        assert (code, body["role"], body["region"]) == (200, user["role"], user["region"])
        for request in sample:
            code, _ = http("GET", f"{base}/requests/{request['request_id']}", token=token)
            allowed = can_read_request(user, members[request["member_id"]])
            assert code == (200 if allowed else 404), (user["user_id"], request["request_id"])


def test_the_database_password_is_generated_not_the_one_in_the_source(config):
    state = State(config.state_dir)
    assert stat.S_IMODE(state.secrets_file.stat().st_mode) == 0o600
    secret = state.secrets()["db_app_password"]
    assert secret != APP_PASSWORD
    with psycopg.connect(app_database_url(config, secret)) as conn:
        assert conn.execute("SELECT current_user").fetchone()[0] == "fde_app"
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(app_database_url(config, APP_PASSWORD)).close()


def test_running_it_again_changes_nothing_and_keeps_decisions(config, admin_dsn):
    plan = smoke_plan(config.seed)
    reviewer = plan.reviewer
    secret = State(config.state_dir).secrets()["db_app_password"]
    with psycopg.connect(app_database_url(config, secret), autocommit=True) as conn:
        with principal_tx(conn, "reviewer", reviewer["region"], "ci-reviewer"):
            conn.execute(INSERT, (plan.own_request, reviewer["region"], "ci-reviewer", "approve"))
    assert decisions(admin_dsn) == 1
    before = State(config.state_dir).running("api")
    outcome = up(config)
    assert (outcome.result, outcome.database) == ("unchanged", "kept")
    assert State(config.state_dir).running("api") == before
    assert decisions(admin_dsn) == 1


def test_a_new_release_swaps_and_keeps_the_data(config, admin_dsn):
    outcome = up(config.with_release("ci-2"))
    assert (outcome.result, outcome.previous, outcome.database) == ("deployed", "ci-1", "kept")
    assert status(config) == {"current": "ci-2", "api": "ci-2", "worker": "ci-2", "candidate": None}
    assert decisions(admin_dsn) == 1
    assert smoke(config.with_release("ci-2"), config.port)


def test_a_release_real_keycloak_would_refuse_never_serves(config):
    bad = dataclasses.replace(config, release="ci-bad", audience="not-this-api")
    with pytest.raises(DeployError) as caught:
        up(bad)
    assert (caught.value.code, caught.value.serving) == ("candidate_smoke_failed", "ci-2")
    assert status(config)["api"] == "ci-2"


def test_install_refuses_a_schema_it_did_not_make(config, admin_dsn):
    """Last, because it drops the schema. Measures what the old reset path does to decisions,
    then shows the deploy refusing the schema that reset leaves behind."""
    assert decisions(admin_dsn) == 1
    rebuild(admin_dsn, seed=config.seed)
    assert decisions(admin_dsn) == 0  # the reset path deletes every decision
    secret = State(config.state_dir).secrets()["db_app_password"]
    with pytest.raises(DatabaseRefused) as caught:
        install(admin_dsn, config.seed, secret)
    assert caught.value.code == "schema_unrecognised"
    with pytest.raises(DeployError) as refused:
        up(config.with_release("ci-3"))
    assert (refused.value.code, refused.value.serving) == ("schema_unrecognised", "ci-2")
    assert status(config)["current"] == "ci-2"
