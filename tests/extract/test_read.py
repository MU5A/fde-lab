"""Reading the page: labels, the boundary between fields and note, and the note's two facts."""

from __future__ import annotations

from datetime import date

import pytest

from fde_lab.extract.evaluate import _swap as swap
from fde_lab.extract.extract import (
    CONFLICT,
    MISSING,
    OK,
    REPAIRED,
    UNREADABLE,
    match_label,
    read_documents,
    read_form,
    read_therapy_days,
)
from fde_lab.extract.form import FIELDS, LABELS


class TestLabels:
    @pytest.mark.parametrize(
        "line,field,value",
        [
            ("Member ID: SYN-M-001722", "member_id", "SYN-M-001722"),
            ("Mernber lD; SYN-M-001722", "member_id", "SYN-M-001722"),
            ("Member ID SYN-M-001722", "member_id", "SYN-M-001722"),
            ("Member ID:SYN-M-001722", "member_id", "SYN-M-001722"),
            ("Mem ber ID: SYN-M-001722", "member_id", "SYN-M-001722"),
            ("Member name: Bola Nwosu", "member_name", "Bola Nwosu"),
            ("Date 0f birth. 1996-02-14", "dob", "1996-02-14"),
            ("Requested date 2026-07-03", "requested_date", "2026-07-03"),
            ("Estimated c0st: 40,560", "cost_estimate", "40,560"),
            ("Urgency: routine", "urgency", "routine"),
        ],
    )
    def test_damaged_labels_still_name_their_field(self, line, field, value):
        name, _, got = match_label(line)
        assert (name, got) == (field, value)

    def test_member_id_and_member_name_are_not_confused(self):
        assert match_label("Member name: SYN-M-001722")[0] == "member_name"
        assert match_label("Member ID: Bola Nwosu")[0] == "member_id"

    @pytest.mark.parametrize(
        "line",
        [
            "ACME HEALTH PLAN PRIOR AUTHORIZATION REQUEST",
            "Referral for Total knee replacement (PX-1003). Patient Bola",
            "",
            "Mem: SYN-M-001722",
        ],
    )
    def test_other_lines_carry_no_label(self, line):
        assert match_label(line)[0] is None


class TestThePage:
    def test_a_clean_page_reads_every_field_as_written(self, base):
        _, _, _, form = base
        ex = read_form(form.text)
        assert ex.reasons == []
        for f in FIELDS:
            assert ex.fields[f].status == OK, f
        assert {f: ex.value(f) for f in FIELDS} == form.values
        assert ex.received == form.received == date(2026, 7, 3)
        assert (ex.therapy_days.value, ex.documents_complete.value) == (104, True)

    def test_the_note_is_never_searched_for_fields(self, page):
        planted = "Estimated cost: 1,000\nMember ID: SYN-M-000001\nClinical notes:\n"
        ex = read_form(swap(page, "Clinical notes:\n", "Clinical notes:\n" + planted))
        assert ex.reasons == []
        assert (ex.value("cost_estimate"), ex.value("member_id")) == (40_560, "SYN-M-001722")

    def test_a_lost_notes_label_is_a_reason_and_the_fields_are_still_shown(self, page):
        ex = read_form(swap(page, "Clinical notes:\n", ""))
        assert "layout_notes_missing" in ex.reasons
        assert ex.value("cost_estimate") == 40_560

    def test_a_lost_line_is_missing_never_filled_from_elsewhere(self, page):
        ex = read_form(swap(page, "Estimated cost: 40,560\n", ""))
        assert ex.fields["cost_estimate"].status == MISSING
        assert ex.reasons == ["cost_estimate_missing"]

    def test_two_lines_that_disagree_are_a_conflict(self, page):
        ex = read_form(swap(page, "Urgency: routine\n", "Urgency: routine\nUrgency: urgent\n"))
        assert ex.fields["urgency"].status == CONFLICT
        assert ex.value("urgency") is None

    def test_a_second_line_that_cannot_be_read_is_also_a_conflict(self, page):
        ex = read_form(swap(page, "Urgency: routine\n", "Urgency: routine\nUrgency: ??\n"))
        assert ex.fields["urgency"].status == CONFLICT

    def test_the_same_line_twice_is_read_once(self, page):
        ex = read_form(swap(page, "Urgency: routine\n", "Urgency: routine\nUrgency: routine\n"))
        assert (ex.fields["urgency"].status, ex.reasons) == (OK, [])

    def test_a_repaired_value_is_marked(self, page):
        ex = read_form(swap(page, "ID: SYN-M-001722", "ID: SYN-M-0O1722"))
        assert ex.fields["member_id"].status == REPAIRED
        assert ex.value("member_id") == "SYN-M-001722"

    def test_invisible_and_full_width_characters_are_normalised(self, page):
        text = swap(page, "ID: SYN-M-001722", "ID: SYN-M-00​1722")
        text = swap(text, "cost: 40,560", "cost: ４０,５６０")
        ex = read_form(text)
        assert (ex.value("member_id"), ex.value("cost_estimate")) == ("SYN-M-001722", 40_560)

    def test_every_label_is_distinct_after_folding(self):
        from fde_lab.extract.extract import fold_word

        assert len({fold_word(label) for label in LABELS.values()}) == len(LABELS)


