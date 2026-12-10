"""The measured results in docs/etl.md, pinned. All measured on synthetic data: a simulated
platform history and a simulated faulty channel, with a fault schedule I chose.

Known exposures are pinned as well as successes, so a change that makes any number better or worse
fails here and has to be explained in the doc.
"""

from __future__ import annotations

import pytest

from fde_lab.etl.evaluate import compare, measure, search_audit, wrong_region_reach

COMMON = {
    "records_in_source": 1500,
    "live_in_source": 1460,
    "loaded": 11,
    "unknown_records": 0,
    "search": {"hits": 1430, "violations": 0, "withheld": {}},
    "wrong_region_found_by_search": 0,
}


@pytest.fixture(scope="module")
def report(dataset, tmp_path_factory):
    return measure(dataset, tmp_path_factory.mktemp("etl-eval"))


def summary(run: dict) -> dict:
    return {k: v for k, v in run.items() if k not in ("outcomes", "differing_ids")}


def test_in_order_every_record_equals_the_source(report):
    assert summary(report["in_order"]) == COMMON | {
        "deliveries": 11,
        "already_loaded": 0,
        "refused": {},
        "rows_applied": 1940,
        "rows_stale": 0,
        "quarantined": {},
        "differing_from_source": 0,
        "differing_named_by_quarantine": 0,
        "wrong_region": 0,
        "live_vectors": 1460,
        "reconcile_problems": {},
    }


def test_through_the_faulty_channel(report):
    assert summary(report["faulty"]) == COMMON | {
        "deliveries": 14,
        "already_loaded": 1,
        "refused": {"malformed_csv": 1, "schema_mismatch": 1},
        "rows_applied": 1930,
        "rows_stale": 4,
        "quarantined": {
            "cost_invalid": 1,
            "date_invalid": 1,
            "member_unknown": 1,
            "region_unknown": 1,
            "request_id_malformed": 1,
            "status_invalid": 1,
        },
        "differing_from_source": 2,
        "differing_named_by_quarantine": 2,
        "wrong_region": 1,
        "live_vectors": 1459,
        "reconcile_problems": {"record_behind_source": 2},
    }


def test_what_happened_to_each_delivery(report):
    assert [
        (o["name"][-9:-4], o["status"], o["reason"], o["applied"], o["stale"], o["quarantined"])
        for o in report["faulty"]["outcomes"]
    ] == [
        ("00001", "loaded", None, 1300, 0, 0),
        ("00002", "loaded", None, 64, 0, 0),
        ("00003", "loaded", None, 64, 0, 0),
        ("00003", "already_loaded", None, 0, 0, 0),
        ("00004", "loaded", None, 58, 0, 6),
        ("00006", "loaded", None, 64, 0, 0),
        ("00005", "loaded", None, 63, 1, 0),
        ("00007", "refused", "malformed_csv", 0, 0, 0),
        ("00008", "loaded", None, 64, 0, 0),
        ("00007", "loaded", None, 64, 0, 0),
        ("00009", "loaded", None, 64, 0, 0),
        ("00010", "refused", "schema_mismatch", 0, 0, 0),
        ("00011", "loaded", None, 64, 0, 0),
        ("00010", "loaded", None, 61, 3, 0),
    ]


def test_the_two_records_that_differ_are_the_two_behind_the_source(report):
    """SYN-R-000228 missed a move from north to central in a row with an impossible date;
    SYN-R-001357 never arrived, because its only row had an unknown region."""
    assert report["faulty"]["differing_ids"] == ["SYN-R-000228", "SYN-R-001357"]


def test_the_negative_control_in_order(report):
    assert report["naive_in_order"] == {
        "records": 1461,
        "unknown_records": 0,
        "live_with_a_wrong_field": 6,
        "wrong_by_field": {"status": 4, "region": 2},
        "worst_with_a_blank_field": 0,
        "withdrawn_but_present": 1,
        "live_but_missing": 0,
        "wrong_region": 2,
        "vector_wrong_region": 2,
    }


def test_the_negative_control_through_the_faulty_channel(report):
    assert report["naive_faulty"] == {
        "records": 1462,
        "unknown_records": 1,
        "live_with_a_wrong_field": 12,
        "wrong_by_field": {
            "status": 4,
            "requested_date": 1,
            "cost_estimate": 2,
            "note": 1,
            "region": 4,
        },
        "worst_with_a_blank_field": 59,
        "withdrawn_but_present": 1,
        "live_but_missing": 0,
        "wrong_region": 4,
        "vector_wrong_region": 4,
    }


class TestTheGrading:
    """The evaluation's own grading, on planted cases, since the measured data never trips it."""

    def truth_of(self, rel):
        return {rid: {**r, "deleted": bool(r["deleted"])} for rid, r in rel.records().items()}

    def test_a_record_with_the_same_fields_and_another_version_differs(self, loaded):
        rel, _ = loaded
        truth = self.truth_of(rel)
        rid = next(k for k, t in truth.items() if not t["deleted"])
        truth[rid] = {**truth[rid], "version": truth[rid]["version"] + 1}
        assert compare(rel.records(), truth)["differing"] == [rid]

    def test_only_a_region_difference_counts_as_the_wrong_region(self, loaded):
        rel, _ = loaded
        truth = self.truth_of(rel)
        live = [k for k, t in truth.items() if not t["deleted"]]
        truth[live[0]] = {**truth[live[0]], "status": "decided-elsewhere"}
        other = "coast" if truth[live[1]]["region"] != "coast" else "north"
        truth[live[1]] = {**truth[live[1]], "region": other}
        result = compare(rel.records(), truth)
        assert result["differing"] == sorted(live[:2])
        assert result["wrong_region"] == [live[1]]

    def test_a_hit_the_source_says_the_user_may_not_read_is_a_violation(self, loaded, dataset):
        from fde_lab.etl.evaluate import QUERIES
        from fde_lab.etl.search import search

        rel, vec = loaded
        north = next(
            u for u in dataset["users"] if u["username"] == "syn.reviewer.north.1@acme.test"
        )
        rid = search(rel, vec, north, QUERIES[0], k=1).hits[0].request_id
        truth = self.truth_of(rel)
        truth[rid] = {**truth[rid], "region": "coast"}
        run = {"relational": rel, "vectors": vec}
        assert search_audit(run, [north], truth)["violations"] >= 1
        # Every north reviewer finds it by its own text; the medical directors may read it anyway.
        assert wrong_region_reach(run, dataset["users"], truth, [rid]) == 3
