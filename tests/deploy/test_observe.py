"""Observability in a real deployment: what the processes write, and what an operator reads."""

from __future__ import annotations

import json
import os
import signal
import time
from datetime import UTC, datetime, timedelta

from fde_lab.deploy.checks import http, smoke_plan, token_for
from fde_lab.deploy.deploy import up
from fde_lab.deploy.process import child_environment
from fde_lab.deploy.state import State
from fde_lab.observe.__main__ import read_health
from fde_lab.observe.telemetry import Telemetry


def ops_health(config, user):
    url = f"http://{config.host}:{config.port}/ops/health"
    return http("GET", url, token=token_for(config, user))


def test_the_deployed_release_reports_its_health_and_a_dead_worker(config):
    up(config)
    plan = smoke_plan(config.seed)
    code, body = ops_health(config, plan.admin)
    platform = {s["name"]: s["status"] for s in body["platform"]["signals"]}
    assert code == 200 and platform["worker"] == "ok"
    # Nothing has been submitted, and that is not called healthy.
    assert body["status"] == "not_enough_data"

    code, body = ops_health(config, plan.reviewer)
    assert [t["tenant"] for t in body["tenants"]] == [plan.reviewer["region"]]
    assert ops_health(config, plan.analyst)[0] == 403

    # The smoke test's own requests were measured, by route and with no request id.
    state = State(config.state_dir)
    with Telemetry(state.telemetry_db).reading() as conn:
        routes = {r["route"] for r in conn.execute("SELECT route FROM http_requests")}
    assert {"/whoami", "/requests/{request_id}", "/healthz"} <= routes
    for path in state.data.glob("telemetry.sqlite*"):
        assert plan.own_request.encode() not in path.read_bytes()

    os.kill(state.running("worker")["pid"], signal.SIGKILL)
    beat = json.loads(state.heartbeat().read_text())["at"]
    later = datetime.fromtimestamp(beat + 31, UTC)
    report = read_health(state, config.worker_interval_seconds, later)
    assert report["status"] == "critical"
    assert {s["name"]: s["status"] for s in report["platform"]["signals"]}["worker"] == "critical"


def test_the_worker_deletes_telemetry_older_than_ninety_days(config):
    state = State(config.state_dir)
    state.prepare()
    now = datetime.now(UTC)
    telemetry = Telemetry(state.telemetry_db)
    for days in (89, 91):
        telemetry.record_http(now - timedelta(days=days), "north", "GET", f"/{days}", 200, 0.1)
    up(config)  # waits for the worker's first round
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with telemetry.reading() as conn:
            old = {r["route"] for r in conn.execute("SELECT route FROM http_requests")}
        if "/91" not in old:
            break
        time.sleep(0.05)
    assert "/89" in old and "/91" not in old


def test_the_operators_shell_cannot_redirect_telemetry(monkeypatch):
    monkeypatch.setenv("TELEMETRY_DB", "/elsewhere")
    monkeypatch.setenv("OPS_STATE_DIR", "/elsewhere")
    assert not {"TELEMETRY_DB", "OPS_STATE_DIR"} & set(child_environment())
