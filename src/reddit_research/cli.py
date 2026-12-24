"""Command-line interface for the Reddit Biohacking Research pipeline."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .analyze import generate_comparison_report, generate_report
from .author_ids import AuthorKeyError, secure_existing_ids
from .backfill import ALIGNED_START_YEAR, backfill_year, format_backfill_status
from .backup import backup_database
from .config import Settings
from .dashboard import generate_dashboard_html
from .extract_llm import (
    DEFAULT_DOT_EVERY,
    DEFAULT_LOCAL_ENDPOINT,
    DEFAULT_QWEN_MODEL,
    DEFAULT_WORKERS,
    MAGNITUDE_DEFAULT_MODEL,
    MAGNITUDE_DEFAULT_WORKERS,
    MAGNITUDE_ENDPOINT,
    apply_llm_extractions_to_tables,
    format_model_presets,
    get_model_preset,
    run_local_llm_extraction,
)
from .extract_rules import run_extraction
from .fetch import fetch_subreddit
from .gold import draw_gold_sample, score_gold_answers, write_scoring_page
from .store import load_jsonl_into_db


def _parse_date(date_str: str | None) -> int | None:
    if not date_str:
        return None
    dt = datetime.fromisoformat(date_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return value


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or greater")
    return value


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

    # backfill (resumable annual increments, aligned to Jul 2021 start)
    p_bf = sub.add_parser(
        "backfill",
        help="Resumable annual-increment multi-year backfill into DuckDB (aligned to Jul 2021 start, £0).",
    )
    p_bf.add_argument("--subreddits", nargs="+", default=["biohacking", "Biohackers"])
    p_bf.add_argument("--year", type=int, default=None, help="Run a single calendar year (e.g. 2026)")
    p_bf.add_argument(
        "--from-year",
        type=int,
        default=ALIGNED_START_YEAR,
        help=f"First year to backfill (default: {ALIGNED_START_YEAR}, starting July)",
    )
    p_bf.add_argument(
        "--to-year",
        type=int,
        default=datetime.now(timezone.utc).year,
        help="Last year to backfill (default: current year)",
    )
    p_bf.add_argument("--max-posts-per-month", type=int, default=0, help="Optional cap per month (0 = ALL posts)")
    p_bf.add_argument(
        "--max-comments-per-month", type=int, default=0, help="Optional cap per month (0 = ALL comments)"
    )
    p_bf.add_argument(
        "--backup-dest",
        type=Path,
        default=None,
        help="Optional NAS folder (e.g. R:\\Reddit-research-backups) to auto-backup after each completed year",
    )
    p_bf.add_argument(
        "--page-limit",
        type=str,
        default="auto",
        help="Starting Arctic Shift page size: 'auto' (100-1000 server-adaptive, default) or integer 50-100",
    )
    p_bf.add_argument("--force", action="store_true", help="Re-download months already marked completed")
    p_bf.add_argument("--status", action="store_true", help="Show completed backfill progress without downloading")

    # backup (safe NAS snapshot + compressed Parquet)
    p_bk = sub.add_parser(
        "backup",
        help="Safely checkpoint DuckDB, export ZSTD Parquet, and copy a SHA-256 verified backup to a NAS (e.g. R:\\).",
    )
    p_bk.add_argument(
        "--dest",
        type=Path,
        required=True,
        help="Destination folder (e.g. R:\\Reddit-research-backups)",
    )
    p_bk.add_argument("--tag", type=str, default=None, help="Optional label (e.g. year2025 or post_qwen)")
    p_bk.add_argument("--no-parquet", action="store_true", help="Skip Parquet export (DuckDB file only)")

    # load
    p_load = sub.add_parser("load", help="Load local JSONL files into DuckDB & build thread context.")
    p_load.add_argument("--subreddit", default="biohacking")

    # extract (Stage A rules)
    p_ext = sub.add_parser("extract", help="Run 100% free local Stage-A rule/lexicon extraction into DuckDB.")
    p_ext.add_argument("--subreddit", default="biohacking")

    # extract-llm (Stage B local Qwen via Ollama/vLLM)
    p_llm = sub.add_parser(
        "extract-llm",
        help="Run resumable Stage-B extraction via local Qwen (Ollama/vLLM/Magnitude, £0 localhost/LAN guardrail).",
    )
    p_llm.add_argument("--subreddit", default="biohacking")
    p_llm.add_argument(
        "--engine",
        choices=["ollama", "magnitude"],
        default="ollama",
        help="Local engine; sets the default endpoint and model (default: ollama, also fine for vLLM)",
    )
    p_llm.add_argument(
        "--model",
        default=None,
        help=(
            "Preset alias (e.g. qwen4-35b-a3b, qwen3.6-35b-a3b, qwen3.5-35b-a3b, qwen2.5-14b), raw Ollama tag, "
            f"or Magnitude model ID (default: {DEFAULT_QWEN_MODEL}; with --engine magnitude: {MAGNITUDE_DEFAULT_MODEL})"
        ),
    )
    p_llm.add_argument("--list-models", action="store_true", help="List built-in local Qwen presets and exit")
    p_llm.add_argument(
        "--endpoint",
        default=None,
        help=(
            f"Local OpenAI-compatible endpoint (default: {DEFAULT_LOCAL_ENDPOINT}; "
            f"with --engine magnitude: {MAGNITUDE_ENDPOINT})"
        ),
    )
    p_llm.add_argument(
        "--workers",
        type=_positive_int,
        default=None,
        help=(
            f"Messages to send to the engine at once (default: {DEFAULT_WORKERS}; "
            f"with --engine magnitude: {MAGNITUDE_DEFAULT_WORKERS})"
        ),
    )
    p_llm.add_argument(
        "--dot-every",
        type=_non_negative_int,
        default=DEFAULT_DOT_EVERY,
        help=f"Print a keepalive dot every N messages attempted (default: {DEFAULT_DOT_EVERY}, 0 = off)",
    )
    p_llm.add_argument(
        "--all-product-messages",
        action="store_true",
        help="Process all product-matched messages instead of only dose/symptom candidates",
    )
    p_llm.add_argument("--limit", type=int, default=None, help="Optional cap on messages to process in this run")
    p_llm.add_argument("--dry-run", action="store_true", help="Print candidate counts without calling the LLM")
    p_llm.add_argument(
        "--think",
        action="store_true",
        help="Enable chain-of-thought thinking mode on Qwen3.5/3.6/4 (slower; disabled by default for fast JSON)",
    )
    p_llm.add_argument(
        "--allow-remote",
        action="store_true",
        help="Override localhost/LAN guardrail (only use with explicit spend approval)",
    )

    # apply-llm
    p_apply = sub.add_parser(
        "apply-llm",
        help="Apply cached local Qwen extractions into DuckDB dose & side-effect tables (excluding indications).",
    )
    p_apply.add_argument("--subreddit", default="biohacking")
    p_apply.add_argument("--model", default=DEFAULT_QWEN_MODEL)

    # analyze
    p_gs = sub.add_parser("gold-sample", help="Write an offline page for hand-scoring a sample of LLM extractions.")
    p_gs.add_argument("--subreddit", default="biohacking")
    p_gs.add_argument("--model", required=True, help="Same --model you would pass to apply-llm")
    p_gs.add_argument("--size", type=int, default=200)
    p_gs.add_argument("--seed", type=int, default=1, help="Change to draw a different sample")

    p_gr = sub.add_parser("gold-score", help="Report accuracy from the answers exported by the scoring page.")
    p_gr.add_argument("answers", type=Path)

    p_ana = sub.add_parser("analyze", help="Generate an anonymised Markdown analytics report.")
    p_ana.add_argument("--subreddit", default="biohacking")
    p_ana.add_argument("--out", type=Path, default=None, help="Output Markdown report path")
    p_ana.add_argument("--min-users", type=int, default=5, help="Minimum distinct users for ROR table (default: 5)")
    p_ana.add_argument("--min-dose-users", type=int, default=5, help="Minimum distinct users for dosage consensus (default: 5)")
    p_ana.add_argument("--first-hand-only", action="store_true", help="Restrict every section to first-hand mentions")
    p_ana.add_argument("--all-experiences", action="store_true", help="Count side effects from all messages, not only first-hand reports")

    # compare
    p_cmp = sub.add_parser("compare", help="Compare two or more loaded subreddits side-by-side.")
    p_cmp.add_argument("--subreddits", nargs="+", default=["biohacking", "Biohackers"])
    p_cmp.add_argument("--out", type=Path, default=None)
    p_cmp.add_argument("--min-users", type=int, default=5)
    p_cmp.add_argument("--min-dose-users", type=int, default=5)
    p_cmp.add_argument("--all-experiences", action="store_true", help="Count side effects from all messages, not only first-hand reports")

    # secure-ids
    sub.add_parser(
        "secure-ids",
        help="Create your private author key (first run) and convert existing downloads and database to it.",
    )

    # dashboard
    p_dash = sub.add_parser("dashboard", help="Build a standalone offline-friendly interactive HTML dashboard.")
    p_dash.add_argument("--subreddits", nargs="+", default=["biohacking", "Biohackers"])
    p_dash.add_argument("--out", type=Path, default=None, help="Output HTML file (default: reports/dashboard.html)")
    p_dash.add_argument("--min-users", type=int, default=5)
    p_dash.add_argument("--min-dose-users", type=int, default=5)
    p_dash.add_argument("--all-experiences", action="store_true", help="Count side effects from all messages, not only first-hand reports")

    # run-pilot
    p_pilot = sub.add_parser("run-pilot", help="Run fetch -> load -> extract -> analyze end-to-end.")
    p_pilot.add_argument("--subreddit", default="biohacking")
    p_pilot.add_argument("--days", type=int, default=30)
    p_pilot.add_argument("--max-posts", type=int, default=500)
    p_pilot.add_argument("--max-comments", type=int, default=3000)
    p_pilot.add_argument("--min-users", type=int, default=5)
    p_pilot.add_argument("--min-dose-users", type=int, default=5)
    p_pilot.add_argument("--first-hand-only", action="store_true")
    p_pilot.add_argument("--all-experiences", action="store_true", help="Count side effects from all messages, not only first-hand reports")
    p_pilot.add_argument("--out", type=Path, default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        return _run(argv)
    except AuthorKeyError as exc:
        raise SystemExit(f"[!] {exc}") from exc


def _run(argv: list[str] | None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings()

    if args.command == "secure-ids":
        res = secure_existing_ids(settings)
        print(f"Converted {res.file_ids_converted:,} IDs in {res.files_converted:,} downloaded files.")
        print(f"Converted {res.db_users_converted:,} users in the database.")
        print(f"{'Created your private key' if res.key_created else 'Used your private key'}: {res.key_path}")
        print("Back up that file somewhere private, away from your database backups. Without it, new")
        print("downloads cannot be matched to existing users.")
        if res.file_ids_converted or res.db_users_converted:
            print("Backups made before today still contain the old IDs. Make a new backup, then remove them.")
        return 0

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

    if args.command == "backfill":
        if args.status:
            print(format_backfill_status(args.subreddits, settings))
            return 0

        raw_limit = str(args.page_limit).strip().lower()
        if raw_limit == "auto":
            settings.page_limit = "auto"
        else:
            try:
                settings.page_limit = max(50, min(100, int(raw_limit)))
            except ValueError as exc:
                raise SystemExit(f"Invalid --page-limit {args.page_limit!r}: use 'auto' or an integer 50-100.") from exc
        years = [args.year] if args.year is not None else list(range(args.from_year, args.to_year + 1))
        max_p = None if args.max_posts_per_month == 0 else args.max_posts_per_month
        max_c = None if args.max_comments_per_month == 0 else args.max_comments_per_month

        for yr in years:
            print(f"\n=== Year {yr} ===")
            for sub in args.subreddits:
                res = backfill_year(
                    sub,
                    yr,
                    settings,
                    max_posts_per_month=max_p,
                    max_comments_per_month=max_c,
                    force=args.force,
                    verbose=True,
                )
                print(
                    f"Summary r/{res.subreddit} {res.year}: "
                    f"{res.months_completed_now} fetched now, {res.months_already_done} skipped, "
                    f"+{res.posts_loaded:,} posts, +{res.comments_loaded:,} comments."
                )
            if args.backup_dest is not None:
                bk = backup_database(args.backup_dest, settings, tag=f"year_{yr}")
                print(
                    f"Verified NAS backup after {yr} -> {bk.backup_dir} "
                    f"({bk.duckdb_size_bytes / (1024 * 1024):.1f} MB, sha256={bk.duckdb_sha256[:12]}...)"
                )
        return 0

    if args.command == "backup":
        bk = backup_database(
            args.dest,
            settings,
            tag=args.tag,
            include_parquet=not args.no_parquet,
        )
        print(f"Verified backup written -> {bk.backup_dir}")
        print(
            f"  DuckDB: {bk.duckdb_size_bytes / (1024 * 1024):.2f} MB | SHA-256: {bk.duckdb_sha256}"
        )
        print(f"  Table row counts: {bk.table_counts}")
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

    if args.command == "extract-llm":
        if args.list_models:
            print(format_model_presets())
            return 0
        use_magnitude = args.engine == "magnitude"
        res = run_local_llm_extraction(
            args.subreddit,
            settings,
            endpoint=args.endpoint or (MAGNITUDE_ENDPOINT if use_magnitude else DEFAULT_LOCAL_ENDPOINT),
            model_name=args.model or (MAGNITUDE_DEFAULT_MODEL if use_magnitude else DEFAULT_QWEN_MODEL),
            symptoms_or_doses_only=not args.all_product_messages,
            limit=args.limit,
            dry_run=args.dry_run,
            think=args.think,
            allow_remote=args.allow_remote,
            dot_every=args.dot_every,
            workers=args.workers or (MAGNITUDE_DEFAULT_WORKERS if use_magnitude else DEFAULT_WORKERS),
        )
        remaining = max(0, res.candidate_messages - res.already_cached - res.processed_now)
        preset = get_model_preset(res.model_name)
        sec_per_msg = preset.est_seconds_per_msg if preset else 3.0
        est_min = round((remaining * sec_per_msg) / 60.0, 1)
        mode_tag = "[DRY RUN] " if args.dry_run else ""
        print(
            f"{mode_tag}r/{res.subreddit} ({res.model_name}): "
            f"candidates={res.candidate_messages}, already_cached={res.already_cached}, "
            f"processed_now={res.processed_now}, failed={res.failed_count}, remaining={remaining} "
            f"(est. 16GB/64GB time: ~{est_min} min at ~{sec_per_msg:.1f}s/msg)"
        )
        return 0

    if args.command == "apply-llm":
        res = apply_llm_extractions_to_tables(args.subreddit, settings, model_name=args.model)
        print(
            f"Applied r/{res.subreddit} ({res.model_name}): read {res.extractions_read} LLM records -> "
            f"wrote {res.dose_events_written} dose events and {res.symptom_mentions_written} symptom/benefit mentions."
        )
        return 0

    if args.command == "gold-sample":
        sample = draw_gold_sample(args.subreddit, settings, model_name=args.model, size=args.size, seed=args.seed)
        if not sample["items"]:
            print("No LLM extractions found for that subreddit and model.")
            return 1
        out = write_scoring_page(sample, settings.data_dir / "gold")
        print(f"[+] {len(sample['items'])} messages to score. Open in your browser: {out}")
        return 0

    if args.command == "gold-score":
        print(score_gold_answers(json.loads(args.answers.read_text(encoding="utf-8"))))
        return 0

    if args.command == "analyze":
        out = generate_report(
            args.subreddit,
            settings,
            output_path=args.out,
            min_signal_users=args.min_users,
            min_dose_users=args.min_dose_users,
            first_hand_only=args.first_hand_only,
            all_experiences=args.all_experiences,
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
            all_experiences=args.all_experiences,
        )
        print(f"Comparison report written -> {out}")
        return 0

    if args.command == "dashboard":
        out = generate_dashboard_html(
            args.subreddits,
            settings,
            output_path=args.out,
            min_signal_users=args.min_users,
            min_dose_users=args.min_dose_users,
            all_experiences=args.all_experiences,
        )
        print(f"Interactive dashboard written -> {out}")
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
            all_experiences=args.all_experiences,
        )
        print(f"[4/4] Report written -> {out}")
        return 0

    return 1
