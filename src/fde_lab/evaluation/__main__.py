"""`python -m fde_lab.evaluation label` to label the cases, `status` to see how many are done."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..approval.evaluate import load
from .cases import load_cases
from .labels import BadLabel, label_all, load_labels

ROOT = Path(__file__).resolve().parents[3]
CASES = ROOT / "tests/evaluation/data/cases.jsonl"
LABELS = ROOT / "labels-in-progress.jsonl"  # ignored by git until all cases are labelled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fde_lab.evaluation")
    parser.add_argument("command", choices=("label", "status"))
    parser.add_argument("--redo", metavar="CASE", help="label one case again, for example C05")
    parser.add_argument("--labels", type=Path, default=LABELS)
    args = parser.parse_args(argv)
    cases = load_cases(load(), CASES)
    try:
        if args.command == "label":
            label_all(cases, args.labels, redo=args.redo)
        done = len(load_labels(args.labels, cases))
    except BadLabel as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        done = len(load_labels(args.labels, cases))
        print("\nStopped. Finished cases are saved; run the same command to go on.")
    print(f"{done} of {len(cases)} cases labelled.")
    return 0 if done == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
