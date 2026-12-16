"""Resumable, annual-increment multi-year backfill engine (£0 Arctic Shift).

Why annual increments with monthly checkpoints?
- Aligns both `r/biohacking` and `r/Biohackers` cleanly from July 2021 (when
  `r/biohacking` launched) through the present day.
- Lets you run one year at a time (e.g., `--year 2026`, then `--year 2025`, ...)
  or a range (`--from-year 2021 --to-year 2026`) with optional automatic NAS
  backup after each completed year.
- Internally checkpoints every completed calendar month in DuckDB's
  `backfill_progress` table, so pressing Ctrl+C or rebooting Windows resumes
  cleanly at the exact next unfinished month without redownloading anything.
"""

from __future__ import annotations

import calendar
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .fetch import fetch_kind
from .store import connect_db, load_jsonl_files

# r/biohacking launched July 2021 — align both subreddits to this exact month by default
ALIGNED_START_YEAR = 2021
ALIGNED_START_MONTH = 7


@dataclass(frozen=True)
class MonthWindow:
    year: int
    month: int
    month_key: str  # e.g. "2025-03"
    after_utc: int
    before_utc: int


@dataclass
class BackfillYearSummary:
    subreddit: str
    year: int
    months_completed_now: int
    months_already_done: int
    posts_loaded: int
    comments_loaded: int


def build_month_windows(
    year: int,
    *,
    start_month: int | None = None,
    end_month: int | None = None,
    now_utc: datetime | None = None,
) -> list[MonthWindow]:
    """Build exact UTC [after, before) windows for each calendar month in `year`."""
    now = now_utc or datetime.now(timezone.utc)
    if year > now.year:
        return []

    first_m = start_month if start_month is not None else (ALIGNED_START_MONTH if year == ALIGNED_START_YEAR else 1)
    default_last = now.month if year == now.year else 12
    last_m = min(end_month, default_last) if end_month is not None else default_last

    windows: list[MonthWindow] = []
    for m in range(first_m, last_m + 1):
        start_dt = datetime(year, m, 1, 0, 0, 0, tzinfo=timezone.utc)
        last_day = calendar.monthrange(year, m)[1]
        if year == now.year and m == now.month:
            end_dt = now
        else:
            end_dt = datetime(year, m, last_day, 23, 59, 59, tzinfo=timezone.utc)
        windows.append(
            MonthWindow(
                year=year,
                month=m,
                month_key=f"{year:04d}-{m:02d}",
                after_utc=int(start_dt.timestamp()),
                before_utc=int(end_dt.timestamp()),
            )
        )
    return windows


def get_completed_months(subreddit: str, settings: Settings) -> set[str]:
    """Return set of YYYY-MM month keys already marked completed in DuckDB."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    conn = connect_db(settings)
    try:
        rows = conn.execute(
            "SELECT month_key FROM backfill_progress WHERE subreddit = ? AND status = 'completed'",
            [sub_clean],
        ).fetchall()
    finally:
        conn.close()
    return {r[0] for r in rows}


def _mark_month_completed(
    subreddit: str,
    month_key: str,
    posts_fetched: int,
    comments_fetched: int,
    settings: Settings,
) -> None:
    conn = connect_db(settings)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO backfill_progress
            (subreddit, month_key, posts_fetched, comments_fetched, status, completed_utc)
            VALUES (?, ?, ?, ?, 'completed', ?)
            """,
            [subreddit, month_key, posts_fetched, comments_fetched, int(time.time())],
        )
    finally:
        conn.close()


