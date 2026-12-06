"""Deliver queued effects to the claims system.

The effect was written in the same transaction as the decision, so it exists if and only if the
decision does. The worker sends it and then marks it delivered. A kill between the two means it
is sent again on restart: delivery is at least once, and the receiver must ignore repeats.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

from .store import ApprovalStore
from .workflow import Fault, no_fault, stamp

Send = Callable[[str, dict], None]


def deliver_pending(
    store: ApprovalStore,
    send: Send,
    *,
    fault: Fault = no_fault,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Send every undelivered effect, oldest first. Returns how many were sent."""
    with store.reading() as conn:
        pending = conn.execute(
            "SELECT effect_id, payload FROM outbox WHERE delivered_at IS NULL"
            " ORDER BY created_at, effect_id"
        ).fetchall()
    for row in pending:
        fault("deliver.before_send")
        send(row["effect_id"], json.loads(row["payload"]))
        fault("deliver.after_send")
        with store.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET delivered_at = ? WHERE effect_id = ? AND delivered_at IS NULL",
                (stamp(clock()), row["effect_id"]),
            )
    return len(pending)
