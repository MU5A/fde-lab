"""Request telemetry and `/ops/health` over HTTP, the command line, and a real deployment."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from fde_lab.auth.app import Store, create_app
from fde_lab.observe.__main__ import main
from fde_lab.observe.telemetry import Telemetry

GROUPS = {
    "north": ["acme-um-reviewers-north"],
    "director": ["acme-medical-directors"],
    "analyst": ["acme-claims-analysts-north"],
    "admin": ["acme-it-admins"],
}


@pytest.fixture(scope="module")
def data_store():
    return Store.generate(42)


@pytest.fixture
def api(world, verifier, mint, bearer, data_store):
    for i in range(20):
        world.handled(f"north-{i}")
        world.submit(f"coast-{i}")
    app = create_app(verifier, data_store, telemetry=world.telemetry, health=world.report)

    @app.get("/boom")
    def boom():
        raise RuntimeError("planted")

    client = TestClient(app, raise_server_exceptions=False)
    return client, lambda who: bearer(mint(GROUPS[who]))


def http_rows(world) -> list[tuple]:
    with world.telemetry.reading() as conn:
        return [
            (r["tenant"], r["method"], r["route"], r["status"])
            for r in conn.execute("SELECT * FROM http_requests ORDER BY seq")
        ]


class TestRequestTelemetry:
    def test_the_route_is_kept_and_the_path_is_not(self, api, world):
        client, as_ = api
        client.get("/requests/SYN-R-000001", headers=as_("north"))
        client.get("/whoami", headers=as_("admin"))
        client.get("/whoami")
        client.get("/wp-admin/SYN-R-000001")
        client.get("/boom")
        rows = http_rows(world)
        assert rows[0][:3] == ("north", "GET", "/requests/{request_id}")
        assert rows[1:] == [
            ("*", "GET", "/whoami", 200),
            ("unknown", "GET", "/whoami", 401),
            ("unknown", "GET", "unmatched", 404),
            ("unknown", "GET", "/boom", 500),
        ]

    def test_an_invented_method_is_not_stored(self, api, world):
        client, _ = api
        client.request("OKAFOR", "/whoami")
        assert http_rows(world)[0][1] == "other"

    def test_telemetry_that_cannot_be_written_changes_no_answer(
        self, tmp_path, verifier, mint, bearer, data_store
    ):
        broken = Telemetry(tmp_path / "missing" / "t.db")
        client = TestClient(create_app(verifier, data_store, telemetry=broken))
        response = client.get("/whoami", headers=bearer(mint(GROUPS["admin"])))
        assert (response.status_code, response.json()["role"]) == (200, "admin")


class TestOpsHealth:
    def test_who_sees_what(self, api):
        client, as_ = api
        for who in ("admin", "director"):
            body = client.get("/ops/health", headers=as_(who)).json()
            assert [t["tenant"] for t in body["tenants"]] == ["north", "coast", "central"]
            assert body["status"] == "critical"
        body = client.get("/ops/health", headers=as_("north")).json()
        assert ([t["tenant"] for t in body["tenants"]], body["status"]) == (["north"], "ok")
        assert client.get("/ops/health", headers=as_("analyst")).status_code == 403
        assert client.get("/ops/health").status_code == 401

    @pytest.mark.parametrize("error", [sqlite3.OperationalError("x"), FileNotFoundError("x")])
    def test_records_that_cannot_be_read_are_a_503(self, verifier, mint, bearer, data_store, error):
        def broken():
            raise error

        client = TestClient(create_app(verifier, data_store, health=broken))
        response = client.get("/ops/health", headers=bearer(mint(GROUPS["admin"])))
        assert (response.status_code, response.json()) == (503, {"detail": "health_unavailable"})
        analyst = client.get("/ops/health", headers=bearer(mint(GROUPS["analyst"])))
        assert analyst.status_code == 403

    def test_without_records_there_is_no_endpoint(self, verifier, mint, bearer, data_store):
        client = TestClient(create_app(verifier, data_store))
        assert client.get("/ops/health", headers=bearer(mint(GROUPS["admin"]))).status_code == 404


class TestTheCommand:
    @pytest.fixture
    def config(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text('state_dir = "state"\nissuer = "http://127.0.0.1:1/realms/acme"\n')
        return str(path)

    def run(self, capsys, *argv) -> tuple[int, dict]:
        code = main(list(argv))
        return code, json.loads(capsys.readouterr().out)

    def test_no_records_is_not_healthy_and_creates_nothing(self, config, tmp_path, capsys):
        for command in ("health", "usage"):
            code, body = self.run(capsys, command, "--config", config)
            assert (code, body["error"]) == (3, "records_unreadable")
        assert not (tmp_path / "state").exists()

    def test_half_the_records_is_not_healthy_either(self, config, tmp_path, capsys):
        from fde_lab.approval.store import ApprovalStore
        from fde_lab.deploy.state import State

        state = State(tmp_path / "state")
        state.prepare()
        ApprovalStore(state.approvals_db)
        for command in ("health", "usage"):
            code, body = self.run(capsys, command, "--config", config)
            assert (code, body["error"]) == (3, "records_unreadable")
        assert not state.telemetry_db.exists()

    def test_a_bad_configuration_is_named(self, tmp_path, capsys):
        code, body = self.run(capsys, "health", "--config", str(tmp_path / "none.toml"))
        assert (code, body["error"]) == (3, "config_not_found")

    def test_the_exit_code_follows_the_status(self, config, tmp_path, capsys):
        from fde_lab.approval.store import ApprovalStore
        from fde_lab.deploy.state import State, write_atomic

        state = State(tmp_path / "state")
        state.prepare()
        ApprovalStore(state.approvals_db)
        with Telemetry(state.telemetry_db).reading():
            pass
        code, body = self.run(capsys, "health", "--config", config)
        assert (code, body["status"]) == (2, "critical")  # no heartbeat
        write_atomic(state.heartbeat(), {"at": datetime.now(UTC).timestamp()})
        code, body = self.run(capsys, "health", "--config", config)
        assert code == 3 and [t["status"] for t in body["tenants"]] == ["not_enough_data"] * 3

    def test_usage_refuses_a_backwards_range(self, config, tmp_path, capsys):
        from fde_lab.approval.store import ApprovalStore
        from fde_lab.deploy.state import State

        state = State(tmp_path / "state")
        state.prepare()
        ApprovalStore(state.approvals_db)
        with Telemetry(state.telemetry_db).reading():
            pass
        code, body = self.run(capsys, "usage", "--config", config)
        assert (code, body["time_saved"], body["cost"]) == (0, "not_computed", "not_computed")
        code, body = self.run(
            capsys, "usage", "--config", config, "--minutes-per-review", "30", "10"
        )
        assert (code, body["error"]) == (3, "bad_assumption")

    @pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "ten", "91"])
    def test_a_window_that_makes_no_sense_is_refused(self, config, value):
        with pytest.raises(SystemExit):
            main(["health", "--config", config, "--days", value])
