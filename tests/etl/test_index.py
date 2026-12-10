"""The sync from the relational side to the vector side."""

from __future__ import annotations

from dataclasses import replace

from fde_lab.etl.embed import EMBEDDER, embed, from_blob
from fde_lab.etl.index import sync
from fde_lab.etl.source import FIELDS, Change, write_extract
from fde_lab.pii.proxy import residue


def snapshot(vec):
    with vec.reading() as conn:
        return (
            [tuple(r) for r in conn.execute("SELECT * FROM vectors ORDER BY request_id")],
            [tuple(r) for r in conn.execute("SELECT * FROM held ORDER BY request_id")],
            vec.cursor(),
        )


def test_every_live_record_has_one_vector_built_from_its_current_version(loaded):
    rel, vec = loaded
    records, vectors = rel.records(), vec.vectors()
    live = {rid for rid, r in records.items() if not r["deleted"]}
    assert set(vectors) == live
    for rid, v in vectors.items():
        r = records[rid]
        assert (v["version"], v["content_hash"], v["region"]) == (
            r["version"],
            r["content_hash"],
            r["region"],
        )
        assert (v["procedure_code"], v["status"], v["embedder"]) == (
            r["procedure_code"],
            r["status"],
            EMBEDDER,
        )
        assert from_blob(v["vec"]).tobytes() == embed(v["text"]).tobytes()


def test_the_vector_side_holds_no_identifier(loaded, roster, dataset):
    _, vec = loaded
    members = {m["member_id"]: m for m in dataset["members"]}
    for v in vec.vectors().values():
        assert residue(v["text"], roster) == []
        assert "SYN-M-" not in v["text"] and "555-01" not in v["text"]
    for request in dataset["requests"][:200]:
        member = members[request["member_id"]]
        text = vec.vectors().get(request["request_id"], {}).get("text", "")
        assert member["name"] not in text and member["ssn"] not in text


def test_a_note_that_masking_cannot_clean_is_held_and_never_stored(rel, vec, roster, load, nights):
    first = next(c for c in nights[0].changes if c.op == "U")
    # A member id with a space in it: the masker's pattern misses it, the residue check does not.
    dirty = replace(first, record={**first.record, "note": "Follow up for SYN-M- 000019 today."})
    load(1, write_extract(1, [dirty]))
    sync(rel, vec, roster)
    assert vec.vectors() == {}
    with vec.reading() as conn:
        held = [dict(r) for r in conn.execute("SELECT * FROM held")]
    assert held == [{"request_id": first.request_id, "version": 1, "reason": "pii_residue"}]
    clean = replace(dirty, version=2, record=first.record)
    load(2, write_extract(2, [clean]))
    sync(rel, vec, roster)
    assert set(vec.vectors()) == {first.request_id}
    with vec.reading() as conn:
        assert conn.execute("SELECT COUNT(*) FROM held").fetchone()[0] == 0


def test_a_withdrawal_removes_the_vector(loaded, roster, load, nights):
    rel, vec = loaded
    rid = next(iter(vec.vectors()))
    version = rel.records()[rid]["version"] + 1
    load(4, write_extract(4, [Change(rid, version, "D", None)]))
    sync(rel, vec, roster)
    assert rid not in vec.vectors()


def test_a_move_to_another_region_moves_the_vector(loaded, roster, load):
    rel, vec = loaded
    rid, record = next((k, r) for k, r in rel.records().items() if not r["deleted"])
    other = "coast" if record["region"] != "coast" else "north"
    fields = {f: record[f] for f in FIELDS} | {"region": other}
    load(4, write_extract(4, [Change(rid, record["version"] + 1, "U", fields)]))
    sync(rel, vec, roster)
    assert vec.vectors()[rid]["region"] == other


def test_a_second_sync_changes_nothing(loaded, roster):
    rel, vec = loaded
    before = snapshot(vec)
    assert sync(rel, vec, roster) == 0
    assert snapshot(vec) == before


def test_batch_size_does_not_change_the_result(tmp_path, rel, roster, load, files):
    from fde_lab.etl.store import VectorStore

    for seq in (1, 2, 3, 4):
        load(seq, files[seq])
    one, many = VectorStore(tmp_path / "one.db"), VectorStore(tmp_path / "many.db")
    sync(rel, one, roster, batch=100_000)
    sync(rel, many, roster, batch=7)
    assert snapshot(one) == snapshot(many)


def test_the_cursor_ends_at_the_last_change(loaded):
    rel, vec = loaded
    with rel.reading() as conn:
        assert vec.cursor() == conn.execute("SELECT MAX(seq) FROM changes").fetchone()[0]


def test_a_failure_before_commit_leaves_the_vector_side_as_it_was(loaded, roster, load, files):
    rel, vec = loaded
    load(4, files[4])
    before = snapshot(vec)

    def boom(point):
        if point == "index.before_commit":
            raise RuntimeError("simulated failure")

    try:
        sync(rel, vec, roster, fault=boom)
    except RuntimeError:
        pass
    assert snapshot(vec) == before
    assert sync(rel, vec, roster) == 64
