"""The operations page: who may see it, what it says when half of it is broken, and hostile text."""

from __future__ import annotations

import json
import re
import sqlite3
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from fde_lab.auth.app import Store, create_app
from fde_lab.auth.tokens import KeyServiceUnavailable, TokenVerifier
from fde_lab.deploy.state import State
from fde_lab.handoff import page
from fde_lab.observe.telemetry import Telemetry
from support import AUDIENCE, ISSUER

ADMIN = ["acme-it-admins"]
HOSTILE = "<script>alert(1)</script><img src=x onerror=alert(2)>\"'"


def block(*signals: tuple[str, str]) -> dict:
    return {
        "status": "ok",
        "signals": [
            {"name": n, "status": s, "value": 1.5, "n": 3, "detail": f"about {n}"}
            for n, s in signals
        ],
    }


def report(status="ok", platform=(("worker", "ok"),), tenant=(("traffic", "ok"),)) -> dict:
    return {
        "status": status,
        "platform": block(*platform),
        "tenants": [{"tenant": "north", **block(*tenant)}],
    }


def running(**changes) -> dict:
    entry = {
        "at": 1_792_600_000.0,
        "release": "r1",
        "outcome": "deployed",
        "serving": "r1",
        "downtime_s": 0.6,
    }
    entry.update(changes.pop("last", {}))
    return {"current": "r1", "api": "r1", "worker": "r1", "recent": [entry], **changes}


@pytest.fixture(scope="module")
def data_store():
    return Store.generate(42)


@pytest.fixture
def serve(verifier, data_store):
    def _serve(health=report, state=running, verify=verifier, **extras):
        app = create_app(verify, data_store, health=health, running=state, **extras)
        return TestClient(app, raise_server_exceptions=False)

    return _serve


@pytest.fixture
def show(serve, mint):
    """Post an administrator's token and return the page."""

    def _show(**kwargs):
        return serve(**kwargs).post("/admin", data={"token": mint(ADMIN)})

    return _show


class Tags(HTMLParser):
    def __init__(self, text: str):
        super().__init__()
        self.seen: list[tuple[str, dict]] = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.seen.append((tag, dict(attrs)))


class TestWhoMaySee:
    def test_the_first_page_shows_a_form_and_nothing_about_the_deployment(self, serve):
        response = serve().get("/admin")
        assert response.status_code == 200
        assert "r1" not in response.text and "worker" not in response.text

    def test_an_administrator_sees_the_deployment(self, show):
        response = show()
        assert response.status_code == 200
        assert "Should serve" in response.text and "traffic" in response.text

    @pytest.mark.parametrize(
        "groups",
        [
            ["acme-um-reviewers-north"],
            ["acme-medical-directors"],
            ["acme-claims-analysts-north"],
        ],
    )
    def test_nobody_else_does(self, serve, mint, groups):
        response = serve().post("/admin", data={"token": mint(groups)})
        assert response.status_code == 403
        assert "traffic" not in response.text and "Should serve" not in response.text

    @pytest.mark.parametrize(
        ("token", "status", "code"),
        [
            ({"aud": "another"}, 401, "wrong_audience"),
            ({"groups": ["wiki"]}, 403, "no_role"),
        ],
    )
    def test_a_refused_token_says_why(self, serve, mint, token, status, code):
        response = serve().post("/admin", data={"token": mint(**{"groups": ADMIN, **token})})
        assert response.status_code == status
        assert code in response.text and "traffic" not in response.text

    def test_a_token_in_the_url_or_a_header_is_not_enough(self, serve, mint, bearer):
        client = serve()
        token = mint(ADMIN)
        assert client.post(f"/admin?token={token}").status_code == 400
        assert client.post("/admin", headers=bearer(token)).status_code == 400
        assert "traffic" not in client.get(f"/admin?token={token}", headers=bearer(token)).text

    def test_keys_that_cannot_be_fetched_are_503(self, serve, mint):
        def no_keys(_token):
            raise KeyServiceUnavailable("down")

        client = serve(verify=TokenVerifier(ISSUER, AUDIENCE, no_keys))
        response = client.post("/admin", data={"token": mint(ADMIN)})
        assert response.status_code == 503
        assert "identity_provider_unavailable" in response.text

    def test_it_is_not_served_without_a_deployment(self, verifier, data_store):
        client = TestClient(create_app(verifier, data_store, health=report))
        assert client.get("/admin").status_code == 404


