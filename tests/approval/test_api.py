"""The approval endpoints over HTTP, with tokens minted by the test identity provider."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from fde_lab.approval.model import Recommendation
from fde_lab.approval.workflow import APPROVED, ApprovalService
from fde_lab.auth.app import create_app

from .conftest import DIRECTOR, TRUSTED, approve

GROUPS = {
    "north": ["acme-um-reviewers-north"],
    "coast": ["acme-um-reviewers-coast"],
    "director": ["acme-medical-directors"],
    "analyst": ["acme-claims-analysts-north"],
    "admin": ["acme-it-admins"],
}


@pytest.fixture
def api(verifier, mint, bearer, store, clock):
    service = ApprovalService(store, TRUSTED.get, clock=clock)
    client = TestClient(create_app(verifier, store=None, approvals=service))

    def headers(who: str, sub: str | None = None) -> dict:
        return bearer(mint(GROUPS[who], sub=sub or f"sub-{who}"))

    return client, service, headers


def decide(client, headers, request_id, **body):
    return client.post(f"/approvals/{request_id}/decision", json=body, headers=headers)


def test_a_reviewer_signs_off_and_the_decision_is_theirs(api):
    client, service, headers = api
    case = service.submit(approve("SYN-R-T-BIG"))
    response = decide(
        client,
        headers("north", "sub-maria"),
        case.request_id,
        decision="approve",
        digest=case.digest,
    )
    assert response.status_code == 200
    assert response.json()["state"] == APPROVED
    with service.store.reading() as conn:
        actor = conn.execute("SELECT actor FROM events WHERE kind = 'decided'").fetchone()[0]
    assert actor == "sub-maria"


def test_the_body_cannot_name_who_decided(api):
    client, service, headers = api
    case = service.submit(approve("SYN-R-T-BIG"))
    response = decide(
        client,
        headers("north"),
        case.request_id,
        decision="approve",
        digest=case.digest,
        decided_by="sub-medical-director",
    )
    assert response.status_code == 422
    assert service.get(DIRECTOR, case.request_id).state == "AWAITING_HUMAN"


@pytest.mark.parametrize(
    "body",
    [
        {"decision": "deny"},
        {"decision": "APPROVE"},
        {"decision": "approve", "digest": "0" * 63},
        {"decision": "approve", "digest": "G" * 64},
        {"decision": "approve", "note": "x" * 501},
        {"digest": "0" * 64},
    ],
)
def test_malformed_decisions_are_refused_before_the_workflow_sees_them(api, body):
    client, service, headers = api
    case = service.submit(approve("SYN-R-T-BIG"))
    full = {"digest": case.digest, **body}
    assert decide(client, headers("north"), case.request_id, **full).status_code == 422


def test_the_queue_is_filtered_by_region(api):
    client, service, headers = api
    service.submit(approve("SYN-R-T-BIG"))
    service.submit(approve("SYN-R-T-COAST"))
    ids = {
        who: [c["request_id"] for c in client.get("/approvals", headers=headers(who)).json()]
        for who in ("north", "coast", "director")
    }
    assert ids == {
        "north": ["SYN-R-T-BIG"],
        "coast": ["SYN-R-T-COAST"],
        "director": ["SYN-R-T-BIG", "SYN-R-T-COAST"],
    }


@pytest.mark.parametrize("who", ["analyst", "admin"])
def test_roles_that_never_decide_get_403_on_every_endpoint(api, who):
    client, service, headers = api
    case = service.submit(approve("SYN-R-T-BIG"))
    h = headers(who)
    assert client.get("/approvals", headers=h).status_code == 403
    assert client.get(f"/approvals/{case.request_id}", headers=h).status_code == 403
    response = decide(client, h, case.request_id, decision="approve", digest=case.digest)
    assert response.status_code == 403


def test_a_hidden_case_and_a_missing_one_get_the_same_404(api):
    client, service, headers = api
    case = service.submit(approve("SYN-R-T-BIG"))
    h = headers("coast")
    responses = [
        client.get(f"/approvals/{case.request_id}", headers=h),
        client.get("/approvals/SYN-R-NOPE", headers=h),
        decide(client, h, case.request_id, decision="approve", digest=case.digest),
        decide(client, h, "SYN-R-NOPE", decision="approve", digest=case.digest),
    ]
    assert {(r.status_code, r.text) for r in responses} == {(404, '{"detail":"not_found"}')}


def test_conflicts_say_which_one(api):
    client, service, headers = api
    old = service.submit(approve("SYN-R-T-BIG"))
    new = service.submit(Recommendation("SYN-R-T-BIG", "CLINICAL_REVIEW", "RED_FLAG_EXPEDITE"))
    h = headers("north")
    stale = decide(client, h, old.request_id, decision="approve", digest=old.digest)
    assert (stale.status_code, stale.json()) == (409, {"detail": "stale_recommendation"})
    assert (
        decide(client, h, new.request_id, decision="reject", digest=new.digest).status_code == 200
    )
    again = decide(client, h, new.request_id, decision="approve", digest=new.digest)
    assert (again.status_code, again.json()) == (409, {"detail": "already_decided"})


def test_without_a_token_nothing_is_served(api):
    client, service, _ = api
    case = service.submit(approve("SYN-R-T-BIG"))
    assert client.get("/approvals").status_code == 401
    assert (
        decide(client, {}, case.request_id, decision="approve", digest=case.digest).status_code
        == 401
    )


def test_the_note_is_stored_and_never_logged(api, caplog):
    client, service, headers = api
    case = service.submit(approve("SYN-R-T-BIG"))
    note = "Patient Amara Okafor, MRI reviewed"
    with caplog.at_level(logging.DEBUG):
        response = decide(
            client,
            headers("north"),
            case.request_id,
            decision="approve",
            digest=case.digest,
            note=note,
        )
    assert response.status_code == 200
    assert note not in caplog.text
    assert "decision recorded: SYN-R-T-BIG approve" in caplog.text
    with service.store.reading() as conn:
        assert note in conn.execute("SELECT data FROM events WHERE kind = 'decided'").fetchone()[0]


def test_without_a_workflow_the_endpoints_do_not_exist(verifier, mint, bearer):
    client = TestClient(create_app(verifier, store=None))
    assert client.get("/approvals", headers=bearer(mint(GROUPS["north"]))).status_code == 404


def test_the_server_serves_approvals_when_a_workflow_file_is_given(tmp_path, monkeypatch):
    from fde_lab.auth.__main__ import build_app

    monkeypatch.setenv("APPROVALS_DB", str(tmp_path / "approvals.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    paths = {route.path for route in build_app().routes}
    assert {"/approvals", "/approvals/{request_id}", "/approvals/{request_id}/decision"} <= paths
    monkeypatch.delenv("APPROVALS_DB")
    assert "/approvals" not in {route.path for route in build_app().routes}
