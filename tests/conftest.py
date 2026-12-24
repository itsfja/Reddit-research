"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def _throwaway_author_key(tmp_path, monkeypatch):
    """Give every test its own author key, so tests never read or create the real one."""
    key_file = tmp_path / "home" / "author_key"
    key_file.parent.mkdir()
    key_file.write_text("ab" * 32, encoding="ascii")
    monkeypatch.setenv("REDDIT_RESEARCH_KEY_FILE", str(key_file))
