"""`python -m fde_lab.handoff runbook [code]`: the runbook, from the installed package.

It is part of the package, so it is on the host when the network and the vendor are not. With a
signal's name or an error code it prints that entry. Exit code 1 means there is no such entry.
"""

from __future__ import annotations

import argparse
import sys

from .runbook import entries, find


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fde_lab.handoff")
    parser.add_argument("command", choices=("runbook",))
    parser.add_argument("code", nargs="?")
    args = parser.parse_args(argv)
    if args.code is None:
        for entry in entries():
            print(f"{entry.id:22} {entry.title}")
        return 0
    entry = find(args.code)
    if entry is None:
        print(f"no entry for {args.code!r}; run without a code to list them", file=sys.stderr)
        return 1
    print(entry.text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
