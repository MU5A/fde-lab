"""The loader: whole-file refusals, row checks, versions, and what a bad file leaves behind."""

from __future__ import annotations

import csv
import io
from dataclasses import replace

import pytest

from fde_lab.etl.load import DUPLICATE, LOADED, REFUSED, check_row, load_file
from fde_lab.etl.source import COLUMNS, Change, write_extract
from fde_lab.etl.store import RelationalStore


def rows_of(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))


def to_bytes(lines: list[list[str]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(lines)
    return buf.getvalue().encode()


def snapshot(rel) -> dict:
    with rel.reading() as conn:
        return {
            t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in ("records", "changes", "files", "quarantine")
        }


def state(rel) -> dict:
    return {
        rid: (r["version"], r["deleted"], r["content_hash"]) for rid, r in rel.records().items()
    }


def upsert(base: Change, version: int, **fields) -> Change:
    return replace(base, version=version, op="U", record={**base.record, **fields})


@pytest.fixture
def first(nights):
    """A night-1 record to build hand-written changes from."""
    return next(c for c in nights[0].changes if c.op == "U")


class TestWholeFileRefusals:
    """A refused file writes nothing but its refusal, whatever is wrong with it."""

    def refused(self, rel, load, seq, data, reason, name=None):
        before = snapshot(rel)
        result = load(seq, data, name)
        assert (result.status, result.reason) == (REFUSED, reason)
        assert snapshot(rel) == before
        assert rel.refusals()[-1]["reason"] == reason

    @pytest.mark.parametrize(
        "name",
        [
            "acme_preauth_00002.csv",
            "ACME_PREAUTH_2.csv",
            "ACME_PREAUTH_00002.csv.bak",
            "../ACME_PREAUTH_00002.csv",
            "ACME_PREAUTH_0000２.csv",
        ],
    )
    def test_a_name_off_the_pattern(self, rel, load, files, name):
        self.refused(rel, load, 2, files[2], "name_invalid", name)

    def test_bytes_that_are_not_utf8(self, rel, load, files):
        self.refused(rel, load, 2, files[2].replace(b"Referral", b"R\xe9ferral", 1), "not_utf8")

    @pytest.mark.parametrize(
        "change",
        [
            lambda h: h[::-1],
            lambda h: [c.upper() for c in h],
            lambda h: [*h, "extra"],
            lambda h: h[:-1],
            lambda h: ["cost" if c == "cost_estimate" else c for c in h],
            lambda h: [h[1], h[0], *h[2:]],
            lambda h: [" " + h[0], *h[1:]],
        ],
        ids=["reversed", "upper", "extra", "missing", "renamed", "swapped", "padded"],
    )
    def test_a_header_off_the_contract(self, rel, load, files, change):
        lines = rows_of(files[2])
        lines[0] = change(lines[0])
        self.refused(rel, load, 2, to_bytes(lines), "schema_mismatch")

    def test_an_empty_file(self, rel, load):
        self.refused(rel, load, 2, b"", "schema_mismatch")

    def test_a_missing_trailer(self, rel, load, files):
        self.refused(rel, load, 2, to_bytes(rows_of(files[2])[:-1]), "trailer_missing")

    def test_a_trailer_with_another_marker(self, rel, load, files):
        lines = rows_of(files[2])
        lines[-1][0] = "TRAILER"
        self.refused(rel, load, 2, to_bytes(lines), "trailer_missing")

    def test_a_lost_withdrawal_row(self, rel, load, files):
        """A withdrawal has no amount, so only the row count can see it go."""
        lines = rows_of(files[2])
        del lines[next(i for i, r in enumerate(lines[1:-1], start=1) if r[2] == "D")]
        self.refused(rel, load, 2, to_bytes(lines), "control_totals_mismatch")

    def test_a_trailer_in_the_middle(self, rel, load, files):
        lines = rows_of(files[2])
        lines.insert(5, lines[-1])
        self.refused(rel, load, 2, to_bytes(lines), "trailer_not_last")

    def test_a_trailer_for_another_night(self, rel, load, files):
        lines = rows_of(files[2])
        lines[-1][1] = "00003"
        self.refused(rel, load, 2, to_bytes(lines), "trailer_sequence_mismatch")

    def test_a_file_renamed_to_another_night(self, rel, load, files):
        self.refused(rel, load, 3, files[2], "trailer_sequence_mismatch")

    def test_an_unreadable_trailer(self, rel, load, files):
        lines = rows_of(files[2])
        lines[-1][2] = "sixty-four"
        self.refused(rel, load, 2, to_bytes(lines), "trailer_unreadable")

    def test_a_lost_row(self, rel, load, files):
        lines = rows_of(files[2])
        del lines[10]
        self.refused(rel, load, 2, to_bytes(lines), "control_totals_mismatch")

    def test_an_added_row(self, rel, load, files):
        lines = rows_of(files[2])
        lines.insert(3, lines[2])
        self.refused(rel, load, 2, to_bytes(lines), "control_totals_mismatch")

    def test_a_changed_amount(self, rel, load, files):
        lines = rows_of(files[2])
        row = next(r for r in lines[1:-1] if r[2] == "U")
        row[COLUMNS.index("cost_estimate")] = str(int(row[COLUMNS.index("cost_estimate")]) + 10)
        self.refused(rel, load, 2, to_bytes(lines), "control_totals_mismatch")

    def test_an_amount_that_is_not_a_number(self, rel, load, files):
        lines = rows_of(files[2])
        row = next(r for r in lines[1:-1] if r[2] == "U")
        row[COLUMNS.index("cost_estimate")] = "1,690"
        self.refused(rel, load, 2, to_bytes(lines), "control_totals_unverifiable")

    @pytest.mark.parametrize("width", [5, 12, 14])
    def test_a_row_with_the_wrong_number_of_columns(self, rel, load, files, width):
        lines = rows_of(files[2])
        withdrawal = next(i for i, r in enumerate(lines[1:-1], start=1) if r[2] == "D")
        lines[withdrawal] = (lines[withdrawal] + ["x"])[:width]
        self.refused(rel, load, 2, to_bytes(lines), "row_width")

    def test_a_quote_left_open(self, rel, load, files):
        broken = files[2].replace(b'"Referral', b'""Referral', 1)
        self.refused(rel, load, 2, broken, "malformed_csv")

    def test_every_cut_of_a_file_is_refused_and_writes_nothing(self, rel, load, files):
        """A transfer cut off at any byte, sampled every 37 bytes and at every line end."""
        data = files[2]
        cuts = set(range(1, len(data), 37)) | {i + 1 for i, b in enumerate(data) if b == 10}
        cuts.discard(len(data))
        before = snapshot(rel)
        for cut in sorted(cuts):
            assert load(2, data[:cut]).status == REFUSED, cut
        assert snapshot(rel) == before
        assert load(2, data).status == LOADED

    def test_the_same_night_with_other_bytes_after_it_loaded(self, rel, load, files, nights):
        assert load(1, files[1]).status == LOADED
        other = write_extract(1, nights[0].changes[:-1])
        self.refused(rel, load, 1, other, "sequence_reused")


class TestFilesAndOrder:
    def test_a_file_delivered_twice_changes_nothing(self, rel, load, files):
        load(1, files[1])
        before = snapshot(rel)
        result = load(1, files[1])
        assert (result.status, result.seq) == (DUPLICATE, 1)
        assert snapshot(rel) == before

    def test_a_refused_file_can_be_sent_again(self, rel, load, files):
        assert load(2, files[2][:500]).status == REFUSED
        assert load(2, files[2]).status == LOADED

    def test_a_byte_order_mark_and_crlf_load_the_same_records(
        self, tmp_path, load, rel, files, directory
    ):
        load(1, files[1])
        other = RelationalStore(tmp_path / "other.db")
        dressed = b"\xef\xbb\xbf" + files[1].replace(b"\n", b"\r\n")
        result = load_file(other, "ACME_PREAUTH_00001.csv", dressed, directory)
        assert result.status == LOADED
        assert state(other) == state(rel)

    def test_any_order_of_files_ends_in_the_same_state(self, tmp_path, files, nights, directory):
        orders = [
            [1, 2, 3, 4, 5, 6],
            [6, 5, 4, 3, 2, 1],
            [3, 1, 6, 2, 5, 4],
            [1, 1, 4, 2, 6, 3, 5, 2],
        ]
        states = []
        for k, order in enumerate(orders):
            store = RelationalStore(tmp_path / f"order{k}.db")
            for seq in order:
                load_file(store, f"ACME_PREAUTH_{seq:05d}.csv", files[seq], directory)
            states.append(state(store))
        assert all(s == states[0] for s in states)
        truth = nights[5].truth
        assert {rid: (s[0], bool(s[1])) for rid, s in states[0].items()} == {
            rid: (t["version"], t["deleted"]) for rid, t in truth.items()
        }

    def test_a_withdrawal_is_not_undone_by_an_older_row_that_arrives_later(self, rel, load, first):
        load(1, write_extract(1, [first]))
        load(2, write_extract(2, [Change(first.request_id, 3, "D", None)]))
        load(3, write_extract(3, [upsert(first, 2, status="in_review")]))
        record = rel.records()[first.request_id]
        assert (record["version"], record["deleted"]) == (3, 1)

    def test_two_rows_for_one_record_in_one_file_apply_in_version_order(self, rel, load, first):
        rows = [upsert(first, 3, status="decided"), upsert(first, 2, status="in_review")]
        result = load(1, write_extract(1, [first, *rows]))
        assert result.applied == 3
        record = rel.records()[first.request_id]
        assert (record["version"], record["status"]) == (3, "decided")

    def test_the_same_version_with_other_content_is_quarantined(self, rel, load, first):
        load(1, write_extract(1, [first]))
        result = load(2, write_extract(2, [upsert(first, 1, status="decided")]))
        assert result.quarantined == {"version_conflict": 1}
        assert rel.records()[first.request_id]["status"] == first.record["status"]

    def test_the_same_version_with_the_same_content_is_stale(self, rel, load, first):
        load(1, write_extract(1, [first]))
        result = load(2, write_extract(2, [first]))
        assert (result.applied, result.stale, result.quarantined) == (0, 1, {})

    def test_every_applied_change_is_in_the_change_log_and_nothing_else(self, rel, load, files):
        for seq in (1, 3, 2, 3):
            load(seq, files[seq])
        with rel.reading() as conn:
            logged = conn.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
        assert logged == sum(f["applied"] for f in rel.files())


GOOD = {
    "request_id": "SYN-R-000001",
    "version": "2",
    "op": "U",
    "member_id": "SYN-M-000019",
    "region": "north",
    "provider_id": "SYN-P-0036",
    "procedure_code": "PX-1001",
    "diagnosis_code": "DX-101",
    "urgency": "routine",
    "requested_date": "2026-07-06",
    "cost_estimate": "1690",
    "status": "received",
    "note": "Referral for Lumbar spine MRI (PX-1001).",
}


class TestRowChecks:
    def test_a_good_row_passes(self, directory):
        assert check_row(GOOD, directory) is None

    @pytest.mark.parametrize(
        "field,value,reason",
        [
            ("request_id", "SYN-R-1", "request_id_malformed"),
            ("request_id", "SYN-R-000001 ", "request_id_malformed"),
            ("request_id", "syn-r-000001", "request_id_malformed"),
            ("request_id", "SYN-R-00000１", "request_id_malformed"),
            ("version", "0", "version_invalid"),
            ("version", "-2", "version_invalid"),
            ("version", "2.0", "version_invalid"),
            ("version", "02", "version_invalid"),
            ("version", "1" * 12, "version_invalid"),
            ("version", "２", "version_invalid"),
            ("version", "1２", "version_invalid"),
            ("op", "u", "op_unknown"),
            ("op", "", "op_unknown"),
            ("member_id", "SYN-M-999999", "member_unknown"),
            ("region", "North", "region_unknown"),
            ("region", "*", "region_unknown"),
            ("provider_id", "SYN-P-9999", "provider_unknown"),
            ("procedure_code", "PX-0000", "procedure_unknown"),
            ("diagnosis_code", "DX-191", "diagnosis_not_for_procedure"),
            ("urgency", "URGENT", "urgency_invalid"),
            ("requested_date", "2026-02-30", "date_invalid"),
            ("requested_date", "07/06/2026", "date_invalid"),
            ("requested_date", "2026-7-6", "date_invalid"),
            ("requested_date", "20260706", "date_invalid"),
            ("cost_estimate", "0", "cost_invalid"),
            ("cost_estimate", "-1690", "cost_invalid"),
            ("cost_estimate", "1690.00", "cost_invalid"),
            ("cost_estimate", "01690", "cost_invalid"),
            ("cost_estimate", "１６９０", "cost_invalid"),
            ("cost_estimate", "1６９０", "cost_invalid"),
            ("status", "closed", "status_invalid"),
            ("note", "   ", "note_missing"),
        ],
    )
    def test_each_bad_value_has_its_reason(self, directory, field, value, reason):
        assert check_row({**GOOD, field: value}, directory) == reason

    def test_a_withdrawal_needs_only_an_id_and_a_version(self, directory):
        row = {c: "" for c in COLUMNS} | {"request_id": "SYN-R-000001", "version": "3", "op": "D"}
        assert check_row(row, directory) is None

    def test_a_bad_row_is_quarantined_and_the_rest_of_the_file_loads(self, rel, load, first):
        bad = upsert(first, 1, requested_date="2026-02-30")
        other = replace(first, request_id="SYN-R-999998")
        result = load(1, write_extract(1, [bad, other]))
        assert (result.status, result.applied, result.quarantined) == (
            LOADED,
            1,
            {"date_invalid": 1},
        )
        assert set(rel.records()) == {"SYN-R-999998"}

    def test_quarantine_carries_codes_and_never_values(self, rel, load, first):
        secret = "Patient Zainab Okafor, phone +1-202-555-0199, SSN 900-12-3456."
        bad = upsert(first, 1, note=secret, status="closed")
        load(1, write_extract(1, [bad]))
        dumped = repr(rel.quarantine()) + repr(rel.refusals())
        for value in ("Zainab", "555-0199", "900-12-3456", "closed", first.record["member_id"]):
            assert value not in dumped
        assert rel.quarantine()[0]["reason"] == "status_invalid"

    def test_text_that_looks_like_a_formula_or_sql_is_stored_as_text(self, rel, load, first):
        note = '=HYPERLINK("http://x") \'; DROP TABLE records; -- "quoted", commas'
        load(1, write_extract(1, [upsert(first, 1, note=note)]))
        assert rel.records()[first.request_id]["note"] == note
