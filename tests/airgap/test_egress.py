"""The egress guard: the policy's rules, and the guard refusing in a real process before anything
is sent.

An audit hook cannot be removed once added, so every test that turns the guard on does it in a
child process. Probes go to a documentation address (192.0.2.1) and a name under `.invalid`, so
even a broken guard reaches nothing that answers.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import textwrap

import pytest

from fde_lab.airgap.egress import Policy, PolicyError

ALLOW = {"allow": ["10.20.0.0/16", "fd00:ac3e::/48", "keycloak.acme.internal"]}


@pytest.fixture
def policy() -> Policy:
    return Policy.parse(ALLOW)


def guarded(body: str, allow: dict = ALLOW) -> dict:
    """Run `body` in a child with the guard on. The body fills `out`, which comes back."""
    code = (
        textwrap.dedent(
            f"""
        import json, socket, sys
        from fde_lab.airgap import egress
        egress.install(egress.Policy.parse({allow!r}))
        out = {{}}
        """
        )
        + textwrap.dedent(body)
        + "\nprint(json.dumps(out))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def outcome(expr: str) -> str:
    """Body that records what an expression did: ok, or the exception's class."""
    return textwrap.dedent(
        f"""
        try:
            {expr}
            out["r"] = "ok"
        except Exception as exc:
            out["r"] = type(exc).__name__
        """
    )


class TestPolicyFile:
    def test_networks_and_names_are_read(self, policy):
        assert policy.entries() == ["10.20.0.0/16", "fd00:ac3e::/48", "keycloak.acme.internal"]

    @pytest.mark.parametrize(
        "raw",
        [
            [],
            {"allow": "10.0.0.0/8"},
            {"allow": [], "deny": []},
            {"Allow": []},
            None,
        ],
    )
    def test_a_policy_of_the_wrong_shape_is_refused(self, raw):
        with pytest.raises(PolicyError) as err:
            Policy.parse(raw)
        assert err.value.code == "bad_policy"

    @pytest.mark.parametrize(
        ("entry", "code"),
        [
            ("0.0.0.0/0", "allow_too_broad"),
            ("10.0.0.0/7", "allow_too_broad"),
            ("::/0", "allow_too_broad"),
            ("2001:db8::/31", "allow_too_broad"),
            ("10.20.0.1/16", "bad_network"),  # host bits set: probably a typo for the network
            ("10.20.0.0/33", "bad_network"),
            ("300.1.1.1", "bad_network"),
            ("10.20", "bad_network"),
            ("Keycloak.Acme.Internal", "bad_name"),
            ("*.acme.internal", "bad_name"),
            ("-keycloak.acme.internal", "bad_name"),
            ("keycloak..acme.internal", "bad_name"),
            ("keycloak.acme.internal ", "bad_entry"),
            ("", "bad_entry"),
            (8080, "bad_entry"),
        ],
    )
    def test_entries_that_would_open_too_much_or_mean_nothing_are_refused(self, entry, code):
        with pytest.raises(PolicyError) as err:
            Policy.parse({"allow": [entry]})
        assert err.value.code == code

    def test_the_narrowest_broad_ranges_are_still_accepted(self):
        assert Policy.parse({"allow": ["10.0.0.0/8", "2001:db8::/32", "db1"]}).entries() == [
            "10.0.0.0/8",
            "2001:db8::/32",
            "db1",
        ]

    def test_an_empty_list_is_loopback_only(self):
        assert Policy.parse({"allow": []}) == Policy.loopback_only()


class TestAddresses:
    @pytest.mark.parametrize(
        "addr", ["127.0.0.1", "127.8.9.10", "::1", "10.20.3.4", "fd00:ac3e::5"]
    )
    def test_loopback_and_allowed_networks_pass(self, policy, addr):
        assert policy.address_allowed(addr)

    @pytest.mark.parametrize(
        "addr",
        ["192.0.2.1", "8.8.8.8", "10.21.0.1", "fd00:ac3f::1", "::2", "0.0.0.0"],
    )
    def test_everything_else_is_refused(self, policy, addr):
        assert not policy.address_allowed(addr)

    def test_an_ipv4_address_written_as_ipv6_is_judged_as_ipv4(self, policy):
        assert not policy.address_allowed("::ffff:8.8.8.8")
        assert policy.address_allowed("::ffff:127.0.0.1")
        assert policy.address_allowed("::ffff:10.20.0.9")

    def test_a_zone_id_does_not_change_the_address(self, policy):
        assert not policy.address_allowed("fe80::1%en0")
        assert Policy.parse({"allow": ["fe80::/64"]}).address_allowed("fe80::1%en0")

    @pytest.mark.parametrize("value", ["keycloak.acme.internal", None, 167772161, b"\xff"])
    def test_a_name_or_anything_else_is_not_an_address(self, policy, value):
        assert not policy.address_allowed(value)


