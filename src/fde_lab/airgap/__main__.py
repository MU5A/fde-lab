"""`python -m fde_lab.airgap bundle --out <file> [--config <toml>]...`, on the build machine.

The install side is `install.py` inside the bundle, run on the customer's host with nothing of
ours installed; `python -m fde_lab.airgap install` runs the same code, for convenience here.
The last line printed is JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import install as installer
from .bundle import BuildRefused, build


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["install"]:
        return installer.main(args[1:])
    parser = argparse.ArgumentParser(prog="python -m fde_lab.airgap")
    parser.add_argument("command", choices=("bundle",))
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--config", action="append", default=[], type=Path)
    parsed = parser.parse_args(args)
    try:
        outcome = build(parsed.out, parsed.config)
    except BuildRefused as exc:
        print(json.dumps({"result": "refused", "code": exc.code, "detail": exc.detail}))
        return 1
    print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