def _fetch_month_to_file(
    subreddit: str,
    kind: str,
    window: MonthWindow,
    settings: Settings,
    *,
    max_items: int | None,
    allow_resume: bool = True,
    verbose: bool = True,
) -> tuple[Path, int]:
    """Fetch one month into a resumable .partial JSONL file, renaming atomically when complete."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    monthly_dir = settings.raw_dir / sub_clean / "monthly"
    monthly_dir.mkdir(parents=True, exist_ok=True)
    target_path = monthly_dir / f"{window.month_key}_{kind}.jsonl"
    partial_path = monthly_dir / f"{window.month_key}_{kind}.jsonl.partial"

    if allow_resume and target_path.exists() and not partial_path.exists():
        count = sum(1 for line in target_path.open("r", encoding="utf-8") if line.strip())
        if verbose:
            print(f"    reusing completed {window.month_key}_{kind}.jsonl ({count:,} {kind})")
        return target_path, count

    if not allow_resume and partial_path.exists():
        partial_path.unlink()

    res = fetch_kind(
        sub_clean,
        kind,
        settings,
        after_utc=window.after_utc,
        before_utc=window.before_utc,
        max_items=max_items,
        output_path=partial_path,
        resume=allow_resume,
        progress_every=2000 if (verbose and kind == "comments") else 0,
    )
    if partial_path.exists():
        partial_path.replace(target_path)
    return target_path, res.fetched_count


def backfill_year(
    subreddit: str,
    year: int,
    settings: Settings,
    *,
    max_posts_per_month: int | None = None,
    max_comments_per_month: int | None = None,
    force: bool = False,
    verbose: bool = True,
) -> BackfillYearSummary:
    """Download and load one calendar year for a subreddit, month-by-month with checkpoints."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    windows = build_month_windows(year)
    done = set() if force else get_completed_months(sub_clean, settings)

    completed_now = 0
    already_done = 0
    total_posts = 0
    total_comments = 0

    for win in windows:
        if win.month_key in done:
            already_done += 1
            if verbose:
                print(f"  [r/{sub_clean} {win.month_key}] already completed — skipping")
            continue

        now = datetime.now(timezone.utc)
        is_current_month = (win.year == now.year and win.month == now.month)
        allow_resume = not is_current_month and not force

        if verbose:
            print(f"  [r/{sub_clean} {win.month_key}] fetching posts & comments from Arctic Shift...")

        posts_file, p_fetched = _fetch_month_to_file(
            sub_clean, "posts", win, settings, max_items=max_posts_per_month, allow_resume=allow_resume, verbose=verbose
        )
        comments_file, c_fetched = _fetch_month_to_file(
            sub_clean,
            "comments",
            win,
            settings,
            max_items=max_comments_per_month,
            allow_resume=allow_resume,
            verbose=verbose,
        )
        load_res = load_jsonl_files(sub_clean, settings, posts_file, comments_file)

        # Only checkpoint completed months (don't permanently lock an in-progress current month!)
        if not is_current_month:
            _mark_month_completed(sub_clean, win.month_key, p_fetched, c_fetched, settings)

        completed_now += 1
        total_posts += load_res.posts_loaded
        total_comments += load_res.comments_loaded
        if verbose:
            tag = " (current month — will refresh next run)" if is_current_month else " (checkpoint saved)"
            print(
                f"  [r/{sub_clean} {win.month_key}] loaded {load_res.posts_loaded:,} posts, "
                f"{load_res.comments_loaded:,} comments{tag}"
            )

    return BackfillYearSummary(
        subreddit=sub_clean,
        year=year,
        months_completed_now=completed_now,
        months_already_done=already_done,
        posts_loaded=total_posts,
        comments_loaded=total_comments,
    )


def format_backfill_status(subreddits: list[str], settings: Settings) -> str:
    """Return a clean human-readable summary of completed backfill months per year."""
    conn = connect_db(settings)
    lines: list[str] = ["=== Backfill Progress (DuckDB Checkpoints) ==="]
    try:
        for raw_sub in subreddits:
            sub = raw_sub.strip().lower().removeprefix("r/")
            rows = conn.execute(
                """
                SELECT substr(month_key, 1, 4) AS yr,
                       count(*) AS months_done,
                       sum(posts_fetched) AS posts,
                       sum(comments_fetched) AS comments
                FROM backfill_progress
                WHERE subreddit = ? AND status = 'completed'
                GROUP BY yr
                ORDER BY yr
                """,
                [sub],
            ).fetchall()
            lines.append(f"\nr/{sub}:")
            if not rows:
                lines.append("  (no completed backfill months recorded yet)")
            else:
                for yr, m_cnt, p_sum, c_sum in rows:
                    expected = 6 if yr == str(ALIGNED_START_YEAR) else 12
                    lines.append(
                        f"  {yr}: {m_cnt}/{expected} months completed "
                        f"({int(p_sum):,} posts, {int(c_sum):,} comments)"
                    )
    finally:
        conn.close()
    return "\n".join(lines)
