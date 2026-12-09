"""The simulated form and scanner: deterministic, synthetic, and doing what they say."""

from __future__ import annotations

import re
import subprocess
import sys

import pytest

from fde_lab.extract.form import COST_STYLES, DATE_STYLES, FIELDS, LABELS, render
from fde_lab.extract.noise import DIGIT_SWAP, LEVELS, LOOKALIKE, scan


@pytest.fixture(scope="module")
def forms(dataset):
    members = {m["member_id"]: m for m in dataset["members"]}
    return [render(r, members[r["member_id"]]) for r in dataset["requests"]]


class TestForm:
    def test_every_field_is_on_its_own_labelled_line_before_the_note(self, forms):
        for form in forms[:50]:
            lines = form.text.split("\n")
            assert lines[0].startswith("FAX RECEIVED ")
            for i, f in enumerate(FIELDS):
                assert lines[2 + i].startswith(f"{LABELS[f]}: ")
            assert lines[2 + len(FIELDS)] == "Clinical notes:"

    def test_every_date_and_amount_style_is_used(self, forms):
        text = "\n".join(f.text for f in forms)
        assert re.search(r"Requested date: \d{4}-\d{2}-\d{2}\n", text)
        assert re.search(r"Requested date: \d{2}/\d{2}/\d{4}\n", text)
        assert re.search(r"Requested date: \d{1,2} [A-Z][a-z]{2} \d{4}\n", text)
        for pattern in (r"\d,\d{3}\n", r": \d{3,5}\n", r"\$[\d,]+\.00\n", r"USD [\d,]+\n"):
            assert re.search(r"Estimated cost" + r".*" + pattern, text), pattern
        assert (len(DATE_STYLES), len(COST_STYLES)) == (3, 4)

    def test_the_stamp_is_the_requested_date_or_up_to_three_days_later(self, forms):
        delays = {(f.received - f.values["requested_date"]).days for f in forms}
        assert delays == {0, 1, 2, 3}

    def test_the_form_carries_only_synthetic_identifiers(self, forms):
        text = "\n".join(f.text for f in forms)
        for member_id in re.findall(r"\b\w{3}-M-\d+", text):
            assert member_id.startswith("SYN-M-")
        for phone in re.findall(r"\+1-\d{3}-\d{3}-\d{4}", text):
            assert phone.startswith("+1-202-555-01")
        for ssn in re.findall(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", text):
            assert ssn.startswith("9")

    def test_rendering_is_deterministic(self, dataset, forms):
        members = {m["member_id"]: m for m in dataset["members"]}
        request = dataset["requests"][7]
        assert render(request, members[request["member_id"]]) == forms[7]


class TestNoise:
    def test_clean_is_the_page_unchanged(self, forms):
        for form in forms[:50]:
            assert scan(form.text, "clean", "test", form.request_id) == form.text

    def test_the_same_seed_gives_the_same_scan_and_another_seed_another(self, forms):
        text, rid = forms[0].text, forms[0].request_id
        assert scan(text, "heavy", "test", rid) == scan(text, "heavy", "test", rid)
        assert scan(text, "heavy", "test", rid) != scan(text, "heavy", "dev", rid)

    def test_the_scan_does_not_depend_on_pythons_hash_seed(self, forms):
        text, rid = forms[0].text, forms[0].request_id
        code = (
            "import sys; from fde_lab.extract.noise import scan; "
            "sys.stdout.write(scan(sys.stdin.read(), 'heavy', 'test', sys.argv[1]))"
        )
        outputs = {
            subprocess.run(
                [sys.executable, "-c", code, rid],
                input=text,
                capture_output=True,
                text=True,
                check=True,
                env={"PYTHONHASHSEED": seed, "PATH": ""},
            ).stdout
            for seed in ("0", "1", "12345")
        }
        assert outputs == {scan(text, "heavy", "test", rid)}

    def test_heavier_noise_damages_more(self, forms):
        def changed(level):  # lines that differ from the page, over the first 200 forms
            return sum(
                a != b
                for f in forms[:200]
                for a, b in zip(
                    f.text.split("\n"),
                    scan(f.text, level, "test", f.request_id).split("\n"),
                    strict=False,
                )
            )

        assert changed("clean") == 0 < changed("light") < changed("heavy")

    def test_only_heavy_noise_loses_lines(self, forms):
        def lines(level):
            return sum(scan(f.text, level, "test", f.request_id).count("\n") for f in forms[:200])

        total = sum(f.text.count("\n") for f in forms[:200])
        assert lines("light") == total > lines("heavy")

    def test_the_tables_hold_what_the_doc_says(self):
        assert all(k.isdigit() and v.isdigit() for k, v in DIGIT_SWAP.items())
        assert LOOKALIKE["0"] == "O" and LOOKALIKE["m"] == "rn"
        assert set(LEVELS) == {"clean", "light", "heavy"}
