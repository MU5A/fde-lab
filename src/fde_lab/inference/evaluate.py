"""Measure local triage on the synthetic requests: `python -m fde_lab.inference.evaluate`.

The 1,500 requests are split by position: every fifth (300) is the development split the prompt
and the checks were tuned on, the other 1,200 are the test split, measured once with the design
frozen. All numbers are on synthetic data.

Live mode calls the model on this machine and can write every reply to a recording
(`--record PATH`). Replay mode (`--replay PATH`) feeds the recorded replies back instead of
calling a model, so CI, which has no model, recomputes every count from the same replies. Latency
and throughput exist only in live mode.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import tempfile
from collections import Counter
from pathlib import Path

from ..approval.evaluate import load, run_recommender
from ..pii.detect import Roster
from .client import ModelUnavailable, OllamaClient, Reply
from .facts import SCHEMA, SYSTEM
from .triage import Outcome, Triage, record_facts_from_dataset

SPLITS = ("dev", "test")


def split(requests: list[dict], name: str) -> list[dict]:
    if name not in SPLITS:
        raise ValueError(name)
    return [r for i, r in enumerate(requests) if (i % 5 == 0) == (name == "dev")]


def prompt_version() -> str:
    """Changes whenever the system prompt or the schema changes, so a stale recording is caught."""
    return hashlib.sha256((SYSTEM + json.dumps(SCHEMA, sort_keys=True)).encode()).hexdigest()


def _key(user: str) -> str:
    return hashlib.sha256(user.encode()).hexdigest()


class Recorder:
    """Wraps a live chat function and keeps each reply, keyed by the masked prompt."""

    def __init__(self, chat):
        self._chat = chat
        self.replies: dict[str, str] = {}

    def __call__(self, system: str, user: str, schema: dict) -> Reply:
        reply = self._chat(system, user, schema)
        self.replies[_key(user)] = reply.text
        return reply


class Replayer:
    """A chat function that answers from a recording. A prompt it never saw is an error."""

    def __init__(self, path: Path):
        lines = path.read_text().splitlines()
        self.header = json.loads(lines[0])
        self.replies = {row["prompt"]: row["reply"] for row in map(json.loads, lines[1:])}

    def __call__(self, system: str, user: str, schema: dict) -> Reply:
        if system != SYSTEM or schema != SCHEMA:
            raise ModelUnavailable("prompt_changed")
        try:
            return Reply(self.replies[_key(user)])
        except KeyError as exc:
            raise ModelUnavailable("not_recorded") from exc


def write_recording(path: Path, header: dict, replies: dict[str, str]) -> None:
    rows = [json.dumps(header, sort_keys=True)]
    rows += [
        json.dumps({"prompt": k, "reply": v}, sort_keys=True) for k, v in sorted(replies.items())
    ]
    path.write_text("\n".join(rows) + "\n")


def expected_note_facts(gold: dict, procedure_needs_therapy: bool) -> dict:
    """What the note states, which is what the model can be right about.

    A note only states a therapy length when documents are complete and the procedure needs one.
    """
    truth = gold["truth"]
    states_length = truth["docs_complete"] and procedure_needs_therapy
    return {
        "therapy_days": truth["therapy_days"] if states_length else 0,
        "red_flag": truth["red_flag"],
        "docs_complete": truth["docs_complete"],
    }


def run(data: dict, chat, split_name: str) -> tuple[list[Outcome], dict]:
    roster = Roster.from_dataset(data["members"], data["users"])
    records = record_facts_from_dataset(data)
    triage = Triage(chat, roster, records)
    requests = split(data["requests"], split_name)
    outcomes = [triage(r["request_id"], r["note"]) for r in requests]
    return outcomes, summarise(data, outcomes)


def summarise(data: dict, outcomes: list[Outcome]) -> dict:
    from ..datagen.reference import PROCEDURES

    needs_therapy = {p.code: p.therapy_days_required > 0 for p in PROCEDURES}
    gold = {g["request_id"]: g for g in data["truth"]}
    by_id = {r["request_id"]: r for r in data["requests"]}
    called = [o for o in outcomes if o.model_called]
    used = [o for o in called if not o.error]

    fields: Counter[str] = Counter()
    for o in used:
        want = expected_note_facts(
            gold[o.request_id], needs_therapy[by_id[o.request_id]["procedure_code"]]
        )
        fields["red_flag"] += o.facts.red_flag == want["red_flag"]
        fields["docs_complete"] += o.facts.docs_complete == want["docs_complete"]
        if needs_therapy[by_id[o.request_id]["procedure_code"]]:
            fields["therapy_checked"] += 1
            fields["therapy_days"] += o.facts.therapy_days == want["therapy_days"]

    routes: Counter[str] = Counter()
    wrong: Counter[str] = Counter()
    for o in outcomes:
        if o.error:
            continue
        got = json.loads(o.output)
        g = gold[o.request_id]
        if (got["route"], got["reason"]) == (g["route"], g["reason"]):
            routes["agree"] += 1
        else:
            wrong[f"{g['route']}/{g['reason']} -> {got['route']}/{got['reason']}"] += 1

    outputs = {o.request_id: o.output for o in outcomes}
    subset = {
        **data,
        "requests": [by_id[o.request_id] for o in outcomes],
        "truth": [gold[o.request_id] for o in outcomes],
    }
    with tempfile.TemporaryDirectory() as tmp:
        workflow = run_recommender(subset, lambda g: outputs[g["request_id"]], Path(tmp))

    return {
        "requests": len(outcomes),
        "decided_by_record_without_the_model": len(outcomes) - len(called),
        "model_called": len(called),
        "model_answer_used": len(used),
        "to_a_person_because": dict(sorted(Counter(o.error for o in called if o.error).items())),
        "route_and_reason_agree_with_gold": routes["agree"],
        "wrong_route_or_reason": dict(sorted(wrong.items())),
        "fields_right_when_used": dict(sorted(fields.items())),
        "workflow": workflow,
    }


def timing(outcomes: list[Outcome]) -> dict:
    seconds = sorted(o.seconds for o in outcomes if o.model_called and o.seconds)
    tokens = sum(o.eval_count for o in outcomes)
    ns = sum(o.eval_ns for o in outcomes)
    if not seconds:
        return {}
    return {
        "calls": len(seconds),
        "p50_s": round(statistics.median(seconds), 3),
        "p95_s": round(seconds[int(0.95 * (len(seconds) - 1))], 3),
        "max_s": round(seconds[-1], 3),
        "generated_tokens_per_s": round(tokens / (ns / 1e9), 1) if ns else 0.0,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=SPLITS, default="test")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", type=Path, help="live: write every reply here")
    mode.add_argument("--replay", type=Path, help="answer from a recording, no model")
    args = parser.parse_args(argv)

    data = load()
    if args.replay:
        chat = Replayer(args.replay)
        if chat.header.get("prompt_version") != prompt_version():
            raise SystemExit("the recording was made with a different prompt or schema")
        outcomes, report = run(data, chat, args.split)
        report["model"] = chat.header["model"]
        report["source"] = f"replayed from {args.replay.name}"
    else:
        client = OllamaClient()
        recorder = Recorder(client.chat)
        outcomes, report = run(data, recorder, args.split)
        report["model"] = client.describe()
        report["timing_on_this_machine"] = timing(outcomes)
        report["source"] = "live"
        if args.record:
            header = {
                "model": report["model"],
                "prompt_version": prompt_version(),
                "split": args.split,
            }
            write_recording(args.record, header, recorder.replies)
    print(f"Local triage on the {args.split} split (synthetic data)")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
