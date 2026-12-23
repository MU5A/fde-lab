"""The state directory: what is deployed, what runs, the data that outlives a release, and secrets.

    <state_dir>/
      current.json           the release that serves, replaced atomically, never edited in place
      releases/<id>.json     each release's configuration, so a rollback can start it again
      run/<service>.json     the process a service runs as: pid, release, port
      data/                  approvals, telemetry, the simulated claims ledger; no release owns them
      logs/                  one log per service and release; carries no secret
      history.jsonl          one line per deploy: release, outcome, code, timings
      secrets.json           generated once, owner-only, refused if anyone else can read it
      deploy.lock            held while a deploy runs; the kernel drops it if the deploy dies

Data lives outside any release on purpose, so a new release starts with the queue the old one left.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class StateError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def write_atomic(path: Path, payload: dict, mode: int = 0o644) -> None:
    """Write a whole file or nothing: a reader sees the old content or the new, never half."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


class State:
    def __init__(self, root: Path):
        self.root = Path(root)

    # -- layout -------------------------------------------------------------------------------

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def approvals_db(self) -> Path:
        return self.data / "approvals.sqlite"

    @property
    def ledger_db(self) -> Path:
        return self.data / "claims-ledger.sqlite"

    @property
    def telemetry_db(self) -> Path:
        return self.data / "telemetry.sqlite"

    def log(self, service: str, release: str) -> Path:
        return self.root / "logs" / f"{service}-{release}.log"

    def heartbeat(self, service: str = "worker") -> Path:
        return self.root / "run" / f"{service}.heartbeat"

    def prepare(self) -> None:
        """Create the folders, owner-only, and refuse a state directory others can write to."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise StateError("state_dir_writable_by_others")
        for name in ("releases", "run", "data", "logs"):
            (self.root / name).mkdir(exist_ok=True, mode=0o700)

    # -- lock ---------------------------------------------------------------------------------

    @contextmanager
    def lock(self) -> Iterator[None]:
        """One deploy at a time. A second one fails at once instead of waiting or interleaving."""
        fd = os.open(self.root / "deploy.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StateError("deploy_in_progress") from exc
            yield
        finally:
            os.close(fd)

    # -- releases and the pointer -------------------------------------------------------------

    def save_release(self, release: str, spec: dict) -> None:
        write_atomic(self.root / "releases" / f"{release}.json", spec)

    def release_spec(self, release: str) -> dict | None:
        return read_json(self.root / "releases" / f"{release}.json")

    def current(self) -> dict | None:
        return read_json(self.root / "current.json")

    def set_current(self, release: str, digest: str) -> None:
        write_atomic(self.root / "current.json", {"release": release, "digest": digest})

    def clear_current(self) -> None:
        (self.root / "current.json").unlink(missing_ok=True)

    # -- running processes --------------------------------------------------------------------

    def run_file(self, service: str) -> Path:
        return self.root / "run" / f"{service}.json"

    def running(self, service: str) -> dict | None:
        return read_json(self.run_file(service))

    def record_running(self, service: str, pid: int, release: str, port: int | None) -> None:
        write_atomic(self.run_file(service), {"pid": pid, "release": release, "port": port})

    def forget_running(self, service: str) -> None:
        self.run_file(service).unlink(missing_ok=True)

    # -- history ------------------------------------------------------------------------------

    def append_history(self, entry: dict) -> None:
        line = json.dumps({"at": round(time.time(), 3), **entry}, sort_keys=True)
        path = self.root / "history.jsonl"
        # After a line cut short by a crash, start a new one, or this entry is lost with it.
        torn = path.exists() and path.read_bytes()[-1:] not in (b"", b"\n")
        with open(path, "a") as handle:
            handle.write(("\n" if torn else "") + line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def history(self) -> list[dict]:
        """Every deploy, oldest first. A line cut short by a crash is left out, not raised: this is
        read when something is wrong."""
        path = self.root / "history.jsonl"
        if not path.exists():
            return []
        entries = []
        for line in path.read_text(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    # -- secrets ------------------------------------------------------------------------------

    @property
    def secrets_file(self) -> Path:
        return self.root / "secrets.json"

    def secrets(self) -> dict:
        """Read the secrets, generating them the first time. Never returned from a check."""
        path = self.secrets_file
        if not path.exists():
            write_atomic(path, {"db_app_password": secrets.token_urlsafe(32)}, mode=0o600)
        info = path.stat()
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise StateError("secrets_readable_by_others")
        if info.st_uid != os.getuid():
            raise StateError("secrets_owned_by_someone_else")
        try:
            value = read_json(path)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateError("secrets_unreadable") from exc
        if not isinstance(value, dict) or not isinstance(value.get("db_app_password"), str):
            raise StateError("secrets_unreadable")
        if len(value["db_app_password"]) < 32:
            raise StateError("secrets_too_weak")
        return value
