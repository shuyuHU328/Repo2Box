"""Keep developer credentials and local overrides out of the offline suite."""

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in list(os.environ):
        if key.startswith(("REPO2BOX_", "OPEN_SANDBOX_")):
            monkeypatch.delenv(key)
