"""A stand-in for the claims platform's authorization ledger. Simulated.

The workflow tells the claims system the outcome of every case. Delivery is at least once: a
worker killed after sending and before recording the send will send again. The ledger stays
correct only if the claims system ignores a message id it has already received.

`accepts_idempotency_key=False` models a system that does not. It exists so the tests can show
what happens then, which is a duplicate entry. Whether Acme's real platform takes an idempotency
key is a question for Day 9, which builds the stand-in for that system.
"""

from __future__ import annotations

from pathlib import Path

from .store import connect, immediate, reading

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
  row         INTEGER PRIMARY KEY AUTOINCREMENT,
  effect_id   TEXT NOT NULL,
  request_id  TEXT NOT NULL,
  status      TEXT NOT NULL,
  decided_by  TEXT NOT NULL
);
"""


class ClaimsLedger:
    def __init__(self, path: str | Path, *, accepts_idempotency_key: bool = True):
        self.path = str(path)
        self.accepts_idempotency_key = accepts_idempotency_key
        conn = connect(self.path)
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def receive(self, effect_id: str, payload: dict) -> None:
        with immediate(self.path) as conn:
            if (
                self.accepts_idempotency_key
                and conn.execute(
                    "SELECT 1 FROM ledger WHERE effect_id = ?", (effect_id,)
                ).fetchone()
            ):
                return
            conn.execute(
                "INSERT INTO ledger (effect_id, request_id, status, decided_by)"
                " VALUES (?, ?, ?, ?)",
                (effect_id, payload["request_id"], payload["status"], payload["decided_by"]),
            )

    def records(self) -> list[dict]:
        with reading(self.path) as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT effect_id, request_id, status, decided_by FROM ledger ORDER BY row"
                )
            ]
