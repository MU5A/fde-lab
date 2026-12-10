"""The crash drill: kill a real load or sync process at a named point and check what survives.

Each step runs in its own process, so a restart is a real restart: nothing is shared but the two
SQLite files. With `--crash-at`, the process kills itself with SIGKILL when it reaches that point,
which skips every cleanup handler, as an out-of-memory kill or a node loss would.

    python -m fde_lab.etl.drill load --rel R --file PATH --data DIR [--crash-at POINT]
    python -m fde_lab.etl.drill sync --rel R --vec V --data DIR [--crash-at POINT] [--cursor-first]

`--cursor-first` runs the sync in the order it must not use (see index.py), to show that the
reconciliation finds what a kill then loses.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from fde_lab.pii.detect import Roster

from .index import sync
from .load import Directory, load_file
from .reconcile import reconcile, repair
from .source import file_name, history, write_extract
from .store import RelationalStore, VectorStore

CRASH_POINTS = ("load.before_commit", "index.before_commit", "index.between_cursor_and_vectors")
DRILL_NIGHTS = 3


def kill_at(point: str | None):
    def fault(reached: str) -> None:
        if reached == point:
            os.kill(os.getpid(), signal.SIGKILL)

    return fault


def read_dataset(directory: str | Path) -> dict:
    d = Path(directory)

    def jsonl(name: str) -> list[dict]:
        return [json.loads(line) for line in (d / name).read_text().splitlines()]

    return {
        "users": json.loads((d / "users.json").read_text()),
        "members": jsonl("members.jsonl"),
        "providers": jsonl("providers.jsonl"),
        "requests": jsonl("preauth_requests.jsonl"),
    }


def run(argv: list[str]) -> str:
    parser = argparse.ArgumentParser(prog="python -m fde_lab.etl.drill")
    parser.add_argument("step", choices=("load", "sync"))
    parser.add_argument("--rel", required=True)
    parser.add_argument("--vec")
    parser.add_argument("--file")
    parser.add_argument("--data", required=True)
    parser.add_argument("--crash-at", choices=CRASH_POINTS)
    parser.add_argument("--cursor-first", action="store_true")
    args = parser.parse_args(argv)

    data = read_dataset(args.data)
    fault = kill_at(args.crash_at)
    relational = RelationalStore(args.rel)
    if args.step == "load":
        path = Path(args.file)
        result = load_file(
            relational, path.name, path.read_bytes(), Directory.from_dataset(data), fault=fault
        )
        return f"{result.status} {result.applied}"
    roster = Roster.from_dataset(data["members"], data["users"])
    applied = sync(
        relational,
        VectorStore(args.vec),
        roster,
        fault=fault,
        cursor_first=args.cursor_first,
    )
    return f"synced {applied}"


def step(*args: str) -> subprocess.CompletedProcess:
    """Run one drill step in a fresh Python process."""
    return subprocess.run(
        [sys.executable, "-m", "fde_lab.etl.drill", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


def scenario(directory: Path, data_dir: Path, crash_at: str, *, cursor_first: bool = False) -> dict:
    """Load and sync three nights, killing the process once at `crash_at` during night 2.

    The killed step is run again in a new process, as a supervisor would restart it, and the
    rest carries on. The result says what the reconciliation found, and what was left after the
    repair.
    """
    data = read_dataset(data_dir)
    nights = history(data)[:DRILL_NIGHTS]
    rel, vec = str(directory / "relational.db"), str(directory / "vectors.db")
    paths = []
    for night in nights:
        path = directory / file_name(night.seq)
        path.write_bytes(write_extract(night.seq, night.changes))
        paths.append(path)
    sync_args = ["sync", "--rel", rel, "--vec", vec, "--data", str(data_dir)]
    if cursor_first:
        sync_args.append("--cursor-first")
    killed = 0
    for n, path in enumerate(paths, start=1):
        plan = [("load", ["load", "--rel", rel, "--file", str(path), "--data", str(data_dir)])]
        plan.append(("index", sync_args))
        for name, argv in plan:
            if n == 2 and crash_at.startswith(name + "."):
                first = step(*argv, "--crash-at", crash_at)
                killed += first.returncode == -signal.SIGKILL
            result = step(*argv)
            if result.returncode != 0:
                raise RuntimeError(f"{name} failed after restart: {result.stderr[-500:]}")
    roster = Roster.from_dataset(data["members"], data["users"])
    relational, vectors = RelationalStore(rel), VectorStore(vec)
    found = reconcile(relational, vectors, roster)
    left = repair(relational, vectors, roster, found)
    truth = nights[-1].truth
    records = relational.records()
    return {
        "killed": killed,
        "found": [p.code for p in found],
        "records_found": sorted({p.request_id for p in found if p.request_id}),
        "left": [p.code for p in left],
        "records_match_source": {
            rid: (r["version"], bool(r["deleted"])) for rid, r in records.items()
        }
        == {rid: (t["version"], t["deleted"]) for rid, t in truth.items()},
    }


if __name__ == "__main__":
    print(run(sys.argv[1:]))
