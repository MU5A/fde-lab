"""The runbook's commands that no fault needs: the routine tasks and the first three questions."""

from __future__ import annotations

import json
import re

import pytest

from fde_lab.handoff import chaos
from fde_lab.handoff.runbook import PATH, entries, find


@pytest.fixture
def world(tmp_path):
    w = chaos.World(tmp_path)
    yield w
    w.close()


def test_the_routine_commands_and_the_first_questions_run(world):
    up = world.runbook("upgrade")
    assert up.returncode == 0 and chaos._last_json(up.stdout)["result"] == "deployed"

    first = re.search(r"(?ms)^```bash\n(.*?)\n```$", PATH.read_text())[1].splitlines()
    assert len(first) == 3
    status, health, listing = (world.bash(line) for line in first)
    assert json.loads(status.stdout)["api"] == "r1"
    assert health.returncode == 3  # nothing submitted yet: too little data, not healthy
    assert "api" in {s["name"] for s in json.loads(health.stdout)["platform"]["signals"]}
    assert listing.stdout.count("\n") == len(entries())

    # Entries that only look, or whose repair is the same `up`, on a deployment that is fine.
    drilled = {f.entry for f in chaos.FAULTS.values()}
    for entry in entries():
        if entry.id in drilled | {"upgrade", "stop"} or not entry.commands:
            continue
        done = world.bash(entry.commands)
        assert done.returncode == 0, (entry.id, done.stderr)
    assert world.missing() == []

    assert world.runbook("stop").returncode == 0
    assert world.missing() == ["api_null", "worker_null"]
    assert "deployed" in world.bash(find("read-logs").commands).stdout
