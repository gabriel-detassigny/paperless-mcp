"""Shared pytest fixtures."""

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's real environment and ``.env`` out of every test.

    Removes any ``PAPERLESS_*`` variables and runs the test from an empty temp
    directory so ``Settings`` cannot pick up a local ``.env`` file.
    """
    for key in list(os.environ):
        if key.startswith("PAPERLESS_"):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minimal valid configuration."""
    monkeypatch.setenv("PAPERLESS_URL", "https://paperless.example.test")
    monkeypatch.setenv("PAPERLESS_TOKEN", "test-token")