class TestTheBody:
    def test_two_tokens_are_refused(self, serve, mint):
        response = serve().post("/admin", data={"token": [mint(ADMIN), mint(ADMIN)]})
        assert response.status_code == 400

    def test_json_is_refused(self, serve, mint):
        assert serve().post("/admin", json={"token": mint(ADMIN)}).status_code == 400

    def test_a_form_body_sent_as_another_type_is_refused(self, serve, mint):
        """Only what the page's own form sends counts."""
        body = f"token={mint(ADMIN)}"
        plain = {"Content-Type": "text/plain"}
        assert serve().post("/admin", content=body, headers=plain).status_code == 400

    @pytest.mark.parametrize("token", ["", "   "])
    def test_a_blank_token_asks_for_one(self, serve, token):
        response = serve().post("/admin", data={"token": token})
        assert (response.status_code, "Paste a token." in response.text) == (400, True)

    def test_a_large_body_is_refused_before_it_is_read_whole(self, serve, mint):
        sent = []

        def chunks():
            yield f"token={mint(ADMIN)}&x=".encode()
            for _ in range(100):
                sent.append(1)
                yield b"a" * 1024

        form = {"Content-Type": "application/x-www-form-urlencoded"}
        response = serve().post("/admin", content=chunks(), headers=form)
        assert response.status_code == 400

    def test_a_body_just_over_the_limit_is_refused_and_one_at_it_is_not(self, serve, mint):
        token = mint(ADMIN)
        form = {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}
        start = f"token={token}&x="
        for size, status in ((page.MAX_BODY, 200), (page.MAX_BODY + 1, 400)):
            body = start + "a" * (size - len(start))
            assert serve().post("/admin", content=body, headers=form).status_code == status


class TestNothingLeaksOrRuns:
    def test_the_token_is_not_in_the_answer_or_a_cookie(self, serve, mint):
        for token in (mint(ADMIN), mint(["wiki"]), "not-a-token-at-all"):
            response = serve().post("/admin", data={"token": token})
            assert token not in response.text
            assert "set-cookie" not in response.headers

    def test_every_answer_forbids_scripts_framing_and_caching(self, serve, mint):
        client = serve()
        answers = [
            client.get("/admin"),
            client.post("/admin", data={"token": mint(ADMIN)}),
            client.post("/admin", data={"token": "x"}),
        ]
        for response in answers:
            policy = response.headers["content-security-policy"]
            assert policy.startswith("default-src 'none'; style-src 'sha256-")
            assert "frame-ancestors 'none'" in policy and "form-action 'self'" in policy
            assert "base-uri 'none'" in policy
            assert "script" not in policy and "unsafe" not in policy
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["referrer-policy"] == "no-referrer"

    def test_the_policy_allows_exactly_the_style_on_the_page(self, serve):
        """A wrong hash would leave the page unstyled in a browser and pass every other test."""
        import base64
        import hashlib

        response = serve().get("/admin")
        style = re.search(r"<style>(.*?)</style>", response.text, re.S)[1]
        digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
        assert f"'sha256-{digest}'" in response.headers["content-security-policy"]
        assert not [a for _, a in Tags(response.text).seen if "style" in a]

    def test_text_from_records_is_never_markup(self, show):
        bad = report(platform=((HOSTILE, "critical"),), tenant=((HOSTILE, HOSTILE),))
        bad["tenants"][0]["tenant"] = HOSTILE
        last = {"release": HOSTILE, "outcome": HOSTILE, "serving": HOSTILE, "downtime_s": HOSTILE}
        state = running(current=HOSTILE, api=HOSTILE, worker=HOSTILE, last=last)
        response = show(health=lambda: bad, state=lambda: state)
        assert response.status_code == 200
        tags = {tag for tag, _ in Tags(response.text).seen}
        assert not tags & {"script", "img", "a", "iframe"}
        assert response.text.count("&lt;script&gt;") >= 9

    def test_neither_a_refusal_nor_the_runbook_is_markup(self, monkeypatch):
        """Both are our own text today. The page does not rely on that."""
        from fde_lab.handoff.runbook import Entry

        assert b"<script>" not in page.sign_in(HOSTILE).body
        entry = Entry("x", HOSTILE, ("worker_null",), "", HOSTILE)
        monkeypatch.setattr(page, "find", lambda _code: entry)
        from datetime import UTC, datetime

        shown = page.render(report(), running(worker=None), datetime.now(UTC)).body
        assert shown.count(b"&lt;script&gt;") == 2 and b"<script>" not in shown


