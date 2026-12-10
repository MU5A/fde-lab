"""The reconciliation names each kind of damage planted in either side, and the repair."""

from __future__ import annotations

from dataclasses import replace

import pytest

from fde_lab.etl.embed import embed, to_blob
from fde_lab.etl.index import sync
from fde_lab.etl.reconcile import Problem, reconcile, repair
from fde_lab.etl.source import FIELDS, Change, write_extract


def live_ids(rel, n=3):
    return sorted(rid for rid, r in rel.records().items() if not r["deleted"])[:n]


def deleted_id(rel):
    return next(rid for rid, r in rel.records().items() if r["deleted"])


REWRITE = "UPDATE vectors SET text = ?, vec = ? WHERE request_id = ?"


def plant(vec, sql, *args):
    with vec.transaction() as conn:
        conn.execute(sql, args)


def test_a_clean_load_has_nothing_to_report(loaded, roster):
    assert reconcile(*loaded, roster) == []


VECTOR_DAMAGE = {
    "vector_missing": "DELETE FROM vectors WHERE request_id = ?",
    "vector_stale": "UPDATE vectors SET version = version - 1 WHERE request_id = ?",
    "vector_metadata_drift": "UPDATE vectors SET status = 'decided' || status WHERE request_id = ?",
    "vector_embedder": "UPDATE vectors SET embedder = 'other-model-v2' WHERE request_id = ?",
    "vector_corrupt": "UPDATE vectors SET vec = zeroblob(1024) WHERE request_id = ?",
}


@pytest.mark.parametrize("code", sorted(VECTOR_DAMAGE))
def test_each_kind_of_vector_damage_is_named_and_repaired(loaded, roster, code):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    plant(vec, VECTOR_DAMAGE[code], rid)
    found = reconcile(rel, vec, roster)
    assert found == [Problem(code, rid)]
    assert repair(rel, vec, roster, found) == []


@pytest.mark.parametrize("blob", [b"\x00\x01\x02", b"", bytes(512)])
def test_a_vector_of_the_wrong_length_is_named_not_a_crash(loaded, roster, blob):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    plant(vec, "UPDATE vectors SET vec = ? WHERE request_id = ?", blob, rid)
    assert reconcile(rel, vec, roster) == [Problem("vector_corrupt", rid)]


def test_a_stale_content_hash_is_named(loaded, roster):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    plant(vec, "UPDATE vectors SET content_hash = 'x' WHERE request_id = ?", rid)
    assert reconcile(rel, vec, roster) == [Problem("vector_stale", rid)]


@pytest.mark.parametrize("field", ["region", "procedure_code", "status"])
def test_drift_in_any_filtered_field_is_named(loaded, roster, field):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    plant(vec, f"UPDATE vectors SET {field} = 'elsewhere' WHERE request_id = ?", rid)
    assert reconcile(rel, vec, roster) == [Problem("vector_metadata_drift", rid)]


def test_text_and_vector_replaced_together_are_still_caught(loaded, roster):
    """Someone writes other text with its own correct embedding: the vector matches the text, so
    only the comparison with the record catches it."""
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    text = "Referral for something else entirely."
    plant(vec, REWRITE, text, to_blob(embed(text)), rid)
    assert reconcile(rel, vec, roster) == [Problem("vector_text_mismatch", rid)]


def test_an_identifier_in_the_vector_side_is_named(loaded, roster, dataset):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    member = dataset["members"][0]
    text = f"Patient {member['name']}, member id {member['member_id']}."
    plant(vec, REWRITE, text, to_blob(embed(text)), rid)
    codes = {p.code for p in reconcile(rel, vec, roster)}
    assert codes == {"pii_in_index", "vector_text_mismatch"}
    assert repair(rel, vec, roster, reconcile(rel, vec, roster)) == []


def test_a_vector_for_a_withdrawn_record_and_for_no_record_are_orphans(loaded, roster):
    rel, vec = loaded
    gone = deleted_id(rel)
    with vec.transaction() as conn:
        row = dict(conn.execute("SELECT * FROM vectors LIMIT 1").fetchone())
        for rid in (gone, "SYN-R-999999"):
            conn.execute(
                "INSERT INTO vectors VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, *[row[k] for k in list(row)[1:]]),
            )
    found = reconcile(rel, vec, roster)
    assert found == [Problem("vector_orphan", gone), Problem("vector_orphan", "SYN-R-999999")]
    assert repair(rel, vec, roster, found) == []


def test_a_record_edited_by_hand_is_named_and_not_repaired(loaded, roster):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    with rel.transaction() as conn:
        conn.execute(
            "UPDATE records SET cost_estimate = cost_estimate + 1 WHERE request_id = ?", (rid,)
        )
    found = reconcile(rel, vec, roster)
    assert found == [Problem("record_tampered", rid)]
    assert repair(rel, vec, roster, found) == found


def test_a_missing_night_and_a_lagging_index_are_named(rel, vec, roster, load, files, nights):
    load(1, files[1])
    load(3, files[3])
    sync(rel, vec, roster)
    assert reconcile(rel, vec, roster) == [Problem("extract_missing", seq=2)]
    load(2, files[2])
    found = reconcile(rel, vec, roster)
    changed = {c.request_id for c in nights[1].changes}
    assert Problem("index_behind") in found
    assert {p.request_id for p in found if p.request_id} <= changed
    assert len(found) > 1
    sync(rel, vec, roster)
    assert reconcile(rel, vec, roster) == []


def test_a_record_with_a_newer_version_in_quarantine_is_behind_the_source(loaded, roster, load):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    record = rel.records()[rid]
    fields = {f: record[f] for f in FIELDS} | {"region": "nort"}
    load(4, write_extract(4, [Change(rid, record["version"] + 1, "U", fields)]))
    found = reconcile(rel, vec, roster)
    assert found == [Problem("record_behind_source", rid)]
    assert repair(rel, vec, roster, found) == found


def test_a_held_record_is_reported_for_a_person(rel, vec, roster, load, nights):
    first = next(c for c in nights[0].changes if c.op == "U")
    dirty = replace(first, record={**first.record, "note": "Call SYN-M- 000019 back."})
    load(1, write_extract(1, [dirty]))
    sync(rel, vec, roster)
    assert reconcile(rel, vec, roster) == [Problem("held_for_pii", first.request_id)]


def test_problems_carry_no_values_from_records(loaded, roster):
    rel, vec = loaded
    rid = live_ids(rel, 1)[0]
    plant(vec, "UPDATE vectors SET region = 'elsewhere' WHERE request_id = ?", rid)
    with rel.transaction() as conn:
        conn.execute("UPDATE records SET status = 'secret-value' WHERE request_id = ?", (rid,))
    found = reconcile(rel, vec, roster)
    assert "secret-value" not in repr(found) and "elsewhere" not in repr(found)
    assert {p.code for p in found} == {"record_tampered", "vector_metadata_drift"}
