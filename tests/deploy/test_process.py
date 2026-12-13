"""Processes: ours are told apart from anyone else's, and nothing secret is passed to them."""

from __future__ import annotations

import subprocess
import sys

import pytest

from fde_lab.deploy import process
from fde_lab.deploy.state import State


@pytest.fixture
def state(tmp_path):
    s = State(tmp_path / "state")
    s.prepare()
    return s


@pytest.fixture
def stranger():
    """A process that is not ours, the kind a stale pid file might end up naming."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc
    proc.kill()
    proc.wait()


def test_a_stranger_is_not_ours(state, stranger):
    assert process.alive(stranger.pid)
    assert not process.is_ours(stranger.pid, state, "api")


def test_a_pid_file_naming_a_stranger_never_gets_it_killed(state, stranger):
    state.record_running("api", stranger.pid, "r1", 8000)
    assert process.stop(state, "api") is False
    assert stranger.poll() is None
    assert state.running("api") is None


def test_a_dead_pid_is_not_alive_or_ours(state):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert not process.alive(proc.pid)
    assert not process.is_ours(proc.pid, state, "api")


def test_our_launcher_for_another_state_dir_is_not_ours(tmp_path, state):
    other = State(tmp_path / "other")
    other.prepare()
    cmd = [sys.executable, "-c", "import time; time.sleep(60)", process.LAUNCHER, "api"]
    proc = subprocess.Popen([*cmd, str(other.root), "r1"])
    try:
        assert not process.is_ours(proc.pid, state, "api")
        assert process.is_ours(proc.pid, other, "api")
        assert not process.is_ours(proc.pid, other, "worker")
    finally:
        proc.kill()
        proc.wait()


def test_a_zombie_is_not_alive(state):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    # Not waited: until reaped it is a zombie, and `ps` still lists it.
    import time

    time.sleep(0.5)
    assert process.command_line(proc.pid) is None
    proc.wait()


def test_stop_pid_escalates_to_sigkill(state):
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    import time

    time.sleep(0.3)
    begin = time.monotonic()
    process.stop_pid(proc.pid, grace=0.5)
    assert proc.wait(5) == -9
    assert time.monotonic() - begin < 5


def test_the_children_do_not_inherit_credentials(monkeypatch):
    monkeypatch.setenv("DEPLOY_ADMIN_DSN", "postgresql://postgres:pw@db/fdelab")
    monkeypatch.setenv("CUSTOM_ADMIN", "postgresql://postgres:pw@db/fdelab")
    monkeypatch.setenv("DATABASE_URL", "postgresql://x:pw@db/fdelab")
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://x:pw@db/fdelab")
    monkeypatch.setenv("PGPASSWORD", "pw")
    monkeypatch.setenv("OIDC_AUDIENCE", "something-else")
    monkeypatch.setenv("RELEASE_ID", "spoofed")
    monkeypatch.setenv("APPROVALS_DB", "/tmp/elsewhere.sqlite")
    monkeypatch.setenv("HARMLESS_SETTING", "kept")
    env = process.child_environment("CUSTOM_ADMIN")
    assert "pw" not in "".join(env.values())
    for name in (
        "DEPLOY_ADMIN_DSN",
        "CUSTOM_ADMIN",
        "DATABASE_URL",
        "DATABASE_ADMIN_URL",
        "PGPASSWORD",
        "OIDC_AUDIENCE",
        "RELEASE_ID",
        "APPROVALS_DB",
    ):
        assert name not in env
    assert env["HARMLESS_SETTING"] == "kept"
    assert "PATH" in env


def test_the_command_line_names_no_secret(state):
    argv = process.command(process_name := "api", state, "r1", 8000)
    assert argv[1:] == ["-m", process.LAUNCHER, process_name, str(state.root), "r1", "8000"]


def test_port_free(state):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        assert not process.port_free("127.0.0.1", port)
    assert process.port_free("127.0.0.1", port)


def test_ownership_survives_a_long_state_path(tmp_path):
    """Found in CI: Linux's ps cut piped output to 80 columns, so every process looked foreign."""
    deep = tmp_path / ("d" * 120) / ("e" * 120) / "state"
    state = State(deep)
    state.prepare()
    cmd = [sys.executable, "-c", "import time; time.sleep(60)", process.LAUNCHER, "worker"]
    proc = subprocess.Popen([*cmd, str(state.root), "r1"], start_new_session=True)
    try:
        assert process.is_ours(proc.pid, state, "worker")
        assert (proc.pid, "worker") in process.ours_on_this_host(state)
    finally:
        proc.kill()
        proc.wait()
