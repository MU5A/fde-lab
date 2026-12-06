"""Durable state for the workflow: cases, an append-only event log, and an outbox.

Every state change writes the case, its event and, when the case is final, the effect to deliver,
in one transaction. A process killed at any point therefore leaves either all of a change or none
of it, and the effect that tells the claims system is never lost or invented.

Simulated: SQLite stands in for the customer's database. It is in the standard library, so a real
process kill can be tested on this machine. At Acme the same tables would sit in Postgres next to
`fde.review_decisions`, under row-level security (see docs/approval.md, "What is simulated").
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  request_id    TEXT PRIMARY KEY,
  region        TEXT NOT NULL,
  cost_estimate INTEGER NOT NULL,
  route         TEXT NOT NULL,
  reason        TEXT NOT NULL,
  citations     TEXT NOT NULL,
  digest        TEXT NOT NULL,
  state         TEXT NOT NULL,
  kind          TEXT,
  assignee_role TEXT,
  opened_at     TEXT NOT NULL,
  due_at        TEXT,
  version       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  seq          INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id   TEXT NOT NULL,
  kind         TEXT NOT NULL,
  state        TEXT NOT NULL,
  actor        TEXT NOT NULL,
  actor_role   TEXT,
  actor_region TEXT,
  data         TEXT NOT NULL,
  at           TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TABLE IF NOT EXISTS outbox (
  effect_id    TEXT PRIMARY KEY,
  request_id   TEXT NOT NULL,
  payload      TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  delivered_at TEXT
);
"""


def connect(path: str) -> sqlite3.Connection:
    """A connection with no implicit transactions: callers say BEGIN and COMMIT themselves."""
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # FULL survives power loss in WAL mode. A process kill, which is what the tests do, cannot
    # tell FULL from NORMAL, so power loss is untested (see the doc's limits).
    conn.execute("PRAGMA synchronous=FULL")
    return conn


@contextmanager
def immediate(path: str) -> Iterator[sqlite3.Connection]:
    """A write transaction that takes the write lock before it reads anything.

    Reading the case and writing its new state happen under one lock, so two people deciding the
    same case at once cannot both see it as open.
    """
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


@contextmanager
def reading(path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


class ApprovalStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        conn = connect(self.path)
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def transaction(self):
        return immediate(self.path)

    def reading(self):
        return reading(self.path)
