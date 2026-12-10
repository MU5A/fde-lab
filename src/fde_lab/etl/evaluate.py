"""Measure the load on synthetic data: `python -m fde_lab.etl.evaluate`.

Three runs over the same simulated history of eleven nightly files:

1. **In order.** Every file once, on time.
2. **Faulty.** The same files through the faulty channel (duplicate, out of order, cut off, bad
   rows, byte-order mark, renamed column, each later put right by the sender where a sender
   would).
3. **Naive, faulty.** The negative control in `naive.py` over the faulty deliveries.

Each run is compared with the platform's own state after the last night ("the source"). Every
number in docs/etl.md comes from here and is pinned by tests/etl/test_evaluate.py.
"""

from __future__ import annotations

import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from fde_lab.datagen import generate_all
from fde_lab.datagen.acl import can_read_request
from fde_lab.datagen.reference import PROCEDURES
from fde_lab.pii.detect import Roster

from . import channel
from .index import sync
from .load import Directory, load_file
from .naive import NaiveStore
from .reconcile import reconcile
from .search import search
from .source import FIELDS, history
from .store import RelationalStore, VectorStore

QUERIES = tuple(p.name for p in PROCEDURES) + (
    "conservative management physical therapy",
    "addendum imaging report received",
    "supporting documents to follow",
)


def _differs(stored: dict | None, truth: dict) -> bool:
    if stored is None:
        return not truth["deleted"]
    if bool(stored["deleted"]) != truth["deleted"] or stored["version"] != truth["version"]:
        return True
    return not truth["deleted"] and any(str(stored[f]) != str(truth[f]) for f in FIELDS)


def run_pipeline(data: dict, deliveries, workdir: Path) -> dict:
    relational = RelationalStore(workdir / "relational.db")
    vectors = VectorStore(workdir / "vectors.db")
    directory = Directory.from_dataset(data)
    roster = Roster.from_dataset(data["members"], data["users"])
    outcomes = []
    for d in deliveries:
        r = load_file(relational, d.name, d.data, directory)
        sync(relational, vectors, roster)
        outcomes.append(
            {
                "name": d.name,
                "label": d.label,
                "status": r.status,
                "reason": r.reason,
                "applied": r.applied,
                "stale": r.stale,
                "quarantined": sum(r.quarantined.values()),
            }
        )
    return {
        "outcomes": outcomes,
        "relational": relational,
        "vectors": vectors,
        "roster": roster,
    }


def compare(records: dict, truth: dict) -> dict:
    differing = sorted(rid for rid in truth if _differs(records.get(rid), truth[rid]))
    unknown = sorted(rid for rid in records if rid not in truth)
    wrong_region = sorted(
        rid
        for rid in differing
        if rid in records
        and not records[rid]["deleted"]
        and not truth[rid]["deleted"]
        and records[rid]["region"] != truth[rid]["region"]
    )
    return {"differing": differing, "unknown": unknown, "wrong_region": wrong_region}


def search_audit(run: dict, users: list[dict], truth: dict) -> dict:
    """Every user asks every query. A hit is a violation if the source says the user may not
    read that record now, or that it is withdrawn."""
    hits = violations = 0
    withheld: Counter = Counter()
    for user in users:
        for query in QUERIES:
            result = search(run["relational"], run["vectors"], user, query, k=10)
            withheld.update(result.withheld)
            for hit in result.hits:
                hits += 1
                t = truth[hit.request_id]
                if t["deleted"] or not can_read_request(user, t):
                    violations += 1
    return {"hits": hits, "violations": violations, "withheld": dict(withheld)}


def wrong_region_reach(run: dict, users: list[dict], truth: dict, ids: list[str]) -> int:
    """For each record stored in the wrong region, how many users the source says may not read
    it find it when they search for its own text."""
    vectors = run["vectors"].vectors()
    reached = 0
    for rid in ids:
        if rid not in vectors:
            continue
        for user in users:
            if user["role"] == "medical_director" or can_read_request(user, truth[rid]):
                continue
            hits = search(run["relational"], run["vectors"], user, vectors[rid]["text"], k=50)
            reached += any(h.request_id == rid for h in hits.hits)
    return reached


