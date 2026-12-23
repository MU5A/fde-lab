"""Per-tenant health, from the workflow's records first and telemetry second.

Every signal is one of four states. `ok`, `warn` and `critical` are judgements. `not_enough_data`
is the refusal to make one, and it is always shown: a page that turns "we cannot tell" into green
is how a tenant stays broken for a week.

A tenant is as healthy as its worst signal. Nothing is averaged across tenants, because one broken
region out of three moves an average less than a normal week does.

The limits below are choices for this lab. Two come from the Day 1 plan (a third for overrides,
and 0 approvals at or above the threshold without a person). `REJECTED` was set after seeing that
25 to 31 percent of answers per region are refused by the Day 12 checks in normal running, so it
describes this model on these notes and would be set again for any other.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..approval.audit import audit
from ..approval.store import ApprovalStore
from ..approval.workflow import AWAITING, stamp
from ..datagen.pools import REGIONS
from .telemetry import Telemetry, is_failure

OK, WARN, CRITICAL, UNKNOWN = "ok", "warn", "critical", "not_enough_data"
RANK = {OK: 0, UNKNOWN: 1, WARN: 2, CRITICAL: 3}

WINDOW = timedelta(days=14)  # the plan's "first fortnight"
MIN_CALLS = 20
MIN_DECISIONS = 10
FAILURES = (0.05, 0.20)  # share of attempts with no answer: warn above, critical above
REJECTED = (0.40, 0.60)  # share of answers the checks refused
LATENCY_P95 = (2.0, 10.0)  # seconds, failures and timeouts included
OVERRIDE_LIMIT = 1 / 3
UNMEASURED = 0.05  # share of cases with no telemetry
ESCALATION_GRACE = timedelta(minutes=5)
DELIVERY_GRACE = timedelta(minutes=10)
HTTP_ERRORS = (0.01, 0.05)

# What agreeing with a recommendation looks like. A route that only says "a person should look"
# recommends no outcome, so nothing a person then decides can override it.
AGREES = {"APPROVE_RECOMMENDED": "approve", "NEEDS_INFO": "request_info"}


@dataclass(frozen=True)
class Signal:
    name: str
    status: str
    value: float | int | None
    n: int  # how many observations the value rests on
    detail: str = ""

    def public(self) -> dict:
        value = round(self.value, 4) if isinstance(self.value, float) else self.value
        return {
            "name": self.name,
            "status": self.status,
            "value": value,
            "n": self.n,
            "detail": self.detail,
        }


def worst(statuses) -> str:
    """One tenant's status: its worst judged signal. The ones not judged are listed beside it."""
    seen = set(statuses)
    judged = seen - {UNKNOWN}
    return max(judged, key=RANK.__getitem__) if judged else UNKNOWN


def overall(statuses) -> str:
    """For a set of tenants, one that cannot be judged keeps the whole from being called ok."""
    return max(statuses, key=RANK.__getitem__, default=UNKNOWN)


