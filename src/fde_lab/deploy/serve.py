"""What a deployed process runs.

    python -m fde_lab.deploy.serve <api|worker> <state_dir> <release> [port]


The command line carries no secret, because any user on the host can read it with `ps`. The
process reads its release's configuration from the state directory and the database password
from the owner-only secrets file. The administrator's database URL is never passed to it.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import DeployConfig, check_release
from .state import State, write_atomic

TELEMETRY_KEPT = timedelta(days=90)


def app_database_url(config: DeployConfig, password: str) -> str:
    db = config.database
    assert db is not None
    from urllib.parse import quote

    return f"postgresql://fde_app:{quote(password, safe='')}@{db.host}:{db.port}/{db.dbname}"


def api_environment(config: DeployConfig, state: State) -> dict[str, str]:
    """The settings `fde_lab.auth` reads, built from the release and the secrets file."""
    env = {
        "OIDC_ISSUER": config.issuer,
        "OIDC_AUDIENCE": config.audience,
        "OIDC_JWKS_URL": config.keys_url,
        "SEED": str(config.seed),
        "RELEASE_ID": config.release,
        "TELEMETRY_DB": str(state.telemetry_db),
    }
    if config.approvals:
        env["APPROVALS_DB"] = str(state.approvals_db)
        env["OPS_STATE_DIR"] = str(state.root)
        env["OPS_WORKER_INTERVAL"] = str(config.worker_interval_seconds)
    if config.database is not None:
        env["DATABASE_URL"] = app_database_url(config, state.secrets()["db_app_password"])
    return env


def run_api(config: DeployConfig, state: State, port: int) -> None:
    import uvicorn

    from ..auth.__main__ import build_app

    os.environ.update(api_environment(config, state))
    uvicorn.run(build_app(), host=config.host, port=port, log_level="warning")


def run_worker(config: DeployConfig, state: State) -> None:
    """Deliver queued effects and escalate overdue cases, every interval, until told to stop.

    These are the Day 6 functions that nothing ran on a schedule until now. The claims ledger is
    the Day 6 stand-in (simulated).
    """
    from ..approval.claims import ClaimsLedger
    from ..approval.worker import deliver_pending
    from ..auth.__main__ import approval_service
    from ..observe.telemetry import Telemetry

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    service = approval_service(str(state.approvals_db), config.seed)
    ledger = ClaimsLedger(state.ledger_db)
    telemetry = Telemetry(state.telemetry_db)
    delivered = escalated = 0
    while True:
        delivered += deliver_pending(service.store, ledger.receive)
        escalated += len(service.escalate_due())
        telemetry.prune(datetime.now(UTC) - TELEMETRY_KEPT)
        write_atomic(
            state.heartbeat(),
            {
                "release": config.release,
                "pid": os.getpid(),
                "at": time.time(),
                "delivered": delivered,
                "escalated": escalated,
            },
        )
        if stop.wait(config.worker_interval_seconds):
            return


def main(argv: list[str] | None = None) -> None:
    from ..airgap.egress import require_guard

    require_guard()
    args = sys.argv[1:] if argv is None else argv
    service, state_dir, release = args[0], Path(args[1]), check_release(args[2])
    state = State(state_dir)
    spec = state.release_spec(release)
    if spec is None:
        raise SystemExit(f"no such release: {release}")
    config = DeployConfig.from_spec(spec)
    if service == "api":
        run_api(config, state, int(args[3]))
    elif service == "worker":
        run_worker(config, state)
    else:
        raise SystemExit(f"unknown service: {service}")


if __name__ == "__main__":
    main()