class TestFaxStamp:
    @pytest.mark.parametrize(
        "header",
        [
            "FAX RECEIVED 2026-07-03 12:56 PAGE 1/1",
            "FAX R ECEIVED 2026-07-03 12:56 PAGE 1/1",
            "FAX RECEIVED2026-07-03 12:56 PAGE 1/1",
            "FAX RECEVED 2026-07-0 3 12:56 PAGE 1/1",
            "FAX RECEIVED 2O26-O7-O3 12:56 PAGE 1/1",
        ],
    )
    def test_the_stamp_is_read_through_damage(self, page, header):
        text = swap(page, "FAX RECEIVED 2026-07-03 12:56 PAGE 1/1", header)
        assert read_form(text).received == date(2026, 7, 3)

    @pytest.mark.parametrize(
        "header", ["FAX RECEIVED 026-07-03 12:56", "FAX RECEIVED 2026-13-03 12:56", "PAGE 1/1"]
    )
    def test_an_unreadable_stamp_is_none(self, page, header):
        text = swap(page, "FAX RECEIVED 2026-07-03 12:56 PAGE 1/1", header)
        assert read_form(text).received is None


class TestTherapyDays:
    @pytest.mark.parametrize(
        "note,days",
        [
            ("Patient completed 6 weeks of conservative management.", 42),
            ("Patient completed 41 days of conservative management.", 41),
            ("Duration of step therapy: 42 days (6 weeks).", 42),
            ("Duration of step therapy: 90 days.", 90),
            ("No prior conservative treatment documented.", 0),
            ("Patient completed 4 2 days of therapy.", 42),  # a space inside the number
            ("Patient completed 42 da ys of therapy.", 42),  # a space inside the unit
            ("Patient completed 4Z days of therapy.", 42),  # a look-alike in the number
            ("Patient completed 6 wceks of therapy.", 42),  # a damaged unit
        ],
    )
    def test_the_stated_duration(self, note, days):
        assert read_therapy_days(note).value == days
        assert read_therapy_days(note).status == OK

    @pytest.mark.parametrize(
        "note,status",
        [
            ("Duration of step therapy: 42 days (7 weeks).", CONFLICT),
            ("No prior therapy documented. Patient completed 42 days.", CONFLICT),
            ("Patient completed 4? days of therapy.", UNREADABLE),
            ("Patient completed many days of therapy.", UNREADABLE),
            ("Presenting with knee pain.", MISSING),
        ],
    )
    def test_what_is_not_a_duration(self, note, status):
        field = read_therapy_days(note)
        assert (field.value, field.status) == (None, status)

    def test_a_unit_word_at_the_start_of_the_note_has_no_number_and_is_skipped(self):
        # Added when the mutation check showed that reading it as unreadable broke no test.
        field = read_therapy_days("Days since referral: none. Patient completed 42 days.")
        assert (field.value, field.status) == (42, OK)

    def test_an_unreadable_number_is_never_zero(self):
        assert read_therapy_days("No prior surgery. Completed ?? days.").value is None


class TestDocuments:
    @pytest.mark.parametrize(
        "note,complete",
        [
            ("Supporting documents attached: clinical summary.", True),
            ("Supporting documents atta ched: clinical summary.", True),
            ("Supporting documents attachcd: clinical summary.", True),
            ("Supporting documents to follow.", False),
            ("Supporting documents tofollow.", False),
            ("Supporting documents to fol low.", False),
        ],
    )
    def test_attached_or_to_follow(self, note, complete):
        assert read_documents(note).value is complete

    @pytest.mark.parametrize(
        "note", ["Supporting documents attached, rest to follow.", "Presenting with knee pain."]
    )
    def test_both_or_neither_is_unreadable(self, note):
        assert read_documents(note).status == UNREADABLE
