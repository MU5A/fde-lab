"""Hybrid search: the access filter in the query, the second check, and hostile input."""

from __future__ import annotations

import pytest

from fde_lab.datagen.acl import can_read_request
from fde_lab.etl.embed import cosine, embed, from_blob
from fde_lab.etl.search import MAX_K, search
from fde_lab.etl.source import FIELDS, Change, write_extract

QUESTIONS = (
    "Lumbar spine MRI",
    "knee replacement conservative management",
    "addendum imaging report received",
    "supporting documents to follow",
)


def brute_force(vec, user, query, k, **filters):
    """The top k over exactly the vectors the user may read, ranked in Python."""
    q = embed(query)
    readable = [
        (round(cosine(q, from_blob(v["vec"])), 6), rid)
        for rid, v in vec.vectors().items()
        if (user["region"] == "*" or v["region"] == user["region"])
        and all(v[f] == want for f, want in filters.items() if want is not None)
    ]
    readable.sort(key=lambda s: (-s[0], s[1]))
    return [rid for _, rid in readable[:k]]


@pytest.fixture
def reviewer(users):
    return users["syn.reviewer.north.1@acme.test"]


class TestCorrectness:
    @pytest.mark.parametrize(
        "username",
        ["syn.reviewer.north.1@acme.test", "syn.reviewer.coast.2@acme.test", "syn.md.1@acme.test"],
    )
    @pytest.mark.parametrize("query", QUESTIONS)
    def test_the_top_k_are_the_top_k_of_what_the_user_may_read(
        self, loaded, users, username, query
    ):
        rel, vec = loaded
        user = users[username]
        hits = search(rel, vec, user, query, k=10).hits
        assert [h.request_id for h in hits] == brute_force(vec, user, query, 10)
        assert len(hits) == 10

    def test_structured_filters_are_in_the_same_query(self, loaded, reviewer):
        rel, vec = loaded
        hits = search(rel, vec, reviewer, "MRI", k=20, procedure_code="PX-1001", status="received")
        assert [h.request_id for h in hits.hits] == brute_force(
            vec, reviewer, "MRI", 20, procedure_code="PX-1001", status="received"
        )
        records = rel.records()
        assert all(records[h.request_id]["procedure_code"] == "PX-1001" for h in hits.hits)

    def test_scores_do_not_depend_on_vectors_the_caller_cannot_see(self, loaded, reviewer, roster):
        rel, vec = loaded
        before = search(rel, vec, reviewer, QUESTIONS[0], k=10).hits
        with vec.transaction() as conn:
            conn.execute("DELETE FROM vectors WHERE region != 'north'")
        after = search(rel, vec, reviewer, QUESTIONS[0], k=10).hits
        assert before == after

    @pytest.mark.parametrize("username", ["syn.analyst.north@acme.test", "syn.admin.1@acme.test"])
    def test_roles_that_never_read_a_request_get_nothing(self, loaded, users, username):
        """Refused before any query: nothing ranked, so nothing withheld either."""
        result = search(*loaded, users[username], "MRI", k=10)
        assert result.hits == [] and result.withheld == {}

    @pytest.mark.parametrize("k,expected", [(0, 1), (-5, 1), (1, 1), (10**9, MAX_K)])
    def test_k_is_bounded(self, loaded, reviewer, k, expected):
        assert len(search(*loaded, reviewer, "MRI", k=k).hits) == expected

    def test_no_hit_for_any_user_is_one_they_may_not_read(self, loaded, users):
        rel, vec = loaded
        records = rel.records()
        for user in users.values():
            for query in QUESTIONS:
                for hit in search(rel, vec, user, query, k=MAX_K).hits:
                    assert can_read_request(user, records[hit.request_id])


