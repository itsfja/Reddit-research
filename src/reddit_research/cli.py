"""Command-line interface for the Reddit Biohacking Research pipeline."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from .analyze import generate_comparison_report, generate_report
from .config import Settings
from .extract_rules import run_extraction
from .fetch import fetch_subreddit
from .store import load_jsonl_into_db


def _parse_date(date_str: str | None) -> int | None:
    if not date_str:
        return None
    dt = datetime.fromisoformat(date_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reddit-research",
        description="Zero-cost pipeline to analyse biohacking product usage, dosage consensus, regimens, and side effects on Reddit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # fetch
    p_fetch = sub.add_parser("fetch", help="Download posts & comments from Arctic Shift (free).")
    p_fetch.add_argument("--subreddit", default="biohacking", help="Subreddit name (default: biohacking)")
    p_fetch.add_argument("--days", type=int, default=30, help="Look back N days (ignored if --after is set)")
    p_fetch.add_argument("--after", type=str, default=None, help="Earliest ISO date, e.g. 2026-01-01")
    p_fetch.add_argument("--before", type=str, default=None, help="Latest ISO date, e.g. 2026-12-15")
    p_fetch.add_argument("--max-posts", type=int, default=500, help="Cap posts (0 = no cap)")
    p_fetch.add_argument("--max-comments", type=int, default=3000, help="Cap comments (0 = no cap)")
    p_fetch.add_argument("--append", action="store_true", help="Append to existing JSONL instead of overwriting")

    # load
    p_load = sub.add_parser("load", help="Load local JSONL files into DuckDB & build thread context.")
    p_load.add_argument("--subreddit", default="biohacking")

    # extract
    p_ext = sub.add_parser("extract", help="Run 100% free local rule/lexicon extraction into DuckDB.")
    p_ext.add_argument("--subreddit", default="biohacking")

    # analyze
    p_ana = sub.add_parser("analyze", help="Generate an anonymised Markdown analytics report.")
    p_ana.add_argument("--subreddit", default="biohacking")
    p_ana.add_argument("--out", type=Path, default=None, help="Output Markdown report path")
    p_ana.add_argument("--min-users", type=int, default=3, help="Minimum distinct users for ROR table")
    p_ana.add_argument("--min-dose-users", type=int, default=3, help="Minimum distinct users for dosage consensus")
    p_ana.add_argument("--first-hand-only", action="store_true", help="Restrict report to first-hand mentions")

    # compare
    p_cmp = sub.add_parser("compare", help="Compare two or more loaded subreddits side-by-side.")
    p_cmp.add_argument("--subreddits", nargs="+", default=["biohacking", "Biohackers"])
    p_cmp.add_argument("--out", type=Path, default=None)
    p_cmp.add_argument("--min-users", type=int, default=3)
    p_cmp.add_argument("--min-dose-users", type=int, default=3)

    # run-pilot (all 4 steps together)
    p_pilot = sub.add_parser("run-pilot", help="Run fetch -> load -> extract -> analyze end-to-end.")
    p_pilot.add_argument("--subreddit", default="biohacking")
    p_pilot.add_argument("--days", type=int, default=30)
    p_pilot.add_argument("--max-posts", type=int, default=500)
    p_pilot.add_argument("--max-comments", type=int, default=3000)
    p_pilot.add_argument("--min-users", type=int, default=3)
    p_pilot.add_argument("--min-dose-users", type=int, default=3)
    p_pilot.add_argument("--first-hand-only", action="store_true")
    p_pilot.add_argument("--out", type=Path, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()

    if args.command == "fetch":
        max_p = None if args.max_posts == 0 else args.max_posts
        max_c = None if args.max_comments == 0 else args.max_comments
        posts_res, comments_res = fetch_subreddit(
            args.subreddit,
            settings,
            days=None if args.after else args.days,
            after_utc=_parse_date(args.after),
            before_utc=_parse_date(args.before),
            max_posts=max_p,
            max_comments=max_c,
            append=args.append,
        )
        print(f"Fetched {posts_res.fetched_count} posts -> {posts_res.output_path}")
        print(f"Fetched {comments_res.fetched_count} comments -> {comments_res.output_path}")
        return 0

    if args.command == "load":
        summary = load_jsonl_into_db(args.subreddit, settings)
        print(
            f"Loaded r/{summary.subreddit}: {summary.posts_loaded} posts "
            f"(skipped {summary.posts_skipped}), {summary.comments_loaded} comments "
            f"(skipped {summary.comments_skipped})."
        )
        return 0

    if args.command == "extract":
        summary = run_extraction(args.subreddit, settings)
        print(
            f"Extracted r/{summary.subreddit}: scanned {summary.messages_scanned} messages, "
            f"wrote {summary.product_mentions_written} product mentions, "
            f"{summary.dose_events_written} normalised dose events, and "
            f"{summary.symptom_mentions_written} symptom mentions."
        )
        return 0

    if args.command == "analyze":
        out = generate_report(
            args.subreddit,
            settings,
            output_path=args.out,
            min_signal_users=args.min_users,
            min_dose_users=args.min_dose_users,
            first_hand_only=args.first_hand_only,
        )
        print(f"Report written -> {out}")
        return 0

    if args.command == "compare":
        out = generate_comparison_report(
            args.subreddits,
            settings,
            output_path=args.out,
            min_signal_users=args.min_users,
            min_dose_users=args.min_dose_users,
        )
        print(f"Comparison report written -> {out}")
        return 0

    if args.command == "run-pilot":
        max_p = None if args.max_posts == 0 else args.max_posts
        max_c = None if args.max_comments == 0 else args.max_comments
        posts_res, comments_res = fetch_subreddit(
            args.subreddit,
            settings,
            days=args.days,
            max_posts=max_p,
            max_comments=max_c,
        )
        print(f"[1/4] Fetched {posts_res.fetched_count} posts & {comments_res.fetched_count} comments")
        load_res = load_jsonl_into_db(args.subreddit, settings)
        print(f"[2/4] Loaded {load_res.posts_loaded} posts & {load_res.comments_loaded} comments into DuckDB")
        ext_res = run_extraction(args.subreddit, settings)
        print(
            f"[3/4] Scanned {ext_res.messages_scanned} messages -> "
            f"{ext_res.product_mentions_written} product mentions, "
            f"{ext_res.dose_events_written} dose events, "
            f"{ext_res.symptom_mentions_written} symptom mentions"
        )
        out = generate_report(
            args.subreddit,
            settings,
            output_path=args.out,
            min_signal_users=args.min_users,
            min_dose_users=args.min_dose_users,
            first_hand_only=args.first_hand_only,
        )
        print(f"[4/4] Report written -> {out}")
        return 0

    return 1
