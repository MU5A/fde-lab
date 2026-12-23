"""The state directory: owner-only secrets, one deploy at a time, whole-file writes."""

from __future__ import annotations

import json
import os
import threading

import pytest

from fde_lab.deploy.state import State, StateError, write_atomic


@pytest.fixture
def state(tmp_path):
    s = State(tmp_path / "state")
    s.prepare()
    return s


def test_prepare_makes_owner_only_folders(state):
    assert state.root.stat().st_mode & 0o777 == 0o700
    for name in ("releases", "run", "data", "logs"):
        assert (state.root / name).stat().st_mode & 0o777 == 0o700


def test_a_state_dir_others_can_write_is_refused(tmp_path):
    root = tmp_path / "open"
    root.mkdir()
    os.chmod(root, 0o777)
    with pytest.raises(StateError) as caught:
        State(root).prepare()
    assert caught.value.code == "state_dir_writable_by_others"


def test_secrets_are_generated_once_owner_only_and_strong(state):
    first = state.secrets()
    assert state.secrets_file.stat().st_mode & 0o777 == 0o600
    assert len(first["db_app_password"]) >= 32
    assert state.secrets() == first


def test_two_deployments_get_different_secrets(tmp_path):
    a, b = State(tmp_path / "a"), State(tmp_path / "b")
    a.prepare()
    b.prepare()
    assert a.secrets() != b.secrets()


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o610, 0o644])
def test_secrets_anyone_else_can_reach_are_refused(state, mode):
    state.secrets()
    os.chmod(state.secrets_file, mode)
    with pytest.raises(StateError) as caught:
        state.secrets()
    assert caught.value.code == "secrets_readable_by_others"


@pytest.mark.parametrize(
    "content,code",
    [
        ("not json", "secrets_unreadable"),
        ("\udcff", "secrets_unreadable"),
        ("[]", "secrets_unreadable"),
        ('{"db_app_password": 7}', "secrets_unreadable"),
        ('{"other": "x"}', "secrets_unreadable"),
        ('{"db_app_password": "short"}', "secrets_too_weak"),
    ],
)
def test_damaged_secrets_are_refused_not_regenerated(state, content, code):
    fd = os.open(state.secrets_file, os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, content.encode("utf-8", "surrogateescape"))
    os.close(fd)
    with pytest.raises(StateError) as caught:
        state.secrets()
    assert caught.value.code == code
    # Regenerating would silently change the database password under a running release.
    assert state.secrets_file.read_bytes() == content.encode("utf-8", "surrogateescape")


def test_the_lock_admits_one_deploy(state):
    with state.lock():
        with pytest.raises(StateError) as caught:
            with state.lock():
                pass
        assert caught.value.code == "deploy_in_progress"
    with state.lock():
        pass


def test_the_lock_holds_across_threads_of_other_deploys(state):
    """Each deploy opens its own descriptor, so a second one in the same process is refused too."""
    entered = threading.Event()
    release = threading.Event()

    def hold():
        with state.lock():
            entered.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    entered.wait(5)
    try:
        with pytest.raises(StateError):
            with state.lock():
                pass
    finally:
        release.set()
        t.join()


def test_write_atomic_replaces_whole_files_and_leaves_no_temp(state):
    path = state.root / "current.json"
    write_atomic(path, {"release": "r1"})
    write_atomic(path, {"release": "r2", "digest": "d"})
    assert json.loads(path.read_text()) == {"release": "r2", "digest": "d"}
    assert [p.name for p in state.root.iterdir() if p.name.endswith(".tmp")] == []


def test_write_atomic_keeps_the_old_file_when_the_new_one_cannot_be_written(state):
    path = state.root / "current.json"
    write_atomic(path, {"release": "r1"})
    with pytest.raises(TypeError):
        write_atomic(path, {"release": object()})
    assert json.loads(path.read_text()) == {"release": "r1"}
    assert [p.name for p in state.root.iterdir() if p.name.endswith(".tmp")] == []


def test_pointer_and_records(state):
    assert state.current() is None
    state.set_current("r1", "abc")
    assert state.current() == {"release": "r1", "digest": "abc"}
    state.clear_current()
    assert state.current() is None
    state.record_running("api", 123, "r1", 8000)
    assert state.running("api") == {"pid": 123, "release": "r1", "port": 8000}
    state.forget_running("api")
    assert state.running("api") is None


def test_history_appends(state):
    state.append_history({"release": "r1", "outcome": "deployed"})
    state.append_history({"release": "r2", "outcome": "rolled_back"})
    assert [(h["release"], h["outcome"]) for h in state.history()] == [
        ("r1", "deployed"),
        ("r2", "rolled_back"),
    ]


def test_a_history_line_cut_short_by_a_crash_costs_only_itself(state):
    state.append_history({"release": "r1", "outcome": "deployed"})
    with open(state.root / "history.jsonl", "a") as handle:
        handle.write('{"release": "r2", "outc')
    assert [h["release"] for h in state.history()] == ["r1"]
    state.append_history({"release": "r3", "outcome": "deployed"})
    assert [h["release"] for h in state.history()] == ["r1", "r3"]
    assert (state.root / "history.jsonl").read_text().count("\n") == 3


def test_a_history_line_that_is_not_an_entry_is_left_out(state):
    (state.root / "history.jsonl").write_text('42\n\n{"release": "r1"}\n')
    assert state.history() == [{"release": "r1"}]
