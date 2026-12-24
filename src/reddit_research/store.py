"""DuckDB storage layer: loads JSONL archives and reconstructs thread context.

Why DuckDB?
It is 100% free, lives in a single local file, requires no server setup, and
can join and aggregate millions of Reddit comments in seconds.
"""

from __future__ import annotations

import json
import logging
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

import duckdb

from .config import DELETED_MARKERS, Settings

logger = logging.getLogger(__name__)


@dataclass
class LoadSummary:
    subreddit: str
    posts_loaded: int
    comments_loaded: int
    posts_skipped: int
    comments_skipped: int
    malformed_posts: int = 0
    malformed_comments: int = 0


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS posts (
    id VARCHAR PRIMARY KEY,
    subreddit VARCHAR NOT NULL,
    author_hash VARCHAR NOT NULL,
    created_utc BIGINT NOT NULL,
    title VARCHAR NOT NULL,
    selftext VARCHAR NOT NULL,
    score INTEGER NOT NULL,
    num_comments INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS comments (
    id VARCHAR PRIMARY KEY,
    subreddit VARCHAR NOT NULL,
    link_id VARCHAR NOT NULL,
    parent_id VARCHAR NOT NULL,
    author_hash VARCHAR NOT NULL,
    created_utc BIGINT NOT NULL,
    body VARCHAR NOT NULL,
    score INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS product_mentions (
    message_id VARCHAR NOT NULL,
    message_type VARCHAR NOT NULL,
    subreddit VARCHAR NOT NULL,
    author_hash VARCHAR NOT NULL,
    created_utc BIGINT NOT NULL,
    compound VARCHAR NOT NULL,
    category VARCHAR NOT NULL,
    product_form VARCHAR,
    matched_alias VARCHAR NOT NULL,
    match_source VARCHAR NOT NULL,
    experience_type VARCHAR NOT NULL,
    doses_json VARCHAR NOT NULL,
    timings_json VARCHAR NOT NULL,
    routes_json VARCHAR NOT NULL,
    stack_size INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dose_events (
    message_id VARCHAR NOT NULL,
    subreddit VARCHAR NOT NULL,
    author_hash VARCHAR NOT NULL,
    created_utc BIGINT NOT NULL,
    compound VARCHAR NOT NULL,
    dose_value DOUBLE NOT NULL,
    dose_unit VARCHAR NOT NULL,
    raw_dose VARCHAR NOT NULL,
    attribution VARCHAR NOT NULL,
    experience_type VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS symptom_mentions (
    message_id VARCHAR NOT NULL,
    message_type VARCHAR NOT NULL,
    subreddit VARCHAR NOT NULL,
    author_hash VARCHAR NOT NULL,
    created_utc BIGINT NOT NULL,
    symptom VARCHAR NOT NULL,
    polarity VARCHAR NOT NULL,
    negated BOOLEAN NOT NULL,
    matched_alias VARCHAR NOT NULL,
    experience_type VARCHAR NOT NULL,
    compound VARCHAR  -- product blamed/credited by Stage B; NULL = not linked to a product (Stage-A rules)
);
-- Upgrade databases created before `compound` existed
ALTER TABLE symptom_mentions ADD COLUMN IF NOT EXISTS compound VARCHAR;

CREATE TABLE IF NOT EXISTS llm_extractions (
    message_id VARCHAR NOT NULL,
    subreddit VARCHAR NOT NULL,
    model_name VARCHAR NOT NULL,
    extracted_json VARCHAR NOT NULL,
    processed_utc BIGINT NOT NULL,
    PRIMARY KEY (message_id, subreddit, model_name)
);

CREATE TABLE IF NOT EXISTS backfill_progress (
    subreddit VARCHAR NOT NULL,
    month_key VARCHAR NOT NULL,
    posts_fetched INTEGER NOT NULL,
    comments_fetched INTEGER NOT NULL,
    status VARCHAR NOT NULL,
    completed_utc BIGINT NOT NULL,
    PRIMARY KEY (subreddit, month_key)
);

-- Unified view attaching every comment to its parent post title & parent comment
CREATE OR REPLACE VIEW messages_with_context AS
SELECT
    p.id AS message_id,
    'post' AS message_type,
    p.subreddit,
    p.author_hash,
    p.created_utc,
    trim(p.title || E'\n' || p.selftext) AS text,
    '' AS context_text,
    p.score
FROM posts p
UNION ALL
SELECT
    c.id AS message_id,
    'comment' AS message_type,
    c.subreddit,
    c.author_hash,
    c.created_utc,
    c.body AS text,
    trim(
        coalesce(p.title, '') ||
        CASE WHEN parent_c.body IS NOT NULL THEN E'\n' || parent_c.body ELSE '' END
    ) AS context_text,
    c.score
FROM comments c
LEFT JOIN posts p
    ON p.id = c.link_id
LEFT JOIN comments parent_c
    ON c.parent_id LIKE 't1_%' AND parent_c.id = substr(c.parent_id, 4);
"""


def _ensure_extracted_table_columns(conn: duckdb.DuckDBPyConnection) -> None:
    """Safely migrate derived extraction tables if upgrading from an older schema."""
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'product_mentions'"
        ).fetchall()
    }
    missing = [col for col in ("category", "routes_json") if col not in existing]
    if existing and missing:
        msg = (
            f"Schema mismatch on `product_mentions` (missing columns: {', '.join(missing)}). "
            "Dropping and recreating derived tables `product_mentions` and `dose_events`. "
            "Raw tables (`posts`, `comments`, `backfill_progress`, `llm_extractions`) are preserved. "
            "Run `reddit-research backup --dest <folder>` before upgrading if you need a snapshot, "
            "and rebuild derived tables with `reddit-research extract`."
        )
        logger.warning(msg)
        warnings.warn(msg, UserWarning, stacklevel=2)
        conn.execute("DROP TABLE IF EXISTS product_mentions")
        conn.execute("DROP TABLE IF EXISTS dose_events")


def connect_db(settings: Settings) -> duckdb.DuckDBPyConnection:
    """Open the local DuckDB database and ensure all tables/views exist."""
    settings.ensure_dirs()
    conn = duckdb.connect(str(settings.db_path))
    _ensure_extracted_table_columns(conn)
    conn.execute(SCHEMA_SQL)
    return conn


def _refuse_mixed_ids(conn: duckdb.DuckDBPyConnection, author_ids: set[str]) -> None:
    """Stop old (`u_`) and keyed (`u2_`) IDs meeting in one database, which would count people twice."""
    old = any(re.fullmatch(r"u_[0-9a-f]{16}", a) for a in author_ids)
    keyed = any(a.startswith("u2_") for a in author_ids)
    if not old and not keyed:
        return
    stored_old, stored_keyed = conn.execute(
        """
        SELECT coalesce(bool_or(regexp_matches(author_hash, '^u_[0-9a-f]{16}$')), FALSE),
               coalesce(bool_or(starts_with(author_hash, 'u2_')), FALSE)
        FROM (SELECT author_hash FROM posts UNION ALL SELECT author_hash FROM comments)
        """
    ).fetchone()
    if (old or stored_old) and (keyed or stored_keyed):
        raise ValueError(
            "These downloads and the database use different kinds of author ID. "
            "Run `reddit-research secure-ids` to convert the old ones, then try again."
        )


def _is_usable_author(author_hash: str) -> bool:
    return not author_hash.startswith("BOT:")


def _is_usable_text(text: str) -> bool:
    cleaned = text.strip().lower()
    return cleaned not in DELETED_MARKERS


def load_jsonl_files(
    subreddit: str,
    settings: Settings,
    posts_file: Path | None,
    comments_file: Path | None,
) -> LoadSummary:
    """Load specific posts/comments JSONL files into DuckDB (deduplicated by Reddit ID)."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    conn = connect_db(settings)
    posts_loaded = 0
    posts_skipped = 0
    comments_loaded = 0
    comments_skipped = 0
    malformed_posts = 0
    malformed_comments = 0

    try:
        if posts_file and posts_file.exists():
            post_rows: list[tuple] = []
            with posts_file.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        posts_skipped += 1
                        malformed_posts += 1
                        continue
                    if not isinstance(rec, dict) or not rec.get("id"):
                        posts_skipped += 1
                        malformed_posts += 1
                        continue
                    try:
                        created_utc = int(rec.get("created_utc", 0))
                        score = int(rec.get("score", 0))
                        num_comments = int(rec.get("num_comments", 0))
                    except (TypeError, ValueError):
                        posts_skipped += 1
                        malformed_posts += 1
                        continue
                    author_hash = str(rec.get("author_hash", "DELETED"))
                    title = str(rec.get("title", ""))
                    selftext = str(rec.get("selftext", ""))
                    if selftext.strip().lower() in DELETED_MARKERS:
                        selftext = ""
                    if not _is_usable_author(author_hash) or not _is_usable_text(title):
                        posts_skipped += 1
                        continue
                    post_rows.append(
                        (
                            str(rec["id"]),
                            str(rec.get("subreddit", sub_clean)).lower(),
                            author_hash,
                            created_utc,
                            title,
                            selftext,
                            score,
                            num_comments,
                        )
                    )
            if malformed_posts:
                msg = f"Skipped {malformed_posts} malformed line(s) while loading {posts_file}."
                logger.warning(msg)
                warnings.warn(msg, UserWarning, stacklevel=2)
            if post_rows:
                _refuse_mixed_ids(conn, {row[2] for row in post_rows})
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO posts
                    (id, subreddit, author_hash, created_utc, title, selftext, score, num_comments)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    post_rows,
                )
                posts_loaded = len(post_rows)

        if comments_file and comments_file.exists():
            comment_rows: list[tuple] = []
            with comments_file.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        comments_skipped += 1
                        malformed_comments += 1
                        continue
                    if not isinstance(rec, dict) or not rec.get("id"):
                        comments_skipped += 1
                        malformed_comments += 1
                        continue
                    try:
                        created_utc = int(rec.get("created_utc", 0))
                        score = int(rec.get("score", 0))
                    except (TypeError, ValueError):
                        comments_skipped += 1
                        malformed_comments += 1
                        continue
                    author_hash = str(rec.get("author_hash", "DELETED"))
                    body = str(rec.get("body", ""))
                    if not _is_usable_author(author_hash) or not _is_usable_text(body):
                        comments_skipped += 1
                        continue
                    link_id = str(rec.get("link_id", "")).removeprefix("t3_")
                    comment_rows.append(
                        (
                            str(rec["id"]),
                            str(rec.get("subreddit", sub_clean)).lower(),
                            link_id,
                            str(rec.get("parent_id", "")),
                            author_hash,
                            created_utc,
                            body,
                            score,
                        )
                    )
            if malformed_comments:
                msg = f"Skipped {malformed_comments} malformed line(s) while loading {comments_file}."
                logger.warning(msg)
                warnings.warn(msg, UserWarning, stacklevel=2)
            if comment_rows:
                _refuse_mixed_ids(conn, {row[4] for row in comment_rows})
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO comments
                    (id, subreddit, link_id, parent_id, author_hash, created_utc, body, score)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    comment_rows,
                )
                comments_loaded = len(comment_rows)
    finally:
        conn.close()

    return LoadSummary(
        subreddit=sub_clean,
        posts_loaded=posts_loaded,
        comments_loaded=comments_loaded,
        posts_skipped=posts_skipped,
        comments_skipped=comments_skipped,
        malformed_posts=malformed_posts,
        malformed_comments=malformed_comments,
    )


def load_jsonl_into_db(subreddit: str, settings: Settings) -> LoadSummary:
    """Load downloaded JSONL posts and comments for a subreddit into DuckDB."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    raw_sub_dir = settings.raw_dir / sub_clean
    return load_jsonl_files(
        sub_clean,
        settings,
        raw_sub_dir / "posts.jsonl",
        raw_sub_dir / "comments.jsonl",
    )
