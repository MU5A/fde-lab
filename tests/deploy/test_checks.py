"""Preflight, readiness and smoke checks, each shown failing for the reason it exists."""

from __future__ import annotations

import subprocess
import sys

import pytest

from fde_lab.datagen.acl import can_read_request
from fde_lab.deploy import process
from fde_lab.deploy.checks import (
    CheckFailed,
    identity_provider,
    smoke_plan,
    token_for,
    wait_ready,
)
from fde_lab.deploy.state import State

from .conftest import ForeignServer, free_port


def test_the_identity_provider_check_passes_for_the_real_issuer(config):
    identity_provider(config)


def test_an_unreachable_issuer_is_named(make_config):
    cfg = make_config(issuer=f"http://127.0.0.1:{free_port()}/realms/acme")
    with pytest.raises(CheckFailed) as caught:
        identity_provider(cfg)
    assert caught.value.code == "issuer_unreachable"


def test_an_issuer_that_names_itself_differently_is_refused(make_config, idp):
    # Same server, but `localhost` instead of `127.0.0.1`: every token's `iss` would differ.
    cfg = make_config(issuer=idp.issuer.replace("127.0.0.1", "localhost"))
    with pytest.raises(CheckFailed) as caught:
        identity_provider(cfg)
    assert caught.value.code == "issuer_mismatch"


def test_a_wrong_realm_path_is_unreachable(make_config, idp):
    cfg = make_config(issuer=idp.issuer.replace("/acme", "/other"))
    with pytest.raises(CheckFailed) as caught:
        identity_provider(cfg)
    assert caught.value.code == "issuer_unreachable"


def test_a_keys_url_with_no_keys_is_refused(make_config, idp):
    port = free_port()
    keys = ForeignServer(port, b'{"keys": []}')
    try:
        cfg = make_config(jwks_url=f"http://127.0.0.1:{port}/certs")
        with pytest.raises(CheckFailed) as caught:
            identity_provider(cfg)
        assert caught.value.code == "no_signing_keys"
    finally:
        keys.close()


def test_a_keys_url_that_does_not_answer_is_refused(make_config):
    cfg = make_config(jwks_url=f"http://127.0.0.1:{free_port()}/certs")
    with pytest.raises(CheckFailed) as caught:
        identity_provider(cfg)
    assert caught.value.code == "keys_unreachable"


def test_the_smoke_plan_follows_the_oracle(dataset):
    plan = smoke_plan(42)
    members = {m["member_id"]: m for m in dataset["members"]}
    requests = {r["request_id"]: r for r in dataset["requests"]}

    def member(request_id):
        return members[requests[request_id]["member_id"]]

    assert plan.admin["role"] == "admin"
    assert plan.reviewer["role"] == "reviewer" and plan.analyst["role"] == "claims_analyst"
    assert can_read_request(plan.reviewer, member(plan.own_request))
    assert not can_read_request(plan.reviewer, member(plan.other_request))
    assert member(plan.analyst_request)["region"] == plan.analyst["region"]
    assert not can_read_request(plan.analyst, member(plan.analyst_request))


def test_tokens_come_from_the_identity_provider(config):
    plan = smoke_plan(42)
    assert token_for(config, plan.admin).count(".") == 2
    with pytest.raises(CheckFailed) as caught:
        token_for(config, {**plan.admin, "user_id": "SYN-U-999"})  # wrong password
    assert caught.value.code == "no_token"
    assert "synthetic-" not in str(caught.value)


class FakeStarted:
    def __init__(self, popen):
        self.popen = popen
        self.pid = popen.pid

    def exited(self):
        return self.popen.poll()


def test_readiness_fails_at_once_when_our_process_exits(config):
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    proc.wait()
    with pytest.raises(CheckFailed) as caught:
        wait_ready(config, FakeStarted(proc), config.port)
    assert (caught.value.code, caught.value.detail) == ("process_exited", "exit code 3")


def test_readiness_refuses_another_server_on_the_port(config):
    """The trap measured before this module existed: something else answers healthz with 200."""
    foreign = ForeignServer(config.port)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(CheckFailed) as caught:
            wait_ready(config, FakeStarted(proc), config.port)
        assert caught.value.code == "another_server_answers"
    finally:
        foreign.close()
        proc.kill()
        proc.wait()


def test_readiness_refuses_an_older_release_answering(make_config):
    cfg = make_config("r2")
    old = ForeignServer(cfg.port, b'{"status": "ok", "release": "r1"}')
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(CheckFailed) as caught:
            wait_ready(cfg, FakeStarted(proc), cfg.port)
        assert caught.value.code == "another_server_answers"
    finally:
        old.close()
        proc.kill()
        proc.wait()


