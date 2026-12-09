"""Fixtures for the extraction tests: the directory and one clean form to damage by hand."""

from __future__ import annotations

import pytest

from fde_lab.extract import evaluate
from fde_lab.extract.check import Directory


@pytest.fixture(scope="session")
def directory(dataset) -> Directory:
    return Directory.from_dataset(dataset)


@pytest.fixture(scope="session")
def base(dataset):
    """SYN-R-000066 as a clean form with ISO dates and a comma amount: a total knee replacement,
    40,560, member SYN-M-001722, 104 days of therapy, received the day it was requested."""
    return evaluate._base(dataset)


@pytest.fixture
def page(base) -> str:
    return base[3].text