class TestLookups:
    @pytest.mark.parametrize(
        "host",
        [None, "", "localhost", "LOCALHOST.", "keycloak.acme.internal", "Keycloak.ACME.internal."],
    )
    def test_loopback_and_listed_names_may_be_looked_up(self, policy, host):
        assert policy.lookup_allowed(host)

    def test_a_name_as_bytes_is_read_as_text(self, policy):
        assert policy.lookup_allowed(b"keycloak.acme.internal")
        assert not policy.lookup_allowed(b"\xffkeycloak")

    @pytest.mark.parametrize(
        "host",
        [
            "telemetry.example.com",
            "acme.internal",
            "evil.keycloak.acme.internal",
            "keycloak.acme.internal.evil.example",
            "192.0.2.1",
            "2130706433",  # 127.0.0.1 as one number: refused, the safe way to be wrong
            "0x7f.1",
        ],
    )
    def test_anything_else_is_refused_before_a_resolver_sees_it(self, policy, host):
        assert not policy.lookup_allowed(host)


class TestConnect:
    def test_unix_sockets_are_local(self, policy):
        assert policy.connect_allowed(socket.AF_UNIX, "/tmp/.s.PGSQL.5432")

    def test_other_families_are_refused(self, policy):
        assert not policy.connect_allowed(9999, ("10.20.0.1", 80))

    @pytest.mark.parametrize("address", [(), "10.20.0.1", None, ("192.0.2.1", 80)])
    def test_malformed_or_outside_addresses_are_refused(self, policy, address):
        assert not policy.connect_allowed(socket.AF_INET, address)

    def test_an_allowed_address_passes(self, policy):
        assert policy.connect_allowed(socket.AF_INET, ("10.20.0.1", 443))
        assert policy.connect_allowed(socket.AF_INET6, ("fd00:ac3e::1", 443, 0, 0))

    def _resolving_to(self, monkeypatch, addresses):
        calls = []

        def fake(host, port, family=0, *args):
            calls.append(host)
            if addresses is None:
                raise socket.gaierror("no such name")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]

        monkeypatch.setattr(socket, "getaddrinfo", fake)
        return calls

    def test_a_listed_name_must_resolve_inside_an_allowed_network(self, policy, monkeypatch):
        self._resolving_to(monkeypatch, ["10.20.0.7"])
        assert policy.connect_allowed(socket.AF_INET, ("keycloak.acme.internal", 443))

    def test_a_listed_name_pointed_at_a_public_address_stays_closed(self, policy, monkeypatch):
        self._resolving_to(monkeypatch, ["10.20.0.7", "93.184.216.34"])
        assert not policy.connect_allowed(socket.AF_INET, ("keycloak.acme.internal", 443))

    def test_a_name_that_does_not_resolve_is_refused(self, policy, monkeypatch):
        self._resolving_to(monkeypatch, None)
        assert not policy.connect_allowed(socket.AF_INET, ("keycloak.acme.internal", 443))
        self._resolving_to(monkeypatch, [])
        assert not policy.connect_allowed(socket.AF_INET, ("keycloak.acme.internal", 443))

    def test_an_unlisted_name_is_never_resolved(self, policy, monkeypatch):
        calls = self._resolving_to(monkeypatch, ["10.20.0.7"])
        assert not policy.connect_allowed(socket.AF_INET, ("telemetry.example.com", 443))
        assert calls == []


class TestTheGuardInAProcess:
    def test_a_connection_outside_the_policy_is_refused_at_once(self):
        out = guarded(
            outcome("socket.create_connection(('192.0.2.1', 9), timeout=5)")
            + "import time\nt = time.monotonic()\n"
            + outcome("socket.create_connection(('192.0.2.1', 9), timeout=5)")
            + "out['seconds'] = time.monotonic() - t\n"
        )
        assert out["r"] == "EgressDenied"
        assert out["seconds"] < 0.5  # refused, not timed out

    def test_the_refusal_is_a_permission_error_so_callers_handle_it_as_a_network_failure(self):
        out = guarded(
            "out['oserror'] = issubclass(egress.EgressDenied, OSError)\n"
            "out['permission'] = issubclass(egress.EgressDenied, PermissionError)\n"
            "try:\n"
            "    socket.create_connection(('192.0.2.1', 9), timeout=5)\n"
            "except OSError as exc:\n"
            "    out['errno'] = exc.errno\n"
        )
        assert out == {"oserror": True, "permission": True, "errno": 13}

    def test_urllib_sees_it_inside_a_url_error(self):
        out = guarded(
            textwrap.dedent(
                """
                import urllib.request, urllib.error
                try:
                    urllib.request.urlopen("http://192.0.2.1:9/", timeout=5)
                except urllib.error.URLError as exc:
                    out["reason"] = type(exc.reason).__name__
                """
            )
        )
        assert out["reason"] == "EgressDenied"

    @pytest.mark.parametrize(
        "expr",
        [
            "socket.getaddrinfo('egress-probe.invalid', 443)",
            "socket.gethostbyname('egress-probe.invalid')",
            "socket.gethostbyname_ex('egress-probe.invalid')",
            "socket.gethostbyaddr('192.0.2.1')",
            "socket.getnameinfo(('192.0.2.1', 80), 0)",
            "socket.create_connection(('egress-probe.invalid', 443), timeout=5)",
            "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('192.0.2.1', 53))",
            "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendmsg([b'x'], [], 0, "
            "('192.0.2.1', 53))",
            "socket.socket(socket.AF_INET6).connect(('::ffff:192.0.2.1', 9))",
            "socket.socket().connect_ex(('192.0.2.1', 9))",
        ],
    )
    def test_lookups_datagrams_and_every_way_to_connect_are_refused(self, expr):
        assert guarded(outcome(expr))["r"] == "EgressDenied"

    def test_asyncio_is_refused_too(self):
        # uvicorn and httpx's async client connect through asyncio.
        out = guarded(
            textwrap.dedent(
                """
                import asyncio
                async def go():
                    await asyncio.wait_for(asyncio.open_connection("192.0.2.1", 9), 5)
                """
            )
            + outcome("asyncio.run(go())")
        )
        assert out["r"] == "EgressDenied"

    def test_loopback_works(self):
        out = guarded(
            textwrap.dedent(
                """
                server = socket.create_server(("127.0.0.1", 0))
                port = server.getsockname()[1]
                socket.create_connection(("127.0.0.1", port), timeout=5).close()
                socket.create_connection(("localhost", port), timeout=5).close()
                out["r"] = "ok"
                """
            )
        )
        assert out["r"] == "ok"

    def test_it_cannot_be_installed_twice_or_widened(self):
        out = guarded(
            outcome("egress.install(egress.Policy.parse({'allow': ['192.0.2.0/24']}))")
            + "out['status'] = egress.status()\n"
            + outcome("socket.create_connection(('192.0.2.1', 9), timeout=5)").replace(
                'out["r"]', 'out["after"]'
            )
        )
        assert out["r"] == "PolicyError"
        assert out["status"]["allow"] == ALLOW["allow"]
        assert out["after"] == "EgressDenied"

    def test_status_is_off_until_installed(self):
        code = "from fde_lab.airgap import egress; print(egress.status())"
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert "'active': False" in result.stdout


