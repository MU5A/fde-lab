"""The simulated platform's history, its file format, and the faulty channel."""

from __future__ import annotations

import subprocess
import sys
from collections import Counter

from fde_lab.etl import channel
from fde_lab.etl.embed import EMBEDDER, cosine, embed
from fde_lab.etl.load import parse
from fde_lab.etl.source import (
    COLUMNS,
    DELETES_PER_NIGHT,
    FIRST_NIGHT,
    NIGHTS,
    UPDATES_PER_NIGHT,
    control_totals,
    file_name,
    history,
)


def test_the_history_is_deterministic(dataset, nights):
    assert history(dataset) == nights


def test_the_first_night_carries_1300_requests_and_every_later_night_64_changes(nights):
    assert len(nights) == NIGHTS + 1
    assert len(nights[0].changes) == FIRST_NIGHT
    for night in nights[1:]:
        assert len(night.changes) == 20 + DELETES_PER_NIGHT + UPDATES_PER_NIGHT


def test_versions_go_up_by_one_per_change_and_nothing_changes_after_a_withdrawal(nights):
    seen: dict[str, int] = {}
    withdrawn: set[str] = set()
    for night in nights:
        for change in sorted(night.changes, key=lambda c: (c.request_id, c.version)):
            assert change.request_id not in withdrawn
            assert change.version == seen.get(change.request_id, 0) + 1
            seen[change.request_id] = change.version
            if change.op == "D":
                withdrawn.add(change.request_id)


def test_the_history_holds_every_trap_the_loader_must_handle(nights):
    """Two changes to one record in one file, in an order other than their versions, and a
    record created and withdrawn in the same night."""
    twice = out_of_order = born_and_gone = 0
    for night in nights[1:]:
        by_id: dict[str, list] = {}
        for change in night.changes:
            by_id.setdefault(change.request_id, []).append(change)
        for changes in by_id.values():
            if len(changes) > 1:
                twice += 1
                versions = [c.version for c in changes]
                out_of_order += versions != sorted(versions)
                born_and_gone += {c.version for c in changes} >= {1} and any(
                    c.op == "D" for c in changes
                )
    assert twice >= 5 and out_of_order >= 1 and born_and_gone >= 1


def test_the_truth_after_each_night_is_the_changes_applied_in_version_order(nights):
    state: dict[str, dict] = {}
    for night in nights:
        for change in sorted(night.changes, key=lambda c: (c.request_id, c.version)):
            state[change.request_id] = {
                "version": change.version,
                "deleted": change.op == "D",
                **(change.record or {}),
            }
        assert state == night.truth


def test_every_kind_of_update_happens(nights):
    kinds = Counter()
    for before, night in zip(nights, nights[1:], strict=False):
        for change in night.changes:
            old = before.truth.get(change.request_id)
            if change.op != "U" or old is None or old["deleted"]:
                continue
            for field in ("status", "cost_estimate", "note", "region"):
                kinds[field] += old[field] != change.record[field]
    assert all(kinds[f] >= 10 for f in ("status", "cost_estimate", "note", "region")), kinds


def test_a_written_file_parses_back_to_its_rows_and_totals(nights, files):
    for night in nights[:3]:
        seq, rows, trailer = parse(file_name(night.seq), files[night.seq])
        assert seq == night.seq
        assert [r["request_id"] for r in rows] == [c.request_id for c in night.changes]
        assert (int(trailer[2]), int(trailer[3])) == control_totals(night.changes)
        assert all(tuple(r) == COLUMNS for r in rows)


def test_the_faulty_schedule_delivers_what_the_doc_says(nights, files):
    deliveries = channel.faulty(nights)
    assert [(d.name[-9:-4], d.label) for d in deliveries] == [
        ("00001", "on time"),
        ("00002", "on time"),
        ("00003", "on time"),
        ("00003", "delivered again"),
        ("00004", "six bad rows"),
        ("00006", "early"),
        ("00005", "late"),
        ("00007", "cut off"),
        ("00008", "on time"),
        ("00007", "sent again in full"),
        ("00009", "byte-order mark and CRLF"),
        ("00010", "renamed column"),
        ("00011", "on time"),
        ("00010", "sent again with the contract header"),
    ]
    assert deliveries[3].data == deliveries[2].data
    assert deliveries[7].data == files[7][: len(files[7]) * 6 // 10]
    assert deliveries[9].data == files[7] and deliveries[13].data == files[10]
    assert deliveries[10].data.startswith(b"\xef\xbb\xbf") and b"\r\n" in deliveries[10].data


def test_each_bad_row_damages_one_field_of_one_row(nights):
    original, bad = nights[3].changes, channel.damage_rows(nights[3].changes)
    changed = [(o, b) for o, b in zip(original, bad, strict=True) if o != b]
    assert len(changed) == len(channel.BAD_ROWS)
    for (o, b), (column, value) in zip(changed, channel.BAD_ROWS, strict=True):
        if column == "request_id":
            assert b.request_id == value and b.record == o.record
        else:
            assert b.record == {**o.record, column: value}


def test_the_embedding_does_not_depend_on_the_hash_seed():
    code = "from fde_lab.etl.embed import embed; print(embed('lumbar spine MRI').tobytes().hex())"
    outputs = {
        subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env={"PYTHONHASHSEED": seed, "PATH": ""},
        ).stdout
        for seed in ("0", "1", "12345")
    }
    assert outputs == {embed("lumbar spine MRI").tobytes().hex() + "\n"}
    assert EMBEDDER == "hash-ngram-256-v1"


def test_an_embedding_is_unit_length_and_empty_text_is_zero():
    assert abs(sum(x * x for x in embed("knee replacement")) - 1) < 1e-5
    assert set(embed("")) == {0.0} and set(embed("!!! ...")) == {0.0}


def test_shared_spellings_count_and_unrelated_words_do_not():
    """Trigrams make words with a common stem close; that is all this embedding knows."""
    assert cosine(embed("radiculopathy"), embed("radicular")) > 0.4
    assert cosine(embed("radiculopathy"), embed("fusion")) < 0.1
