"""Triage one request with the local model, ending in an answer the Day 6 workflow reads.

The pieces, in order:

1. The note goes through the Day 5 PII proxy. The model only ever sees the masked note.
2. The model answers four small questions about it (`facts.py`), and code checks the answer.
3. The gold routing rules run on those note facts plus the facts the model is never asked about:
   procedure, plan, whether the member is active, spend so far, cost and urgency. Those come from
   the system of record (simulated here by the generated dataset).
4. The route and reason are written as the JSON the Day 6 workflow parses. Its sign-off gate still
   reads cost and authorization from the system of record, so nothing here can loosen it.

Any failure (model down, PII left after masking, an answer that fails a check) gives an empty
answer, which the workflow records as `MODEL_OUTPUT_INVALID`: a person reviews the request.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from ..datagen.reference import PLANS, PROCEDURES
from ..datagen.rules import RoutingInput, route
from ..pii.detect import Roster, normalise
from ..pii.proxy import PiiBlocked, PiiProxy
from .client import ModelUnavailable, Reply
from .facts import MAX_DAYS, SCHEMA, SYSTEM, InvalidFacts, NoteFacts, parse_facts

# (system prompt, user prompt, output schema) -> reply
Chat = Callable[[str, str, dict], Reply]

_PROCEDURES = {p.code: p for p in PROCEDURES}
_PLANS = {p.plan_id: p for p in PLANS}


@dataclass(frozen=True)
class RecordFacts:
    """What the system of record says about a request. The model is never asked for these."""

    request_id: str
    procedure_code: str
    plan_id: str
    member_active: bool
    ytd_spend: int
    cost_estimate: int
    urgency: str


def record_facts_from_dataset(data: dict) -> dict[str, RecordFacts]:
    """Simulated: at a customer these come from the claims platform and the member directory."""
    members = {m["member_id"]: m for m in data["members"]}
    out = {}
    for r in data["requests"]:
        m = members[r["member_id"]]
        term = m["term_date"]
        active = term is None or date.fromisoformat(term) >= date.fromisoformat(r["requested_date"])
        out[r["request_id"]] = RecordFacts(
            r["request_id"],
            r["procedure_code"],
            m["plan_id"],
            active,
            m["ytd_spend"],
            r["cost_estimate"],
            r["urgency"],
        )
    return out


@dataclass(frozen=True)
class Outcome:
    request_id: str
    output: str  # what the workflow's submit_model_output receives; "" means a person reviews
    error: str = ""  # why the model's answer was not used, as a code
    facts: NoteFacts | None = None
    raw: str = ""  # the model's reply as the model wrote it, before placeholders are restored
    seconds: float = 0.0
    eval_count: int = 0
    eval_ns: int = 0
    model_called: bool = True
    prompt_count: int = 0


def _route(record: RecordFacts, facts: NoteFacts):
    return route(
        RoutingInput(
            procedure=_PROCEDURES[record.procedure_code],
            plan=_PLANS[record.plan_id],
            member_active=record.member_active,
            ytd_spend=record.ytd_spend,
            cost_estimate=record.cost_estimate,
            urgency=record.urgency,
            therapy_days=facts.therapy_days,
            red_flag=facts.red_flag,
            docs_complete=facts.docs_complete,
        )
    )


# Two sets of note facts that every rule reading the note answers differently: the first stops at
# missing documents, the second never does. If both give the same routing, a rule that reads only
# the system of record decided it, and nothing the model could say would change it.
_STOPS_AT_DOCUMENTS = NoteFacts(therapy_days=0, red_flag=False, docs_complete=False)
_PASSES_EVERY_NOTE_RULE = NoteFacts(therapy_days=MAX_DAYS, red_flag=False, docs_complete=True)


def decided_by_record(record: RecordFacts) -> bool:
    """The route does not depend on the note, so the model is not called."""
    return _route(record, _STOPS_AT_DOCUMENTS) == _route(record, _PASSES_EVERY_NOTE_RULE)


def recommend(record: RecordFacts, facts: NoteFacts) -> str:
    """The gold rules on trusted record facts plus checked note facts, as workflow JSON."""
    routing = _route(record, facts)
    return json.dumps(
        {"request_id": record.request_id, "route": routing.route, "reason": routing.reason}
    )


class Triage:
    def __init__(self, chat: Chat, roster: Roster, records: dict[str, RecordFacts]):
        self._chat = chat
        self._roster = roster
        self._records = records

    def __call__(self, request_id: str, note: str) -> Outcome:
        record = self._records.get(request_id)
        if record is None:
            return Outcome(request_id, "", "unknown_request")
        if decided_by_record(record):
            return Outcome(request_id, recommend(record, _STOPS_AT_DOCUMENTS), model_called=False)
        replies: list[Reply] = []

        def model(prompt: str) -> str:
            reply = self._chat(SYSTEM, prompt, SCHEMA)
            replies.append(reply)
            return reply.text

        started = time.perf_counter()
        try:
            answer = PiiProxy(model, self._roster)(note)
        except PiiBlocked:
            return Outcome(request_id, "", "pii_blocked")
        except ModelUnavailable as exc:
            return Outcome(request_id, "", exc.code, seconds=time.perf_counter() - started)
        seconds = time.perf_counter() - started
        reply = replies[-1]
        try:
            # The proxy normalises the note before masking, so the answer is checked against the
            # same normalised text.
            facts = parse_facts(
                normalise(note),
                answer,
                needs_therapy=_PROCEDURES[record.procedure_code].therapy_days_required > 0,
            )
            if record.urgency == "urgent" and not facts.red_flag:
                # Measured: the model misses red flags. On an urgent request a miss skips the
                # expedited clinical review, so its "no red flag" is not trusted there.
                raise InvalidFacts("urgent_red_flag_unconfirmed")
        except InvalidFacts as exc:
            return Outcome(
                request_id,
                "",
                exc.code,
                raw=reply.text,
                seconds=seconds,
                eval_count=reply.eval_count,
                eval_ns=reply.eval_ns,
                prompt_count=reply.prompt_count,
            )
        return Outcome(
            request_id,
            recommend(record, facts),
            "",
            facts,
            reply.text,
            seconds,
            reply.eval_count,
            reply.eval_ns,
            prompt_count=reply.prompt_count,
        )
