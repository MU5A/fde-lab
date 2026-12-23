"""The auth bridge API.

Status codes: 401 when the token cannot be trusted, 403 when the caller lacks the role for an
endpoint, 404 for an id that does not exist or that the caller may not see, 409 when an approval
case is not in a state the decision applies to, and 503 when the identity provider's keys cannot
be fetched.

A resource the caller may not read is reported exactly like one that does not exist, so a
caller cannot probe which ids are real. Day 2 returned 403 for these and said so as a known
limit. Day 3 moves row filtering into the database, where a hidden row is simply absent, so the
two cases can no longer be told apart and the limit is closed.
"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from ..approval.workflow import ApprovalService, NotAllowed, NotFound, WorkflowError
from ..datagen import generate_all
from ..datagen.acl import can_read, can_read_request
from ..observe.health import NotPermitted, visible
from ..observe.middleware import HttpTelemetry
from ..observe.telemetry import Telemetry
from ..pii.proxy import PiiBlocked
from ..retrieval.assistant import Assistant
from ..retrieval.guard import PermissionLeak
from .tokens import Identity, KeyServiceUnavailable, RoleError, TokenError, TokenVerifier


class DataStore(Protocol):
    """What the API needs from storage. Every call is made on behalf of a caller."""

    def list_documents(self, user: Identity) -> list[dict]: ...
    def get_document(self, user: Identity, doc_id: str) -> dict | None: ...
    def get_request(self, user: Identity, request_id: str) -> dict | None: ...
    def list_users(self, user: Identity) -> list[dict]: ...


@dataclass(frozen=True)
class Store:
    """The dataset in memory, filtered in Python by the access oracle."""

    users: list[dict]
    documents: list[dict]
    documents_by_id: dict[str, dict]
    requests_by_id: dict[str, dict]
    members_by_id: dict[str, dict]

    @classmethod
    def generate(cls, seed: int = 42) -> Store:
        with tempfile.TemporaryDirectory() as tmp:
            data = generate_all(seed, Path(tmp))
        return cls(
            users=data["users"],
            documents=data["documents"],
            documents_by_id={d["doc_id"]: d for d in data["documents"]},
            requests_by_id={r["request_id"]: r for r in data["requests"]},
            members_by_id={m["member_id"]: m for m in data["members"]},
        )

    def list_documents(self, user: Identity) -> list[dict]:
        return [d for d in self.documents if can_read(user.as_user(), d)]

    def get_document(self, user: Identity, doc_id: str) -> dict | None:
        doc = self.documents_by_id.get(doc_id)
        return doc if doc is not None and can_read(user.as_user(), doc) else None

    def get_request(self, user: Identity, request_id: str) -> dict | None:
        req = self.requests_by_id.get(request_id)
        if req is None:
            return None
        member = self.members_by_id[req["member_id"]]
        return req if can_read_request(user.as_user(), member) else None

    def list_users(self, user: Identity) -> list[dict]:
        return self.users if user.role == "admin" else []


log = logging.getLogger(__name__)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


class SearchRequest(AskRequest):
    k: int = Field(5, ge=1, le=10)


class DecisionRequest(BaseModel):
    """A person's decision. Who decided comes from the token, so the body may not say."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject", "request_info"]
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    note: str | None = Field(None, max_length=500)