def test_readiness_times_out_when_nothing_answers(make_config):
    cfg = make_config(ready_timeout_seconds=0.5)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(CheckFailed) as caught:
            wait_ready(cfg, FakeStarted(proc), cfg.port)
        assert caught.value.code == "not_ready"
    finally:
        proc.kill()
        proc.wait()


def test_readiness_accepts_our_release(make_config):
    cfg = make_config("r7")
    ours = ForeignServer(cfg.port, b'{"status": "ok", "release": "r7"}')
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert wait_ready(cfg, FakeStarted(proc), cfg.port) < cfg.ready_timeout_seconds
    finally:
        ours.close()
        proc.kill()
        proc.wait()


def test_the_launcher_refuses_a_release_it_does_not_know(config):
    state = State(config.state_dir)
    state.prepare()
    out = subprocess.run(
        process.command("api", state, "r404", config.port),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode != 0
    assert "no such release: r404" in out.stderr


def test_the_launcher_refuses_a_path_as_a_release(config):
    state = State(config.state_dir)
    state.prepare()
    out = subprocess.run(
        [sys.executable, "-m", process.LAUNCHER, "api", str(state.root), "../x", "1"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode != 0
    assert "bad_release_id" in out.stderr


class CarelessApi:
    """An API that checks who you are and then lets everyone read everything. For the smoke test.

    It reads the role from the token without verifying it, which is fine for a stand-in that
    only ever sees tokens from the simulated identity provider.
    """

    def __init__(self, port: int):
        import base64
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from fde_lab.datagen.acl import role_from_groups

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                return

            def _send(self, status: int, body: object) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _role(self):
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    return None
                payload = auth.split(".")[1]
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                return role_from_groups(claims["groups"])

            def do_GET(self) -> None:  # noqa: N802
                role = self._role()
                if self.path == "/healthz":
                    self._send(200, {"status": "ok"})
                elif role is None:
                    self._send(401, {"detail": "missing_token"})
                elif self.path == "/whoami":
                    self._send(200, {"role": role[0], "region": role[1]})
                else:
                    self._send(200, [] if self.path.startswith("/approvals") else {})

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_smoke_catches_an_api_that_signs_people_in_but_lets_them_read_everything(config):
    from fde_lab.deploy.checks import smoke, smoke_results

    careless = CarelessApi(config.port)
    try:
        names, failed = smoke_results(config, config.port)
        with pytest.raises(CheckFailed):
            smoke(config, config.port)
    finally:
        careless.close()
    assert sorted(f.split(" ")[0] for f in failed) == [
        "analyst_cannot_read_requests",
        "only_admin_lists_users",
        "reviewer_cannot_read_other_region",
    ]
    assert len(names) == 8


def test_smoke_catches_wrong_roles(config):
    from fde_lab.deploy.checks import smoke_results

    api = ForeignServer(config.port, b'{"role": "reviewer", "region": "north"}')
    try:
        _names, failed = smoke_results(config, config.port)
    finally:
        api.close()
    assert "admin_signs_in_as_admin (wrong role)" in failed
    assert "no_token_is_refused (got 200)" in failed


def test_a_key_published_only_for_encryption_is_not_a_signing_key(make_config):
    port = free_port()
    keys = ForeignServer(port, b'{"keys": [{"kty": "RSA", "use": "enc", "n": "x", "e": "AQAB"}]}')
    try:
        with pytest.raises(CheckFailed) as caught:
            identity_provider(make_config(jwks_url=f"http://127.0.0.1:{port}/certs"))
        assert caught.value.code == "no_signing_keys"
    finally:
        keys.close()


def test_a_heartbeat_from_another_process_does_not_count(make_config, tmp_path):
    """A worker of the same release that was killed leaves its heartbeat behind."""
    import json as _json

    from fde_lab.deploy.checks import wait_heartbeat

    cfg = make_config(ready_timeout_seconds=0.5)
    beat = tmp_path / "worker.heartbeat"
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        beat.write_text(_json.dumps({"release": "r1", "pid": proc.pid + 100000}))
        with pytest.raises(CheckFailed) as caught:
            wait_heartbeat(cfg, beat, FakeStarted(proc))
        assert caught.value.code == "worker_not_ready"
        beat.write_text(_json.dumps({"release": "r1", "pid": proc.pid}))
        assert wait_heartbeat(cfg, beat, FakeStarted(proc)) < 0.5
    finally:
        proc.kill()
        proc.wait()


def test_an_answer_counts_only_from_the_release_that_should_serve(config):
    from fde_lab.deploy.checks import answers

    assert not answers(config, config.port)
    for body, counts in (
        (b'{"status": "ok", "release": "r1"}', True),
        (b'{"status": "ok", "release": "r0"}', False),
        (b"[]", False),
    ):
        server = ForeignServer(config.port, body)
        try:
            assert answers(config, config.port) is counts, body
        finally:
            server.close()
