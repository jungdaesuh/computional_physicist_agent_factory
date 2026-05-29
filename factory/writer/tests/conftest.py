"""Shared pytest fixtures for the writer module tests."""

from __future__ import annotations

import pytest

from factory.writer.fixtures import WriterFixture, load_fixture


@pytest.fixture
def passed_fixture() -> WriterFixture:
    """A passed/approved hypothesis package (C4 dissent preserved)."""
    return load_fixture("sample_passed")


@pytest.fixture
def falsified_fixture() -> WriterFixture:
    """A falsified/rejected hypothesis package (forces Negative-Result Discussion)."""
    return load_fixture("sample_falsified")


@pytest.fixture
def inconclusive_fixture() -> WriterFixture:
    """An inconclusive/rejected hypothesis package (forces Negative-Result Discussion)."""
    return load_fixture("sample_inconclusive")
