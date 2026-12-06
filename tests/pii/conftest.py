"""Fixtures for the PII guard tests. Token fixtures live in tests/support.py."""

from __future__ import annotations

import pytest

from fde_lab.pii.detect import Roster
from support import (  # noqa: F401  (fixtures are registered by importing them)
    bearer,
    mint,
    signing_key,
    verifier,
)


@pytest.fixture(scope="session")
def roster(dataset):
    return Roster.from_dataset(dataset["members"], dataset["users"])


@pytest.fixture(scope="session")
def member(dataset):
    """A member whose note carries every kind of identifier, SSN included."""
    from fde_lab.pii.evaluate import subject

    return subject(dataset)
