"""The Day 10 deploy, run from an installed bundle: it serves from the release's own interpreter,
names a host the egress policy refuses, and treats a new bundle as a new release."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

from fde_lab.airgap.egress import EgressDenied
from fde_lab.deploy import process
from fde_lab.deploy.checks import _unreachable, http
from fde_lab.deploy.config import parse
from fde_lab.deploy.idp import SimulatedIdp
from fde_lab.deploy.state import State

from .conftest import copy_prefix


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def idp():
    server = SimulatedIdp().start()
    yield server
    server.stop()


@pytest.fixture
def site(installed_template, tmp_path, idp):
    """An installed bundle, a config for it, and teardown that leaves nothing running."""
    prefix = copy_prefix(installed_template, tmp_path / "prefix")
    raw = {
        "state_dir": str(tmp_path / "state"),
        "issuer": idp.issuer,
        "port": free_port(),
        "candidate_port": free_port(),
        "worker_interval_seconds": 0.2,
        "ready_timeout_seconds": 30,
    }
    yield prefix, raw, tmp_path
    state = State(tmp_path / "state")
    if state.root.exists():
        deploy(prefix, raw, tmp_path, "down")
        left = process.ours_on_this_host(state)
        for pid, _service in left:
            process.stop_pid(pid)
        assert left == []


def write_config(path: Path, raw: dict) -> Path:
    lines = [f"{k} = {json.dumps(v)}" for k, v in raw.items()]
    path.write_text("\n".join(lines) + "\n")
    return path


def deploy(prefix: Path, raw: dict, tmp_path: Path, command="up", release="r1"):
    """The deploy as the operator runs it on the host: the installed interpreter, via `current`."""
    config = write_config(tmp_path / "deploy.toml", raw)
    python = prefix / "current" / "venv" / "bin" / "python"
    result = subprocess.run(
        [str(python), "-m", "fde_lab.deploy", command, "--config", str(config)]
        + ["--release", release],
        capture_output=True,
        text=True,
        timeout=180,
        env={"PATH": "/usr/bin:/bin"},
    )
    return result, json.loads(result.stdout.strip().splitlines()[-1])


def serving(raw) -> str | None:
    try:
        code, body = http("GET", f"http://127.0.0.1:{raw['port']}/healthz", timeout=2)
    except OSError:
        return None
    return body.get("release") if code == 200 and isinstance(body, dict) else None


def interpreters(state_dir: Path) -> set[str]:
    out = set()
    for pid, _service in process.ours_on_this_host(State(state_dir)):
        out.add(process.command_line(pid).split()[0])
    return out


def test_the_deploy_serves_from_the_release_interpreter(site):
    prefix, raw, tmp_path = site
    result, out = deploy(prefix, raw, tmp_path)
    assert result.returncode == 0, result.stderr
    assert out["result"] == "deployed"
    assert serving(raw) == "r1"
    release = (prefix / "current").resolve()
    # Resolved through `current`, so the record says which bundle serves.
    assert interpreters(tmp_path / "state") == {str(release / "venv" / "bin" / "python")}
    spec = State(tmp_path / "state").release_spec("r1")
    assert spec["python"] == str(release / "venv" / "bin" / "python")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (
            {"issuer": "http://idp.example.org/realms/acme"},
            "preflight_issuer_blocked_by_egress_policy",
        ),
        ({"jwks_url": "http://192.0.2.1:9/certs"}, "preflight_keys_blocked_by_egress_policy"),
    ],
)
def test_a_host_the_policy_refuses_is_named_as_such(site, change, code):
    prefix, raw, tmp_path = site
    result, out = deploy(prefix, {**raw, **change}, tmp_path)
    assert result.returncode == 2
    assert out == {"result": code, "serving": None}


def test_a_new_bundle_is_a_new_release_and_the_old_one_stays_for_a_rollback(site, other_bundle):
    from fde_lab.airgap.install import install

    prefix, raw, tmp_path = site
    assert deploy(prefix, raw, tmp_path)[1]["result"] == "deployed"
    first = (prefix / "current").resolve()
    install(other_bundle.path, other_bundle.sha256, prefix, ["10.20.0.0/16"])
    second = (prefix / "current").resolve()
    assert first != second

    # Before the fix this was "unchanged", and the old code went on serving.
    result, out = deploy(prefix, raw, tmp_path, release="r1")
    assert result.returncode == 1
    assert out == {"result": "release_changed", "serving": "r1"}
    assert interpreters(tmp_path / "state") == {str(first / "venv" / "bin" / "python")}

    result, out = deploy(prefix, raw, tmp_path, release="r2")
    assert result.returncode == 0, result.stderr
    assert (out["result"], out["previous"]) == ("deployed", "r1")
    assert serving(raw) == "r2"
    assert interpreters(tmp_path / "state") == {str(second / "venv" / "bin" / "python")}
    # A rollback to r1 starts the interpreter r1 recorded: the first bundle's code.
    state = State(tmp_path / "state")
    assert state.release_spec("r1")["python"] == str(first / "venv" / "bin" / "python")


class TestTheInterpreterInTheRelease:
    def test_the_folder_is_resolved_and_the_file_is_not(self, tmp_path, monkeypatch):
        real = tmp_path / "releases" / "abc" / "venv" / "bin"
        real.mkdir(parents=True)
        (real / "python").symlink_to(sys.executable)
        (tmp_path / "current").symlink_to(tmp_path / "releases" / "abc")
        monkeypatch.setattr(sys, "executable", str(tmp_path / "current/venv/bin/python"))
        config = parse(
            {"state_dir": "s", "issuer": "http://127.0.0.1:1/realms/acme"}, "r1", tmp_path
        )
        assert config.python == str(real.resolve() / "python")

    def test_the_file_cannot_set_it(self, tmp_path):
        from fde_lab.deploy.config import ConfigError

        with pytest.raises(ConfigError) as err:
            parse(
                {"state_dir": "s", "issuer": "http://127.0.0.1:1/r", "python": "/bin/sh"},
                "r1",
                tmp_path,
            )
        assert err.value.code == "unknown_key"

    def test_it_is_part_of_the_release_digest(self, tmp_path, monkeypatch):
        raw = {"state_dir": "s", "issuer": "http://127.0.0.1:1/realms/acme"}
        one = parse(raw, "r1", tmp_path)
        monkeypatch.setattr(sys, "executable", "/elsewhere/bin/python")
        assert parse(raw, "r1", tmp_path).digest() != one.digest()


class TestNamingTheCause:
    def test_a_refusal_by_the_guard_is_named(self):
        assert _unreachable("issuer", EgressDenied("x")) == "issuer_blocked_by_egress_policy"
        wrapped = urllib.error.URLError(EgressDenied("x"))
        assert _unreachable("keys", wrapped) == "keys_blocked_by_egress_policy"

    @pytest.mark.parametrize(
        "exc",
        [
            urllib.error.URLError(ConnectionRefusedError()),
            urllib.error.URLError(PermissionError()),
            TimeoutError(),
            ConnectionResetError(),
        ],
    )
    def test_anything_else_is_unreachable(self, exc):
        assert _unreachable("issuer", exc) == "issuer_unreachable"


def test_the_bundle_runs_the_deploy_without_the_build_machine_environment(site):
    """`env` above is PATH alone: no PYTHONPATH, no venv activation, no home on the path."""
    prefix, _raw, _tmp = site
    python = prefix / "current" / "venv" / "bin" / "python"
    code = "import sys; print([p for p in sys.path if 'site-packages' in p or 'lib' in p])"
    out = subprocess.run(
        [str(python), "-c", code], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}
    ).stdout
    assert os.path.expanduser("~") + "/fde-lab" not in out
    assert "fde-lab/.venv" not in out
