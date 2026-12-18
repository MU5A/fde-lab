"""In a network namespace with no route anywhere: the namespace really is closed, pip cannot
install anything, and the bundle installs and deploys all the same, with the guard on.

The digest is read from the `.sha256` file built beside the bundle. At a customer it arrives by
a separate channel; in this job both come from the same build step, which is the simulated part.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time

import pytest

from fde_lab.deploy import process
from fde_lab.deploy.state import State

PUBLIC = ("1.1.1.1", 443)  # any public address; nothing in the namespace can route to it
ENV = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def raw_connect(python: str, *flags: str) -> str:
    """What a connection to a public address does from a child: the error's name and errno."""
    code = (
        "import socket\n"
        "try:\n"
        f"    socket.create_connection({PUBLIC!r}, timeout=5)\n"
        "    print('connected')\n"
        "except OSError as exc:\n"
        "    print(type(exc).__name__, exc.errno)\n"
    )
    out = subprocess.run([python, *flags, "-c", code], capture_output=True, text=True, env=ENV)
    return out.stdout.strip()


def test_the_namespace_has_no_route_out_even_without_the_guard():
    # `-I -S`: no site, so nothing of ours runs; the kernel alone refuses.
    result = raw_connect(sys.executable, "-I", "-S")
    assert result == f"OSError {errno.ENETUNREACH}", result
    with pytest.raises(OSError):
        socket.getaddrinfo("pypi.org", 443)


def test_pip_cannot_install_anything_here(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "pip", "download", "--no-cache-dir", "--retries", "0"]
        + ["--timeout", "5", "-d", str(tmp_path), "fastapi"],
        capture_output=True,
        text=True,
        env=ENV,
        timeout=120,
    )
    assert result.returncode != 0
    assert list(tmp_path.iterdir()) == []


@pytest.fixture(scope="module")
def installed(bundle_path, tmp_path_factory):
    work = tmp_path_factory.mktemp("offline")
    with tarfile.open(bundle_path, "r:gz") as tar:
        member = tar.getmember("install.py")
        (work / "install.py").write_bytes(tar.extractfile(member).read())
    digest = bundle_path.with_name(bundle_path.name + ".sha256").read_text().split()[0]
    prefix = work / "prefix"
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(work / "install.py"), str(bundle_path)]
        + ["--sha256", digest, "--prefix", str(prefix)],
        capture_output=True,
        text=True,
        env=ENV,
        timeout=300,
    )
    yield work, prefix, result
    for dirpath, _dirs, _files in os.walk(prefix):
        os.chmod(dirpath, 0o755)


def test_the_bundle_installs_with_no_network(installed):
    _work, prefix, result = installed
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["result"] == "installed"
    assert out["guard"]["active"] and out["guard"]["source"] == "policy_file"
    assert (prefix / "current" / "venv" / "bin" / "python").exists()


def test_inside_the_release_the_guard_refuses_before_the_kernel_has_to(installed):
    _work, prefix, _result = installed
    python = str(prefix / "current" / "venv" / "bin" / "python")
    assert raw_connect(python) == f"EgressDenied {errno.EACCES}"


def test_the_deploy_runs_from_the_bundle_with_no_network(installed):
    work, prefix, _result = installed
    python = str(prefix / "current" / "venv" / "bin" / "python")
    idp_port, port, candidate = free_port(), free_port(), free_port()
    # The stand-in identity provider, from the bundle too: nothing on this host but the bundle.
    idp = subprocess.Popen(
        [python, "-m", "fde_lab.deploy.idp", "--port", str(idp_port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=ENV,
    )
    config = work / "deploy.toml"
    state_dir = work / "state"
    config.write_text(
        f'state_dir = "{state_dir}"\n'
        f'issuer = "http://127.0.0.1:{idp_port}/realms/acme"\n'
        f"port = {port}\ncandidate_port = {candidate}\n"
        "worker_interval_seconds = 0.5\nready_timeout_seconds = 60\n"
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", idp_port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        up = subprocess.run(
            [python, "-m", "fde_lab.deploy", "up", "--config", str(config), "--release", "r1"],
            capture_output=True,
            text=True,
            env=ENV,
            timeout=300,
        )
        assert up.returncode == 0, up.stderr + up.stdout
        assert json.loads(up.stdout.strip().splitlines()[-1])["result"] == "deployed"
        state = State(state_dir)
        commands = [process.command_line(pid) for pid, _s in process.ours_on_this_host(state)]
        release = str((prefix / "current").resolve())
        assert len(commands) == 2
        assert all(c.startswith(release + "/venv/bin/python ") for c in commands)
    finally:
        subprocess.run(
            [python, "-m", "fde_lab.deploy", "down", "--config", str(config)],
            capture_output=True,
            env=ENV,
            timeout=120,
        )
        idp.terminate()
        idp.wait(timeout=30)
        shutil.rmtree(state_dir, ignore_errors=True)
