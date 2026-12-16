"""User-deduplicated analytics: products, regimens, dosage consensus/convergence, and side-effect ROR.

Produces anonymised, plain-English Markdown reports safe to commit to GitHub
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


@dataclass(frozen=True)
class DosageConsensus:
    compound: str
    unit: str
    unique_users: int
    median: float
    mode: float
    p25: float
    p75: float
    iqr: float
    rel_iqr: float
    pct_within_25: float
    min_dose: float
    max_dose: float
    consensus_label: str


@dataclass(frozen=True)
class TimeSliceStats:
    label: str
    unique_users: int
    median: float
    rel_iqr: float
    pct_within_25: float


@dataclass(frozen=True)
class DosageConvergence:
    compound: str
    unit: str
    slices: tuple[TimeSliceStats, ...]
    early_rel_iqr: float
    late_rel_iqr: float
    early_median: float
    late_median: float
    trend_label: str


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


def _quantile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated quantile on a non-empty sorted list."""
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def classify_consensus_label(rel_iqr: float) -> str:
    """Plain-English label for how tightly users agree on a dosage."""
    if rel_iqr <= 0.35:
        return "Tight consensus"
    if rel_iqr <= 0.80:
        return "Banded / moderate"
    return "No consensus (Wild West)"


def summarize_user_doses(compound: str, unit: str, user_doses: list[float]) -> DosageConsensus:
    """Compute consensus metrics from a list of per-user representative doses."""
    vals = sorted(user_doses)
    median = _quantile(vals, 0.50)
    p25 = _quantile(vals, 0.25)
    p75 = _quantile(vals, 0.75)
    iqr = p75 - p25
    rel_iqr = (iqr / median) if median > 0 else 0.0
    within_25 = sum(1 for v in vals if abs(v - median) <= 0.25 * median)
    pct_within_25 = 100.0 * within_25 / len(vals)
    # Most common rounded dose
    rounded_counts = Counter(round(v, 2) for v in vals)
    mode_val = rounded_counts.most_common(1)[0][0]
    return DosageConsensus(
        compound=compound,
        unit=unit,
        unique_users=len(vals),
        median=median,
        mode=mode_val,
        p25=p25,
        p75=p75,
        iqr=iqr,
        rel_iqr=rel_iqr,
        pct_within_25=pct_within_25,
        min_dose=vals[0],
        max_dose=vals[-1],
        consensus_label=classify_consensus_label(rel_iqr),
    )


def compute_convergence_trend(slices: list[TimeSliceStats]) -> str:
    """Classify whether dosage spread is converging, stable, or diverging over time."""
    if len(slices) < 2:
        return "Insufficient time slices"
    early = slices[0]
    late = slices[-1]
    if early.rel_iqr <= 0.35 and late.rel_iqr <= 0.35:
        return "Stable consensus"
    if late.rel_iqr <= early.rel_iqr * 0.80 or (early.rel_iqr - late.rel_iqr) >= 0.15:
        return "Converging"
    if late.rel_iqr >= early.rel_iqr * 1.25 and (late.rel_iqr - early.rel_iqr) >= 0.10:
        return "Diverging"
    return "Fluctuating / no convergence yet"


