"""Kill the deploy with SIGKILL at every step, then run the same command again.

The deploy runs as a real process through the command line. After each kill the test records
what serves, then runs the command again and requires: the new release serves and passes the
smoke test, exactly one API and one worker of ours run, no candidate is left, and the pointer
names the new release.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys

import pytest

from fde_lab.deploy import process
from fde_lab.deploy.checks import smoke
from fde_lab.deploy.deploy import status, up
from fde_lab.deploy.state import State

from .test_deploy import serving

POINTS = (
    "after_secrets",
    "after_database",
    "after_candidate",
    "after_old_stopped",
    "after_new_api",
    "after_new_worker",
)

# What serves between the kill and the next run. After the old release stops and before the new
# one answers, nothing does: that gap lasts until someone runs the command again.
SERVING_AFTER_KILL = {
    "after_secrets": "r1",
    "after_database": "r1",
    "after_candidate": "r1",
    "after_old_stopped": None,
    "after_new_api": "r2",
    "after_new_worker": "r2",
}


def write_toml(path, raw: dict) -> None:
    lines = []
    for key, value in raw.items():
        if isinstance(value, str):
            lines.append(f'{key} = "{value}"')
        elif isinstance(value, bool):
            lines.append(f"{key} = {'true' if value else 'false'}")
        else:
            lines.append(f"{key} = {value}")
    path.write_text("\n".join(lines) + "\n")


def cli(config_path, release, *, kill_at=None, command="up"):
    env = {k: v for k, v in __import__("os").environ.items() if k != "FDE_DEPLOY_KILL_AT"}
    if kill_at:
        env["FDE_DEPLOY_KILL_AT"] = kill_at
    return subprocess.run(
        [sys.executable, "-m", "fde_lab.deploy", command, "--config", str(config_path)]
        + ["--release", release],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


@pytest.mark.parametrize("point", POINTS)
def test_a_kill_at_any_step_is_repaired_by_running_the_command_again(
    point, raw_config, make_config, tmp_path
):
    config_path = tmp_path / "deploy.toml"
    write_toml(config_path, raw_config)
    r1, r2 = make_config("r1"), make_config("r2")
    up(r1)

    killed = cli(config_path, "r2", kill_at=point)
    assert killed.returncode == -signal.SIGKILL
    assert serving(r1) == SERVING_AFTER_KILL[point]
    if point == "after_candidate":
        assert status(r2)["candidate"] == "r2"  # an orphan the next run has to clear
    # The kernel released the lock with the dead process.
    rerun = cli(config_path, "r2")
    assert rerun.returncode == 0, rerun.stderr
    assert json.loads(rerun.stdout.strip().splitlines()[-1])["result"] == "deployed"

    state = State(r2.state_dir)
    assert serving(r2) == "r2"
    assert smoke(r2, r2.port)
    assert status(r2) == {"current": "r2", "api": "r2", "worker": "r2", "candidate": None}
    assert sorted(s for _pid, s in process.ours_on_this_host(state)) == ["api", "worker"]
    assert state.current() == {"release": "r2", "digest": r2.digest()}


def test_a_kill_during_the_first_deploy_is_repaired(raw_config, make_config, tmp_path):
    config_path = tmp_path / "deploy.toml"
    write_toml(config_path, raw_config)
    cfg = make_config("r1")
    assert cli(config_path, "r1", kill_at="after_new_api").returncode == -signal.SIGKILL
    assert State(cfg.state_dir).current() is None
    assert cli(config_path, "r1").returncode == 0
    assert status(cfg) == {"current": "r1", "api": "r1", "worker": "r1", "candidate": None}
    assert sorted(s for _pid, s in process.ours_on_this_host(State(cfg.state_dir))) == [
        "api",
        "worker",
    ]


class TestCommandLine:
    def test_up_status_down(self, raw_config, make_config, tmp_path):
        config_path = tmp_path / "deploy.toml"
        write_toml(config_path, raw_config)
        first = cli(config_path, "r1")
        assert first.returncode == 0
        result = json.loads(first.stdout.strip().splitlines()[-1])
        assert (result["result"], result["release"], result["previous"]) == ("deployed", "r1", None)
        again = json.loads(cli(config_path, "r1").stdout.strip().splitlines()[-1])
        assert again["result"] == "unchanged"
        shown = json.loads(cli(config_path, "r1", command="status").stdout)
        assert shown == {"current": "r1", "api": "r1", "worker": "r1", "candidate": None}
        stopped = json.loads(cli(config_path, "r1", command="down").stdout)
        assert sorted(stopped["stopped"]) == ["api", "worker"]

    def test_a_refused_config_exits_1_and_names_the_key(self, raw_config, tmp_path):
        config_path = tmp_path / "deploy.toml"
        write_toml(config_path, {**raw_config, "prot": 9000})
        out = cli(config_path, "r1")
        assert out.returncode == 1
        assert json.loads(out.stdout) == {
            "result": "config_refused",
            "code": "unknown_key",
            "key": "prot",
        }

    def test_a_refused_release_exits_1_while_the_old_one_serves(
        self, raw_config, make_config, tmp_path
    ):
        config_path = tmp_path / "deploy.toml"
        up(make_config("r1"))
        write_toml(config_path, {**raw_config, "audience": "wrong"})
        out = cli(config_path, "r2")
        assert out.returncode == 1
        assert json.loads(out.stdout.strip().splitlines()[-1]) == {
            "result": "candidate_smoke_failed",
            "serving": "r1",
        }

    def test_nothing_serving_exits_2(self, raw_config, tmp_path):
        config_path = tmp_path / "deploy.toml"
        write_toml(config_path, {**raw_config, "issuer": "http://127.0.0.1:9/realms/acme"})
        out = cli(config_path, "r1")
        assert out.returncode == 2
        assert json.loads(out.stdout.strip().splitlines()[-1])["result"] == (
            "preflight_issuer_unreachable"
        )
