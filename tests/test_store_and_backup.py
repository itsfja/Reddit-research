"""Regression tests for store.py robustness (Issue #17) and backup.py SQL quoting (Issue #28)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import duckdb
import pytest

from reddit_research.backup import _sql_quote_literal, backup_database
from reddit_research.config import REPO_ROOT, Settings
from reddit_research.store import connect_db, load_jsonl_files


def _make_settings(tmp_path: Path, db_name: str = "test.duckdb") -> Settings:
    return Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / db_name,
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )


def test_load_jsonl_files_skips_and_counts_malformed_lines(tmp_path: Path, caplog) -> None:
    settings = _make_settings(tmp_path)
    raw = settings.raw_dir / "biohacking"
    raw.mkdir(parents=True, exist_ok=True)

    posts_file = raw / "posts.jsonl"
    posts_file.write_text(
        "\n".join(
            [
                "{truncated json",
                json.dumps(["not", "a", "dict"]),
                json.dumps({"subreddit": "biohacking", "author_hash": "u1", "title": "missing id"}),
                json.dumps({"id": "p_bad_ts", "subreddit": "biohacking", "author_hash": "u1", "created_utc": "nope", "title": "bad ts"}),
                json.dumps(
                    {
                        "id": "p_ok",
                        "subreddit": "biohacking",
                        "author_hash": "u_ok",
                        "created_utc": 1760000000,
                        "title": "Valid post",
                        "selftext": "Body text",
                        "score": 3,
                        "num_comments": 0,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    comments_file = raw / "comments.jsonl"
    comments_file.write_text(
        "\n".join(
            [
                "corrupt line {{{",
                json.dumps(
                    {
                        "id": "c_ok",
                        "subreddit": "biohacking",
                        "link_id": "t3_p_ok",
                        "parent_id": "t3_p_ok",
                        "author_hash": "u_ok",
                        "created_utc": 1760000010,
                        "body": "Valid comment",
                        "score": 1,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="reddit_research.store"):
        with pytest.warns(UserWarning, match="malformed line"):
            summary = load_jsonl_files("biohacking", settings, posts_file, comments_file)

    assert summary.posts_loaded == 1
    assert summary.malformed_posts == 4
    assert summary.posts_skipped == 4
    assert summary.comments_loaded == 1
    assert summary.malformed_comments == 1
    assert summary.comments_skipped == 1
    assert any("Skipped 4 malformed line(s)" in rec.message for rec in caplog.records)
    assert any("Skipped 1 malformed line(s)" in rec.message for rec in caplog.records)


def test_schema_migration_warns_and_preserves_raw_tables(tmp_path: Path, caplog) -> None:
    settings = _make_settings(tmp_path, db_name="migrate.duckdb")
    settings.ensure_dirs()

    # Simulate an older DB with legacy product_mentions schema (missing category/routes_json)
    raw_conn = duckdb.connect(str(settings.db_path))
    raw_conn.execute(
        """
        CREATE TABLE posts (
            id VARCHAR PRIMARY KEY,
            subreddit VARCHAR NOT NULL,
            author_hash VARCHAR NOT NULL,
            created_utc BIGINT NOT NULL,
            title VARCHAR NOT NULL,
            selftext VARCHAR NOT NULL,
            score INTEGER NOT NULL,
            num_comments INTEGER NOT NULL
        );
        INSERT INTO posts VALUES ('p1', 'biohacking', 'u1', 1760000000, 'Keep me', '', 1, 0);
        CREATE TABLE product_mentions (message_id VARCHAR, compound VARCHAR);
        CREATE TABLE dose_events (message_id VARCHAR, compound VARCHAR);
        """
    )
    raw_conn.close()

    with caplog.at_level(logging.WARNING, logger="reddit_research.store"):
        with pytest.warns(UserWarning, match="reddit-research backup"):
            conn = connect_db(settings)

    try:
        cols = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'product_mentions'"
            ).fetchall()
        }
        assert "category" in cols
        assert "routes_json" in cols
        assert conn.execute("SELECT count(*) FROM posts").fetchone()[0] == 1
    finally:
        conn.close()

    assert any("Dropping and recreating derived tables" in rec.message for rec in caplog.records)


def test_backup_database_handles_single_quotes_in_destination_path(tmp_path: Path) -> None:
    assert _sql_quote_literal("C:/O'Brien's NAS/file.parquet") == "'C:/O''Brien''s NAS/file.parquet'"

    settings = _make_settings(tmp_path, db_name="reddit_research.duckdb")
    conn = connect_db(settings)
    conn.execute("INSERT INTO posts VALUES ('p1', 'biohacking', 'u1', 1760000000, 'Quoted path test', '', 1, 0)")
    conn.close()

    quoted_dest = tmp_path / "O'Brien's NAS backups"
    summary = backup_database(quoted_dest, settings, tag="quote'test")
    assert summary.duckdb_copy.exists()
    assert (summary.parquet_dir / "posts.parquet").exists()
    assert summary.table_counts["posts"] == 1
