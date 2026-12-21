"""Starting and stopping the deployed processes, and telling ours from anyone else's.

Simulated: on one host these are plain processes in their own sessions. At a customer they are
pods or units under a supervisor; the checks here (is this process ours, did it start, is the port
free) are the ones a deploy has to make in either case.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

from .state import State

LAUNCHER = "fde_lab.deploy.serve"
# Variables a deployed process must not inherit from the shell that ran the deploy.
SCRUBBED_PREFIXES = (
    "DATABASE_",
    "DEPLOY_",
    "PG",
    "OIDC_",
    "APPROVALS_DB",
    "RELEASE_ID",
    "TELEMETRY_DB",
    "OPS_",
)


@dataclass
class Started:
    service: str
    release: str
    port: int | None
    popen: subprocess.Popen

    @property
    def pid(self) -> int:
        return self.popen.pid

    def exited(self) -> int | None:
        return self.popen.poll()


def child_environment(admin_url_env: str | None = None) -> dict[str, str]:
    """The deploying shell's environment without anything that could carry a credential.

    The administrator's database URL is the one that matters: a process holding it could drop
    the schema or read every row. The others are scrubbed so a stray setting in the operator's
    shell cannot override what the release says.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(SCRUBBED_PREFIXES) and k != admin_url_env
    }
    return env


def command(
    service: str, state: State, release: str, port: int | None, python: str = ""
) -> list[str]:
    argv = [python or sys.executable, "-m", LAUNCHER, service, str(state.root), release]
    if port is not None:
        argv.append(str(port))
    return argv


def start(
    service: str,
    state: State,
    release: str,
    port: int | None,
    *,
    slot: str = "live",
    admin_url_env: str | None = None,
    python: str = "",
) -> Started:
    """Start a service and record its pid before anything else can go wrong."""
    log_path = state.log(f"{service}-{slot}" if slot != "live" else service, release)
    with open(log_path, "ab") as log:
        popen = subprocess.Popen(
            command(service, state, release, port, python),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=child_environment(admin_url_env),
            start_new_session=True,
        )
    state.record_running(run_name(service, slot), popen.pid, release, port)
    return Started(service, release, port, popen)


def run_name(service: str, slot: str) -> str:
    return service if slot == "live" else f"{service}-{slot}"


def command_line(pid: int) -> str | None:
    """The command a pid runs now, or None if there is no such live process."""
    try:
        out = subprocess.run(
            # -ww: procps cuts piped output to 80 columns, which drops the state directory.
            ["ps", "-ww", "-p", str(pid), "-o", "stat=", "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    line = out.stdout.strip()
    if out.returncode != 0 or not line:
        return None
    status, _, cmd = line.partition(" ")
    if status.startswith("Z"):  # exited, waiting to be reaped
        return None
    return cmd.strip()


def is_ours(pid: int, state: State, service: str) -> bool:
    """True only if the pid is our launcher for this service and this state directory.

    A pid file can outlive its process, and the pid can be reused by anything. Signalling a pid
    because a file names it could kill an unrelated process.
    """
    cmd = command_line(pid)
    if cmd is None:
        return False
    parts = cmd.split()
    try:
        at = parts.index(LAUNCHER)
    except ValueError:
        return False
    return parts[at + 1 : at + 3] == [service, str(state.root)]


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def alive(pid: int) -> bool:
    _reap(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return command_line(pid) is not None


def stop_pid(pid: int, grace: float = 10.0) -> None:
    """SIGTERM the process group, then SIGKILL whatever is left after the grace period."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not alive(pid):
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    while alive(pid):
        time.sleep(0.05)


def stop(state: State, service: str, slot: str = "live") -> bool:
    """Stop the recorded process if it is ours. Returns whether one was stopped."""
    name = run_name(service, slot)
    record = state.running(name)
    stopped = False
    if record is not None and is_ours(record["pid"], state, service):
        stop_pid(record["pid"])
        stopped = True
    state.forget_running(name)
    return stopped


def running_release(state: State, service: str, slot: str = "live") -> str | None:
    record = state.running(run_name(service, slot))
    if record is None or not is_ours(record["pid"], state, service):
        return None
    return record["release"]


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def ours_on_this_host(state: State) -> list[tuple[int, str]]:
    """Every live launcher process for this state directory: (pid, service). For drills."""
    # -A is every process on Linux and macOS alike; Linux's -a leaves out session leaders,
    # which is what our processes are.
    out = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=,stat=,command="], capture_output=True, text=True
    )
    found = []
    for line in out.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        status, _, cmd = rest.strip().partition(" ")
        if status.startswith("Z"):
            continue
        parts = cmd.split()
        if LAUNCHER in parts:
            at = parts.index(LAUNCHER)
            if parts[at + 2 : at + 3] == [str(state.root)]:
                found.append((int(pid), parts[at + 1]))
    return sorted(found)