class TestKnownGaps:
    """What the guard does not see, pinned so the doc stays true. The network is the control."""

    def test_libpq_opens_its_own_sockets_and_is_not_seen(self):
        out = guarded(
            textwrap.dedent(
                """
                import psycopg
                try:
                    psycopg.connect("host=192.0.2.1 port=9 connect_timeout=1 dbname=x user=x")
                except Exception as exc:
                    out["r"] = type(exc).__name__
                    out["operational"] = isinstance(exc, psycopg.OperationalError)
                """
            )
        )
        # A timeout: libpq sent the packet itself, and the guard never saw it.
        assert out == {"r": "ConnectionTimeout", "operational": True}

    def test_but_psycopg_resolves_a_host_name_in_python_so_that_lookup_is_refused(self):
        out = guarded(
            textwrap.dedent(
                """
                import psycopg
                try:
                    psycopg.connect("host=egress-probe.invalid port=9 connect_timeout=1 user=x")
                except psycopg.OperationalError as exc:
                    out["denied"] = "egress denied" in str(exc)
                """
            )
        )
        assert out == {"denied": True}

    def test_a_child_started_without_site_is_not_guarded(self):
        out = guarded(
            textwrap.dedent(
                """
                import subprocess
                child = (
                    "import socket\\n"
                    "try:\\n"
                    "    socket.create_connection(('192.0.2.1', 9), timeout=1)\\n"
                    "except OSError as exc:\\n"
                    "    print(type(exc).__name__)\\n"
                )
                out["r"] = subprocess.run(
                    [sys.executable, "-S", "-c", child], capture_output=True, text=True
                ).stdout.strip()
                """
            )
        )
        assert out["r"] in ("TimeoutError", "OSError")  # it tried; nothing in it said no


class TestInstalledFromAFile:
    def run(self, tmp_path, policy_text: str | None) -> dict:
        if policy_text is not None:
            (tmp_path / "egress.json").write_text(policy_text)
        code = (
            "import json, socket\n"
            "from fde_lab.airgap import egress\n"
            f"egress.enforce_installed({str(tmp_path)!r})\n"
            f"egress.enforce_installed({str(tmp_path)!r})\n"  # a second call changes nothing
            "out = egress.status()\n"
            "try:\n"
            "    socket.create_connection(('192.0.2.1', 9), timeout=5)\n"
            "except OSError as exc:\n"
            "    out['probe'] = type(exc).__name__\n"
            "print(json.dumps(out))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def test_a_good_file_is_used(self, tmp_path):
        out = self.run(tmp_path, json.dumps(ALLOW))
        assert (out["active"], out["source"], out["allow"]) == (True, "policy_file", ALLOW["allow"])
        assert out["probe"] == "EgressDenied"

    @pytest.mark.parametrize(
        "text", [None, "", "{not json", '{"allow": ["0.0.0.0/0"]}', '{"allow": "x"}', "\xff"]
    )
    def test_a_missing_or_bad_file_falls_back_to_loopback_only(self, tmp_path, text):
        out = self.run(tmp_path, text)
        assert (out["active"], out["source"], out["allow"]) == (
            True,
            "fallback_loopback_only",
            [],
        )
        assert out["probe"] == "EgressDenied"
