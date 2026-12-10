"""Kill a real load or sync process at each named point and check what the restart finds.

Each drill step runs in its own Python process and kills itself with SIGKILL at the point under
test. With the sync's correct ordering, the reconciliation then finds nothing at all. With the
cursor committed first, it finds every change the kill lost, and the repair rebuilds them.
"""

from __future__ import annotations

import signal

import pytest

from fde_lab.etl.drill import CRASH_POINTS, scenario, step
from fde_lab.etl.source import file_name, history, write_extract
from fde_lab.etl.store import RelationalStore, VectorStore

KILLED = -signal.SIGKILL


@pytest.mark.parametrize("point", ["load.before_commit", "index.before_commit"])
def test_a_kill_with_the_correct_order_leaves_nothing_to_find(tmp_path, dataset_dir, point):
    result = scenario(tmp_path, dataset_dir, point)
    assert result["killed"] == 1
    assert result["found"] == [] and result["left"] == []
    assert result["records_match_source"]


@pytest.mark.parametrize("point", ["index.before_commit", "index.between_cursor_and_vectors"])
def test_a_kill_with_the_cursor_first_loses_changes_that_reconciliation_finds(
    tmp_path, dataset, dataset_dir, point
):
    result = scenario(tmp_path, dataset_dir, point, cursor_first=True)
    assert result["killed"] == 1
    assert set(result["found"]) == {
        "vector_missing",
        "vector_stale",
        "vector_metadata_drift",
        "vector_text_mismatch",
        "vector_orphan",
    }
    # Exactly the records night 2 changed and night 3 did not touch again, apart from any that
    # night 2 both created and withdrew, which never had a vector.
    night2, night3 = history(dataset)[1].changes, history(dataset)[2].changes
    born_and_gone = {c.request_id for c in night2 if c.version == 1} & {
        c.request_id for c in night2 if c.op == "D"
    }
    expected = {c.request_id for c in night2} - {c.request_id for c in night3} - born_and_gone
    assert result["records_found"] == sorted(expected)
    assert len(expected) == 57
    assert result["left"] == []
    assert result["records_match_source"]


def test_a_killed_load_wrote_nothing(tmp_path, dataset, dataset_dir):
    night = history(dataset)[0]
    path = tmp_path / file_name(night.seq)
    path.write_bytes(write_extract(night.seq, night.changes))
    rel = str(tmp_path / "relational.db")
    args = ["load", "--rel", rel, "--file", str(path), "--data", str(dataset_dir)]
    assert step(*args, "--crash-at", "load.before_commit").returncode == KILLED
    store = RelationalStore(rel)
    assert store.records() == {} and store.files() == []
    with store.reading() as conn:
        assert conn.execute("SELECT COUNT(*) FROM changes").fetchone()[0] == 0
    assert step(*args).stdout.strip() == "loaded 1300"


def test_a_killed_sync_moved_nothing(tmp_path, dataset, dataset_dir):
    night = history(dataset)[0]
    path = tmp_path / file_name(night.seq)
    path.write_bytes(write_extract(night.seq, night.changes))
    rel, vec = str(tmp_path / "relational.db"), str(tmp_path / "vectors.db")
    loading = ["load", "--rel", rel, "--file", str(path), "--data", str(dataset_dir)]
    assert step(*loading).returncode == 0
    args = ["sync", "--rel", rel, "--vec", vec, "--data", str(dataset_dir)]
    assert step(*args, "--crash-at", "index.before_commit").returncode == KILLED
    assert VectorStore(vec).cursor() == 0 and VectorStore(vec).vectors() == {}
    assert step(*args).stdout.strip() == "synced 1300"


def test_the_drill_names_every_point_it_kills_at():
    assert CRASH_POINTS == (
        "load.before_commit",
        "index.before_commit",
        "index.between_cursor_and_vectors",
    )
