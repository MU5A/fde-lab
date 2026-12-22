"""Measure the judge and the Day 12 triage on the twenty notes.

`python -m fde_lab.evaluation.evaluate --record DIR` asks the model on this machine and writes every
reply. `--replay DIR` recomputes every count from them with no model, as CI does.

The reference readings were made by the assistant that wrote the notes, not by a person. All counts
are on synthetic data.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from ..approval.evaluate import load
from ..datagen.reference import PROCEDURES
from ..inference.client import OllamaClient
from ..inference.evaluate import (
    Recorder,
    Replayer,
    _key,
    expected_note_facts,
    prompt_version,
    split,
    write_recording,
)
from ..inference.facts import STATUSES, UNITS, NoteFacts
from ..inference.triage import Outcome, Triage, recommend, record_facts_from_dataset
from ..pii.detect import Roster
from . import judge
from .__main__ import CASES, ROOT
from .cases import Case, load_cases
from .labels import Label, load_labels, treatment_days

DATA = ROOT / "tests/evaluation/data"
REFERENCE = DATA / "reference.jsonl"
TRIAGE, JUDGE = "triage-replies.jsonl", "judge-replies.jsonl"
SWAPPED = "judge-swapped-replies.jsonl"
_NEEDS_THERAPY = {p.code: p.therapy_days_required > 0 for p in PROCEDURES}


class JudgeReplayer(Replayer):
    def __init__(self, path: Path, system: str):
        super().__init__(path)
        self.system = system

    def __call__(self, system, user, schema):
        if system != self.system or schema != judge.SCHEMA:
            raise SystemExit("the judge's prompt changed; record again")
        return judge.Reply(self.replies[_key(user)])


def reading(label: Label) -> judge.Reading:
    """A label as one line per answer. Lengths that were added up are shown as their sum."""
    parts = [p.split() for p in label.treatment.split("+")]
    treatment = label.treatment
    if len(parts) > 1:
        units = {unit for _, unit in parts}
        if len(units) != 1:
            raise ValueError(f"{label.case_id}: mixed units")
        treatment = f"{sum(int(n) for n, _ in parts)} {units.pop()}"
    return judge.Reading(treatment, label.red_flag, label.documents)


def template_proposals(data: dict, n: int = 20) -> list[judge.Proposal]:
    """The same test on the first development-split notes the generator rendered."""
    gold = {g["request_id"]: g for g in data["truth"]}
    out = []
    for r in split(data["requests"], "dev")[:n]:
        want = expected_note_facts(gold[r["request_id"]], _NEEDS_THERAPY[r["procedure_code"]])
        days = want["therapy_days"]
        right = judge.Reading(
            f"{days} days" if days else judge.NONE,
            "yes" if want["red_flag"] else "no",
            "attached" if want["docs_complete"] else "to follow",
        )
        out += judge.proposals(r["request_id"], r["note"], right)
    return out


def raw_answers(cases: list[Case], labels: dict[str, Label], outcomes: list[Outcome]) -> dict:
    """What the model answered before any check, against the reference."""
    right: Counter[str] = Counter()
    misses = []
    for case, o in zip(cases, outcomes, strict=True):
        label = labels[case.case_id]
        try:
            a = json.loads(o.raw)
            amount, unit, status = a["therapy_amount"], a["therapy_unit"], a["documents_status"]
            readable = unit in UNITS and status in STATUSES and isinstance(a["red_flag"], bool)
        except (ValueError, KeyError, TypeError):
            readable = False
        if not readable:
            misses.append([case.case_id, "unreadable"])
            continue
        days = {"none": 0, "days": amount, "weeks": amount * 7}[unit]
        got = {
            "treatment": days == treatment_days(label.treatment),
            "red_flag": a["red_flag"] == (label.red_flag == "yes"),
            "documents": status.replace("_", " ") == label.documents,
        }
        right.update(k for k, ok in got.items() if ok)
        right["all_three"] += all(got.values())
        misses += [[case.case_id, k] for k, ok in got.items() if not ok]
    return {"right": dict(sorted(right.items())), "misses": misses}


def without_the_checks(records: dict, gold: dict, outcomes: list[Outcome]) -> dict:
    """The routes if the model's answers had been used as given: what the checks prevented."""
    right, wrong = 0, []
    for o in outcomes:
        a = json.loads(o.raw)
        days = {"none": 0, "days": 1, "weeks": 7}[a["therapy_unit"]] * a["therapy_amount"]
        facts = NoteFacts(days, a["red_flag"], a["documents_status"] == "attached")
        got = json.loads(recommend(records[o.request_id], facts))["reason"]
        want = gold[o.request_id]["reason"]
        if got == want:
            right += 1
        else:
            wrong.append(f"{want} -> {got}")
    return {
        "right": right,
        "wrong": dict(sorted(Counter(wrong).items())),
        "wrong_approvals": sum(w.endswith("CRITERIA_MET") for w in wrong),
    }


def evaluate(data: dict, triage_chat, judge_chat, swapped_chat) -> dict:
    cases = load_cases(data, CASES)
    labels = load_labels(REFERENCE, cases)
    roster = Roster.from_dataset(data["members"], data["users"])
    records = record_facts_from_dataset(data)
    triage = Triage(triage_chat, roster, records)
    outcomes = [triage(c.request_id, c.note) for c in cases]
    gold = {g["request_id"]: g for g in data["truth"]}
    used = [o for o in outcomes if not o.error]
    agree = 0
    for o in used:
        got, want = json.loads(o.output), gold[o.request_id]
        agree += (got["route"], got["reason"]) == (want["route"], want["reason"])

    def judged(proposals, chat=judge_chat, system=judge.SYSTEM):
        return judge.score([(p, judge.verdict(chat, roster, p, system)) for p in proposals])

    templates = template_proposals(data)
    ours = [
        p for c in cases for p in judge.proposals(c.case_id, c.note, reading(labels[c.case_id]))
    ]
    return {
        "triage": {
            "cases": len(cases),
            "answer_used": len(used),
            "used_and_agrees_with_gold": agree,
            "to_a_person_because": dict(sorted(Counter(o.error for o in outcomes).items())),
        },
        "model_answers_before_the_checks": raw_answers(cases, labels, outcomes),
        "routes_without_the_checks": without_the_checks(records, gold, outcomes),
        "judge_on_these_notes": judged(ours),
        "judge_on_template_notes": judged(templates),
        "judge_on_template_notes_verdicts_swapped_in_prompt": judged(
            templates, swapped_chat, judge.FALSE_FIRST
        ),
    }


def replay(data: dict, directory: Path) -> dict:
    triage = Replayer(directory / TRIAGE)
    judged = JudgeReplayer(directory / JUDGE, judge.SYSTEM)
    swapped = JudgeReplayer(directory / SWAPPED, judge.FALSE_FIRST)
    if triage.header["prompt_version"] != prompt_version():
        raise SystemExit("the triage prompt changed; record again")
    return evaluate(data, triage, judged, swapped)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", type=Path, metavar="DIR")
    mode.add_argument("--replay", type=Path, metavar="DIR")
    args = parser.parse_args(argv)
    if args.replay:
        report = replay(load(), args.replay)
    else:
        client = OllamaClient()
        triage, judged, swapped = (Recorder(client.chat) for _ in range(3))
        report = evaluate(load(), triage, judged, swapped)
        model = client.describe()
        header = {"model": model, "prompt_version": prompt_version()}
        write_recording(args.record / TRIAGE, header, triage.replies)
        write_recording(args.record / JUDGE, {"model": model}, judged.replies)
        write_recording(args.record / SWAPPED, {"model": model}, swapped.replies)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