def _bucket_label(ts: int, span_days: float) -> str:
    dt = datetime.fromtimestamp(ts, timezone.utc)
    if span_days <= 95:
        iso_year, iso_week, _ = dt.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    if span_days <= 400:
        return dt.strftime("%Y-%m")
    quarter = ((dt.month - 1) // 3) + 1
    return f"{dt.year}-Q{quarter}"


def _fmt_num(val: float) -> str:
    if val >= 100:
        return f"{val:,.0f}"
    if val >= 10:
        return f"{val:.1f}".rstrip("0").rstrip(".")
    return f"{val:.2f}".rstrip("0").rstrip(".")


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _compute_dosage_tables(
    conn,
    sub_clean: str,
    *,
    first_hand_only: bool,
    min_dose_users: int,
    min_bucket_users: int = 3,
) -> tuple[list[DosageConsensus], list[DosageConvergence]]:
    """Compute overall user-deduplicated dosage consensus & time convergence."""
    exp_sql = "AND experience_type = 'first_hand'" if first_hand_only else ""
    rows = conn.execute(
        f"""
        SELECT compound, dose_unit, author_hash, created_utc, dose_value
        FROM dose_events
        WHERE subreddit = ?
          AND author_hash != 'DELETED'
          {exp_sql}
        """,
        [sub_clean],
    ).fetchall()

    if not rows:
        return [], []

    # Group by (compound, unit) -> user -> list of doses (take per-user median)
    by_comp_unit_user: dict[tuple[str, str], dict[str, list[float]]] = {}
    by_comp_unit_events: dict[tuple[str, str], list[tuple[int, str, float]]] = {}
    for comp, unit, user, ts, val in rows:
        by_comp_unit_user.setdefault((comp, unit), {}).setdefault(user, []).append(float(val))
        by_comp_unit_events.setdefault((comp, unit), []).append((int(ts), user, float(val)))

    consensus_list: list[DosageConsensus] = []
    convergence_list: list[DosageConvergence] = []

    for (comp, unit), user_map in by_comp_unit_user.items():
        if len(user_map) < min_dose_users:
            continue
        per_user_medians = [_quantile(sorted(v), 0.50) for v in user_map.values()]
        consensus_list.append(summarize_user_doses(comp, unit, per_user_medians))

        # Chronological convergence across time buckets
        events = by_comp_unit_events[(comp, unit)]
        min_ts = min(e[0] for e in events)
        max_ts = max(e[0] for e in events)
        span_days = max(1.0, (max_ts - min_ts) / 86400.0)

        buckets: dict[str, dict[str, list[float]]] = {}
        for ts, user, val in events:
            b_label = _bucket_label(ts, span_days)
            buckets.setdefault(b_label, {}).setdefault(user, []).append(val)

        slice_stats: list[TimeSliceStats] = []
        for b_label in sorted(buckets.keys()):
            b_users = buckets[b_label]
            if len(b_users) < min_bucket_users:
                continue
            b_medians = [_quantile(sorted(v), 0.50) for v in b_users.values()]
            summary = summarize_user_doses(comp, unit, b_medians)
            slice_stats.append(
                TimeSliceStats(
                    label=b_label,
                    unique_users=summary.unique_users,
                    median=summary.median,
                    rel_iqr=summary.rel_iqr,
                    pct_within_25=summary.pct_within_25,
                )
            )

        if len(slice_stats) >= 2:
            trend = compute_convergence_trend(slice_stats)
            convergence_list.append(
                DosageConvergence(
                    compound=comp,
                    unit=unit,
                    slices=tuple(slice_stats),
                    early_rel_iqr=slice_stats[0].rel_iqr,
                    late_rel_iqr=slice_stats[-1].rel_iqr,
                    early_median=slice_stats[0].median,
                    late_median=slice_stats[-1].median,
                    trend_label=trend,
                )
            )

    consensus_list.sort(key=lambda c: (-c.unique_users, c.rel_iqr))
    convergence_list.sort(key=lambda c: (-sum(s.unique_users for s in c.slices), c.late_rel_iqr))
    return consensus_list, convergence_list


def _compute_ror_signals(
    conn,
    sub_clean: str,
    *,
    first_hand_only: bool,
    min_signal_users: int,
    max_stack_size: int = 4,
) -> tuple[int, list[RORSignal]]:
    exp_filter_sql = "AND pm.experience_type = 'first_hand'" if first_hand_only else ""
    stack_filter_sql = f"AND pm.stack_size <= {int(max_stack_size)}"
    user_product_rows = conn.execute(
        f"""
        SELECT DISTINCT pm.author_hash, pm.compound
        FROM product_mentions pm
        WHERE pm.subreddit = ?
          AND pm.author_hash != 'DELETED'
          {stack_filter_sql}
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
          {stack_filter_sql}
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
          {stack_filter_sql}
          {exp_filter_sql}
        """,
        [sub_clean],
    ).fetchall()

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
    return total_exposed, signals


def generate_report(
    subreddit: str,
    settings: Settings,
    *,
    output_path: Path | None = None,
    min_signal_users: int = 3,
    min_dose_users: int = 3,
    first_hand_only: bool = False,
) -> Path:
    """Compute aggregated stats from DuckDB and save a plain-English Markdown report."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    out = output_path or (settings.reports_dir / f"report_{sub_clean}.md")
    out.parent.mkdir(parents=True, exist_ok=True)

    conn = connect_db(settings)
    try:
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

        # Category breakdown
        category_rows = conn.execute(
            f"""
            SELECT
                pm.category,
                count(DISTINCT pm.author_hash) FILTER (WHERE pm.author_hash != 'DELETED') AS unique_users,
                count(*) AS mentions
            FROM product_mentions pm
            WHERE pm.subreddit = ? {exp_filter_sql}
            GROUP BY pm.category
            ORDER BY unique_users DESC, mentions DESC
            """,
            [sub_clean],
        ).fetchall()

        # Top products
        top_products = conn.execute(
            f"""
            SELECT
                pm.compound,
                pm.category,
                count(DISTINCT pm.author_hash) FILTER (WHERE pm.author_hash != 'DELETED') AS unique_users,
                count(*) AS total_mentions,
                count(*) FILTER (WHERE pm.experience_type = 'first_hand') AS first_hand_mentions,
                count(*) FILTER (WHERE pm.match_source = 'direct') AS direct_mentions
            FROM product_mentions pm
            WHERE pm.subreddit = ? {exp_filter_sql}
            GROUP BY pm.compound, pm.category
            ORDER BY unique_users DESC, total_mentions DESC
            LIMIT 30
            """,
            [sub_clean],
        ).fetchall()

        # Chemical forms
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

        # Common stacks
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
            LIMIT 20
            """,
            [sub_clean],
        ).fetchall()

        # Regimen patterns (routes + schedules/timings, user-deduplicated per product)
        regimen_rows = conn.execute(
            f"""
            SELECT pm.compound, pm.author_hash, pm.routes_json, pm.timings_json
            FROM product_mentions pm
            WHERE pm.subreddit = ?
              AND pm.author_hash != 'DELETED'
              AND pm.stack_size = 1
              {exp_filter_sql}
            """,
            [sub_clean],
        ).fetchall()

        routes_by_comp: dict[str, dict[str, set[str]]] = {}
        timings_by_comp: dict[str, dict[str, set[str]]] = {}
        for comp, u_hash, r_json, t_json in regimen_rows:
            for r in json.loads(r_json):
                routes_by_comp.setdefault(comp, {}).setdefault(r, set()).add(u_hash)
            for t in json.loads(t_json):
                timings_by_comp.setdefault(comp, {}).setdefault(t, set()).add(u_hash)

        # Dosage consensus & convergence
        consensus_list, convergence_list = _compute_dosage_tables(
            conn,
            sub_clean,
            first_hand_only=first_hand_only,
            min_dose_users=min_dose_users,
        )

        # Side-effect ROR signals
        total_exposed, signals = _compute_ror_signals(
            conn,
            sub_clean,
            first_hand_only=first_hand_only,
            min_signal_users=min_signal_users,
        )

        # Perceived benefits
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
            LIMIT 20
            """,
            [sub_clean],
        ).fetchall()
    finally:
        conn.close()

    # Render Markdown report
    lines: list[str] = [
        f"# Biohacking Analysis Report — `r/{sub_clean}`",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
        f"Filter: `{'first-hand experiences only' if first_hand_only else 'all experience types'}` | "
        f"External API Cost: **£0.00***",
        "",
        "> **How to read this report:** Every count below is deduplicated by **anonymised unique user** so one repetitive commenter cannot skew the numbers. Reddit posts reflect self-reported community signals—not medical advice or clinical incidence rates.",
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
        "## 2. Category Mix",
        "",
    ]

    if category_rows:
        lines.append("| Category | Unique Users | Total Mentions |")
        lines.append("|---|---:|---:|")
        for cat, u_cnt, m_cnt in category_rows:
            lines.append(f"| `{cat}` | {u_cnt:,} | {m_cnt:,} |")
    else:
        lines.append("_No categories matched._")

    lines.extend(["", "## 3. Most Mentioned Products & Protocols", ""])
    if top_products:
        lines.append("| Product | Category | Unique Users | Total Mentions | First-Hand | Direct (vs. Parent Context) |")
        lines.append("|---|---|---:|---:|---:|---:|")
        for comp, cat, u_cnt, m_cnt, fh_cnt, dir_cnt in top_products:
            pct_direct = int(round(100 * dir_cnt / m_cnt)) if m_cnt else 0
            lines.append(f"| `{comp}` | `{cat}` | {u_cnt:,} | {m_cnt:,} | {fh_cnt:,} | {pct_direct}% |")
    else:
        lines.append("_No tracked products matched in this dataset yet._")

    lines.extend(["", "## 4. Dosage Consensus (Do Users Agree on a Dose?)", ""])
    lines.extend(
        [
            "*Plain-English key: **Median** = typical dose; **IQR (25th–75th)** = middle 50% of users; "
            "**Spread (`IQR/Median`)** ≤ 0.35 = **Tight consensus**, 0.35–0.80 = **Banded/moderate** (e.g. titration tiers), "
            "> 0.80 = **No consensus (Wild West)**. Container/vial sizes (`10mg vial`) and food weights are excluded automatically.*",
            "",
        ]
    )
    if consensus_list:
        lines.append(
            "| Product | Unit | Users | Median | Most Common (Mode) | Middle 50% (IQR) | Range | Within ±25% | Spread (`IQR/Med`) | Verdict |"
        )
        lines.append("|---|---|---:|---:|---:|---|---|---:|---:|---|")
        for c in consensus_list[:25]:
            lines.append(
                f"| `{c.compound}` | `{c.unit}` | {c.unique_users} | **{_fmt_num(c.median)}** | {_fmt_num(c.mode)} | "
                f"{_fmt_num(c.p25)}–{_fmt_num(c.p75)} | {_fmt_num(c.min_dose)}–{_fmt_num(c.max_dose)} | "
                f"{c.pct_within_25:.0f}% | {c.rel_iqr:.2f} | {c.consensus_label} |"
            )
    else:
        lines.append(f"_No products had at least {min_dose_users} distinct users reporting a normalised numeric dose._")

    lines.extend(["", "## 5. Convergence Upon Dosage Consensus Over Time", ""])
    lines.extend(
        [
            "*Tracks whether the spread (`IQR/Median`) shrinks across chronological time buckets (weekly for pilots, monthly/quarterly for multi-year archives). Requires ≥ 2 populated buckets with ≥ 3 distinct users each.*",
            "",
        ]
    )
    if convergence_list:
        lines.append("| Product | Unit | Early → Late Median | Early → Late Spread | Trend | Bucket Timeline (`label: median [spread, n]`) |")
        lines.append("|---|---|---|---|---|---|")
        for conv in convergence_list[:20]:
            timeline = " → ".join(
                f"`{s.label}`: {_fmt_num(s.median)} (sp={s.rel_iqr:.2f}, n={s.unique_users})"
                for s in conv.slices
            )
            lines.append(
                f"| `{conv.compound}` | `{conv.unit}` | {_fmt_num(conv.early_median)} → {_fmt_num(conv.late_median)} | "
                f"{conv.early_rel_iqr:.2f} → {conv.late_rel_iqr:.2f} | **{conv.trend_label}** | {timeline} |"
            )
    else:
        lines.append(
            "_Not enough multi-bucket dose volume in this window yet — full multi-month/multi-year backfill will populate long-term convergence curves._"
        )

    lines.extend(["", "## 6. Regimen Patterns (Routes & Dosing Schedules)", ""])
    regimen_compounds = [
        row[0] for row in top_products[:20] if row[0] in routes_by_comp or row[0] in timings_by_comp
    ]
    if regimen_compounds:
        lines.append("| Product | Top Routes (unique users) | Top Schedules & Timing (unique users) |")
        lines.append("|---|---|---|")
        for comp in regimen_compounds:
            r_top = ", ".join(
                f"`{k}` ({len(v)})"
                for k, v in sorted(routes_by_comp.get(comp, {}).items(), key=lambda kv: -len(kv[1]))[:3]
            ) or "—"
            t_top = ", ".join(
                f"`{k}` ({len(v)})"
                for k, v in sorted(timings_by_comp.get(comp, {}).items(), key=lambda kv: -len(kv[1]))[:4]
            ) or "—"
            lines.append(f"| `{comp}` | {r_top} | {t_top} |")
    else:
        lines.append("_No single-product route or schedule hints extracted in this sample._")

    lines.extend(["", "## 7. Specific Chemical Forms Named", ""])
    if top_forms:
        lines.append("| Compound | Specific Form | Unique Users | Mentions |")
        lines.append("|---|---|---:|---:|")
        for comp, form, u_cnt, m_cnt in top_forms:
            lines.append(f"| `{comp}` | `{form}` | {u_cnt:,} | {m_cnt:,} |")
    else:
        lines.append("_No specific chemical forms matched in this sample._")

    lines.extend(["", "## 8. Most Common Product Stacks (Co-Mentions)", ""])
    if top_stacks:
        lines.append("| Product A | Product B | Unique Users | Messages Together |")
        lines.append("|---|---|---:|---:|")
        for comp_a, comp_b, u_cnt, m_cnt in top_stacks:
            lines.append(f"| `{comp_a}` | `{comp_b}` | {u_cnt:,} | {m_cnt:,} |")
    else:
        lines.append("_No multi-product stacks found in this sample._")

    lines.extend(
        [
            "",
            "## 9. Side-Effect Signals (User-Deduplicated Reporting Odds Ratio)",
            "",
            f"*Showing `(product, side_effect)` pairs reported by at least **{min_signal_users}** distinct users (excluding negated mentions like \"no nausea\"). An **ROR > 2.0** indicates the symptom shows up disproportionately often alongside that product.*",
            "",
        ]
    )
    if signals:
        lines.append("| Product | Side Effect | Unique Users | Single-Agent Users | ROR | 95% CI |")
        lines.append("|---|---|---:|---:|---:|---|")
        for sig in signals[:30]:
            lines.append(
                f"| `{sig.compound}` | `{sig.symptom}` | {sig.users_both} | {sig.single_agent_users} | "
                f"**{sig.ror:.2f}** | {sig.ci_low:.2f} – {sig.ci_high:.2f} |"
            )
    else:
        lines.append(f"_No side-effect pairs met the minimum threshold of {min_signal_users} distinct users in this sample._")

    lines.extend(["", "## 10. Perceived Benefits Mentioned (Context)", ""])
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


def generate_comparison_report(
    subreddits: list[str],
    settings: Settings,
    *,
    output_path: Path | None = None,
    min_signal_users: int = 3,
    min_dose_users: int = 3,
) -> Path:
    """Compare two or more subreddits side-by-side (focus, dosage consensus, and side-effect signals)."""
    subs = [s.strip().lower().removeprefix("r/") for s in subreddits]
    out = output_path or (settings.reports_dir / f"comparison_{'_vs_'.join(subs)}.md")
    out.parent.mkdir(parents=True, exist_ok=True)

    conn = connect_db(settings)
    try:
        overviews: dict[str, tuple] = {}
        top_prods: dict[str, list[tuple]] = {}
        cat_mix: dict[str, dict[str, int]] = {}
        dose_maps: dict[str, dict[str, DosageConsensus]] = {}
        top_signals: dict[str, list[RORSignal]] = {}

        for sub in subs:
            overviews[sub] = conn.execute(
                """
                SELECT
                    count(*) FILTER (WHERE message_type = 'post'),
                    count(*) FILTER (WHERE message_type = 'comment'),
                    count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED'),
                    min(created_utc),
                    max(created_utc)
                FROM messages_with_context
                WHERE subreddit = ?
                """,
                [sub],
            ).fetchone()

            top_prods[sub] = conn.execute(
                """
                SELECT compound, category,
                       count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED') AS u_cnt
                FROM product_mentions
                WHERE subreddit = ?
                GROUP BY compound, category
                ORDER BY u_cnt DESC
                LIMIT 15
                """,
                [sub],
            ).fetchall()

            cats = conn.execute(
                """
                SELECT category,
                       count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED') AS u_cnt
                FROM product_mentions
                WHERE subreddit = ?
                GROUP BY category
                """,
                [sub],
            ).fetchall()
            cat_mix[sub] = {c: u for c, u in cats}

            c_list, _ = _compute_dosage_tables(
                conn, sub, first_hand_only=False, min_dose_users=min_dose_users
            )
            dose_maps[sub] = {c.compound: c for c in c_list}

            _, sigs = _compute_ror_signals(
                conn, sub, first_hand_only=False, min_signal_users=min_signal_users
            )
            top_signals[sub] = sigs[:10]
    finally:
        conn.close()

    lines: list[str] = [
        f"# Cross-Subreddit Comparison: {' vs. '.join(f'`r/{s}`' for s in subs)}",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | External API Cost: **£0.00***",
        "",
        "## 1. Corpus Overview",
        "",
        "| Subreddit | Date Range | Posts | Comments | Distinct Users |",
        "|---|---|---:|---:|---:|",
    ]
    for sub in subs:
        p, c, u, mn, mx = overviews[sub]
        lines.append(f"| `r/{sub}` | {_fmt_ts(mn)} → {_fmt_ts(mx)} | {p:,} | {c:,} | {u:,} |")

    lines.extend(["", "## 2. Community Focus by Category (Unique Users)", ""])
    all_cats = sorted(
        {cat for d in cat_mix.values() for cat in d},
        key=lambda cat: -sum(d.get(cat, 0) for d in cat_mix.values()),
    )
    header = "| Category | " + " | ".join(f"`r/{s}`" for s in subs) + " |"
    sep = "|---|" + "|".join("---:" for _ in subs) + "|"
    lines.extend([header, sep])
    for cat in all_cats:
        vals = " | ".join(f"{cat_mix[s].get(cat, 0):,}" for s in subs)
        lines.append(f"| `{cat}` | {vals} |")

    lines.extend(["", "## 3. Top 10 Products per Subreddit", ""])
    lines.append("| Rank | " + " | ".join(f"`r/{s}` (unique users)" for s in subs) + " |")
    lines.append("|---:|" + "|".join("---" for _ in subs) + "|")
    for idx in range(10):
        cells = []
        for s in subs:
            if idx < len(top_prods[s]):
                comp, cat, u_cnt = top_prods[s][idx]
                cells.append(f"`{comp}` ({u_cnt})")
            else:
                cells.append("—")
        lines.append(f"| {idx + 1} | " + " | ".join(cells) + " |")

    lines.extend(["", "## 4. Dosage Consensus Comparison (Shared Products)", ""])
    shared_dose_compounds = sorted(
        {c for dm in dose_maps.values() for c in dm},
        key=lambda c: -sum(dose_maps[s][c].unique_users for s in subs if c in dose_maps[s]),
    )
    shared_only = [c for c in shared_dose_compounds if sum(1 for s in subs if c in dose_maps[s]) >= 2]
    if shared_only:
        lines.append(
            "| Product | " + " | ".join(f"`r/{s}` Median (IQR, n, Verdict)" for s in subs) + " |"
        )
        lines.append("|---|" + "|".join("---" for _ in subs) + "|")
        for comp in shared_only[:20]:
            cells = []
            for s in subs:
                dc = dose_maps[s].get(comp)
                if dc:
                    cells.append(
                        f"**{_fmt_num(dc.median)} {dc.unit}** ({_fmt_num(dc.p25)}–{_fmt_num(dc.p75)}, n={dc.unique_users}, {dc.consensus_label})"
                    )
                else:
                    cells.append("—")
            lines.append(f"| `{comp}` | " + " | ".join(cells) + " |")
    else:
        lines.append("_No shared compounds met the minimum dosage user threshold across both subreddits._")

    lines.extend(["", "## 5. Strongest Side-Effect Signals per Subreddit (Top ROR)", ""])
    for s in subs:
        lines.append(f"### `r/{s}`")
        if top_signals[s]:
            lines.append("| Product | Side Effect | Unique Users | Single-Agent | ROR | 95% CI |")
            lines.append("|---|---|---:|---:|---:|---|")
            for sig in top_signals[s]:
                lines.append(
                    f"| `{sig.compound}` | `{sig.symptom}` | {sig.users_both} | {sig.single_agent_users} | "
                    f"**{sig.ror:.2f}** | {sig.ci_low:.2f} – {sig.ci_high:.2f} |"
                )
        else:
            lines.append("_No signals above minimum threshold._")
        lines.append("")

    out.write_text("\n".join(lines), encoding="utf-8")
    return out