class TestSecondCheck:
    """A hit the relational side disagrees with is withheld, and counted by reason."""

    def first_hit(self, rel, vec, user):
        return search(rel, vec, user, QUESTIONS[0], k=1).hits[0].request_id

    def change(self, rel, load, rid, seq, **fields):
        record = rel.records()[rid]
        body = {f: record[f] for f in FIELDS} | fields
        return load(seq, write_extract(seq, [Change(rid, record["version"] + 1, "U", body)]))

    def test_a_move_to_another_region_before_the_sync(self, loaded, load, reviewer):
        rel, vec = loaded
        rid = self.first_hit(rel, vec, reviewer)
        self.change(rel, load, rid, 4, region="coast")
        result = search(rel, vec, reviewer, QUESTIONS[0], k=1)
        assert rid not in [h.request_id for h in result.hits]
        assert result.withheld == {"stale": 1}

    def test_a_withdrawal_before_the_sync(self, loaded, load, reviewer):
        rel, vec = loaded
        rid = self.first_hit(rel, vec, reviewer)
        version = rel.records()[rid]["version"] + 1
        load(4, write_extract(4, [Change(rid, version, "D", None)]))
        assert search(rel, vec, reviewer, QUESTIONS[0], k=1).withheld == {"not_live": 1}

    def test_a_vector_whose_region_was_changed_by_hand(self, loaded, users):
        """The vector says coast, so a coast reviewer's query finds it; the record says north."""
        rel, vec = loaded
        north = users["syn.reviewer.north.1@acme.test"]
        coast = users["syn.reviewer.coast.1@acme.test"]
        rid = self.first_hit(rel, vec, north)
        with vec.transaction() as conn:
            conn.execute("UPDATE vectors SET region = 'coast' WHERE request_id = ?", (rid,))
        text = vec.vectors()[rid]["text"]
        result = search(rel, vec, coast, text, k=MAX_K)
        assert rid not in [h.request_id for h in result.hits]
        assert result.withheld == {"not_readable": 1}

    def test_a_record_behind_the_source_is_withheld(self, loaded, load, reviewer):
        rel, vec = loaded
        rid = self.first_hit(rel, vec, reviewer)
        result = self.change(rel, load, rid, 4, region="nort")
        assert result.quarantined == {"region_unknown": 1}
        assert search(rel, vec, reviewer, QUESTIONS[0], k=1).withheld == {"behind_source": 1}

    def test_a_later_good_version_clears_it(self, loaded, load, reviewer, roster):
        from fde_lab.etl.index import sync

        rel, vec = loaded
        rid = self.first_hit(rel, vec, reviewer)
        record = rel.records()[rid]
        body = {f: record[f] for f in FIELDS}
        load(4, write_extract(4, [Change(rid, record["version"] + 1, "U", body | {"region": "x"})]))
        load(5, write_extract(5, [Change(rid, record["version"] + 2, "U", body)]))
        sync(rel, vec, roster)
        result = search(rel, vec, reviewer, QUESTIONS[0], k=1)
        assert [h.request_id for h in result.hits] == [rid] and not result.withheld


@pytest.mark.parametrize(
    "query",
    [
        "",
        " ",
        "'; DROP TABLE vectors; --",
        "' OR 1=1 --",
        "%",
        "\x00\x01",
        "MRI " * 5000,
        "ＭＲＩ",
        "😀 MRI",
        "region = 'coast'",
    ],
)
def test_hostile_query_text_changes_nothing(loaded, reviewer, query):
    rel, vec = loaded
    before = vec.vectors()
    result = search(rel, vec, reviewer, query, k=MAX_K)
    records = rel.records()
    assert all(records[h.request_id]["region"] == "north" for h in result.hits)
    assert vec.vectors() == before


@pytest.mark.parametrize("bad", ["'; DROP TABLE vectors; --", "PX-1001' OR '1'='1", "%"])
def test_hostile_filter_values_match_nothing(loaded, reviewer, bad):
    rel, vec = loaded
    assert search(rel, vec, reviewer, "MRI", procedure_code=bad).hits == []
    assert search(rel, vec, reviewer, "MRI", status=bad).hits == []
