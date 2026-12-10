"""The hybrid store: a relational side that holds the records, and a separate vector index.

The two sides are two databases on purpose. At a customer the vector index is usually its own
service, so no transaction can span both, and the design has to be correct without one:

- The relational side is the store of record. A loaded file writes its records, one change-log
  row per applied change, and its ledger entry in one transaction.
- The vector side holds, per live record, one vector of the masked note and the metadata the
  search filters on (region, procedure, status), with the record version and content hash it was
  built from. Its cursor, the last change-log row it has applied, is written in the same
  transaction as the vectors, so a restart resumes exactly where the last commit ended.
- Neither side trusts the other: `reconcile.py` compares them record by record.

Simulated: SQLite stands in for Postgres on the relational side and for a vector database on the
other. Both are in the standard library, so a real process kill can be tested on this machine.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from fde_lab.approval.store import connect, immediate, reading

from .source import FIELDS

RELATIONAL = """
CREATE TABLE IF NOT EXISTS records (
  request_id     TEXT PRIMARY KEY,
  version        INTEGER NOT NULL,
  deleted        INTEGER NOT NULL,
  member_id      TEXT,
  region         TEXT,
  provider_id    TEXT,
  procedure_code TEXT,
  diagnosis_code TEXT,
  urgency        TEXT,
  requested_date TEXT,
  cost_estimate  INTEGER,
  status         TEXT,
  note           TEXT,
  content_hash   TEXT NOT NULL,
  file_seq       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL,
  version    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
  seq         INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  sha256      TEXT NOT NULL UNIQUE,
  rows        INTEGER NOT NULL,
  applied     INTEGER NOT NULL,
  stale       INTEGER NOT NULL,
  quarantined INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS refusals (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  name   TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quarantine (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  file_seq   INTEGER NOT NULL,
  line       INTEGER NOT NULL,
  request_id TEXT,
  version    INTEGER,
  reason     TEXT NOT NULL
);
"""

VECTORS = """
CREATE TABLE IF NOT EXISTS vectors (
  request_id     TEXT PRIMARY KEY,
  version        INTEGER NOT NULL,
  region         TEXT NOT NULL,
  procedure_code TEXT NOT NULL,
  status         TEXT NOT NULL,
  content_hash   TEXT NOT NULL,
  embedder       TEXT NOT NULL,
  text           TEXT NOT NULL,
  vec            BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS held (
  request_id TEXT PRIMARY KEY,
  version    INTEGER NOT NULL,
  reason     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cursor (
  id  INTEGER PRIMARY KEY CHECK (id = 1),
  seq INTEGER NOT NULL
);
INSERT OR IGNORE INTO cursor (id, seq) VALUES (1, 0);
"""


def content_hash(record: dict | None) -> str:
    """A digest of what a record says. A withdrawal hashes as empty."""
    h = hashlib.sha256()
    if record is not None:
        for field in FIELDS:
            h.update(field.encode())
            h.update(b"\0")
            h.update(str(record[field]).encode())
            h.update(b"\0")
    return h.hexdigest()


class _Db:
    schema = ""

    def __init__(self, path: str | Path):
        self.path = str(path)
        conn = connect(self.path)
        try:
            conn.executescript(self.schema)
        finally:
            conn.close()

    def transaction(self):
        return immediate(self.path)

    def reading(self):
        return reading(self.path)


class RelationalStore(_Db):
    schema = RELATIONAL

    def records(self) -> dict[str, dict]:
        with self.reading() as conn:
            return {r["request_id"]: dict(r) for r in conn.execute("SELECT * FROM records")}

    def quarantine(self) -> list[dict]:
        with self.reading() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM quarantine ORDER BY id")]

    def refusals(self) -> list[dict]:
        with self.reading() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM refusals ORDER BY id")]

    def files(self) -> list[dict]:
        with self.reading() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM files ORDER BY seq")]


class VectorStore(_Db):
    schema = VECTORS

    def vectors(self) -> dict[str, dict]:
        with self.reading() as conn:
            return {r["request_id"]: dict(r) for r in conn.execute("SELECT * FROM vectors")}

    def cursor(self) -> int:
        with self.reading() as conn:
            return conn.execute("SELECT seq FROM cursor").fetchone()[0]
