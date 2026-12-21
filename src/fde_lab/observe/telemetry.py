"""What the model and the API did, as rows that cannot carry clinical text or a member's name.

Three rules shape this file:

- **Nothing free-form is stored.** A row holds times, counts, a request id and values from closed
  lists. A code this module does not know is stored as `other`, a tenant it does not know as
  `unknown`, and an HTTP path as its route template, because `/requests/SYN-R-000123` in a metrics
  table is an access log nobody agreed to keep.
- **A write that fails never fails the work.** The request has been answered or the case recorded;
  losing a measurement is cheaper than losing either. The loss is counted, and the count is written
  with the next row that succeeds. If none ever does, health finds the gap from the other side, by
  comparing with the workflow's records.
- **Not measured is not zero.** A call whose reply carried no token count is stored as NULL.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from ..approval.workflow import stamp
from ..datagen.pools import REGIONS

# No answer to check: the model failed, or the guard refused to send it the note.
FAILURE_CODES = frozenset({"timeout", "unreachable", "bad_envelope", "pii_blocked", "other"})
# The model answered and the Day 12 checks refused the answer.
REJECTED_CODES = frozenset(
    {
        "amount_not_in_note",
        "amount_without_unit",
        "missing_key",
        "not_an_object",
        "not_json",
        "status_not_in_note",
        "therapy_amount_range",
        "type",
        "urgent_red_flag_unconfirmed",
    }
)
# The model was never asked: no such request, or the Day 5 guard refused to send the note.
NOT_ASKED_CODES = frozenset({"unknown_request", "pii_blocked"})
HTTP_CODE = re.compile(r"http_[1-5][0-9]{2}")
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_calls (
  seq           INTEGER PRIMARY KEY AUTOINCREMENT,
  at            TEXT NOT NULL,
  request_id    TEXT NOT NULL,
  tenant        TEXT NOT NULL,
  called        INTEGER NOT NULL,
  code          TEXT NOT NULL,
  seconds       REAL NOT NULL,
  prompt_tokens INTEGER,
  output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS model_calls_at ON model_calls (at);
CREATE TABLE IF NOT EXISTS http_requests (
  seq     INTEGER PRIMARY KEY AUTOINCREMENT,
  at      TEXT NOT NULL,
  tenant  TEXT NOT NULL,
  method  TEXT NOT NULL,
  route   TEXT NOT NULL,
  status  INTEGER NOT NULL,
  seconds REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS http_requests_at ON http_requests (at);
CREATE TABLE IF NOT EXISTS dropped (at TEXT NOT NULL, rows INTEGER NOT NULL);
"""


def known_code(code: str) -> str:
    if code == "" or code in FAILURE_CODES | REJECTED_CODES | NOT_ASKED_CODES:
        return code
    return code if HTTP_CODE.fullmatch(code) else "other"


def is_failure(code: str) -> bool:
    return code in FAILURE_CODES or bool(HTTP_CODE.fullmatch(code))


def known_tenant(tenant: str | None) -> str:
    """A region, `*` for a caller whose role covers every region, or `unknown`."""
    return tenant if tenant in REGIONS or tenant == "*" else "unknown"


class Telemetry:
    def __init__(self, path: str | Path, *, timeout: float = 1.0):
        self.path = str(path)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._dropped = 0

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=self.timeout, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            # A power cut may lose the last rows. That is acceptable for a measurement, and is why
            # the workflow's own store (synchronous=FULL) is a different file.
            conn.execute("PRAGMA synchronous=NORMAL")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'dropped'").fetchone():
                conn.executescript(SCHEMA)
            yield conn
        finally:
            conn.close()

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        """Reads raise on a broken file: a report built from nothing must not look healthy."""
        with self._connection() as conn:
            conn.execute("BEGIN")
            yield conn

    def _write(self, at: datetime, sql: str, values: tuple) -> bool:
        with self._lock:
            try:
                with self._connection() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(sql, values)
                    if self._dropped:
                        conn.execute(
                            "INSERT INTO dropped VALUES (?, ?)", (stamp(at), self._dropped)
                        )
                    conn.execute("COMMIT")
            except (sqlite3.Error, OSError):
                self._dropped += 1
                return False
            self._dropped = 0
            return True

    def record_triage(self, outcome, tenant: str | None, at: datetime) -> bool:
        """One row per attempt. A retried request costs twice and is still one request."""
        return self._write(
            at,
            "INSERT INTO model_calls (at, request_id, tenant, called, code, seconds,"
            " prompt_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stamp(at),
                outcome.request_id,
                known_tenant(tenant),
                int(outcome.model_called and outcome.error not in NOT_ASKED_CODES),
                known_code(outcome.error),
                outcome.seconds,
                outcome.prompt_count or None,
                outcome.eval_count or None,
            ),
        )

    def record_http(
        self,
        at: datetime,
        tenant: str | None,
        method: str,
        route: str,
        status: int,
        seconds: float,
    ) -> bool:
        return self._write(
            at,
            "INSERT INTO http_requests (at, tenant, method, route, status, seconds)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                stamp(at),
                known_tenant(tenant),
                method if method in METHODS else "other",
                route,
                status,
                seconds,
            ),
        )

    def prune(self, before: datetime) -> bool:
        """Delete rows older than `before`, so the file does not grow for ever."""
        with self._lock:
            try:
                with self._connection() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    for table in ("model_calls", "http_requests", "dropped"):
                        conn.execute(f"DELETE FROM {table} WHERE at < ?", (stamp(before),))
                    conn.execute("COMMIT")
            except (sqlite3.Error, OSError):
                return False
            return True
