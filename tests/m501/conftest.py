"""Pytest fixtures for R3 (#501) acceptance tests."""

import pytest

from tests.m501.support import browser_session


@pytest.fixture
def open_page(tmp_path):
    with browser_session(tmp_path) as opener:
        yield opener
