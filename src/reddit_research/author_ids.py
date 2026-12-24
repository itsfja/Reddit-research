"""Private author IDs: turns Reddit usernames into IDs that cannot be guessed without your key.

Usernames are easy to list, so a hash with a public salt can be reversed by hashing every known
name and comparing. IDs are therefore keyed with a random secret that lives outside the repo:

    legacy ID = "u_"  + sha256(salt:username)[:16]      (public salt, reversible)
    author ID = "u2_" + HMAC-SHA256(key, legacy ID)[:32]

Going through the legacy ID lets existing data be converted in place: the same person gets the
same ID whether their messages were downloaded before or after the change.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

import duckdb

from .config import Settings, legacy_author_hash
from .store import connect_db

LEGACY_ID = re.compile(r"u_[0-9a-f]{16}")
_LEGACY_ID_SQL = f"^{LEGACY_ID.pattern}$"
# Matches only the JSON field itself: quotes inside a post's text are escaped as \"
_LEGACY_FIELD = re.compile(rb'("author_hash": ")(u_[0-9a-f]{16})(")')
_KEYED_FIELD = re.compile(rb'"author_hash": "u2_[0-9a-f]{32}"')
_KEY_FORMAT = re.compile(r"[0-9a-f]{64}")


class AuthorKeyError(RuntimeError):
    """The private key is missing, damaged, or would not match the existing data."""


@dataclass(frozen=True)
class SecureIdsSummary:
    key_path: Path
    key_created: bool
    files_converted: int
    file_ids_converted: int
    db_users_converted: int


def load_author_key(settings: Settings) -> bytes:
    """Read the private key, refusing to continue without a valid one."""
    path = settings.author_key_path
    if not path.exists():
        raise AuthorKeyError(
            f"No private author key at {path}. Run `reddit-research secure-ids` once to create it "
            "(or put your backed-up key there)."
        )
    text = path.read_text(encoding="ascii", errors="replace").strip()
    if not _KEY_FORMAT.fullmatch(text):
        raise AuthorKeyError(f"The author key at {path} is damaged. Restore it from your backup.")
    return bytes.fromhex(text)


def key_legacy_id(legacy_id: str, key: bytes) -> str:
    """Turn a legacy `u_` ID into a keyed `u2_` ID."""
    return "u2_" + hmac.new(key, legacy_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]


def author_id(author: str | None, key: bytes, *, salt: str) -> str:
    """Convert a Reddit username into a keyed ID. `DELETED` and `BOT:` markers are left readable."""
    legacy = legacy_author_hash(author, salt=salt)
    return key_legacy_id(legacy, key) if LEGACY_ID.fullmatch(legacy) else legacy


def _raw_files(settings: Settings) -> list[Path]:
    return sorted(settings.raw_dir.rglob("*.jsonl")) if settings.raw_dir.exists() else []


def _author_tables(conn: duckdb.DuckDBPyConnection) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            """
            SELECT c.table_name FROM information_schema.columns c
            JOIN information_schema.tables t USING (table_schema, table_name)
            WHERE c.column_name = 'author_hash' AND t.table_type = 'BASE TABLE'
            ORDER BY c.table_name
            """
        ).fetchall()
    ]


def _has_keyed_ids(settings: Settings) -> bool:
    if settings.db_path.exists():
        conn = connect_db(settings)
        try:
            for table in _author_tables(conn):
                if conn.execute(f"SELECT 1 FROM {table} WHERE starts_with(author_hash, 'u2_') LIMIT 1").fetchone():
                    return True
        finally:
            conn.close()
    for path in _raw_files(settings):
        with path.open("rb") as fh:
            if any(_KEYED_FIELD.search(line) for line in fh):
                return True
    return False


def _create_key(settings: Settings) -> None:
    if _has_keyed_ids(settings):
        raise AuthorKeyError(
            f"Your data already uses a private key, but none was found at {settings.author_key_path}. "
            "Restore that key from your backup: a new one would count every existing user twice."
        )
    path = settings.author_key_path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(secrets.token_hex(32) + "\n")


def _convert_file(path: Path, key: bytes) -> int:
    """Rewrite one JSONL file via a temporary copy, changing only the `author_hash` values."""
    converted = 0

    def replace(match: re.Match[bytes]) -> bytes:
        return match[1] + key_legacy_id(match[2].decode("ascii"), key).encode("ascii") + match[3]

    tmp = path.with_name(path.name + ".tmp")
    with path.open("rb") as src, tmp.open("wb") as dst:
        for line in src:
            new_line, count = _LEGACY_FIELD.subn(replace, line)
            converted += count
            dst.write(new_line)
    if converted:
        tmp.replace(path)
    else:
        tmp.unlink()
    return converted


def _table_counts(conn: duckdb.DuckDBPyConnection, catalog: str, author_tables: list[str]) -> dict[str, tuple]:
    """Rows (and distinct users, where stored) in every table of a database."""
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT table_name FROM duckdb_tables() WHERE database_name = ? AND NOT temporary ORDER BY 1", [catalog]
        ).fetchall()
    ]
    return {
        t: conn.execute(
            f'SELECT count(*), {"count(DISTINCT author_hash)" if t in author_tables else "0"} FROM "{catalog}"."{t}"'
        ).fetchone()
        for t in tables
    }


def _convert_database(settings: Settings, key: bytes) -> int:
    """Convert every table, then rewrite the database file so no old ID survives in its free space."""
    if not settings.db_path.exists():
        return 0
    # The same HMAC-SHA256 as `key_legacy_id`, written in SQL so millions of rows take seconds
    padded = key.ljust(64, b"\0")
    inner, outer = bytes(b ^ 0x36 for b in padded), bytes(b ^ 0x5C for b in padded)
    keyed_sql = "'u2_' || left(sha256(?::BLOB || unhex(sha256(?::BLOB || encode({})))), 32)"

    new_path = settings.db_path.with_name(settings.db_path.name + ".tmp")
    new_path.unlink(missing_ok=True)
    conn = connect_db(settings)
    try:
        probe = "u_0123456789abcdef"
        if conn.execute(f"SELECT {keyed_sql.format('?')}", [outer, inner, probe]).fetchone()[0] != key_legacy_id(probe, key):
            raise RuntimeError("This DuckDB version computes a different keyed hash. Update duckdb and retry.")

        catalog = conn.execute("SELECT current_database()").fetchone()[0]
        tables = _author_tables(conn)
        before = _table_counts(conn, catalog, tables)
        users = conn.execute(
            "SELECT count(DISTINCT author_hash) FROM ("
            + " UNION ALL ".join(f"SELECT author_hash FROM {t}" for t in tables)
            + ") WHERE regexp_matches(author_hash, ?)",
            [_LEGACY_ID_SQL],
        ).fetchone()[0]

        conn.execute("BEGIN")
        for table in tables:
            conn.execute(
                f"UPDATE {table} SET author_hash = {keyed_sql.format('author_hash')} WHERE regexp_matches(author_hash, ?)",
                [outer, inner, _LEGACY_ID_SQL],
            )
        if _table_counts(conn, catalog, tables) != before:
            conn.execute("ROLLBACK")
            raise RuntimeError("User counts changed during conversion, so the database was left as it was.")
        conn.execute("COMMIT")

        quoted = str(new_path).replace("'", "''")
        conn.execute(f"ATTACH '{quoted}' AS rewritten")
        conn.execute(f'COPY FROM DATABASE "{catalog}" TO rewritten')
        copied = _table_counts(conn, "rewritten", tables)
        conn.execute("DETACH rewritten")
        if copied != before:
            raise RuntimeError("The rewritten database did not match, so the original file was kept.")
        conn.execute("CHECKPOINT")
    finally:
        conn.close()
    new_path.replace(settings.db_path)
    return int(users)


def secure_existing_ids(settings: Settings) -> SecureIdsSummary:
    """Create the private key if needed, then convert all downloaded files and the database.

    Safe to run again, including after an interruption: IDs already converted are skipped.
    """
    created = not settings.author_key_path.exists()
    if created:
        _create_key(settings)
    key = load_author_key(settings)

    counts = [_convert_file(path, key) for path in _raw_files(settings)]
    return SecureIdsSummary(
        key_path=settings.author_key_path,
        key_created=created,
        files_converted=sum(1 for c in counts if c),
        file_ids_converted=sum(counts),
        db_users_converted=_convert_database(settings, key),
    )
