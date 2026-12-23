"""Run the auth bridge: `python -m fde_lab.auth`.

Environment:
  OIDC_ISSUER    expected `iss` claim (default: the local Keycloak realm)
  OIDC_AUDIENCE  expected `aud` claim (default: fde-lab-api)
  OIDC_JWKS_URL  where to fetch signing keys (default: derived from the issuer)
  DATABASE_URL   Postgres connection as the fde_app role. Unset means the in-memory store, and
                 /search and /ask are only served when this is set.
  APPROVALS_DB   SQLite file for the approval workflow. Unset means /approvals is not served.
  TELEMETRY_DB   SQLite file for request timings. Unset means none are kept.
  OPS_STATE_DIR  the deployment's state directory. Set, with OPS_WORKER_INTERVAL (seconds), it
                 serves /ops/health and the operations page, /admin, from the records there.
  HOST, PORT     bind address (default: 127.0.0.1:8000)
  RELEASE_ID     reported by /healthz, so a deploy can tell its own process from another
"""

from __future__ import annotations

import os

import uvicorn

from ..observe.telemetry import Telemetry
from .app import Store, create_app
from .tokens import TokenVerifier, jwks_key_resolver


def guarded_model(seed: int, model=None):
    """The model behind the PII proxy. Every model call the server makes goes through it.

    The model defaults to the extractive stand-in.

    Simulated: the name roster comes from the generator. At a customer it is loaded from the
    member and staff directories, inside the same trust boundary as the proxy.
    """
    from ..datagen.generate import make_members, make_users
    from ..pii.detect import Roster
    from ..pii.proxy import PiiProxy
    from ..retrieval.assistant import extractive_model

    roster = Roster.from_dataset(make_members(seed, 2000), make_users(seed))
    return PiiProxy(model or extractive_model, roster)


def approval_service(path: str, seed: int):
    """The approval workflow, with request facts looked up from the generated dataset.

    Simulated: at a customer the lookup reads the claims platform, not a generator.
    """
    import tempfile
    from pathlib import Path

    from ..approval.model import lookup_from_dataset
    from ..approval.store import ApprovalStore
    from ..approval.workflow import ApprovalService
    from ..datagen import generate_all

    with tempfile.TemporaryDirectory() as tmp:
        lookup = lookup_from_dataset(generate_all(seed, Path(tmp)))
    return ApprovalService(ApprovalStore(path), lookup.get)


def ops_health(state_dir: str, worker_interval: float):
    """The health report of the deployment this process belongs to, read when asked."""
    from datetime import UTC, datetime
    from pathlib import Path

    from ..deploy.state import State
    from ..observe.__main__ import read_health

    state = State(Path(state_dir))
    return lambda: read_health(state, worker_interval, datetime.now(UTC))


def ops_running(state_dir: str):
    """What the deployment's state directory says runs, read when asked."""
    from pathlib import Path

    from ..deploy.state import State
    from ..handoff.page import deployment

    state = State(Path(state_dir))
    return lambda: deployment(state)


def build_app():
    issuer = os.environ.get("OIDC_ISSUER", "http://localhost:8080/realms/acme")
    audience = os.environ.get("OIDC_AUDIENCE", "fde-lab-api")
    jwks_url = os.environ.get("OIDC_JWKS_URL", f"{issuer}/protocol/openid-connect/certs")
    verifier = TokenVerifier(issuer, audience, jwks_key_resolver(jwks_url))
    seed = int(os.environ.get("SEED", "42"))
    approvals_db = os.environ.get("APPROVALS_DB")
    approvals = approval_service(approvals_db, seed) if approvals_db else None
    release = os.environ.get("RELEASE_ID") or None
    telemetry_db = os.environ.get("TELEMETRY_DB")
    telemetry = Telemetry(telemetry_db) if telemetry_db else None
    state_dir = os.environ.get("OPS_STATE_DIR")
    interval = float(os.environ.get("OPS_WORKER_INTERVAL", "2"))
    health = ops_health(state_dir, interval) if state_dir else None
    extras = {
        "approvals": approvals,
        "release": release,
        "telemetry": telemetry,
        "health": health,
        "running": ops_running(state_dir) if state_dir else None,
    }
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        from ..db.session import make_pool
        from ..db.store import PgStore
        from ..retrieval.assistant import Assistant
        from ..retrieval.pg import PgRetriever

        model = guarded_model(seed)
        pool = make_pool(database_url)
        assistant = Assistant(PgRetriever(pool), model)
        return create_app(verifier, PgStore(pool), assistant, **extras)
    return create_app(verifier, Store.generate(seed), **extras)


def main() -> None:
    uvicorn.run(
        build_app(),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )


if __name__ == "__main__":
    main()
