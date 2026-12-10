"""Fixtures for the ETL tests: the simulated history, the checks' inputs, and fresh stores."""

from __future__ import annotations

import sqlite3

import pytest

from fde_lab.etl.index import sync
from fde_lab.etl.load import Directory, load_file
from fde_lab.etl.source import file_name, history, write_extract
from fde_lab.etl.store import RelationalStore, VectorStore
from fde_lab.pii.detect import Roster


@pytest.fixture(scope="session")
def nights(dataset):
    return history(dataset)


@pytest.fixture(scope="session")
def directory(dataset) -> Directory:
    return Directory.from_dataset(dataset)


@pytest.fixture(scope="session")
def roster(dataset) -> Roster:
    return Roster.from_dataset(dataset["members"], dataset["users"])


@pytest.fixture(scope="session")
def files(nights) -> dict[int, bytes]:
    return {n.seq: write_extract(n.seq, n.changes) for n in nights}


@pytest.fixture
def rel(tmp_path) -> RelationalStore:
    return RelationalStore(tmp_path / "relational.db")


@pytest.fixture
def vec(tmp_path) -> VectorStore:
    return VectorStore(tmp_path / "vectors.db")


@pytest.fixture
def load(rel, directory):
    def _load(seq: int, data: bytes, name: str | None = None):
        return load_file(rel, name or file_name(seq), data, directory)

    return _load


@pytest.fixture(scope="session")
def loaded_template(tmp_path_factory, roster, directory, files):
    """Both stores after the first three nights, loaded and synced in order, built once."""
    out = tmp_path_factory.mktemp("loaded")
    rel, vec = RelationalStore(out / "relational.db"), VectorStore(out / "vectors.db")
    for seq in (1, 2, 3):
        assert load_file(rel, file_name(seq), files[seq], directory).status == "loaded"
    sync(rel, vec, roster)
    return out


@pytest.fixture
def loaded(rel, vec, loaded_template):
    """A private copy of the template, under the paths the `rel`, `vec` and `load` fixtures use.

    Copied with SQLite's backup API, not as files: the write-ahead log can outlive the
    connections, so a copy of the database file alone can miss committed pages.
    """
    for name, store in (("relational.db", rel), ("vectors.db", vec)):
        src, dst = sqlite3.connect(loaded_template / name), sqlite3.connect(store.path)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
    return rel, vec


@pytest.fixture(scope="session")
def users(dataset) -> dict[str, dict]:
    return {u["username"]: u for u in dataset["users"]}
