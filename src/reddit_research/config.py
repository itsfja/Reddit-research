"""Central configuration and safety guardrails for the pipeline.

All external data sources configured here are 100% free (Arctic Shift public
archive). No paid APIs are configured or called.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseModel):
    """Runtime paths, polite rate limits, and privacy settings."""

    repo_root: Path = Field(default=REPO_ROOT)
    data_dir: Path = Field(default=REPO_ROOT / "data")
    raw_dir: Path = Field(default=REPO_ROOT / "data" / "raw")
    db_path: Path = Field(default=REPO_ROOT / "data" / "db" / "reddit_research.duckdb")
    config_dir: Path = Field(default=REPO_ROOT / "config")
    reports_dir: Path = Field(default=REPO_ROOT / "reports")

    # Free Arctic Shift API configuration
    arctic_shift_base_url: str = "https://arctic-shift.photon-reddit.com/api"
    user_agent: str = "itsfja-reddit-research/0.1 (non-commercial research pilot)"
    request_timeout_seconds: int = 35
    request_delay_seconds: float = 1.5  # Base polite pacing between pages
    max_adaptive_delay_seconds: float = 8.0  # Ceiling when slowing down during Arctic Shift busy spells
    max_retries: int = 15  # Patiently rides out brief 2-10 min Arctic Shift load spikes
    page_limit: int | str = "auto"  # Arctic Shift 'auto' returns 100-1000 items depending on server capacity

    # Privacy salt for one-way username hashing.
    # You can override this via REDDIT_RESEARCH_HASH_SALT in your local shell.
    hash_salt: str = Field(
        default_factory=lambda: os.environ.get(
            "REDDIT_RESEARCH_HASH_SALT", "reddit-research-local-salt-v1"
        )
    )

    def ensure_dirs(self) -> None:
        """Create local working directories if they do not exist yet."""
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)


BOT_AUTHORS: frozenset[str] = frozenset(
    {
        "automoderator",
        "remindmebot",
        "sneakpeekbot",
        "haikusbot",
        "wikisummarizerbot",
        "repostsleuthbot",
        "botdefense",
    }
)

DELETED_MARKERS: frozenset[str] = frozenset({"[deleted]", "[removed]", ""})


def hash_author(author: str | None, salt: str = "reddit-research-local-salt-v1") -> str:
    """Convert a Reddit username into an irreversible anonymised ID.

    Keeping a consistent hash lets us deduplicate repeat posts by the same user
    without ever storing their real Reddit username on disk.
    """
    if not author:
        return "DELETED"
    cleaned = author.strip().lower()
    if cleaned in {"[deleted]", "[removed]", "none", ""}:
        return "DELETED"
    if cleaned in BOT_AUTHORS:
        return f"BOT:{cleaned}"
    digest = hashlib.sha256(f"{salt}:{cleaned}".encode("utf-8")).hexdigest()[:16]
    return f"u_{digest}"
