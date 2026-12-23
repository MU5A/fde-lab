"""The one command, end to end, with real processes and the simulated identity provider.

Each test checks what actually serves afterwards (the release `/healthz` names, the pids, the
smoke test), not only what the deploy reported.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time

import pytest

from fde_lab.approval.claims import ClaimsLedger
from fde_lab.approval.model import AUTH_REQUIRED, Recommendation
from fde_lab.auth.__main__ import approval_service
from fde_lab.datagen.reference import APPROVAL_THRESHOLD
from fde_lab.deploy import process
from fde_lab.deploy.checks import CheckFailed, heartbeat_fresh, http, smoke
from fde_lab.deploy.deploy import DeployError, down, status, up
from fde_lab.deploy.state import State, write_atomic

from .conftest import ForeignServer


def serving(config) -> str | None:
    try:
        code, body = http("GET", f"http://{config.host}:{config.port}/healthz", timeout=2)
    except OSError:
        return None
    return body.get("release") if code == 200 and isinstance(body, dict) else None


def pids(config) -> dict:
    state = State(config.state_dir)
    return {name: (state.running(name) or {}).get("pid") for name in ("api", "worker")}


def refused(config, **kwargs) -> DeployError:
    with pytest.raises(DeployError) as caught:
        up(config, **kwargs)
    return caught.value


def approvable_requests(dataset) -> list[str]:
    """Requests a rule may approve without a person: authorization needed, below threshold."""
    return [
        r["request_id"]
        for r in dataset["requests"]
        if AUTH_REQUIRED[r["procedure_code"]] and r["cost_estimate"] < APPROVAL_THRESHOLD
    ]


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class TestFirstDeploy:
    def test_it_serves_the_release_and_passes_the_smoke_test(self, config):
        outcome = up(config)
        assert (outcome.result, outcome.release, outcome.previous) == ("deployed", "r1", None)
        assert serving(config) == "r1"
        assert status(config) == {"current": "r1", "api": "r1", "worker": "r1", "candidate": None}
        assert "approvals_queue_served" in smoke(config, config.port)
        assert outcome.timings["downtime_s"] > 0

    def test_exactly_one_api_and_one_worker_run(self, config):
        up(config)
        services = sorted(s for _pid, s in process.ours_on_this_host(State(config.state_dir)))
        assert services == ["api", "worker"]

    def test_the_record_is_written(self, config):
        up(config)
        state = State(config.state_dir)
        assert state.current() == {"release": "r1", "digest": config.digest()}
        assert state.release_spec("r1") == config.spec()
        [entry] = state.history()
        assert (entry["release"], entry["outcome"], entry["serving"]) == ("r1", "deployed", "r1")

    def test_no_secret_leaves_the_secrets_file(self, config):
        up(config)
        state = State(config.state_dir)
        secret = state.secrets()["db_app_password"]
        for path in state.root.rglob("*"):
            if path.is_file() and path != state.secrets_file:
                assert secret.encode() not in path.read_bytes(), path
        listing = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True)
        assert secret not in listing.stdout


class TestRunningItAgain:
    def test_the_same_release_changes_nothing(self, config):
        up(config)
        before = pids(config)
        outcome = up(config)
        assert outcome.result == "unchanged"
        assert pids(config) == before
        assert serving(config) == "r1"
        assert "downtime_s" not in outcome.timings

    def test_a_killed_api_is_restored(self, config):
        up(config)
        os.kill(pids(config)["api"], signal.SIGKILL)
        assert wait_for(lambda: serving(config) is None)
        outcome = up(config)
        assert outcome.result == "deployed"
        assert serving(config) == "r1"

    def test_a_killed_worker_is_restored(self, config):
        up(config)
        old = pids(config)
        os.kill(old["worker"], signal.SIGKILL)
        assert wait_for(lambda: not process.alive(old["worker"]))
        outcome = up(config)
        assert outcome.result == "worker_restarted" and "downtime_s" not in outcome.timings
        assert process.alive(pids(config)["worker"])
        assert pids(config)["worker"] != old["worker"]
        assert pids(config)["api"] == old["api"]  # its users notice nothing

    def test_a_failed_smoke_on_the_serving_release_is_redeployed(self, config, monkeypatch):
        """The unchanged path still runs the smoke test; a failure means a full deploy."""
        up(config)
        import fde_lab.deploy.deploy as deploy_module

        calls = []
        real = deploy_module.smoke

        def first_fails(cfg, port):
            calls.append(port)
            if len(calls) == 1:
                raise CheckFailed("smoke_failed", "planted")
            return real(cfg, port)

        monkeypatch.setattr(deploy_module, "smoke", first_fails)
        assert up(config).result == "deployed"
        assert calls[0] == config.port and config.candidate_port in calls


class TestANewRelease:
    def test_it_replaces_the_old_one(self, config, make_config):
        up(config)
        before = pids(config)
        outcome = up(make_config("r2"))
        assert (outcome.result, outcome.previous) == ("deployed", "r1")
        assert serving(config) == "r2"
        after = pids(config)
        assert after["api"] != before["api"] and after["worker"] != before["worker"]
        assert not process.alive(before["api"]) and not process.alive(before["worker"])
        assert outcome.timings["downtime_s"] < config.ready_timeout_seconds

    def test_the_queue_and_the_ledger_outlive_the_release(self, config, make_config, dataset):
        """Data lives outside the release, and the deployed worker delivers what was decided."""
        up(config)
        state = State(config.state_dir)
        service = approval_service(str(state.approvals_db), 42)
        first, second = approvable_requests(dataset)[:2]
        service.submit(Recommendation(first, "APPROVE_RECOMMENDED", "CRITERIA_MET"))
        ledger = ClaimsLedger(state.ledger_db)
        assert wait_for(lambda: [r["request_id"] for r in ledger.records()] == [first])
        up(make_config("r2"))
        service.submit(Recommendation(second, "APPROVE_RECOMMENDED", "CRITERIA_MET"))
        assert wait_for(lambda: [r["request_id"] for r in ledger.records()] == [first, second])

        # The heartbeat is written after the round's delivery, so it can lag the ledger.
        def beat():
            return json.loads(state.heartbeat().read_text())

        assert wait_for(lambda: beat()["delivered"] == 1)
        assert beat()["release"] == "r2"
        assert service.get(_Director(), first).state == "APPROVED"

    def test_a_release_id_cannot_be_reused_for_another_configuration(self, config, make_config):
        up(config)
        before = pids(config)
        error = refused(make_config("r1", audience="another-api"))
        assert (error.code, error.serving) == ("release_changed", "r1")
        assert pids(config) == before
        assert State(config.state_dir).release_spec("r1") == config.spec()

    def test_a_failed_release_id_may_be_retried_with_a_fixed_configuration(
        self, config, make_config
    ):
        up(config)
        assert refused(make_config("r2", audience="wrong")).code == "candidate_smoke_failed"
        assert up(make_config("r2")).result == "deployed"
        assert serving(config) == "r2"


class _Director:
    subject, role, region = "deploy-test-director", "medical_director", "*"


class TestBadReleasesNeverReachUsers:
    def test_a_wrong_audience_is_caught_on_the_candidate(self, config, make_config):
        """The trap: healthz is fine, every signed-in request is 401."""
        up(config)
        before = pids(config)
        error = refused(make_config("r2", audience="not-this-api"))
        assert (error.code, error.serving) == ("candidate_smoke_failed", "r1")
        assert "admin_signs_in_as_admin (got 401)" in error.detail
        assert "no_token_is_refused" not in error.detail
        assert pids(config) == before
        assert serving(config) == "r1"
        assert status(config)["candidate"] is None

    def test_a_candidate_that_cannot_start_is_caught(self, config, make_config):
        """The candidate port is taken after preflight: the new process exits, the old serves."""
        up(config)
        before = pids(config)
        taken = socket.socket()
        # The earlier candidate leaves connections in TIME_WAIT on this port.
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        def take_candidate_port(point):
            if point == "after_database":
                taken.bind(("127.0.0.1", config.candidate_port))
                # Listening, so the candidate's bind fails on Linux too, where two sockets with
                # SO_REUSEADDR may share a port that nobody listens on.
                taken.listen()

        try:
            error = refused(make_config("r2"), fault=take_candidate_port)
        finally:
            taken.close()
        assert (error.code, error.serving) == ("candidate_process_exited", "r1")
        assert pids(config) == before and serving(config) == "r1"

    def test_an_issuer_mismatch_stops_before_anything_starts(self, config, make_config, idp):
        up(config)
        before = pids(config)
        error = refused(make_config("r2", issuer=idp.issuer.replace("127.0.0.1", "localhost")))
        assert error.code == "preflight_issuer_mismatch"
        assert pids(config) == before
        assert State(config.state_dir).release_spec("r2") is None

    def test_an_unreachable_issuer_stops_the_first_deploy(self, make_config):
        cfg = make_config(issuer="http://127.0.0.1:9/realms/acme")
        assert refused(cfg).code == "preflight_issuer_unreachable"
        assert process.ours_on_this_host(State(cfg.state_dir)) == []

    def test_a_port_held_by_someone_else_is_refused_and_left_alone(self, config):
        foreign = ForeignServer(config.port)
        try:
            error = refused(config)
            assert error.code == "preflight_port_in_use"
            code, body = http("GET", f"http://127.0.0.1:{config.port}/healthz")
            assert (code, body) == (200, {"status": "ok"})
            assert process.ours_on_this_host(State(config.state_dir)) == []
        finally:
            foreign.close()

    def test_a_candidate_port_held_by_someone_else_is_refused(self, config):
        foreign = ForeignServer(config.candidate_port)
        try:
            assert refused(config).code == "preflight_port_in_use"
        finally:
            foreign.close()


class TestRollback:
    def test_a_failure_after_the_swap_brings_the_old_release_back(self, config, make_config):
        up(config)

        def fail_after_new_api(point):
            if point == "after_new_api":
                raise CheckFailed("planted", "after the swap")

        error = refused(make_config("r2"), fault=fail_after_new_api)
        assert (error.code, error.serving) == ("rolled_back", "r1")
        assert serving(config) == "r1"
        assert status(config) == {"current": "r1", "api": "r1", "worker": "r1", "candidate": None}
        assert smoke(config, config.port)

    def test_a_worker_that_fails_rolls_back_the_api_too(self, config, make_config):
        up(config)

        def fail_after_worker(point):
            if point == "after_new_worker":
                raise CheckFailed("planted", "worker")

        error = refused(make_config("r2"), fault=fail_after_worker)
        assert error.code == "rolled_back"
        assert status(config) == {"current": "r1", "api": "r1", "worker": "r1", "candidate": None}

    def test_when_the_old_release_cannot_come_back_the_deploy_says_nothing_serves(
        self, config, make_config
    ):
        """Someone takes the port during the swap: the new release and the old one both fail."""
        up(config)
        holder = []

        def take_the_port(point):
            if point == "after_old_stopped":
                holder.append(ForeignServer(config.port))

        try:
            error = refused(make_config("r2"), fault=take_the_port)
            assert (error.code, error.serving) == ("rollback_failed", None)
            # Either our new process exits first, or the stranger answers first: both refuse.
            assert error.detail.split(":")[0] in ("process_exited", "another_server_answers")
            assert State(config.state_dir).current() is None
            assert process.ours_on_this_host(State(config.state_dir)) == []
        finally:
            for server in holder:
                server.close()
        # Once the port is free again, the same command brings a release back.
        assert up(make_config("r2")).result == "deployed"

    def test_a_first_deploy_that_fails_after_the_swap_leaves_nothing_running(self, config):
        def fail(point):
            if point == "after_new_api":
                raise CheckFailed("planted")

        error = refused(config, fault=fail)
        assert (error.code, error.serving) == ("failed_nothing_serves", None)
        assert process.ours_on_this_host(State(config.state_dir)) == []

    def test_every_outcome_is_in_the_history(self, config, make_config):
        up(config)
        up(config)
        refused(make_config("r2", audience="x"))
        up(make_config("r3"))
        history = State(config.state_dir).history()
        assert [(h["release"], h["outcome"], h["serving"]) for h in history] == [
            ("r1", "deployed", "r1"),
            ("r1", "unchanged", "r1"),
            ("r2", "candidate_smoke_failed", "r1"),
            ("r3", "deployed", "r3"),
        ]


class TestOneAtATime:
    def test_a_second_deploy_is_refused_while_one_runs(self, config):
        state = State(config.state_dir)
        state.prepare()
        with state.lock():
            with pytest.raises(Exception) as caught:
                up(config)
        assert getattr(caught.value, "code", None) == "deploy_in_progress"
        assert process.ours_on_this_host(state) == []


class TestDown:
    def test_down_stops_everything_and_keeps_data(self, config, dataset):
        up(config)
        state = State(config.state_dir)
        before = pids(config)
        assert sorted(down(config)) == ["api", "worker"]
        assert not any(process.alive(p) for p in before.values())
        assert serving(config) is None
        assert state.approvals_db.exists() and state.secrets_file.exists()
        assert status(config) == {"current": None, "api": None, "worker": None, "candidate": None}
        assert up(config).result == "deployed"

    def test_down_with_nothing_running(self, config):
        assert down(config) == []


class TestLeftovers:
    def test_down_stops_a_candidate_an_interrupted_deploy_left(self, config):
        state = State(config.state_dir)
        state.prepare()
        state.save_release("r1", config.spec())
        started = process.start("api", state, "r1", config.candidate_port, slot="candidate")
        assert wait_for(lambda: process.running_release(state, "api", slot="candidate") == "r1")
        assert down(config) == ["api-candidate"]
        assert started.popen.wait(10) is not None

    def test_the_worker_finishes_its_round_and_exits_cleanly_on_sigterm(self, config):
        """Exit code 0, not death by signal: the round in progress completes before it stops."""
        up(config)
        pid = pids(config)["worker"]
        # The deploy ran in this process, so the worker is our child and its status is ours.
        os.killpg(pid, signal.SIGTERM)
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0


class TestARepairDoesNoHarm:
    """Found by the Day 15 chaos test, on the deploy as it was."""

    def test_a_frozen_worker_is_replaced_and_the_api_is_left_alone(self, config):
        up(config)
        old = pids(config)
        os.kill(old["worker"], signal.SIGSTOP)
        state = State(config.state_dir)
        time.sleep(0.5)
        beat = json.loads(state.heartbeat().read_text())
        write_atomic(state.heartbeat(), {**beat, "at": beat["at"] - 31})
        assert status(config)["worker"] == "r1"  # the process still exists
        assert up(config).result == "worker_restarted"
        assert pids(config)["api"] == old["api"] and pids(config)["worker"] != old["worker"]
        assert not process.alive(old["worker"])

    @pytest.mark.parametrize(
        ("change", "fresh"),
        [({}, True), ({"at": -29}, True), ({"at": -31}, False), ({"pid": 1}, False)],
    )
    def test_a_heartbeat_counts_only_if_recent_and_from_the_recorded_worker(
        self, config, change, fresh
    ):
        state = State(config.state_dir)
        state.prepare()
        assert not heartbeat_fresh(config, state)
        state.record_running("worker", 4242, "r1", None)
        assert not heartbeat_fresh(config, state)
        beat = {"pid": 4242 + change.get("pid", 0), "at": time.time() + change.get("at", 0)}
        write_atomic(state.heartbeat(), beat)
        assert heartbeat_fresh(config, state) is fresh
        state.forget_running("worker")

    def test_a_preflight_refusal_says_what_still_serves(self, config, make_config):
        up(config)
        error = refused(make_config("r2", issuer="http://127.0.0.1:9/realms/acme"))
        assert (error.code, error.serving) == ("preflight_issuer_unreachable", "r1")
        assert serving(config) == "r1"

    def test_so_does_a_refusal_over_the_secrets_file(self, config):
        up(config)
        State(config.state_dir).secrets_file.chmod(0o644)
        error = refused(config)
        assert (error.code, error.serving) == ("secrets_readable_by_others", "r1")

    def test_a_worker_that_cannot_start_does_not_take_the_api_with_it(self, config, make_config):
        """The claims ledger cannot be opened: first a repair, then an upgrade, are tried anyway."""
        up(config)
        before = pids(config)
        state = State(config.state_dir)
        ledger = list(state.data.glob("claims-ledger.sqlite*"))
        os.kill(before["worker"], signal.SIGKILL)
        for path in ledger:
            path.chmod(0)
        try:
            error = refused(config)
            assert (error.code, error.serving) == ("worker_failed", "r1")
            assert pids(config) == {"api": before["api"], "worker": None}
            error = refused(make_config("r2"))
            assert (error.code, error.serving) == ("rolled_back_without_worker", "r1")
            assert serving(config) == "r1" and status(config)["worker"] is None
            assert state.current()["release"] == "r1"
        finally:
            for path in ledger:
                if path.exists():
                    path.chmod(0o600)
        assert up(config).result == "worker_restarted"

    def test_an_api_that_answers_nothing_is_not_smoke_tested_first(self, config, monkeypatch):
        import fde_lab.deploy.deploy as deploy_module

        up(config)
        asked = []
        real = deploy_module.smoke
        monkeypatch.setattr(
            deploy_module, "smoke", lambda c, port: (asked.append(port), real(c, port))[1]
        )
        os.kill(pids(config)["api"], signal.SIGSTOP)
        assert up(config).result == "deployed"
        assert asked == [config.candidate_port, config.port]
