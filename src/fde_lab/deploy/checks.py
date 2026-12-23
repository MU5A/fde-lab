"""Checks before, during and after a deploy.

`/healthz` answering 200 proves very little. Measured on this code before this module existed: a
server started with an unreachable issuer answers `/healthz` with 200 and every real request with
401, and a second server started on a busy port exits while the first one keeps answering. So
readiness requires our own process to be alive and the answer to name the release, and a release
is accepted only after a smoke test that signs in as real (synthetic) users and checks one thing
each role may do and one thing it may not, against the Day 1 access oracle.
"""

from __future__ import annotations

import json
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from ..airgap.egress import EgressDenied
from ..auth.realm import API_CLIENT, password_for
from ..datagen.acl import can_read_request
from ..observe.health import worker_silence_limit
from .config import DeployConfig
from .process import Started
from .state import State, read_json


class CheckFailed(RuntimeError):
    """A check failed. `code` is fixed text; `detail` carries status codes and names, no secrets."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def http(
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    form: dict | None = None,
    timeout: float = 5.0,
) -> tuple[int, object]:
    headers = {}
    data = None
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        return status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return status, None


# -- preflight --------------------------------------------------------------------------------


def _unreachable(what: str, exc: BaseException) -> str:
    """On an air-gapped host, "unreachable" because the egress policy refused it is a different
    fix from a server that is down: the operator adds the host to `--allow`, not a ticket."""
    if isinstance(exc, EgressDenied) or isinstance(getattr(exc, "reason", None), EgressDenied):
        return f"{what}_blocked_by_egress_policy"
    return f"{what}_unreachable"


def identity_provider(config: DeployConfig) -> None:
    """The issuer must answer, name itself exactly as configured, and publish a signing key.

    A trailing slash or http for https in the issuer makes every token fail the issuer check,
    while the server itself starts and reports healthy.
    """
    try:
        status, body = http("GET", f"{config.issuer}/.well-known/openid-configuration")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise CheckFailed(_unreachable("issuer", exc), type(exc).__name__) from exc
    if status != 200 or not isinstance(body, dict):
        raise CheckFailed("issuer_unreachable", f"status {status}")
    if body.get("issuer") != config.issuer:
        raise CheckFailed("issuer_mismatch", "discovery names a different issuer")
    try:
        status, keys = http("GET", config.keys_url)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise CheckFailed(_unreachable("keys", exc), type(exc).__name__) from exc
    usable = [
        k
        for k in (keys or {}).get("keys", [])
        if isinstance(k, dict) and k.get("kty") == "RSA" and k.get("use", "sig") == "sig"
    ]
    if status != 200 or not usable:
        raise CheckFailed("no_signing_keys", f"status {status}")


# -- readiness --------------------------------------------------------------------------------


def wait_ready(config: DeployConfig, started: Started, port: int) -> float:
    """Wait until our process answers for its release. Returns the seconds it took.

    Fails at once if our process exits, instead of waiting out the timeout while whatever else
    holds the port answers.
    """
    begin = time.monotonic()
    deadline = begin + config.ready_timeout_seconds
    url = f"http://{config.host}:{port}/healthz"
    while True:
        code = started.exited()
        if code is not None:
            raise CheckFailed("process_exited", f"exit code {code}")
        try:
            status, body = http("GET", url, timeout=1.0)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            status, body = None, None
        if status == 200 and isinstance(body, dict):
            if body.get("release") == config.release:
                # Answered as our release; confirm it was our process and not one about to die.
                if started.exited() is None:
                    return time.monotonic() - begin
            else:
                raise CheckFailed("another_server_answers", "healthz names a different release")
        if time.monotonic() > deadline:
            raise CheckFailed("not_ready", f"no answer in {config.ready_timeout_seconds:.0f}s")
        time.sleep(0.05)


def answers(config: DeployConfig, port: int, timeout: float = 5.0) -> bool:
    """Whether anything answers `/healthz` as this release, asked once."""
    try:
        status, body = http("GET", f"http://{config.host}:{port}/healthz", timeout=timeout)
    except OSError:
        return False
    return status == 200 and isinstance(body, dict) and body.get("release") == config.release


def heartbeat_fresh(config: DeployConfig, state: State) -> bool:
    """The recorded worker wrote its heartbeat within the time health allows it (Day 13)."""
    beat, record = read_json(state.heartbeat()), state.running("worker")
    if beat is None or record is None or beat.get("pid") != record["pid"]:
        return False
    return time.time() - beat["at"] <= worker_silence_limit(config.worker_interval_seconds)


def wait_heartbeat(config: DeployConfig, heartbeat: Path, started: Started) -> float:
    """The worker is ready once it has finished a round as this release."""
    begin = time.monotonic()
    deadline = begin + config.ready_timeout_seconds
    while True:
        code = started.exited()
        if code is not None:
            raise CheckFailed("process_exited", f"worker exit code {code}")
        try:
            beat = json.loads(heartbeat.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            beat = None
        if beat and beat.get("release") == config.release and beat.get("pid") == started.pid:
            return time.monotonic() - begin
        if time.monotonic() > deadline:
            raise CheckFailed("worker_not_ready")
        time.sleep(0.05)


# -- smoke ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SmokePlan:
    """Who signs in and what each must and must not be able to read, from the Day 1 oracle."""

    admin: dict
    reviewer: dict
    analyst: dict
    own_request: str
    other_request: str
    analyst_request: str


@cache
def smoke_plan(seed: int) -> SmokePlan:
    from ..datagen import generate_all

    with tempfile.TemporaryDirectory() as tmp:
        data = generate_all(seed, Path(tmp))
    users = data["users"]
    members = {m["member_id"]: m for m in data["members"]}
    admin = next(u for u in users if u["role"] == "admin")
    reviewer = next(u for u in users if u["role"] == "reviewer")
    analyst = next(u for u in users if u["role"] == "claims_analyst")

    def first(predicate) -> str:
        return next(r["request_id"] for r in data["requests"] if predicate(members[r["member_id"]]))

    return SmokePlan(
        admin=admin,
        reviewer=reviewer,
        analyst=analyst,
        own_request=first(lambda m: can_read_request(reviewer, m)),
        other_request=first(lambda m: not can_read_request(reviewer, m)),
        analyst_request=first(lambda m: m["region"] == analyst["region"]),
    )


def token_for(config: DeployConfig, user: dict) -> str:
    status, body = http(
        "POST",
        config.tokens_url,
        form={
            "grant_type": "password",
            "client_id": API_CLIENT,
            "username": user["username"],
            "password": password_for(user["user_id"]),
        },
        timeout=20,
    )
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        raise CheckFailed("no_token", f"{user['username']} status {status}")
    return body["access_token"]


def _role(body: object) -> object:
    return body.get("role") if isinstance(body, dict) else None


def smoke(config: DeployConfig, port: int) -> list[str]:
    """Run every check, then fail with all that failed. Returns the names of the checks run."""
    names, failed = smoke_results(config, port)
    if failed:
        raise CheckFailed("smoke_failed", "; ".join(failed))
    return names


def smoke_results(config: DeployConfig, port: int) -> tuple[list[str], list[str]]:
    """(checks run, failures with the status each got). Tokens come from `config`'s issuer."""
    plan = smoke_plan(config.seed)
    base = f"http://{config.host}:{port}"
    admin = token_for(config, plan.admin)
    reviewer = token_for(config, plan.reviewer)
    analyst = token_for(config, plan.analyst)
    checks: list[tuple[str, tuple[str, str], dict, int, object]] = [
        ("no_token_is_refused", ("GET", "/whoami"), {}, 401, None),
        ("admin_signs_in_as_admin", ("GET", "/whoami"), {"token": admin}, 200, "admin"),
        ("reviewer_signs_in_as_reviewer", ("GET", "/whoami"), {"token": reviewer}, 200, "reviewer"),
        (
            "reviewer_reads_own_region",
            ("GET", f"/requests/{plan.own_request}"),
            {"token": reviewer},
            200,
            None,
        ),
        (
            "reviewer_cannot_read_other_region",
            ("GET", f"/requests/{plan.other_request}"),
            {"token": reviewer},
            404,
            None,
        ),
        (
            "analyst_cannot_read_requests",
            ("GET", f"/requests/{plan.analyst_request}"),
            {"token": analyst},
            404,
            None,
        ),
        ("only_admin_lists_users", ("GET", "/admin/users"), {"token": reviewer}, 403, None),
    ]
    if config.approvals:
        checks.append(
            ("approvals_queue_served", ("GET", "/approvals"), {"token": reviewer}, 200, None)
        )
    if config.database is not None:
        checks.append(
            (
                "search_served",
                ("POST", "/search"),
                {"token": reviewer, "body": {"question": "prior authorization policy"}},
                200,
                None,
            )
        )
    failed = []
    for name, (method, path), kwargs, want_status, want_role in checks:
        try:
            status, body = http(method, base + path, **kwargs)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            failed.append(f"{name} ({type(exc).__name__})")
            continue
        if status != want_status:
            failed.append(f"{name} (got {status})")
        elif want_role is not None and _role(body) != want_role:
            failed.append(f"{name} (wrong role)")
    return [name for name, *_ in checks], failed
