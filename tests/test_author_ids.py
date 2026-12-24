"""Tests for keyed author IDs and converting existing data to them."""

import json
import shutil
from pathlib import Path

import pytest

from reddit_research import cli
from reddit_research.author_ids import (
    AuthorKeyError,
    author_id,
    key_legacy_id,
    load_author_key,
    secure_existing_ids,
)
from reddit_research.config import REPO_ROOT, Settings, legacy_author_hash
from reddit_research.store import connect_db, load_jsonl_into_db

SALT = "reddit-research-local-salt-v1"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "it's.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )


def _post(pid: str, author: str, title: str = "Reta 2mg weekly") -> dict:
    return {"id": pid, "subreddit": "biohacking", "author_hash": author, "created_utc": 1760000000, "title": title, "selftext": "", "score": 1, "num_comments": 0}


def _write_posts(settings: Settings, posts: list[dict]) -> Path:
    path = settings.raw_dir / "biohacking" / "posts.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(p) for p in posts) + "\n", encoding="utf-8")
    return path


def _legacy_data(settings: Settings) -> tuple[str, str, Path]:
    """Two users downloaded before keyed IDs existed: Jane twice, Bob once, plus a deleted author."""
    jane, bob = (legacy_author_hash(n, salt=SALT) for n in ("Jane", "Bob"))
    quoted = f'see "author_hash": "{jane}" in my notes'  # An ID quoted inside a post is text, not a field
    path = _write_posts(settings, [_post("p1", jane), _post("p2", jane, quoted), _post("p3", bob), _post("p4", "DELETED")])
    load_jsonl_into_db("biohacking", settings)
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO symptom_mentions VALUES ('p1', 'post', 'biohacking', ?, 1, 'nausea_vomiting', 'side_effect', FALSE, 'nausea', 'first_hand', NULL)",
        [jane],
    )
    conn.execute("INSERT INTO llm_extractions VALUES ('p1', 'biohacking', 'm', '{\"mentions\": []}', 1)")
    conn.close()
    return jane, bob, path


def test_author_ids_are_consistent_keyed_and_keep_markers() -> None:
    key, other = b"k" * 32, b"o" * 32
    jane = author_id("BioHacker_Jane", key, salt=SALT)
    assert jane == author_id(" biohacker_jane ", key, salt=SALT)
    assert jane.startswith("u2_") and len(jane) == 35 and "jane" not in jane
    assert jane != author_id("BioHacker_Jane", other, salt=SALT)
    assert author_id("[deleted]", key, salt=SALT) == author_id(None, key, salt=SALT) == "DELETED"
    assert author_id("AutoModerator", key, salt=SALT) == "BOT:automoderator"


def test_missing_or_damaged_key_stops_downloads(tmp_path: Path, monkeypatch) -> None:
    from reddit_research import fetch

    settings = _settings(tmp_path)
    monkeypatch.setattr(fetch, "_http_get_json", lambda *_: pytest.fail("must not download without a key"))
    settings.author_key_path.write_text("short", encoding="ascii")
    with pytest.raises(AuthorKeyError, match="damaged"):
        fetch.fetch_kind("biohacking", "posts", settings)
    settings.author_key_path.unlink()
    with pytest.raises(AuthorKeyError, match="secure-ids"):
        fetch.fetch_kind("biohacking", "posts", settings)


def test_secure_ids_converts_files_and_database_in_place(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    jane, bob, path = _legacy_data(settings)
    before = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    settings.author_key_path.unlink()

    result = secure_existing_ids(settings)
    assert (result.key_created, result.files_converted, result.file_ids_converted, result.db_users_converted) == (True, 1, 3, 2)

    key = load_author_key(settings)
    new = {jane: key_legacy_id(jane, key), bob: key_legacy_id(bob, key), "DELETED": "DELETED"}
    assert new[jane] == author_id("Jane", key, salt=SALT)  # Future downloads give the same person the same ID
    after = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert after == [{**rec, "author_hash": new[rec["author_hash"]]} for rec in before]

    conn = connect_db(settings)
    try:
        assert conn.execute("SELECT id, author_hash FROM posts ORDER BY id").fetchall() == [
            ("p1", new[jane]), ("p2", new[jane]), ("p3", new[bob]), ("p4", "DELETED"),
        ]
        assert conn.execute("SELECT author_hash FROM symptom_mentions").fetchall() == [(new[jane],)]
        assert conn.execute("SELECT count(*) FROM llm_extractions").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM messages_with_context").fetchone() == (4,)
        conn.execute("INSERT OR REPLACE INTO posts SELECT * FROM posts WHERE id = 'p1'")  # Primary key survived
        assert conn.execute("SELECT count(*) FROM posts").fetchone() == (4,)
    finally:
        conn.close()
    assert bob.encode() not in settings.db_path.read_bytes()  # Not even in the file's free space
    assert [p.name for p in settings.db_path.parent.iterdir()] == [settings.db_path.name]

    again = secure_existing_ids(settings)
    assert (again.key_created, again.file_ids_converted, again.db_users_converted) == (False, 0, 0)


def test_lost_key_is_not_silently_replaced(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _legacy_data(settings)
    secure_existing_ids(settings)
    settings.author_key_path.unlink()
    with pytest.raises(AuthorKeyError, match="Restore that key"):
        secure_existing_ids(settings)
    shutil.rmtree(settings.db_path.parent)  # The downloaded files alone are enough to notice
    with pytest.raises(AuthorKeyError, match="Restore that key"):
        secure_existing_ids(settings)
    assert not settings.author_key_path.exists()


def test_loading_refuses_to_mix_old_and_keyed_ids(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    jane, _, _ = _legacy_data(settings)
    _write_posts(settings, [_post("p9", key_legacy_id(jane, load_author_key(settings)))])
    with pytest.raises(ValueError, match="secure-ids"):
        load_jsonl_into_db("biohacking", settings)


def test_cli_explains_a_missing_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("REDDIT_RESEARCH_KEY_FILE", str(tmp_path / "none"))
    with pytest.raises(SystemExit, match="secure-ids"):
        cli.main(["fetch", "--subreddit", "biohacking"])