class TestWhatItSays:
    def test_a_healthy_deployment_needs_nothing(self, show):
        assert "What to do" not in show().text

    def test_a_critical_signal_brings_its_runbook_entry_once(self, show):
        sick = report(
            "critical", platform=(("worker", "critical"),), tenant=(("undelivered", "critical"),)
        )
        text = show(health=lambda: sick).text
        assert text.count("<h3>The worker has stopped or hangs</h3>") == 1
        assert "fde_lab.deploy up --config" in text
        assert text.index("What to do") < text.index("<h2>Release</h2>")

    def test_a_warning_brings_its_entry_too(self, show):
        slow = report("warn", tenant=(("latency_p95", "warn"),))
        assert "A signal about the work" in show(health=lambda: slow).text

    @pytest.mark.parametrize("outcome", ["deployed", "unchanged", "worker_restarted"])
    def test_a_deploy_that_went_well_asks_for_nothing(self, show, outcome):
        text = show(state=lambda: running(last={"outcome": outcome})).text
        assert "What to do" not in text and outcome in text

    def test_not_enough_data_is_shown_and_is_not_ok(self, show):
        quiet = report("not_enough_data", tenant=(("traffic", "not_enough_data"),))
        text = show(health=lambda: quiet).text
        assert "Overall: <span class='s dim'>not enough data" in text
        assert "What to do" not in text

    def test_a_worker_that_is_not_running_brings_its_entry(self, show):
        text = show(state=lambda: running(worker=None)).text
        assert "The worker has stopped or hangs" in text

    @pytest.mark.parametrize("error", [sqlite3.DatabaseError("x"), OSError("y")])
    def test_unreadable_health_is_critical_and_the_rest_is_still_shown(self, show, error):
        def broken():
            raise error

        text = show(health=broken).text
        assert "Overall: <span class='s critical'>" in text
        assert "Health cannot read its records" in text and "Should serve" in text

    @pytest.mark.parametrize("error", [PermissionError("x"), json.JSONDecodeError("x", "{", 0)])
    def test_an_unreadable_state_is_critical_and_health_is_still_shown(self, show, error):
        def broken():
            raise error

        text = show(state=broken).text
        assert "Overall: <span class='s critical'>" in text
        assert "The state directory cannot be read" in text and "traffic" in text

    def test_only_the_latest_deploy_asks_for_action(self, show):
        state = running(last={"outcome": "rolled_back"})
        assert "A new release was refused" in show(state=lambda: state).text
        state["recent"].insert(0, running()["recent"][0])
        assert "A new release was refused" not in show(state=lambda: state).text

    def test_a_code_without_an_entry_says_so(self, show):
        state = running(last={"outcome": "brand_new_code"})
        assert "The runbook has no entry for this code" in show(state=lambda: state).text


class TestDeployment:
    def test_it_reads_the_last_ten_newest_first_and_nothing_secret(self, tmp_path):
        state = State(tmp_path / "s")
        state.prepare()
        secret = state.secrets()["db_app_password"]
        for i in range(12):
            state.append_history(
                {"release": f"r{i}", "outcome": "deployed", "serving": f"r{i}", "extra": "kept out"}
                | {"timings": {"downtime_s": i}}
            )
        state.set_current("r11", "digest")
        seen = page.deployment(state)
        assert [e["release"] for e in seen["recent"]] == [f"r{i}" for i in range(11, 1, -1)]
        assert seen["recent"][0]["downtime_s"] == 11
        assert (seen["current"], seen["api"], seen["worker"]) == ("r11", None, None)
        assert secret not in json.dumps(seen) and "kept out" not in json.dumps(seen)

    def test_an_empty_state_directory(self, tmp_path):
        assert page.deployment(State(tmp_path))["recent"] == []


def test_the_page_is_measured_by_route_without_the_token(serve, mint, tmp_path):
    telemetry = Telemetry(tmp_path / "t.db")
    token = mint(ADMIN)
    serve(telemetry=telemetry).post("/admin", data={"token": token})
    with telemetry.reading() as conn:
        rows = [tuple(r)[2:6] for r in conn.execute("SELECT * FROM http_requests")]
    assert rows == [("*", "POST", "/admin", 200)]
