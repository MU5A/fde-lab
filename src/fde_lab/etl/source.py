"""The legacy claims platform and its nightly extracts. **Simulated.**

Acme's claims platform cannot be queried by the assistant. What it can do, like most systems of
its age, is write a file every night with the changes of the day, which a transfer job drops in a
folder. This module stands in for that platform:

- `history` plays out a night-by-night history over the generated requests: the first night
  carries 1,300 of them, and every later night brings new requests, status changes, corrected
  amounts, addenda to the note, requests moved to another region's queue when the member moves,
  and withdrawals.
- `write_extract` writes one night as the platform would: a header, one row per change in no
  guaranteed order, and a trailer with the sender's control totals (row count and the sum of the
  amounts on upsert rows).

Every record carries a version that the platform increments on each change, and a withdrawal is
a row with op `D`. A record can change twice in one night, so a file can hold two rows for it.
"""

from __future__ import annotations

import csv
import io
import random
from dataclasses import dataclass

from fde_lab.datagen.pools import REGIONS

COLUMNS = (
    "request_id",
    "version",
    "op",
    "member_id",
    "region",
    "provider_id",
    "procedure_code",
    "diagnosis_code",
    "urgency",
    "requested_date",
    "cost_estimate",
    "status",
    "note",
)
# The fields a record holds, apart from its id and version.
FIELDS = COLUMNS[3:]
STATUSES = ("received", "in_review", "info_requested", "decided")
TRAILER = "#TRAILER"
FIRST_NIGHT = 1300
NIGHTS = 10
NEW_PER_NIGHT = 20
UPDATES_PER_NIGHT = 40
DELETES_PER_NIGHT = 4
ADDENDA = (
    "Addendum: imaging report received from the requesting provider.",
    "Addendum: therapy notes received and filed.",
    "Addendum: provider confirmed the requested date by telephone.",
    "Addendum: duplicate referral from the same office closed.",
)
UPDATE_KINDS = ("status", "cost", "addendum", "region")


def file_name(seq: int) -> str:
    return f"ACME_PREAUTH_{seq:05d}.csv"


@dataclass(frozen=True)
class Change:
    """One row of an extract: the whole record after the change, or a withdrawal."""

    request_id: str
    version: int
    op: str  # "U" for an upsert, "D" for a withdrawal
    record: dict | None  # FIELDS -> value; None for a withdrawal

    def row(self) -> dict[str, str]:
        row = {c: "" for c in COLUMNS}
        row.update(request_id=self.request_id, version=str(self.version), op=self.op)
        if self.record is not None:
            row.update({k: str(v) for k, v in self.record.items()})
        return row


@dataclass(frozen=True)
class Night:
    seq: int
    changes: tuple[Change, ...]
    truth: dict[str, dict]  # request_id -> {"version", "deleted", **FIELDS} after the night


def _record(request: dict, region: str) -> dict:
    return {
        "member_id": request["member_id"],
        "region": region,
        "provider_id": request["provider_id"],
        "procedure_code": request["procedure_code"],
        "diagnosis_code": request["diagnosis_code"],
        "urgency": request["urgency"],
        "requested_date": request["requested_date"],
        "cost_estimate": request["cost_estimate"],
        "status": "received",
        "note": request["note"],
    }


def _update(rng: random.Random, record: dict) -> dict:
    record = dict(record)
    kind = rng.choice(UPDATE_KINDS)
    if kind == "status":
        record["status"] = STATUSES[(STATUSES.index(record["status"]) + 1) % len(STATUSES)]
    elif kind == "cost":
        corrected = int(round(record["cost_estimate"] * (0.9 + 0.2 * rng.random()), -1))
        if corrected == record["cost_estimate"]:
            corrected += 10
        record["cost_estimate"] = corrected
    elif kind == "addendum":
        record["note"] = f"{record['note']} {rng.choice(ADDENDA)}"
    else:
        record["region"] = rng.choice([r for r in REGIONS if r != record["region"]])
    return record


def history(data: dict, nights: int = NIGHTS, seed: str = "feed") -> list[Night]:
    """The platform's history: night 0 is the first full extract, then `nights` nights of change."""
    rng = random.Random(f"{seed}:history")
    region_of = {m["member_id"]: m["region"] for m in data["members"]}
    requests = data["requests"]
    state: dict[str, dict] = {}
    out: list[Night] = []
    waiting = list(requests)
    for night in range(nights + 1):
        changes: list[Change] = []

        def put(rid: str, op: str, record: dict | None, changes: list[Change] = changes) -> None:
            version = state[rid]["version"] + 1 if rid in state else 1
            state[rid] = {"version": version, "deleted": op == "D", **(record or {})}
            changes.append(Change(rid, version, op, record))

        arriving = FIRST_NIGHT if night == 0 else NEW_PER_NIGHT
        for request in waiting[:arriving]:
            put(request["request_id"], "U", _record(request, region_of[request["member_id"]]))
        waiting = waiting[arriving:]
        if night > 0:
            live = sorted(rid for rid, s in state.items() if not s["deleted"])
            for rid in rng.sample(live, DELETES_PER_NIGHT):
                put(rid, "D", None)
            live = sorted(rid for rid, s in state.items() if not s["deleted"])
            # Drawn with replacement, so some records change twice in one night.
            for rid in rng.choices(live, k=UPDATES_PER_NIGHT):
                current = {k: state[rid][k] for k in FIELDS}
                put(rid, "U", _update(rng, current))
        rng.shuffle(changes)
        out.append(Night(night + 1, tuple(changes), {k: dict(v) for k, v in state.items()}))
    return out


def control_totals(changes) -> tuple[int, int]:
    rows = list(changes)
    return len(rows), sum(int(c.record["cost_estimate"]) for c in rows if c.op == "U")


def write_extract(seq: int, changes, *, totals: tuple[int, int] | None = None) -> bytes:
    """The bytes of one night's file. `totals` overrides the trailer, for hostile tests."""
    changes = list(changes)
    count, cost_sum = totals if totals is not None else control_totals(changes)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(COLUMNS)
    for change in changes:
        row = change.row()
        writer.writerow([row[c] for c in COLUMNS])
    writer.writerow([TRAILER, f"{seq:05d}", count, cost_sum])
    return buf.getvalue().encode("utf-8")