def create_app(
    verifier: TokenVerifier,
    store: DataStore,
    assistant: Assistant | None = None,
    approvals: ApprovalService | None = None,
    release: str | None = None,
    telemetry: Telemetry | None = None,
    health: Callable[[], dict] | None = None,
    running: Callable[[], dict] | None = None,
) -> FastAPI:
    app = FastAPI(title="fde-lab auth bridge")
    if telemetry is not None:
        app.add_middleware(HttpTelemetry, telemetry=telemetry)
    bearer = HTTPBearer(auto_error=False)

    def current_user(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> Identity:
        if credentials is None:
            raise HTTPException(401, "missing_token", headers={"WWW-Authenticate": "Bearer"})
        return identify(request, credentials.credentials)

    def identify(request: Request, token: str) -> Identity:
        try:
            user = verifier.identity(token)
        except TokenError as exc:
            raise HTTPException(401, exc.code, headers={"WWW-Authenticate": "Bearer"}) from exc
        except RoleError as exc:
            raise HTTPException(403, exc.code) from exc
        except KeyServiceUnavailable as exc:
            raise HTTPException(503, "identity_provider_unavailable") from exc
        request.state.tenant = user.region  # for telemetry: the region, never who the caller is
        return user

    @app.get("/healthz")
    def healthz() -> dict:
        # The release lets a deploy tell its own process from whatever else answers on the port.
        # It says nothing about whether tokens or the database work; the deploy's smoke test does.
        return {"status": "ok"} if release is None else {"status": "ok", "release": release}

    @app.get("/whoami")
    def whoami(user: Identity = Depends(current_user)) -> dict:
        return {
            "subject": user.subject,
            "username": user.username,
            "role": user.role,
            "region": user.region,
        }

    @app.get("/documents")
    def list_documents(user: Identity = Depends(current_user)) -> list[dict]:
        return store.list_documents(user)

    @app.get("/documents/{doc_id}")
    def get_document(doc_id: str, user: Identity = Depends(current_user)) -> dict:
        doc = store.get_document(user, doc_id)
        if doc is None:
            raise HTTPException(404, "not_found")
        return doc

    @app.get("/requests/{request_id}")
    def get_request(request_id: str, user: Identity = Depends(current_user)) -> dict:
        req = store.get_request(user, request_id)
        if req is None:
            raise HTTPException(404, "not_found")
        return req

    @app.get("/admin/users")
    def admin_users(user: Identity = Depends(current_user)) -> list[dict]:
        if user.role != "admin":
            raise HTTPException(403, "forbidden")
        return store.list_users(user)

    if assistant is not None:

        def fail_closed(exc: PermissionLeak) -> HTTPException:
            # Ids only. The text that should not have been returned is never logged or sent.
            log.error("retrieval returned unreadable passages: %s", exc.chunk_ids)
            return HTTPException(500, "retrieval_failed_closed")

        # Both take the question in the body, never the URL: questions may name a patient, and
        # URLs end up in access logs, proxy logs and browser history.
        @app.post("/search")
        def search(body: SearchRequest, user: Identity = Depends(current_user)) -> list[dict]:
            try:
                passages = assistant.search(user, body.question, body.k)
            except PermissionLeak as exc:
                raise fail_closed(exc) from exc
            return [
                {
                    "chunk_id": p.chunk_id,
                    "doc_id": p.doc_id,
                    "doc_type": p.doc_type,
                    "title": p.title,
                    "text": p.text,
                }
                for p in passages
            ]

        @app.post("/ask")
        def ask(body: AskRequest, user: Identity = Depends(current_user)) -> dict:
            try:
                answer = assistant.ask(user, body.question)
            except PermissionLeak as exc:
                raise fail_closed(exc) from exc
            except PiiBlocked as exc:
                # The proxy refused to send identifier-shaped text to the model. Kinds only.
                log.error("pii guard failed closed: %s", exc.kinds)
                raise HTTPException(500, "pii_guard_failed_closed") from exc
            return {
                "answer": answer.text,
                "sources": [
                    {"doc_id": s.doc_id, "chunk_id": s.chunk_id, "title": s.title}
                    for s in answer.sources
                ],
            }

    if health is not None:

        @app.get("/ops/health")
        def ops_health(user: Identity = Depends(current_user)) -> dict:
            if user.role not in ("admin", "medical_director", "reviewer"):
                raise HTTPException(403, "forbidden")
            try:
                return visible(health(), user.role, user.region)
            except NotPermitted as exc:
                raise HTTPException(403, "forbidden") from exc
            except (sqlite3.Error, OSError) as exc:
                log.error("health records could not be read: %s", type(exc).__name__)
                raise HTTPException(503, "health_unavailable") from exc

        if running is not None:
            from ..handoff.page import add_page

            add_page(app, identify, health, running)

    if approvals is not None:

        def refused(exc: WorkflowError) -> HTTPException:
            if isinstance(exc, NotAllowed):
                return HTTPException(403, exc.code)
            if isinstance(exc, NotFound):
                return HTTPException(404, "not_found")
            return HTTPException(409, exc.code)

        @app.get("/approvals")
        def approval_queue(user: Identity = Depends(current_user)) -> list[dict]:
            try:
                return [case.public() for case in approvals.queue(user)]
            except WorkflowError as exc:
                raise refused(exc) from exc

        @app.get("/approvals/{request_id}")
        def approval_case(request_id: str, user: Identity = Depends(current_user)) -> dict:
            try:
                return approvals.get(user, request_id).public()
            except WorkflowError as exc:
                raise refused(exc) from exc

        @app.post("/approvals/{request_id}/decision")
        def decide(
            request_id: str, body: DecisionRequest, user: Identity = Depends(current_user)
        ) -> dict:
            try:
                case = approvals.decide(user, request_id, body.decision, body.digest, body.note)
            except WorkflowError as exc:
                raise refused(exc) from exc
            # The note may hold clinical text, so it is stored with the decision and never logged.
            log.info("decision recorded: %s %s", request_id, body.decision)
            return case.public()

    return app
