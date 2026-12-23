"""`python -m fde_lab.observe health|usage --config <deploy config>`: read a deployment's state.

It reads the files the deployment writes and needs no token, so it works when the API is down. Run
it from cron: `health` exits 0 when ok, 1 on warn, 2 on critical and 3 when there is too little
data to say, or when the records cannot be read. Nothing here sends a message to anyone.

    python -m fde_lab.observe health --config deploy/local.toml
    python -m fde_lab.observe usage --config deploy/local.toml \\
        --minutes-per-review 10 30 --host-cost-per-hour 1.20
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from ..approval.claims import ClaimsLedger
from ..approval.store import ApprovalStore
from ..deploy.checks import answers
from ..deploy.config import ConfigError, DeployConfig, load
from ..deploy.state import State, read_json
from .health import CRITICAL, OK, UNKNOWN, WARN, health
from .telemetry import Telemetry
from .value import Assumptions, usage

EXIT = {OK: 0, WARN: 1, CRITICAL: 2, UNKNOWN: 3}


def _positive(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("not a number") from exc
    if not value.is_finite() or value <= 0:
        raise argparse.ArgumentTypeError("must be above zero")
    return value


def _days(text: str) -> timedelta:
    value = _positive(text)
    if value > 90:  # telemetry older than this has been deleted
        raise argparse.ArgumentTypeError("at most 90")
    return timedelta(days=float(value))


class RecordsUnreadable(OSError):
    """One of the record files cannot be read. `file` says which, because each has its own repair
    and one of them must never be moved aside."""

    def __init__(self, file: str, kind: str):
        super().__init__(f"{file}: {kind}")
        self.file = file
        self.kind = kind


def _check_readable(name: str, path) -> None:
    if not path.exists():
        raise RecordsUnreadable(name, "FileNotFoundError")
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RecordsUnreadable(name, type(exc).__name__) from exc


def api_answers(config: DeployConfig, state: State) -> bool | None:
    """Whether the release that should serve answers. None if nothing was ever meant to, or the
    service was stopped on purpose; a deploy that left nothing serving is not that."""
    current = state.current()
    if current is None:
        history = state.history()
        return False if history and history[-1].get("serving") is None else None
    return answers(config.with_release(current["release"]), config.port)


def read_health(state: State, worker_interval: float, now: datetime, **kwargs) -> dict:
    """Health from a deployment's state directory. Missing records are an error, never created."""
    _check_readable("approvals", state.approvals_db)
    _check_readable("telemetry", state.telemetry_db)
    if state.ledger_db.exists():
        _check_readable("claims-ledger", state.ledger_db)
    ledger = ClaimsLedger(state.ledger_db).records() if state.ledger_db.exists() else []
    return health(
        ApprovalStore(state.approvals_db),
        Telemetry(state.telemetry_db),
        now,
        ledger=ledger,
        heartbeat=read_json(state.heartbeat()),
        worker_interval=worker_interval,
        **kwargs,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fde_lab.observe")
    parser.add_argument("command", choices=("health", "usage"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--days", type=_days, default=timedelta(days=14))
    parser.add_argument("--minutes-per-review", type=_positive, nargs=2, metavar=("LOW", "HIGH"))
    parser.add_argument("--host-cost-per-hour", type=_positive)
    args = parser.parse_args(argv)
    try:
        config = load(args.config, "r1")  # the release id is not read here
        state = State(config.state_dir)
        now = datetime.now(UTC)
        if args.command == "health":
            report = read_health(
                state,
                config.worker_interval_seconds,
                now,
                window=args.days,
                api_answers=api_answers(config, state),
            )
            print(json.dumps(report, indent=2))
            return EXIT[report["status"]]
        if not state.approvals_db.exists() or not state.telemetry_db.exists():
            raise FileNotFoundError("records")
        minutes = args.minutes_per_review
        report = usage(
            ApprovalStore(state.approvals_db),
            Telemetry(state.telemetry_db),
            now,
            args.days,
            Assumptions(tuple(minutes) if minutes else None, args.host_cost_per_hour),
        )
        print(json.dumps(report, indent=2))
        return 0
    except ConfigError as exc:
        print(json.dumps({"error": exc.code, "key": exc.key}))
    except ValueError as exc:
        print(json.dumps({"error": "bad_assumption", "key": str(exc)}))
    except RecordsUnreadable as exc:
        print(json.dumps({"error": "records_unreadable", "file": exc.file, "detail": exc.kind}))
    except (sqlite3.Error, OSError) as exc:
        print(json.dumps({"error": "records_unreadable", "detail": type(exc).__name__}))
    return 3


if __name__ == "__main__":
    sys.exit(main())
