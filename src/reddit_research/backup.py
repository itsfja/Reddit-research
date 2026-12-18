"""Safe, SHA-256 verified backup of the local DuckDB database & Parquet archive to a NAS (e.g. R:\\).

Why not keep the live working DuckDB directly on an SMB/NFS network drive?
DuckDB uses write-ahead logs (WAL) and file locks that work fastest and safest
on a local SSD. This module:
1. Flushes all pending WAL writes (`CHECKPOINT`) cleanly and closes DuckDB.
2. Exports ZSTD-compressed Parquet files for every table (universal, ~3-5x smaller).
3. Copies `reddit_research.duckdb` to the NAS via a temp file, verifies the
   SHA-256 checksum matches byte-for-byte, and renames atomically.
4. Writes a plain-English `manifest.json` recording row counts and checksums.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .store import connect_db

BACKUP_TABLES: tuple[str, ...] = (
    "posts",
    "comments",
    "product_mentions",
    "dose_events",
    "symptom_mentions",
    "llm_extractions",
    "backfill_progress",
)


@dataclass
class BackupSummary:
    backup_dir: Path
    duckdb_copy: Path
    duckdb_sha256: str
    duckdb_size_bytes: int
    parquet_dir: Path
    table_counts: dict[str, int]


def _sql_quote_literal(value: str) -> str:
    """Safely quote a string literal for DuckDB SQL by doubling single quotes."""
    return "'" + value.replace("'", "''") + "'"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def backup_database(
    dest_root: Path,
    settings: Settings,
    *,
    tag: str | None = None,
    include_parquet: bool = True,
) -> BackupSummary:
    """Safely checkpoint, verify, and back up DuckDB + Parquet tables to `dest_root`."""
    if not settings.db_path.exists():
        raise FileNotFoundError(
            f"Local DuckDB database not found at {settings.db_path}. Run load or backfill first."
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    folder_name = f"backup_{stamp}_{tag}" if tag else f"backup_{stamp}"
    backup_dir = dest_root / folder_name
    parquet_dir = backup_dir / "parquet"
    backup_dir.mkdir(parents=True, exist_ok=True)
    if include_parquet:
        parquet_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: Collect row counts, export ZSTD Parquet (while open), and CHECKPOINT WAL cleanly
    table_counts: dict[str, int] = {}
    conn = connect_db(settings)
    try:
        for tbl in BACKUP_TABLES:
            cnt = int(conn.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0])
            table_counts[tbl] = cnt
            if include_parquet:
                pq_path = (parquet_dir / f"{tbl}.parquet").resolve().as_posix()
                conn.execute(f"COPY {tbl} TO {_sql_quote_literal(pq_path)} (FORMAT PARQUET, COMPRESSION ZSTD)")
        conn.execute("CHECKPOINT")
    finally:
        conn.close()

    # Step 2: Copy DuckDB file safely via temporary file + SHA-256 verification
    src_sha = _sha256_file(settings.db_path)
    src_size = settings.db_path.stat().st_size

    tmp_copy = backup_dir / "reddit_research.duckdb.tmp"
    final_copy = backup_dir / "reddit_research.duckdb"
    shutil.copy2(settings.db_path, tmp_copy)

    dst_sha = _sha256_file(tmp_copy)
    if dst_sha != src_sha:
        tmp_copy.unlink(missing_ok=True)
        raise RuntimeError(
            f"Backup verification FAILED: SHA-256 mismatch ({src_sha} != {dst_sha}). "
            "Check your NAS/SMB connection and retry."
        )
    tmp_copy.replace(final_copy)

    # Step 3: Write manifest.json for auditability & easy restore verification
    manifest: dict[str, Any] = {
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "tag": tag,
        "source_db": str(settings.db_path),
        "duckdb_file": final_copy.name,
        "duckdb_size_bytes": src_size,
        "duckdb_sha256": src_sha,
        "parquet_exported": include_parquet,
        "table_counts": table_counts,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )

    return BackupSummary(
        backup_dir=backup_dir,
        duckdb_copy=final_copy,
        duckdb_sha256=src_sha,
        duckdb_size_bytes=src_size,
        parquet_dir=parquet_dir,
        table_counts=table_counts,
    )