def percentile(values: list[float], q: float) -> float:
    """Nearest rank: the smallest value with at least `q` of the values at or below it."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def wilson_low(hits: int, n: int, z: float = 1.96) -> float:
    """The lower end of the 95 percent Wilson interval for a proportion."""
    if n == 0:
        return 0.0
    p = hits / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - spread) / (1 + z * z / n)


def _graded(name: str, hits: int, n: int, limits: tuple[float, float], minimum: int) -> Signal:
    if n < minimum:
        return Signal(name, UNKNOWN, None, n, f"fewer than {minimum}")
    share = hits / n
    status = CRITICAL if share > limits[1] else WARN if share > limits[0] else OK
    return Signal(name, status, share, n)


def override_signal(overrides: int, n: int) -> Signal:
    """Critical only when the evidence rules out a rate at or below the limit."""
    if n < MIN_DECISIONS:
        return Signal("overrides", UNKNOWN, None, n, f"fewer than {MIN_DECISIONS}")
    rate = overrides / n
    if wilson_low(overrides, n) > OVERRIDE_LIMIT:
        return Signal("overrides", CRITICAL, rate, n)
    if rate > OVERRIDE_LIMIT:
        return Signal("overrides", WARN, rate, n, "above a third, but the sample could be chance")
    return Signal("overrides", OK, rate, n)


def traffic_signal(current: int, previous: int) -> Signal:
    if current == 0 and previous >= MIN_CALLS:
        return Signal("traffic", CRITICAL, 0, previous, "silent; the window before was not")
    if current == 0:
        return Signal("traffic", UNKNOWN, 0, previous, "no cases")
    if previous >= MIN_CALLS and current < previous / 2:
        return Signal("traffic", WARN, current, previous, "less than half the window before")
    return Signal("traffic", OK, current, previous)


@dataclass(frozen=True)
class _Workflow:
    current: dict[str, set[str]]  # tenant -> request ids opened in the window
    previous: Counter
    overrides: Counter
    decisions: Counter
    late_reviewer: Counter  # overdue and still with reviewers: nothing escalated them
    late_director: Counter
    undelivered: Counter
    region: dict[str, str]


def _read_workflow(store: ApprovalStore, now: datetime, window: timedelta) -> _Workflow:
    since, before = stamp(now - window), stamp(now - 2 * window)
    current: dict[str, set[str]] = defaultdict(set)
    previous, overrides, decisions = Counter(), Counter(), Counter()
    late_reviewer, late_director, undelivered = Counter(), Counter(), Counter()
    region: dict[str, str] = {}
    with store.reading() as conn:
        conn.execute("BEGIN")  # one snapshot, so the tables agree with each other
        for c in conn.execute("SELECT * FROM cases"):
            tenant = region[c["request_id"]] = c["region"]
            if since <= c["opened_at"] <= stamp(now):
                current[tenant].add(c["request_id"])
            elif before <= c["opened_at"] < since:
                previous[tenant] += 1
            # A stuck case is stuck however long ago it opened, so the window does not apply.
            if c["state"] == AWAITING and c["due_at"] is not None:
                with_reviewer = c["assignee_role"] == "reviewer"
                if with_reviewer and c["due_at"] < stamp(now - ESCALATION_GRACE):
                    late_reviewer[tenant] += 1
                elif not with_reviewer and c["due_at"] < stamp(now):
                    late_director[tenant] += 1
        # The route a decision was made on is the last one recorded before it. The case row holds
        # the latest, which a later recommendation may have replaced.
        shown: dict[str, str] = {}
        for e in conn.execute("SELECT * FROM events ORDER BY seq"):
            data = json.loads(e["data"])
            if "route" in data:
                shown[e["request_id"]] = data["route"]
            elif e["kind"] == "decided" and since <= e["at"] <= stamp(now):
                agreed = AGREES.get(shown.get(e["request_id"], ""))
                if agreed is not None:
                    decisions[region[e["request_id"]]] += 1
                    overrides[region[e["request_id"]]] += data["decision"] != agreed
        for row in conn.execute(
            "SELECT request_id FROM outbox WHERE delivered_at IS NULL AND created_at < ?",
            (stamp(now - DELIVERY_GRACE),),
        ):
            undelivered[region[row["request_id"]]] += 1
    return _Workflow(
        current,
        previous,
        overrides,
        decisions,
        late_reviewer,
        late_director,
        undelivered,
        region,
    )


def _backlog(name: str, count: int, status: str, detail: str) -> Signal:
    return Signal(name, status if count else OK, count, count, detail if count else "")


def _model_signals(rows: list) -> list[Signal]:
    attempts = [r for r in rows if r["called"] or is_failure(r["code"])]
    failed = sum(is_failure(r["code"]) for r in attempts)
    answered = [r for r in attempts if not is_failure(r["code"])]
    # Timeouts are the slowest calls there are. Leaving failures out makes an outage look fast.
    seconds = [r["seconds"] for r in rows if r["called"]]
    signals = [
        _graded("model_failures", failed, len(attempts), FAILURES, MIN_CALLS),
        # Of the calls that answered, or an outage would hide a drop in quality.
        _graded(
            "answers_rejected",
            sum(r["code"] != "" for r in answered),
            len(answered),
            REJECTED,
            MIN_CALLS,
        ),
    ]
    if len(seconds) < MIN_CALLS:
        latency = Signal("latency_p95", UNKNOWN, None, len(seconds), f"fewer than {MIN_CALLS}")
    else:
        p95 = percentile(seconds, 0.95)
        status = CRITICAL if p95 > LATENCY_P95[1] else WARN if p95 > LATENCY_P95[0] else OK
        latency = Signal("latency_p95", status, p95, len(seconds))
    return [*signals, latency]


def _coverage(opened: set[str], measured: set[str]) -> Signal:
    if not opened:
        return Signal("unmeasured_cases", UNKNOWN, None, 0, "no cases")
    missing = len(opened - measured)
    share = missing / len(opened)
    status = CRITICAL if share > UNMEASURED else WARN if missing else OK
    return Signal("unmeasured_cases", status, share, len(opened))


def _audit_signals(problems: list[str], region: dict[str, str]) -> tuple[Counter, int]:
    """(problems per tenant, problems naming a request the workflow has never seen)."""
    per_tenant: Counter = Counter()
    unattributed = 0
    for problem in problems:
        request_id = problem.split(":", 1)[1].split("/", 1)[0]
        if request_id in region:
            per_tenant[region[request_id]] += 1
        else:
            unattributed += 1
    return per_tenant, unattributed


def worker_silence_limit(interval: float) -> float:
    """Seconds without a heartbeat after which the worker counts as stopped."""
    return max(3 * interval, 30.0)


def _platform(
    telemetry_rows: tuple[list, int],
    unattributed: int,
    heartbeat: dict | None,
    interval: float | None,
    now: datetime,
    api_answers: bool | None,
) -> list[Signal]:
    http, dropped = telemetry_rows
    errors = sum(r["status"] >= 500 for r in http)
    signals = [
        _graded("http_errors", errors, len(http), HTTP_ERRORS, MIN_CALLS),
        _backlog("telemetry_dropped", dropped, WARN, "rows could not be written"),
        _backlog("audit_unattributed", unattributed, CRITICAL, "effects with no case behind them"),
    ]
    if interval is not None:  # None: no worker is expected here
        limit = worker_silence_limit(interval)
        age = None if heartbeat is None else now.timestamp() - heartbeat["at"]
        if age is None:
            signals.append(Signal("worker", CRITICAL, None, 0, "no heartbeat"))
        else:
            status = CRITICAL if age > limit else OK
            signals.append(Signal("worker", status, float(age), 1, "seconds since its last round"))
    if api_answers is not None:  # None: nobody asked, or nothing is meant to serve
        detail = "" if api_answers else "nothing answers as the release that should serve"
        signals.append(Signal("api", OK if api_answers else CRITICAL, None, 1, detail))
    return signals


def health(
    store: ApprovalStore,
    telemetry: Telemetry,
    now: datetime,
    *,
    window: timedelta = WINDOW,
    ledger: list[dict] | None = None,
    heartbeat: dict | None = None,
    worker_interval: float | None = None,
    api_answers: bool | None = None,
) -> dict:
    """The whole report: one block per tenant, one for what all tenants share."""
    work = _read_workflow(store, now, window)
    per_tenant, unattributed = _audit_signals(
        audit(store, ledger or [], drained=False), work.region
    )
    calls: dict[str, list] = defaultdict(list)
    since = stamp(now - window)
    with telemetry.reading() as conn:
        measured = {r["request_id"] for r in conn.execute("SELECT request_id FROM model_calls")}
        for r in conn.execute(
            "SELECT * FROM model_calls WHERE at >= ? AND at <= ?", (since, stamp(now))
        ):
            calls[r["tenant"]].append(r)
        http = conn.execute(
            "SELECT status FROM http_requests WHERE at >= ? AND at <= ?", (since, stamp(now))
        ).fetchall()
        dropped = conn.execute(
            "SELECT coalesce(sum(rows), 0) FROM dropped WHERE at >= ?", (since,)
        ).fetchone()[0]

    tenants = []
    for tenant in REGIONS:
        signals = [
            traffic_signal(len(work.current[tenant]), work.previous[tenant]),
            *_model_signals(calls[tenant]),
            _coverage(work.current[tenant], measured),
            override_signal(work.overrides[tenant], work.decisions[tenant]),
            _backlog(
                "not_escalated", work.late_reviewer[tenant], CRITICAL, "overdue, not escalated"
            ),
            _backlog(
                "overdue_with_directors", work.late_director[tenant], WARN, "past the deadline"
            ),
            _backlog("undelivered", work.undelivered[tenant], CRITICAL, "decided, not sent"),
            _backlog("audit_problems", per_tenant[tenant], CRITICAL, "see the Day 6 audit"),
        ]
        tenants.append(_block({"tenant": tenant}, signals))
    shared = _platform((http, dropped), unattributed, heartbeat, worker_interval, now, api_answers)
    platform = _block({}, shared)
    return {
        "generated_at": stamp(now),
        "window_days": window.total_seconds() / 86400,
        "status": overall([platform["status"], *(t["status"] for t in tenants)]),
        "platform": platform,
        "tenants": tenants,
    }


def _block(head: dict, signals: list[Signal]) -> dict:
    # Without traffic, an empty backlog says nothing about whether the service works.
    silent = any(s.name == "traffic" and s.status == UNKNOWN for s in signals)
    status = worst(s.status for s in signals)
    if silent and status == OK:
        status = UNKNOWN
    return {
        **head,
        "status": status,
        "not_judged": [s.name for s in signals if s.status == UNKNOWN],
        "signals": [s.public() for s in signals],
    }


class NotPermitted(Exception):
    """This role does not read service health."""


def visible(report: dict, role: str, region: str) -> dict:
    """The part of the report a caller may read.

    Administrators run the service and medical directors answer for every region, so they see all
    of it. A reviewer sees their own region. The overall status is worked out again from what is
    left: the original would tell a reviewer that some other region is in trouble.
    """
    if role in ("admin", "medical_director") and region == "*":
        return report
    if role == "reviewer" and region in REGIONS:
        tenants = [t for t in report["tenants"] if t["tenant"] == region]
        shared = {k: report[k] for k in ("generated_at", "window_days")}
        return {**shared, "status": overall(t["status"] for t in tenants), "tenants": tenants}
    raise NotPermitted
