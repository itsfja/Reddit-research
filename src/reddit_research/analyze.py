"""User-deduplicated analytics and Reporting Odds Ratio (ROR) signal detection.

Produces an anonymised, plain-English Markdown report safe to commit to GitHub
(zero raw usernames, zero raw post text).
"""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .store import connect_db


@dataclass(frozen=True)
class RORSignal:
    compound: str
    symptom: str
    users_both: int
    users_product_only: int
    users_symptom_only: int
    users_neither: int
    ror: float
    ci_low: float
    ci_high: float
    single_agent_users: int


def compute_ror(a: int, b: int, c: int, d: int) -> tuple[float, float, float]:
    """Compute Reporting Odds Ratio (ROR) and its 95% confidence interval.

    Uses Haldane-Anscombe (+0.5) continuity correction when any cell is zero
    so the maths never divides by zero.
    """
    if min(a, b, c, d) == 0:
        a_f, b_f, c_f, d_f = a + 0.5, b + 0.5, c + 0.5, d + 0.5
    else:
        a_f, b_f, c_f, d_f = float(a), float(b), float(c), float(d)

    ror = (a_f * d_f) / (b_f * c_f)
    se = math.sqrt((1.0 / a_f) + (1.0 / b_f) + (1.0 / c_f) + (1.0 / d_f))
    log_ror = math.log(ror)
    ci_low = math.exp(log_ror - 1.96 * se)
    ci_high = math.exp(log_ror + 1.96 * se)
    return ror, ci_low, ci_high


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def generate_report(
    subreddit: str,
    settings: Settings,
    *,
    output_path: Path | None = None,
    min_signal_users: int = 2,
    first_hand_only: bool = False,
) -> Path:
    """Compute aggregated stats from DuckDB and save a plain-English Markdown report."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    out = output_path or (settings.reports_dir / f"report_{sub_clean}.md")
    out.parent.mkdir(parents=True, exist_ok=True)

    conn = connect_db(settings)
    try:
        # 1. Corpus overview
        overview = conn.execute(
            """
            SELECT
                count(*) FILTER (WHERE message_type = 'post') AS n_posts,
                count(*) FILTER (WHERE message_type = 'comment') AS n_comments,
                count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED') AS n_users,
                min(created_utc) AS min_ts,
                max(created_utc) AS max_ts
            FROM messages_with_context
            WHERE subreddit = ?
            """,
            [sub_clean],
        ).fetchone()
        n_posts, n_comments, n_users, min_ts, max_ts = overview

        exp_filter_sql = "AND pm.experience_type = 'first_hand'" if first_hand_only else ""

        # 2. Top products (unique users & mentions)
        top_products = conn.execute(
            f"""
            SELECT
                pm.compound,
                count(DISTINCT pm.author_hash) FILTER (WHERE pm.author_hash != 'DELETED') AS unique_users,
                count(*) AS total_mentions,
                count(*) FILTER (WHERE pm.experience_type = 'first_hand') AS first_hand_mentions,
                count(*) FILTER (WHERE pm.match_source = 'direct') AS direct_mentions
            FROM product_mentions pm
            WHERE pm.subreddit = ? {exp_filter_sql}
            GROUP BY pm.compound
            ORDER BY unique_users DESC, total_mentions DESC
            LIMIT 25
            """,
            [sub_clean],
        ).fetchall()

        # 3. Chemical form breakdown (where forms were explicitly named)
        top_forms = conn.execute(
            f"""
            SELECT
                pm.compound,
                pm.product_form,
                count(DISTINCT pm.author_hash) FILTER (WHERE pm.author_hash != 'DELETED') AS unique_users,
                count(*) AS mentions
            FROM product_mentions pm
            WHERE pm.subreddit = ? AND pm.product_form IS NOT NULL {exp_filter_sql}
            GROUP BY pm.compound, pm.product_form
            ORDER BY unique_users DESC, mentions DESC
            LIMIT 15
            """,
            [sub_clean],
        ).fetchall()

        # 4. Most common stacks (co-occurring compound pairs in the same message)
        top_stacks = conn.execute(
            f"""
            SELECT
                a.compound AS compound_a,
                b.compound AS compound_b,
                count(DISTINCT a.author_hash) FILTER (WHERE a.author_hash != 'DELETED') AS unique_users,
                count(DISTINCT a.message_id) AS co_mentions
            FROM product_mentions a
            JOIN product_mentions b
                ON a.message_id = b.message_id
                AND a.subreddit = b.subreddit
                AND a.compound < b.compound
            WHERE a.subreddit = ?
              AND a.match_source = 'direct'
              AND b.match_source = 'direct'
              {"AND a.experience_type = 'first_hand'" if first_hand_only else ""}
            GROUP BY a.compound, b.compound
            ORDER BY unique_users DESC, co_mentions DESC
            LIMIT 15
            """,
            [sub_clean],
        ).fetchall()

        # 5. Dosage & timing usage patterns (only single-product direct mentions to reduce misattribution)
        usage_rows = conn.execute(
            f"""
            SELECT pm.compound, pm.doses_json, pm.timings_json
            FROM product_mentions pm
            WHERE pm.subreddit = ?
              AND pm.match_source = 'direct'
              AND pm.stack_size = 1
              {exp_filter_sql}
            """,
            [sub_clean],
        ).fetchall()

        doses_by_compound: dict[str, Counter[str]] = {}
        timings_by_compound: dict[str, Counter[str]] = {}
        for comp, d_json, t_json in usage_rows:
            for d in json.loads(d_json):
                doses_by_compound.setdefault(comp, Counter())[d] += 1
            for t in json.loads(t_json):
                timings_by_compound.setdefault(comp, Counter())[t] += 1

        # 6. User-deduplicated side-effect Reporting Odds Ratios (ROR)
        # Deduplicate strictly at (author_hash, compound) and (author_hash, symptom)
        # across messages that mention at least one product (the exposed universe).
        user_product_rows = conn.execute(
            f"""
            SELECT DISTINCT pm.author_hash, pm.compound
            FROM product_mentions pm
            WHERE pm.subreddit = ?
              AND pm.author_hash != 'DELETED'
              {exp_filter_sql}
            """,
            [sub_clean],
        ).fetchall()

        user_pair_rows = conn.execute(
            f"""
            SELECT
                pm.compound,
                sm.symptom,
                count(DISTINCT pm.author_hash) AS users_both,
                count(DISTINCT pm.author_hash) FILTER (WHERE pm.stack_size = 1) AS single_agent_users
            FROM product_mentions pm
            JOIN symptom_mentions sm
                ON pm.message_id = sm.message_id AND pm.subreddit = sm.subreddit
            WHERE pm.subreddit = ?
              AND pm.author_hash != 'DELETED'
              AND sm.polarity = 'side_effect'
              AND sm.negated = FALSE
              {exp_filter_sql}
            GROUP BY pm.compound, sm.symptom
            """,
            [sub_clean],
        ).fetchall()

        user_symptom_rows = conn.execute(
            f"""
            SELECT DISTINCT sm.author_hash, sm.symptom
            FROM symptom_mentions sm
            JOIN product_mentions pm
                ON pm.message_id = sm.message_id AND pm.subreddit = sm.subreddit
            WHERE sm.subreddit = ?
              AND sm.author_hash != 'DELETED'
              AND sm.polarity = 'side_effect'
              AND sm.negated = FALSE
              {exp_filter_sql}
            """,
            [sub_clean],
        ).fetchall()

        # Top perceived benefits (for balanced context)
        benefit_rows = conn.execute(
            f"""
            SELECT
                pm.compound,
                sm.symptom,
                count(DISTINCT pm.author_hash) AS unique_users
            FROM product_mentions pm
            JOIN symptom_mentions sm
                ON pm.message_id = sm.message_id AND pm.subreddit = sm.subreddit
            WHERE pm.subreddit = ?
              AND pm.author_hash != 'DELETED'
              AND sm.polarity = 'benefit'
              AND sm.negated = FALSE
              {exp_filter_sql}
            GROUP BY pm.compound, sm.symptom
            ORDER BY unique_users DESC
            LIMIT 15
            """,
            [sub_clean],
        ).fetchall()
    finally:
        conn.close()

    # Build sets for exact 2x2 ROR contingency tables at the unique-user level
    all_exposed_users: set[str] = {u for u, _ in user_product_rows}
    users_by_compound: dict[str, set[str]] = {}
    for u, comp in user_product_rows:
        users_by_compound.setdefault(comp, set()).add(u)

    users_by_symptom: dict[str, set[str]] = {}
    for u, sym in user_symptom_rows:
        users_by_symptom.setdefault(sym, set()).add(u)

    total_exposed = len(all_exposed_users)
    signals: list[RORSignal] = []
    for comp, sym, users_both, single_agent in user_pair_rows:
        if users_both < min_signal_users:
            continue
        comp_total = len(users_by_compound.get(comp, set()))
        sym_total = len(users_by_symptom.get(sym, set()))
        a = users_both
        b = max(0, comp_total - a)
        c = max(0, sym_total - a)
        d = max(0, total_exposed - a - b - c)
        ror, ci_low, ci_high = compute_ror(a, b, c, d)
        signals.append(
            RORSignal(
                compound=comp,
                symptom=sym,
                users_both=a,
                users_product_only=b,
                users_symptom_only=c,
                users_neither=d,
                ror=ror,
                ci_low=ci_low,
                ci_high=ci_high,
                single_agent_users=single_agent,
            )
        )
    signals.sort(key=lambda s: (-s.ror, -s.users_both))

    # Render clean, plain-English Markdown report
    lines: list[str] = [
        f"# Biohacking Analysis Report — `r/{sub_clean}`",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
        f"Filter: `{'first-hand experiences only' if first_hand_only else 'all experience types'}` | "
        f"External API Cost: **£0.00***",
        "",
        "> **How to read this report:** Every count below is deduplicated by **anonymised unique user** so one repetitive commenter cannot distort the numbers. Reddit posts reflect self-reported community discussions—not clinical incidence rates.",
        "",
        "## 1. Dataset Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Subreddit | `r/{sub_clean}` |",
        f"| Date range covered | {_fmt_ts(min_ts)} → {_fmt_ts(max_ts)} |",
        f"| Usable posts loaded | {n_posts:,} |",
        f"| Usable comments loaded | {n_comments:,} |",
        f"| Distinct anonymised users | {n_users:,} |",
        f"| Distinct users mentioning ≥1 tracked product | {total_exposed:,} |",
        "",
        "## 2. Most Mentioned Products",
        "",
    ]

    if top_products:
        lines.append("| Product | Unique Users | Total Mentions | First-Hand Mentions | Direct (vs. Parent Context) |")
        lines.append("|---|---:|---:|---:|---:|")
        for comp, u_cnt, m_cnt, fh_cnt, dir_cnt in top_products:
            pct_direct = int(round(100 * dir_cnt / m_cnt)) if m_cnt else 0
            lines.append(f"| `{comp}` | {u_cnt:,} | {m_cnt:,} | {fh_cnt:,} | {pct_direct}% |")
    else:
        lines.append("_No tracked products matched in this dataset yet._")

    lines.extend(["", "## 3. Specific Chemical Forms Named", ""])
    if top_forms:
        lines.append("| Compound | Specific Form | Unique Users | Mentions |")
        lines.append("|---|---|---:|---:|")
        for comp, form, u_cnt, m_cnt in top_forms:
            lines.append(f"| `{comp}` | `{form}` | {u_cnt:,} | {m_cnt:,} |")
    else:
        lines.append("_No specific chemical forms matched in this sample._")

    lines.extend(["", "## 4. Most Common Product Stacks (Co-Mentions)", ""])
    if top_stacks:
        lines.append("| Product A | Product B | Unique Users | Messages Together |")
        lines.append("|---|---|---:|---:|")
        for comp_a, comp_b, u_cnt, m_cnt in top_stacks:
            lines.append(f"| `{comp_a}` | `{comp_b}` | {u_cnt:,} | {m_cnt:,} |")
    else:
        lines.append("_No multi-product stacks found in this sample._")

    lines.extend(["", "## 5. Usage Patterns (Single-Product Mentions Only)", ""])
    usage_compounds = [row[0] for row in top_products[:15] if row[0] in doses_by_compound or row[0] in timings_by_compound]
    if usage_compounds:
        lines.append("| Product | Top Extracted Doses | Top Timing Hints |")
        lines.append("|---|---|---|")
        for comp in usage_compounds:
            d_top = ", ".join(f"`{k}` ({v})" for k, v in doses_by_compound.get(comp, Counter()).most_common(3)) or "—"
            t_top = ", ".join(f"`{k}` ({v})" for k, v in timings_by_compound.get(comp, Counter()).most_common(3)) or "—"
            lines.append(f"| `{comp}` | {d_top} | {t_top} |")
    else:
        lines.append("_No single-product dosage or timing strings extracted in this sample._")

    lines.extend(
        [
            "",
            "## 6. Side-Effect Signals (User-Deduplicated Reporting Odds Ratio)",
            "",
            f"*Showing `(product, side_effect)` pairs reported by at least **{min_signal_users}** distinct users (excluding negated mentions like \"no insomnia\"). An **ROR > 2.0** suggests the symptom appears disproportionately often with that product.*",
            "",
        ]
    )
    if signals:
        lines.append("| Product | Side Effect | Unique Users | Single-Agent Users | ROR | 95% CI |")
        lines.append("|---|---|---:|---:|---:|---|")
        for sig in signals[:25]:
            lines.append(
                f"| `{sig.compound}` | `{sig.symptom}` | {sig.users_both} | {sig.single_agent_users} | "
                f"**{sig.ror:.2f}** | {sig.ci_low:.2f} – {sig.ci_high:.2f} |"
            )
    else:
        lines.append(f"_No side-effect pairs met the minimum threshold of {min_signal_users} distinct users in this sample._")

    lines.extend(["", "## 7. Perceived Benefits Mentioned (Context)", ""])
    if benefit_rows:
        lines.append("| Product | Perceived Benefit | Unique Users |")
        lines.append("|---|---|---:|")
        for comp, sym, u_cnt in benefit_rows:
            lines.append(f"| `{comp}` | `{sym}` | {u_cnt:,} |")
    else:
        lines.append("_No benefit phrases matched in this sample._")

    lines.append("")
    out.write_text("\n".join(lines), encoding="utf-8")
    return out
