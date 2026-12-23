"""`python -m fde_lab.deploy up|status|down --config <file> [--release <id>]`.

Exit codes: 0 deployed, unchanged or only the worker restarted, 1 refused or rolled back (a
release still serves), 2 nothing serves. The last line printed is JSON, for scripts; it never
carries a secret.
"""

from __future__ import annotations

import argparse
import json
import sys

from ..airgap.egress import require_guard
from .config import ConfigError, load
from .deploy import DeployError, down, status, up
from .state import StateError


def main(argv: list[str] | None = None) -> int:
    require_guard()
    parser = argparse.ArgumentParser(prog="python -m fde_lab.deploy")
    parser.add_argument("command", choices=("up", "status", "down"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--release", default="r1")
    args = parser.parse_args(argv)
    try:
        config = load(args.config, args.release)
    except ConfigError as exc:
        print(json.dumps({"result": "config_refused", "code": exc.code, "key": exc.key}))
        return 1
    try:
        if args.command == "status":
            print(json.dumps(status(config)))
            return 0
        if args.command == "down":
            print(json.dumps({"result": "stopped", "stopped": down(config)}))
            return 0
        outcome = up(config)
    except DeployError as exc:
        print(f"deploy failed: {exc.code}: {exc.detail}", file=sys.stderr)
        print(json.dumps({"result": exc.code, "serving": exc.serving}))
        return 1 if exc.serving else 2
    except StateError as exc:
        print(json.dumps({"result": exc.code, "serving": None}))
        return 1
    print(
        json.dumps(
            {
                "result": outcome.result,
                "release": outcome.release,
                "previous": outcome.previous,
                "database": outcome.database,
                "timings": outcome.timings,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
