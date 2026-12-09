"""The typed parsers: what each repairs, and what each refuses instead of guessing."""

from __future__ import annotations

from datetime import date

import pytest

from fde_lab.extract.extract import (
    Unreadable,
    parse_cost,
    parse_date,
    parse_diagnosis_code,
    parse_member_id,
    parse_name,
    parse_procedure_code,
    parse_provider_id,
    parse_urgency,
)


class TestIds:
    def test_a_clean_id_is_read_as_written(self):
        assert parse_member_id("SYN-M-001722") == ("SYN-M-001722", False)

    @pytest.mark.parametrize(
        "raw",
        [
            "SYN-M-0O1722",  # O for 0
            "SYN-M-00l722",  # l for 1
            "SYN-M-00I722",  # I for 1
            "SYN-M-0017ZZ",  # Z for 2
            "5YN-M-001722",  # 5 for S
            "SYN-rn-001722",  # rn for m
            "SYN~M~001722",  # tilde for hyphen
            "SYN-M-00 1722",  # a space inside
            "SYN-M-001,722",  # a stray mark
            "syn-m-001722",  # lower case letters
        ],
    )
    def test_look_alikes_in_their_own_part_are_repaired(self, raw):
        assert parse_member_id(raw) == ("SYN-M-001722", True)

    def test_b_is_six_and_capital_b_is_eight(self):
        assert parse_member_id("SYN-M-00b8B0")[0] == "SYN-M-006880"

    @pytest.mark.parametrize(
        "raw",
        [
            "SYN-M-00172",  # a digit lost
            "SYN-M-0017222",  # a digit too many
            "SYN-M-00?722",  # an unreadable mark
            "SYN-P-001722",  # the wrong kind of id
            "XYN-M-001722",  # a letter that is not a look-alike
            "SYN-M-О01722",  # Cyrillic O
            "SYN-M-١٧٢٢٠٠",  # Arabic-Indic digits
            "",
        ],
    )
    def test_anything_else_is_unreadable(self, raw):
        with pytest.raises(Unreadable):
            parse_member_id(raw)

    def test_each_kind_of_code(self):
        assert parse_provider_id("SYN-P-0O19") == ("SYN-P-0019", True)
        assert parse_procedure_code("PX-1OO3") == ("PX-1003", True)
        assert parse_procedure_code("PX-1003") == ("PX-1003", False)
        assert parse_diagnosis_code("0X-121") == ("DX-121", True)
        with pytest.raises(Unreadable):
            parse_procedure_code("PX-103")
        with pytest.raises(Unreadable):
            parse_diagnosis_code("DX-1211")

    def test_a_digit_read_as_another_digit_cannot_be_seen(self):
        # This is the failure the cross-checks exist for: the id is well formed and wrong.
        assert parse_member_id("SYN-M-001772") == ("SYN-M-001772", False)


class TestDates:
    @pytest.mark.parametrize(
        "raw",
        ["2026-07-03", "07/03/2026", "3 Jul 2026", "03 Jul 2026", "2O26-O7-O3", "3 Ju1 2026"],
    )
    def test_each_written_style(self, raw):
        assert parse_date(raw)[0] == date(2026, 7, 3)

    def test_stray_marks_and_spaces_are_ignored(self):
        assert parse_date("2026-07-`03")[0] == date(2026, 7, 3)
        assert parse_date("1,996-02-14")[0] == date(1996, 2, 14)
        assert parse_date("14 .Feb 1996")[0] == date(1996, 2, 14)

    def test_repaired_is_true_only_when_something_was_changed(self):
        assert parse_date("2026-07-03")[1] is False
        assert parse_date("07/03/2026")[1] is False
        assert parse_date("3 Jul 2026")[1] is False
        assert parse_date("2O26-07-03")[1] is True

    @pytest.mark.parametrize(
        "raw",
        [
            "13/07/2026",  # day first: refused, not read the other way round
            "2026-02-30",  # no such day
            "2026-07-3",  # a digit lost
            "3 Jly 2026",  # not a month
            "202607",
            "",
        ],
    )
    def test_unreadable_dates(self, raw):
        with pytest.raises(Unreadable):
            parse_date(raw)


class TestCost:
    @pytest.mark.parametrize("raw", ["40,560", "40560", "$40,560.00", "USD 40,560", "U5D 40,560"])
    def test_each_written_style(self, raw):
        assert parse_cost(raw)[0] == 40_560

    def test_look_alikes_are_repaired(self):
        assert parse_cost("4O,S6O") == (40_560, True)
        assert parse_cost("40,560") == (40_560, False)

    @pytest.mark.parametrize(
        "raw",
        [
            "40.560",  # a thousands dot or a decimal point: refused
            "40,56",  # a digit lost after the comma
            "4,0560",
            "40,560.5",
            "-40,560",
            "forty thousand",
            "",
        ],
    )
    def test_ambiguous_or_malformed_amounts_are_unreadable(self, raw):
        with pytest.raises(Unreadable):
            parse_cost(raw)


class TestUrgencyAndName:
    @pytest.mark.parametrize("raw,word", [("routine", "routine"), ("rotuine", "routine"),
                                          ("urgcnt", "urgent"), ("URGENT", "urgent")])  # fmt: skip
    def test_close_spellings_are_read(self, raw, word):
        assert parse_urgency(raw)[0] == word

    @pytest.mark.parametrize("raw", ["", "soon", "ur", "routine urgent"])
    def test_anything_not_clearly_one_of_them_is_unreadable(self, raw):
        with pytest.raises(Unreadable):
            parse_urgency(raw)

    def test_a_spelling_close_to_both_words_is_unreadable(self):
        # "rourent" is 0.77 like routine and 0.57 like urgent: too close to choose. Added when the
        # mutation check showed that dropping the margin rule broke no test.
        with pytest.raises(Unreadable):
            parse_urgency("rourent")

    def test_names_are_kept_as_written_with_spaces_collapsed(self):
        assert parse_name("Bola  Nwosu") == ("Bola Nwosu", True)
        with pytest.raises(Unreadable):
            parse_name(" .. ")
