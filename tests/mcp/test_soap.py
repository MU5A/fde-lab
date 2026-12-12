"""The legacy client: read actions only, escaped input, strict parsing, a cap, bounded retries."""

from __future__ import annotations

import threading
import time
import xml.etree.ElementTree as ET

import pytest

from fde_lab.mcp.legacy import (
    CLM_NS,
    READ_ACTIONS,
    SOAP_NS,
    WRITE_ACTIONS,
    LegacyClaims,
    envelope,
    fault,
)
from fde_lab.mcp.soap import (
    MAX_RESPONSE_BYTES,
    ActionNotAllowed,
    DirectTransport,
    InvalidResponse,
    LegacyBusy,
    LegacyFault,
    LegacyNotFound,
    LegacyUnavailable,
    SoapClient,
    parse_response,
    request_envelope,
)


class Scripted:
    """A transport that answers from a list and records what it was sent."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.sent: list[tuple[str, bytes]] = []

    def post(self, action: str, body: bytes):
        self.sent.append((action, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def ok(action="GetPreAuth") -> tuple[int, bytes]:
    return 200, envelope(f"<clm:{action}Response/>")


BUSY = (500, fault("Server.Busy", "Too many concurrent requests"))


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def __call__(self) -> float:
        return self.now


def client_with(transport, **kw) -> tuple[SoapClient, FakeClock]:
    clock = FakeClock()
    return SoapClient(transport, sleep=clock.sleep, clock=clock, **kw), clock


class TestOnlyReads:
    @pytest.mark.parametrize("action", WRITE_ACTIONS + ("DeleteMember", "getpreauth", ""))
    def test_anything_but_a_read_is_refused_before_the_network(self, action):
        transport = Scripted([])
        client, _ = client_with(transport)
        with pytest.raises(ActionNotAllowed):
            client.call(action, {"REQ_ID": "SYN-R-000001"})
        assert transport.sent == []
        assert client.stats.refused == 1

    def test_a_write_through_the_client_changes_nothing_on_the_platform(self, legacy):
        client = SoapClient(DirectTransport(legacy))
        for action in WRITE_ACTIONS:
            with pytest.raises(ActionNotAllowed):
                client.call(action, {"REQ_ID": "SYN-R-000001", "STAT_CD": "D"})
        assert legacy.writes == [] and legacy.calls == []

    def test_the_read_actions_are_exactly_the_three(self):
        assert READ_ACTIONS == ("GetPreAuth", "GetMember", "ListPreAuth")
        assert not set(READ_ACTIONS) & set(WRITE_ACTIONS)


class TestEscaping:
    def test_a_value_cannot_close_its_element(self):
        value = "SYN-R-000001</clm:REQ_ID><clm:STAT_CD>D</clm:STAT_CD><clm:REQ_ID>x"
        root = ET.fromstring(request_envelope("GetPreAuth", {"REQ_ID": value}))
        op = root.find(f"{{{SOAP_NS}}}Body/{{{CLM_NS}}}GetPreAuth")
        assert [c.tag for c in op] == [f"{{{CLM_NS}}}REQ_ID"]
        assert op[0].text == value

    def test_the_platform_sees_one_parameter_holding_the_whole_value(self, legacy):
        seen = {}

        def capture(action, params):
            seen.update(params)
            return None

        legacy.respond = capture
        with pytest.raises(LegacyNotFound):
            SoapClient(DirectTransport(legacy)).call("GetPreAuth", {"REQ_ID": "a<b>&c"})
        assert seen == {"REQ_ID": "a<b>&c"}


class TestParsing:
    def test_a_good_answer(self):
        answer = parse_response("GetPreAuth", ok()[1])
        assert answer.tag == f"{{{CLM_NS}}}GetPreAuthResponse"

    @pytest.mark.parametrize(
        "code, error",
        [
            ("Server.Busy", LegacyBusy),
            ("Client.NotFound", LegacyNotFound),
            ("Client.Malformed", LegacyFault),
            ("Server.Error", LegacyFault),
        ],
    )
    def test_faults_are_named(self, code, error):
        with pytest.raises(error):
            parse_response("GetPreAuth", fault(code, "x"))

    @pytest.mark.parametrize(
        "body",
        [
            b"",
            b"not xml",
            b"<a/>",
            envelope("<clm:GetMemberResponse/>"),  # the answer to another action
            envelope("<clm:GetPreAuthResponse/><clm:GetPreAuthResponse/>"),  # two answers
            envelope(""),  # no answer
            ok()[1].replace(SOAP_NS.encode(), b"urn:other"),  # not a SOAP envelope
            ok()[1][:-10],  # cut off
        ],
    )
    def test_anything_else_is_refused(self, body):
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", body)

    def test_a_body_inside_something_other_than_an_envelope(self):
        body = (
            f'<x xmlns:soap="{SOAP_NS}" xmlns:clm="{CLM_NS}">'
            "<soap:Body><clm:GetPreAuthResponse/></soap:Body></x>"
        ).encode()
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", body)

    def test_a_good_answer_with_an_error_status_is_refused(self):
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", ok()[1], 500)

    def test_a_document_type_declaration_is_refused_even_a_harmless_one(self):
        # SOAP 1.1 forbids a DTD. Refusing it does not depend on the parser's own limits.
        body = b'<?xml version="1.0"?><!DOCTYPE x>' + ok()[1].split(b"?>", 1)[1]
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", body)

    def test_entity_expansion_is_refused_quickly(self):
        entities = "".join(
            f'<!ENTITY {chr(98 + i)} "' + f"&{chr(97 + i)};" * 10 + '">' for i in range(8)
        )
        body = (
            f'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa">{entities}]>'
            f'<soap:Envelope xmlns:soap="{SOAP_NS}"><soap:Body>&i;</soap:Body></soap:Envelope>'
        ).encode()
        start = time.perf_counter()
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", body)
        assert time.perf_counter() - start < 0.5

    def test_an_external_entity_is_refused(self):
        body = (
            b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><x>&e;</x>'
        )
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", body)

    def test_an_oversized_answer_is_refused_before_parsing(self):
        body = ok()[1].replace(b"<soap:Body>", b"<soap:Body>" + b" " * MAX_RESPONSE_BYTES)
        with pytest.raises(InvalidResponse):
            parse_response("GetPreAuth", body)

    def test_an_answer_just_under_the_limit_is_read(self):
        padding = b" " * (MAX_RESPONSE_BYTES - len(ok()[1]))
        body = ok()[1].replace(b"<soap:Body>", b"<soap:Body>" + padding)
        assert len(body) == MAX_RESPONSE_BYTES
        parse_response("GetPreAuth", body)


class TestRetries:
    def test_a_busy_platform_is_retried_with_growing_waits(self):
        transport = Scripted([BUSY, BUSY, ok()])
        client, clock = client_with(transport, retries=2, backoff=0.1)
        client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert len(transport.sent) == 3
        assert clock.slept == [0.1, 0.2]
        assert (client.stats.busy, client.stats.retries, client.stats.sent) == (2, 2, 3)

    def test_retries_are_bounded(self):
        transport = Scripted([BUSY] * 10)
        client, _ = client_with(transport, retries=2)
        with pytest.raises(LegacyBusy):
            client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert len(transport.sent) == 3

    def test_no_retry_that_would_pass_the_deadline(self):
        transport = Scripted([BUSY] * 10)
        client, clock = client_with(transport, retries=5, backoff=1.0, deadline=2.5)
        with pytest.raises(LegacyBusy):
            client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert clock.slept == [1.0]  # a second wait of 2.0 would end at 3.0, past 2.5
        assert len(transport.sent) == 2

    @pytest.mark.parametrize("answer", [(502, b"<html>Bad gateway</html>"), (503, b"")])
    def test_a_gateway_error_page_is_retried(self, answer):
        transport = Scripted([answer, ok()])
        client, _ = client_with(transport)
        client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert len(transport.sent) == 2

    def test_a_gateway_error_page_that_persists_is_unavailable(self):
        transport = Scripted([(502, b"<html>Bad gateway</html>")] * 3)
        client, _ = client_with(transport)
        with pytest.raises(LegacyUnavailable):
            client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})

    def test_a_failed_connection_is_retried(self):
        transport = Scripted([LegacyUnavailable(), ok()])
        client, _ = client_with(transport)
        client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert len(transport.sent) == 2

    @pytest.mark.parametrize(
        "answer, error",
        [
            ((500, fault("Client.NotFound", "x")), LegacyNotFound),
            ((500, fault("Server.Error", "x")), LegacyFault),
            ((200, b"garbage"), InvalidResponse),
        ],
    )
    def test_other_failures_are_not_retried(self, answer, error):
        transport = Scripted([answer, ok()])
        client, _ = client_with(transport)
        with pytest.raises(error):
            client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert len(transport.sent) == 1


class TestCap:
    def test_never_more_calls_in_flight_than_the_cap(self, dataset):
        legacy = LegacyClaims(dataset, max_in_flight=3, latency=0.03)
        client = SoapClient(DirectTransport(legacy), max_in_flight=3, deadline=10.0)
        gate = threading.Barrier(24)
        errors = []

        def one(i: int) -> None:
            gate.wait()
            try:
                client.call("GetPreAuth", {"REQ_ID": f"SYN-R-{i + 1:06d}"})
            except Exception as exc:  # noqa: BLE001 (any failure is a test failure)
                errors.append(exc)

        threads = [threading.Thread(target=one, args=(i,)) for i in range(24)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert legacy.peak_in_flight == 3
        assert [o for _, o in legacy.calls] == ["ok"] * 24

    def test_a_slot_is_given_back_after_a_failure(self):
        transport = Scripted([(200, b"garbage"), ok()])
        client, _ = client_with(transport, max_in_flight=1, deadline=0.01)
        with pytest.raises(InvalidResponse):
            client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})  # would wait forever otherwise

    def test_waiting_for_a_slot_ends_at_the_deadline(self):
        client = SoapClient(Scripted([]), max_in_flight=1, deadline=0.05)
        client._slots.acquire()
        start = time.perf_counter()
        with pytest.raises(LegacyBusy):
            client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
        assert time.perf_counter() - start < 1.0


def test_calls_are_counted_per_thread(legacy):
    client = SoapClient(DirectTransport(legacy))
    client.call("GetPreAuth", {"REQ_ID": "SYN-R-000001"})
    seen = []
    worker = threading.Thread(target=lambda: seen.append(client.sent_by_this_thread()))
    worker.start()
    worker.join()
    assert client.sent_by_this_thread() == 1 and seen == [0]
