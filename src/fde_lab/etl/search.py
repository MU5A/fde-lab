"""Hybrid search: structured filters and vector similarity in one query, access filter included.

The caller's region, and any procedure or status filter, are in the WHERE clause of the query that
ranks, so the top k are the top k of what the caller may read (the Day 4 lesson: filtering after
ranking returns fewer results, and its scores can depend on rows the caller cannot see).
Similarity is computed by a function registered on the connection, so ranking happens in SQL.

Every hit is then checked a second time against the relational side, which is the store of
record: the record must be live, at the version the vector was built from, not known to be behind
the source (a newer version of it is in quarantine), and readable by the caller under the Day 1
access oracle. A hit that fails is withheld and counted by reason. During
the seconds between a load and the sync this can withhold a hit; it never shows one the caller
may not read or one built from text the record no longer has.

Simulated: the embedding is the stand-in in `embed.py`, so scores measure shared words and
spellings, not meaning.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from fde_lab.datagen.acl import REQUEST_READER_ROLES, can_read_request

from .embed import cosine, embed, from_blob
from .store import RelationalStore, VectorStore

MAX_K = 50


@dataclass(frozen=True)
class Hit:
    request_id: str
    score: float
    text: str


@dataclass
class Result:
    hits: list[Hit]
    withheld: Counter = field(default_factory=Counter)


def search(
    relational: RelationalStore,
    vectors: VectorStore,
    user: dict,
    query: str,
    *,
    k: int = 5,
    procedure_code: str | None = None,
    status: str | None = None,
) -> Result:
    if user["role"] not in REQUEST_READER_ROLES:
        return Result([])
    k = max(1, min(int(k), MAX_K))
    q = embed(query)
    region = user["region"]
    with vectors.reading() as conn:
        conn.create_function(
            "similarity", 1, lambda blob: cosine(q, from_blob(blob)), deterministic=True
        )
        rows = conn.execute(
            "SELECT request_id, version, content_hash, text, similarity(vec) AS score"
            " FROM vectors"
            " WHERE (? = '*' OR region = ?)"
            " AND (? IS NULL OR procedure_code = ?)"
            " AND (? IS NULL OR status = ?)"
            " ORDER BY score DESC, request_id LIMIT ?",
            (region, region, procedure_code, procedure_code, status, status, k),
        ).fetchall()
    result = Result([])
    if not rows:
        return result
    ids = [r["request_id"] for r in rows]
    marks = ",".join("?" * len(ids))
    with relational.reading() as conn:
        conn.execute("BEGIN")
        records = {
            r["request_id"]: dict(r)
            for r in conn.execute(f"SELECT * FROM records WHERE request_id IN ({marks})", ids)
        }
        newest_quarantined = dict(
            conn.execute(
                "SELECT request_id, MAX(version) FROM quarantine"
                f" WHERE request_id IN ({marks}) GROUP BY request_id",
                ids,
            ).fetchall()
        )
        conn.execute("COMMIT")
    for row in rows:
        record = records.get(row["request_id"])
        if record is None or record["deleted"]:
            result.withheld["not_live"] += 1
        elif (row["version"], row["content_hash"]) != (record["version"], record["content_hash"]):
            result.withheld["stale"] += 1
        elif (newest_quarantined.get(row["request_id"]) or 0) > record["version"]:
            # A newer version reached us and was quarantined: this copy is known to be out of
            # date, and the change it missed may have been a move to another region.
            result.withheld["behind_source"] += 1
        elif not can_read_request(user, record):
            result.withheld["not_readable"] += 1
        else:
            result.hits.append(Hit(row["request_id"], row["score"], row["text"]))
    return result