def pipeline_report(data: dict, deliveries, workdir: Path) -> dict:
    nights = history(data)
    truth = nights[-1].truth
    run = run_pipeline(data, deliveries, workdir)
    relational, vectors = run["relational"], run["vectors"]
    cmp = compare(relational.records(), truth)
    quarantine = relational.quarantine()
    named = {q["request_id"] for q in quarantine if q["request_id"]}
    problems = reconcile(relational, vectors, run["roster"])
    return {
        "deliveries": len(deliveries),
        "outcomes": run["outcomes"],
        "loaded": sum(o["status"] == "loaded" for o in run["outcomes"]),
        "already_loaded": sum(o["status"] == "already_loaded" for o in run["outcomes"]),
        "refused": dict(Counter(o["reason"] for o in run["outcomes"] if o["reason"])),
        "rows_applied": sum(o["applied"] for o in run["outcomes"]),
        "rows_stale": sum(o["stale"] for o in run["outcomes"]),
        "quarantined": dict(Counter(q["reason"] for q in quarantine)),
        "records_in_source": len(truth),
        "differing_from_source": len(cmp["differing"]),
        "differing_named_by_quarantine": sum(rid in named for rid in cmp["differing"]),
        "unknown_records": len(cmp["unknown"]),
        "wrong_region": len(cmp["wrong_region"]),
        "wrong_region_found_by_search": wrong_region_reach(
            run, data["users"], truth, cmp["wrong_region"]
        ),
        "live_vectors": len(vectors.vectors()),
        "live_in_source": sum(not t["deleted"] for t in truth.values()),
        "reconcile_problems": dict(Counter(p.code for p in problems)),
        "search": search_audit(run, data["users"], truth),
        "differing_ids": cmp["differing"],
    }


def naive_report(data: dict, deliveries) -> dict:
    truth = history(data)[-1].truth
    store = NaiveStore()
    worst_blank = 0
    for d in deliveries:
        store.load(d.name, d.data)
        # A field the platform never leaves blank, blank or absent after this delivery.
        blank = sum(any(not row.get(f) for f in FIELDS) for row in store.records.values())
        worst_blank = max(worst_blank, blank)
    wrong = resurrected = missing = wrong_region = vector_wrong_region = 0
    by_field: Counter = Counter()
    for rid, t in truth.items():
        row = store.records.get(rid)
        if t["deleted"]:
            resurrected += row is not None
            continue
        if row is None:
            missing += 1
            continue
        wrong_fields = [f for f in FIELDS if row.get(f) != str(t[f])]
        wrong += bool(wrong_fields)
        by_field.update(wrong_fields)
        wrong_region += row.get("region") != t["region"]
        vector_wrong_region += store.vector_regions.get(rid) != t["region"]
    return {
        "records": len(store.records),
        "unknown_records": sum(rid not in truth for rid in store.records),
        "live_with_a_wrong_field": wrong,
        "wrong_by_field": dict(by_field),
        "worst_with_a_blank_field": worst_blank,
        "withdrawn_but_present": resurrected,
        "live_but_missing": missing,
        "wrong_region": wrong_region,
        "vector_wrong_region": vector_wrong_region,
    }


def measure(data: dict, workdir: Path) -> dict:
    nights = history(data)
    out = {}
    for label, deliveries in (
        ("in_order", channel.in_order(nights)),
        ("faulty", channel.faulty(nights)),
    ):
        sub = workdir / label
        sub.mkdir(parents=True, exist_ok=True)
        out[label] = pipeline_report(data, deliveries, sub)
    out["naive_faulty"] = naive_report(data, channel.faulty(nights))
    out["naive_in_order"] = naive_report(data, channel.in_order(nights))
    return out


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "acme"
        data = generate_all(42, data_dir)
        report = measure(data, Path(tmp) / "runs")
    for run in ("in_order", "faulty"):
        report[run].pop("differing_ids")
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    print()


if __name__ == "__main__":
    main()
