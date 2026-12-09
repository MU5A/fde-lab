"""A pre-authorization request laid out as the text of a faxed form. Simulated.

At Acme, providers fax a one-page request form and staff key it into the claims platform. This
module writes what that page says, as text, from a generated request: a fax header stamped by the
receiving machine, labelled fields filled in by the provider's office, and the clinical note. The
office's habits vary, so the same date or amount is written in several formats, chosen from a
stream seeded by the request id.
"""

from __future__ import annotations

import random
import textwrap
from dataclasses import dataclass
from datetime import date, timedelta

LABELS = {
    "member_id": "Member ID",
    "member_name": "Member name",
    "dob": "Date of birth",
    "provider_id": "Requesting provider",
    "procedure_code": "Procedure code",
    "diagnosis_code": "Diagnosis code",
    "requested_date": "Requested date",
    "urgency": "Urgency",
    "cost_estimate": "Estimated cost",
}
FIELDS = tuple(LABELS)
NOTES_LABEL = "Clinical notes"
TITLE = "ACME HEALTH PLAN PRIOR AUTHORIZATION REQUEST"
NOTE_WIDTH = 64
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DATE_STYLES = ("iso", "us", "named")
COST_STYLES = ("comma", "plain", "dollar_cents", "usd")


@dataclass(frozen=True)
class Form:
    """The page as text, and what was written on it. The values are for grading only."""

    request_id: str
    text: str
    received: date
    values: dict


def format_date(d: date, style: str) -> str:
    if style == "iso":
        return d.isoformat()
    if style == "us":
        return f"{d.month:02d}/{d.day:02d}/{d.year}"
    if style == "named":
        return f"{d.day} {MONTHS[d.month - 1]} {d.year}"
    raise ValueError(style)


def format_cost(amount: int, style: str) -> str:
    if style == "comma":
        return f"{amount:,}"
    if style == "plain":
        return str(amount)
    if style == "dollar_cents":
        return f"${amount:,}.00"
    if style == "usd":
        return f"USD {amount:,}"
    raise ValueError(style)


def render(
    request: dict,
    member: dict,
    seed: int = 42,
    date_style: str | None = None,
    cost_style: str | None = None,
) -> Form:
    """The faxed form for one generated request. Styles are drawn per request unless given."""
    rng = random.Random(f"{seed}:form:{request['request_id']}")
    requested = date.fromisoformat(request["requested_date"])
    # The receiving fax machine stamps its own date, the same day or a few days after the form.
    received = requested + timedelta(days=rng.choice((0, 0, 0, 1, 1, 2, 3)))
    drawn_date_style, drawn_cost_style = rng.choice(DATE_STYLES), rng.choice(COST_STYLES)
    date_style = date_style or drawn_date_style
    cost_style = cost_style or drawn_cost_style
    written = {
        "member_id": request["member_id"],
        "member_name": member["name"],
        "dob": format_date(date.fromisoformat(member["dob"]), date_style),
        "provider_id": request["provider_id"],
        "procedure_code": request["procedure_code"],
        "diagnosis_code": request["diagnosis_code"],
        "requested_date": format_date(requested, date_style),
        "urgency": request["urgency"],
        "cost_estimate": format_cost(request["cost_estimate"], cost_style),
    }
    lines = [
        f"FAX RECEIVED {received.isoformat()} {rng.randrange(8, 18):02d}:{rng.randrange(60):02d}"
        " PAGE 1/1",
        TITLE,
        *(f"{LABELS[f]}: {written[f]}" for f in FIELDS),
        f"{NOTES_LABEL}:",
        *textwrap.wrap(request["note"], NOTE_WIDTH, break_on_hyphens=False),
    ]
    values = {
        "member_id": request["member_id"],
        "member_name": member["name"],
        "dob": date.fromisoformat(member["dob"]),
        "provider_id": request["provider_id"],
        "procedure_code": request["procedure_code"],
        "diagnosis_code": request["diagnosis_code"],
        "requested_date": requested,
        "urgency": request["urgency"],
        "cost_estimate": request["cost_estimate"],
    }
    return Form(request["request_id"], "\n".join(lines) + "\n", received, values)
