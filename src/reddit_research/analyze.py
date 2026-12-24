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


DEFAULT_MIN_USERS = 5
SMALL_N_THRESHOLD = 10
SMALL_CELL_THRESHOLD = 5
WIDE_CI_RATIO = 10.0
NEGLIGIBLE_PROBABILITY = 1e-20
MIN_BUCKET_USERS = 3

# Shown in every report, so readers who find one on its own know how far to trust it.
ACCURACY_NOTE = (
    "Messages were read by software, which makes mistakes. In 74 r/biohacking messages scored by one person "
    "(December 2026, read by a local Qwen model), 24 of 28 first-hand side effects and 41 of 46 doses were right. "
    "Other models and subreddits, including r/Biohackers, have not been scored. "
    "\"It didn't help\" is sometimes recorded as a side effect, so be wary of pairs where people take the product "
    "for that very problem, such as magnesium and insomnia. "
    "A link between a product and a side effect does not show that one caused the other."
)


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
    raw_ror: float = 1.0
    p_value: float = 1.0
    fdr_q: float = 1.0
    small_cell: bool = False
    wide_ci: bool = False
    significant_ci: bool = False
    significant_fdr: bool = False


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


def compute_ror(
    a: int, b: int, c: int, d: int, *, correction: float = 0.5
) -> tuple[float, float, float]:
    """Compute Reporting Odds Ratio (ROR) and its 95% confidence interval.

    Standardised convention (Issue #27): ALWAYS applies the Haldane-Anscombe
    continuity correction (`+0.5` by default) to all four cells of the 2x2 table
    so estimates are consistent across zero-cell and non-zero-cell tables.
    """
    a_f = a + correction
    b_f = b + correction
    c_f = c + correction
    d_f = d + correction

    ror = (a_f * d_f) / (b_f * c_f)
    se = math.sqrt((1.0 / a_f) + (1.0 / b_f) + (1.0 / c_f) + (1.0 / d_f))
    log_ror = math.log(ror)
    ci_low = math.exp(log_ror - 1.96 * se)
    ci_high = math.exp(log_ror + 1.96 * se)
    return ror, ci_low, ci_high


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Compute exact two-sided Fisher's exact p-value for a 2x2 table (stdlib only).

    Uses log-factorials (`math.lgamma`) to stay numerically stable for large counts
    without requiring SciPy.
    """
    r1 = a + b
    r2 = c + d
    c1 = a + c
    n = r1 + r2
    if n == 0:
        return 1.0
    c2 = n - c1
    log_num_const = (
        math.lgamma(r1 + 1)
        + math.lgamma(r2 + 1)
        + math.lgamma(c1 + 1)
        + math.lgamma(c2 + 1)
        - math.lgamma(n + 1)
    )

    def _log_pmf(k: int) -> float:
        return log_num_const - (
            math.lgamma(k + 1)
            + math.lgamma(r1 - k + 1)
            + math.lgamma(c1 - k + 1)
            + math.lgamma(r2 - c1 + k + 1)
        )

    k_min = max(0, r1 - c2)
    k_max = min(r1, c1)
    log_p_obs = _log_pmf(a)
    cutoff = log_p_obs + 1e-12
    p_sum = 0.0
    for k in range(k_min, k_max + 1):
        lp = _log_pmf(k)
        if lp <= cutoff:
            p_sum += math.exp(lp)
    return min(1.0, p_sum)


Table = tuple[int, int, int, int]


def activity_band(messages: int) -> int:
    """Group users by posting volume in doubling bands: 1, 2-3, 4-7, 8-15, ... messages."""
    return max(1, messages).bit_length()


def _informative(tables: list[Table]) -> list[Table]:
    """Keep the tables that can say something: both users and non-users, with and without the symptom."""
    return [(a, b, c, d) for a, b, c, d in tables if a + b and c + d and a + c and b + d]


def compute_stratified_ror(tables: list[Table], *, correction: float = 0.5) -> tuple[float, float, float]:
    """Pool 2x2 tables into one Mantel-Haenszel ROR with a Robins-Breslow-Greenland 95% CI.

    Each table compares only users within one posting-activity band. The continuity correction is
    shared across the informative tables, so a single table gives exactly `compute_ror`.
    """
    # With no informative table, the corrected non-empty ones still give a finite, very wide interval
    used = _informative(tables) or [t for t in tables if sum(t)]
    if not used:
        return compute_ror(0, 0, 0, 0, correction=correction)
    k = correction / len(used)
    r_sum = s_sum = pr = ps_qr = qs = 0.0
    for table in used:
        a, b, c, d = (cell + k for cell in table)
        n = a + b + c + d
        r, s = a * d / n, b * c / n
        p, q = (a + d) / n, (b + c) / n
        r_sum += r
        s_sum += s
        pr += p * r
        ps_qr += p * s + q * r
        qs += q * s
    ror = r_sum / s_sum
    se = math.sqrt(pr / (2 * r_sum**2) + ps_qr / (2 * r_sum * s_sum) + qs / (2 * s_sum**2))
    return ror, ror * math.exp(-1.96 * se), ror * math.exp(1.96 * se)


def _hypergeometric_pmf(a: int, b: int, c: int, d: int) -> tuple[int, list[float]]:
    """Distribution of `a` given the table's margins, as (first value, probabilities), without negligible tails."""
    r1, r2, c1 = a + b, c + d, a + c
    n = r1 + r2
    k_min, k_max = max(0, c1 - r2), min(r1, c1)
    mode = min(k_max, max(k_min, (r1 + 1) * (c1 + 1) // (n + 2)))
    upper, lower = [1.0], []
    k = mode
    while k < k_max and upper[-1] > NEGLIGIBLE_PROBABILITY:
        upper.append(upper[-1] * (r1 - k) * (c1 - k) / ((k + 1) * (r2 - c1 + k + 1)))
        k += 1
    k, weight = mode, 1.0
    while k > k_min and weight > NEGLIGIBLE_PROBABILITY:
        weight *= k * (r2 - c1 + k) / ((r1 - k + 1) * (c1 - k + 1))
        lower.append(weight)
        k -= 1
    weights = lower[::-1] + upper
    total = sum(weights)
    return k, [w / total for w in weights]


def stratified_exact_two_sided(tables: list[Table]) -> float:
    """Two-sided exact p-value for no association within any table (Fisher's test when there is one table).

    Results are floored at 1e-16, below which floating-point sums carry no information.
    """
    used = _informative(tables)
    if not used:
        return 1.0
    start, pmf = 0, [1.0]
    for table in used:
        first, probs = _hypergeometric_pmf(*table)
        start += first
        combined = [0.0] * (len(pmf) + len(probs) - 1)
        for i, x in enumerate(pmf):
            for j, y in enumerate(probs, i):
                combined[j] += x * y
        keep = [i for i, x in enumerate(combined) if x > NEGLIGIBLE_PROBABILITY]
        start += keep[0]
        pmf = combined[keep[0] : keep[-1] + 1]
    observed = sum(t[0] for t in used) - start
    cutoff = pmf[observed] * (1 + 1e-9) if 0 <= observed < len(pmf) else 0.0
    return min(1.0, max(1e-16, sum(x for x in pmf if x <= cutoff)))


def benjamini_hochberg(p_values: list[float]) -> list[float]:
    """Compute Benjamini-Hochberg FDR-adjusted q-values for a list of p-values."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1])
    q_sorted = [0.0] * m
    running_min = 1.0
    for rev_idx in range(m - 1, -1, -1):
        rank = rev_idx + 1
        _, p = indexed[rev_idx]
        raw_q = (p * m) / rank
        running_min = min(running_min, raw_q)
        q_sorted[rev_idx] = min(1.0, max(0.0, running_min))
    q_out = [0.0] * m
    for sorted_idx, (orig_idx, _) in enumerate(indexed):
        q_out[orig_idx] = q_sorted[sorted_idx]
    return q_out


def _is_wide_ci(ci_low: float, ci_high: float) -> bool:
    if ci_low <= 0 or not math.isfinite(ci_high):
        return True
    return (ci_high / ci_low) > WIDE_CI_RATIO


def _format_ror_flags(sig: RORSignal) -> str:
    flags: list[str] = []
    if not sig.significant_ci:
        flags.append("not sig. (CI≤1)")
    elif sig.significant_fdr:
        flags.append("FDR sig. (q<0.05)")
    else:
        flags.append("CI>1 (FDR n.s.)")
    if sig.users_both < SMALL_N_THRESHOLD:
        flags.append(f"small n (<{SMALL_N_THRESHOLD})")
    elif sig.small_cell:
        flags.append(f"small cell (<{SMALL_CELL_THRESHOLD})")
    if sig.wide_ci:
        flags.append("wide CI")
    return ", ".join(flags)


def _format_dose_flags(c: DosageConsensus) -> str:
    if c.unique_users < SMALL_N_THRESHOLD:
        return f"small n (<{SMALL_N_THRESHOLD})"
    return "—"


def _get_extraction_provenance(conn, sub_clean: str) -> dict[str, int]:
    """Count Stage-A rule vs Stage-B LLM rows in derived tables (Issue #21)."""
    dose_rule, dose_llm = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE attribution NOT LIKE 'llm:%') AS rule_cnt,
            count(*) FILTER (WHERE attribution LIKE 'llm:%') AS llm_cnt
        FROM dose_events
        WHERE subreddit = ?
        """,
        [sub_clean],
    ).fetchone()
    sym_rule, sym_llm = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE matched_alias NOT LIKE 'llm:%') AS rule_cnt,
            count(*) FILTER (WHERE matched_alias LIKE 'llm:%') AS llm_cnt
        FROM symptom_mentions
        WHERE subreddit = ?
        """,
        [sub_clean],
    ).fetchone()
    return {
        "dose_rule": int(dose_rule or 0),
        "dose_llm": int(dose_llm or 0),
        "symptom_rule": int(sym_rule or 0),
        "symptom_llm": int(sym_llm or 0),
    }


# Model names starting with these were read by a paid cloud API rather than on the owner's PC.
PAID_API_MODEL_PREFIXES = ("deepseek",)


def _external_api_cost(conn, subs: list[str]) -> str:
    """Say whether any saved LLM answers behind these subreddits came from a paid API."""
    models = [
        row[0]
        for row in conn.execute(
            f"SELECT DISTINCT model_name FROM llm_extractions WHERE subreddit IN ({','.join('?' for _ in subs)}) ORDER BY 1",
            subs,
        ).fetchall()
    ]
    paid = [m for m in models if m.lower().startswith(PAID_API_MODEL_PREFIXES)]
    return f"Paid ({', '.join(paid)}; see the spend ledger in docs/03)" if paid else "£0.00"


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


def _fmt_people(count: int, minimum: int) -> str:
    """Show a count, or only that it is small when it covers fewer people than `minimum`."""
    return f"<{minimum}" if 0 < count < minimum else f"{count:,}"


def _top_groups(groups: dict[str, set[str]], minimum: int, limit: int) -> list[tuple[str, int]]:
    """Largest groups of users first, leaving out any with fewer than `minimum` people."""
    sized = [(name, len(users)) for name, users in groups.items() if len(users) >= minimum]
    return sorted(sized, key=lambda item: -item[1])[:limit]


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
    min_bucket_users: int | None = None,
) -> tuple[list[DosageConsensus], list[DosageConvergence]]:
    """Compute overall user-deduplicated dosage consensus & time convergence.

    Time buckets need `min_dose_users` people too (never fewer than `MIN_BUCKET_USERS`).
    """
    if min_bucket_users is None:
        min_bucket_users = max(MIN_BUCKET_USERS, min_dose_users)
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


def _count_product_users(conn, sub_clean: str, *, first_hand_only: bool = False, max_stack_size: int = 4) -> int:
    """Distinct non-deleted users mentioning at least one tracked product."""
    exp_sql = "AND experience_type = 'first_hand'" if first_hand_only else ""
    return int(
        conn.execute(
            f"""
            SELECT count(DISTINCT author_hash) FROM product_mentions
            WHERE subreddit = ? AND author_hash != 'DELETED' AND stack_size <= ? {exp_sql}
            """,
            [sub_clean, max_stack_size],
        ).fetchone()[0]
    )


def _side_effect_filter_label(first_hand: bool) -> str:
    return "first-hand reports only" if first_hand else "all experience types"


def _compute_ror_signals(
    conn,
    sub_clean: str,
    *,
    first_hand_only: bool,
    min_signal_users: int,
    max_stack_size: int = 4,
) -> tuple[int, list[RORSignal]]:
    """Compute consistent user-level 2x2 ROR signals across the entire usable corpus.

    Population (Issues #20, #26, #27):
    - Universe ``N`` = all distinct non-DELETED authors in ``messages_with_context``.
    - Exposed ``U_x`` = distinct authors mentioning compound ``x`` (with ``stack_size <= max_stack_size``).
    - Symptom ``U_y`` = distinct authors mentioning non-negated side effect ``y`` in ANY message.
    - ``U_xy`` = authors in ``U_y`` whose ``y`` is linked to ``x`` by Stage B, or not linked to any product (Stage A).
    - Cells: ``a = |U_x & U_xy|``, ``b = |U_x| - a``, ``c = |U_y - U_x|``, ``d = N - a - b - c``.
      A user of ``x`` who blames ``y`` only on another product therefore counts once, in ``b``.
    - Frequent posters mention more products AND more symptoms, which alone makes every pair look
      linked. The 2x2 table is therefore split by posting activity (`activity_band`) and pooled:
      Mantel-Haenszel ROR + 95% CI, stratified exact p-value, and Benjamini-Hochberg FDR q-value
      across ALL tested pairs. ``raw_ror`` is the unsplit ROR; the cells are totals over all bands.
    """
    exp_pm_sql = "AND pm.experience_type = 'first_hand'" if first_hand_only else ""
    exp_sm_sql = "AND sm.experience_type = 'first_hand'" if first_hand_only else ""
    stack_filter_sql = f"AND pm.stack_size <= {int(max_stack_size)}"

    band_by_user: dict[str, int] = {
        u: activity_band(int(cnt))
        for u, cnt in conn.execute(
            """
            SELECT author_hash, count(*)
            FROM messages_with_context
            WHERE subreddit = ? AND author_hash != 'DELETED'
            GROUP BY author_hash
            """,
            [sub_clean],
        ).fetchall()
    }

    user_product_rows = conn.execute(
        f"""
        SELECT DISTINCT pm.author_hash, pm.compound
        FROM product_mentions pm
        WHERE pm.subreddit = ?
          AND pm.author_hash != 'DELETED'
          {stack_filter_sql}
          {exp_pm_sql}
        """,
        [sub_clean],
    ).fetchall()

    user_symptom_rows = conn.execute(
        f"""
        SELECT DISTINCT sm.author_hash, sm.symptom, sm.compound
        FROM symptom_mentions sm
        WHERE sm.subreddit = ?
          AND sm.author_hash != 'DELETED'
          AND sm.polarity = 'side_effect'
          AND sm.negated = FALSE
          {exp_sm_sql}
        """,
        [sub_clean],
    ).fetchall()

    single_agent_rows = conn.execute(
        f"""
        SELECT
            pm.compound,
            sm.symptom,
            count(DISTINCT pm.author_hash) AS single_agent_users
        FROM product_mentions pm
        JOIN symptom_mentions sm
            ON pm.message_id = sm.message_id AND pm.subreddit = sm.subreddit
        WHERE pm.subreddit = ?
          AND pm.author_hash != 'DELETED'
          AND pm.stack_size = 1
          AND (sm.compound IS NULL OR sm.compound = pm.compound)
          AND sm.polarity = 'side_effect'
          AND sm.negated = FALSE
          {exp_pm_sql}
          {exp_sm_sql}
        GROUP BY pm.compound, sm.symptom
        """,
        [sub_clean],
    ).fetchall()
    single_agent_map: dict[tuple[str, str], int] = {
        (comp, sym): int(cnt) for comp, sym, cnt in single_agent_rows
    }

    users_by_compound: dict[str, set[str]] = {}
    all_exposed_users: set[str] = set()
    for u, comp in user_product_rows:
        users_by_compound.setdefault(comp, set()).add(u)
        all_exposed_users.add(u)

    users_by_symptom: dict[str, set[str]] = {}
    # Keyed by (symptom, compound); compound is None when the symptom is not linked to a product
    users_by_symptom_link: dict[tuple[str, str | None], set[str]] = {}
    for u, sym, linked_comp in user_symptom_rows:
        users_by_symptom.setdefault(sym, set()).add(u)
        users_by_symptom_link.setdefault((sym, linked_comp), set()).add(u)

    for u in all_exposed_users.union(*users_by_symptom.values()):
        band_by_user.setdefault(u, activity_band(1))
    band_sizes = Counter(band_by_user.values())

    def per_band(users: set[str]) -> Counter[int]:
        return Counter(band_by_user[u] for u in users)

    symptom_bands = {sym: per_band(users) for sym, users in users_by_symptom.items()}
    raw_entries: list[tuple[str, str, Table, float, float, float, float, float, int]] = []
    p_values: list[float] = []

    for comp, comp_users in users_by_compound.items():
        comp_bands = per_band(comp_users)
        for sym, sym_users in users_by_symptom.items():
            attributable_users = users_by_symptom_link.get((sym, None), set()) | users_by_symptom_link.get(
                (sym, comp), set()
            )
            both = comp_users & attributable_users
            if len(both) < min_signal_users:
                continue
            both_bands = per_band(both)
            overlap_bands = per_band(comp_users & sym_users)
            tables: list[Table] = []
            for band, size in band_sizes.items():
                a = both_bands[band]
                b = comp_bands[band] - a
                c = symptom_bands[sym][band] - overlap_bands[band]
                tables.append((a, b, c, size - a - b - c))
            a, b, c, d = (sum(cells) for cells in zip(*tables))
            ror, ci_low, ci_high = compute_stratified_ror(tables)
            p_val = stratified_exact_two_sided(tables)
            raw_ror = compute_ror(a, b, c, d)[0]
            single_agent = single_agent_map.get((comp, sym), 0)
            raw_entries.append((comp, sym, (a, b, c, d), ror, ci_low, ci_high, raw_ror, p_val, single_agent))
            p_values.append(p_val)

    q_values = benjamini_hochberg(p_values)
    signals: list[RORSignal] = []
    for entry, q_val in zip(raw_entries, q_values):
        comp, sym, (a, b, c, d), ror, ci_low, ci_high, raw_ror, p_val, single_agent = entry
        sig_ci = ci_low > 1.0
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
                raw_ror=raw_ror,
                p_value=p_val,
                fdr_q=q_val,
                small_cell=min(a, b, c, d) < SMALL_CELL_THRESHOLD,
                wide_ci=_is_wide_ci(ci_low, ci_high),
                significant_ci=sig_ci,
                significant_fdr=(sig_ci and q_val < 0.05),
            )
        )
    signals.sort(key=lambda s: (not s.significant_fdr, not s.significant_ci, -s.ror, -s.users_both))
    return len(all_exposed_users), signals


def generate_report(
    subreddit: str,
    settings: Settings,
    *,
    output_path: Path | None = None,
    min_signal_users: int = DEFAULT_MIN_USERS,
    min_dose_users: int = DEFAULT_MIN_USERS,
    first_hand_only: bool = False,
    all_experiences: bool = False,
) -> Path:
    """Compute aggregated stats from DuckDB and save a plain-English Markdown report.

    Side effects count first-hand reports only unless `all_experiences` is set: in hand-scored
    r/biohacking messages, links from general talk were mostly wrong. `first_hand_only`
    restricts every other section too. Groups of fewer than `min_signal_users` people are left out
    or shown as "<5", so that no figure describes only one or two people.
    """
    first_hand_signals = first_hand_only or not all_experiences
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
        total_exposed = _count_product_users(conn, sub_clean, first_hand_only=first_hand_only)
        _, signals = _compute_ror_signals(
            conn,
            sub_clean,
            first_hand_only=first_hand_signals,
            min_signal_users=min_signal_users,
        )

        # Extraction provenance (Stage-A rules vs Stage-B local LLM)
        provenance = _get_extraction_provenance(conn, sub_clean)
        external_cost = _external_api_cost(conn, [sub_clean])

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
              AND (sm.compound IS NULL OR sm.compound = pm.compound)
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

    category_rows = [r for r in category_rows if r[1] >= min_signal_users]
    top_products = [r for r in top_products if r[2] >= min_signal_users]
    top_forms = [r for r in top_forms if r[2] >= min_signal_users]
    top_stacks = [r for r in top_stacks if r[2] >= min_signal_users]
    benefit_rows = [r for r in benefit_rows if r[2] >= min_signal_users]

    # Render Markdown report
    lines: list[str] = [
        f"# Biohacking Analysis Report — `r/{sub_clean}`",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | "
        f"Filter: `{'first-hand experiences only' if first_hand_only else 'all experience types'}` | "
        f"Side effects: `{_side_effect_filter_label(first_hand_signals)}` | "
        f"External API Cost: **{external_cost}***",
        "",
        "> **How to read this report:** Every count below is deduplicated by **anonymised unique user** so one repetitive commenter cannot skew the numbers. Reddit posts reflect self-reported community signals—not medical advice or clinical incidence rates.",
        ">",
        f"> **Accuracy:** {ACCURACY_NOTE}",
        ">",
        f"> **Small groups:** figures covering fewer than {min_signal_users} people are left out or shown as `<{min_signal_users}`.",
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
            lines.append(f"| `{comp}` | `{cat}` | {u_cnt:,} | {m_cnt:,} | {_fmt_people(fh_cnt, min_signal_users)} | {pct_direct}% |")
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
            "| Product | Unit | Users | Median | Most Common (Mode) | Middle 50% (IQR) | Range | Within ±25% | Spread (`IQR/Med`) | Verdict | Caveats |"
        )
        lines.append("|---|---|---:|---:|---:|---|---|---:|---:|---|---|")
        for c in consensus_list[:25]:
            lines.append(
                f"| `{c.compound}` | `{c.unit}` | {c.unique_users} | **{_fmt_num(c.median)}** | {_fmt_num(c.mode)} | "
                f"{_fmt_num(c.p25)}–{_fmt_num(c.p75)} | {_fmt_num(c.min_dose)}–{_fmt_num(c.max_dose)} | "
                f"{c.pct_within_25:.0f}% | {c.rel_iqr:.2f} | {c.consensus_label} | {_format_dose_flags(c)} |"
            )
    else:
        lines.append(f"_No products had at least {min_dose_users} distinct users reporting a normalised numeric dose._")

    lines.extend(["", "## 5. Convergence Upon Dosage Consensus Over Time", ""])
    lines.extend(
        [
            f"*Tracks whether the spread (`IQR/Median`) shrinks across chronological time buckets (weekly for pilots, monthly/quarterly for multi-year archives). Requires ≥ 2 populated buckets with ≥ {max(MIN_BUCKET_USERS, min_dose_users)} distinct users each.*",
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
                f"`{k}` ({n})" for k, n in _top_groups(routes_by_comp.get(comp, {}), min_signal_users, 3)
            ) or "—"
            t_top = ", ".join(
                f"`{k}` ({n})" for k, n in _top_groups(timings_by_comp.get(comp, {}), min_signal_users, 4)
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
            f"*Counting **{_side_effect_filter_label(first_hand_signals)}**. Showing `(product, side_effect)` pairs reported by at least **{min_signal_users}** distinct users (excluding negated mentions like \"no nausea\"). "
            "Uses a consistent **user-level 2×2 table** over all distinct non-deleted corpus users (`N`), split into bands of users with similar message counts so that frequent posters, who mention more of everything, do not create false links. "
            "`ROR` is the pooled **Mantel–Haenszel** estimate across bands (`Raw ROR` is the same figure without the split), with **two-sided stratified exact p-values** and **Benjamini–Hochberg FDR (`q`)** across all tested pairs. "
            "Rows with `ci_low ≤ 1.0` are **not statistically significant** even when ROR > 2.0. "
            "Side effects read by the LLM count only towards the product they were attributed to; rule-extracted ones count towards every product the user mentioned. "
            "`Single-Agent Users` counts same-message `stack_size = 1` co-occurrences as a stack-confounding check.*",
            "",
        ]
    )
    if signals:
        lines.append("| Product | Side Effect | Unique Users | Single-Agent Users | ROR | 95% CI | Raw ROR | Exact p | FDR q | Flags |")
        lines.append("|---|---|---:|---:|---:|---|---:|---:|---:|---|")
        for sig in signals[:30]:
            lines.append(
                f"| `{sig.compound}` | `{sig.symptom}` | {sig.users_both} | {_fmt_people(sig.single_agent_users, min_signal_users)} | "
                f"**{sig.ror:.2f}** | {sig.ci_low:.2f} – {sig.ci_high:.2f} | {sig.raw_ror:.2f} | {sig.p_value:.4g} | {sig.fdr_q:.4g} | {_format_ror_flags(sig)} |"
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

    dose_total = provenance["dose_rule"] + provenance["dose_llm"]
    sym_total = provenance["symptom_rule"] + provenance["symptom_llm"]
    lines.extend(
        [
            "",
            "## 11. Extraction Provenance",
            "",
            "| Table | Stage-A Rule Rows | Stage-B LLM Rows | Total |",
            "|---|---:|---:|---:|",
            f"| `dose_events` | {provenance['dose_rule']:,} | {provenance['dose_llm']:,} | {dose_total:,} |",
            f"| `symptom_mentions` | {provenance['symptom_rule']:,} | {provenance['symptom_llm']:,} | {sym_total:,} |",
        ]
    )
    if provenance["dose_llm"] > 0 or provenance["symptom_llm"] > 0:
        lines.append(
            "\n*Note: This report aggregates a **mixed** table of Stage-A rule and Stage-B LLM rows. "
            "Stage-B LLM extraction is pre-filtered by Stage-A rule recall (`product_mentions` + dose/symptom hits by default).*"
        )
    else:
        lines.append("\n*All derived rows in this report come from Stage-A rule/lexicon extraction.*")

    lines.append("")
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def generate_comparison_report(
    subreddits: list[str],
    settings: Settings,
    *,
    output_path: Path | None = None,
    min_signal_users: int = DEFAULT_MIN_USERS,
    min_dose_users: int = DEFAULT_MIN_USERS,
    all_experiences: bool = False,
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
        provenance_by_sub: dict[str, dict[str, int]] = {}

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
                conn, sub, first_hand_only=not all_experiences, min_signal_users=min_signal_users
            )
            top_signals[sub] = sigs[:10]
            provenance_by_sub[sub] = _get_extraction_provenance(conn, sub)

        external_cost = _external_api_cost(conn, subs)

        # Cross-subreddit user overlap & cross-post deduplication stats (Issue #21)
        placeholders = ",".join("?" for _ in subs)
        dedup_posts, dedup_comments, dedup_users, dedup_min, dedup_max = conn.execute(
            f"""
            SELECT
                count(DISTINCT CASE WHEN message_type = 'post' THEN author_hash || '|' || lower(trim(text)) END),
                count(DISTINCT CASE WHEN message_type = 'comment' THEN author_hash || '|' || lower(trim(text)) END),
                count(DISTINCT author_hash) FILTER (WHERE author_hash != 'DELETED'),
                min(created_utc),
                max(created_utc)
            FROM messages_with_context
            WHERE subreddit IN ({placeholders})
            """,
            subs,
        ).fetchone()
        shared_users = int(
            conn.execute(
                f"""
                SELECT count(*) FROM (
                    SELECT author_hash
                    FROM messages_with_context
                    WHERE subreddit IN ({placeholders}) AND author_hash != 'DELETED'
                    GROUP BY author_hash
                    HAVING count(DISTINCT subreddit) >= 2
                )
                """,
                subs,
            ).fetchone()[0]
        )
        cross_posted_posts = int(
            conn.execute(
                f"""
                SELECT count(*) FROM (
                    SELECT author_hash, lower(trim(title)) AS norm_title
                    FROM posts
                    WHERE subreddit IN ({placeholders})
                      AND author_hash != 'DELETED'
                      AND trim(title) != ''
                    GROUP BY author_hash, norm_title
                    HAVING count(DISTINCT subreddit) >= 2
                )
                """,
                subs,
            ).fetchone()[0]
        )
    finally:
        conn.close()

    lines: list[str] = [
        f"# Cross-Subreddit Comparison: {' vs. '.join(f'`r/{s}`' for s in subs)}",
        "",
        f"*Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | External API Cost: **{external_cost}***",
        "",
        f"> **Accuracy:** {ACCURACY_NOTE}",
        ">",
        f"> **Small groups:** figures covering fewer than {min_signal_users} people are left out or shown as `<{min_signal_users}`.",
        "",
        "## 1. Corpus Overview",
        "",
        "| Subreddit | Date Range | Posts | Comments | Distinct Users |",
        "|---|---|---:|---:|---:|",
    ]
    for sub in subs:
        p, c, u, mn, mx = overviews[sub]
        lines.append(f"| `r/{sub}` | {_fmt_ts(mn)} → {_fmt_ts(mx)} | {p:,} | {c:,} | {u:,} |")
    if len(subs) >= 2:
        lines.append(
            f"| **Combined (deduplicated)** | {_fmt_ts(dedup_min)} → {_fmt_ts(dedup_max)} | "
            f"{int(dedup_posts):,} | {int(dedup_comments):,} | {int(dedup_users):,} |"
        )
        lines.extend(
            [
                "",
                f"*Cross-subreddit overlap note: **{shared_users:,}** distinct user(s) appear in ≥2 subreddits and "
                f"**{cross_posted_posts:,}** post(s) share the same author and normalised title across ≥2 subreddits. "
                "Per-subreddit columns count each community independently; the Combined row deduplicates cross-posted content and overlapping users.*",
            ]
        )

    lines.extend(["", "## 2. Community Focus by Category (Unique Users)", ""])
    all_cats = sorted(
        {cat for d in cat_mix.values() for cat in d},
        key=lambda cat: -sum(d.get(cat, 0) for d in cat_mix.values()),
    )
    header = "| Category | " + " | ".join(f"`r/{s}`" for s in subs) + " |"
    sep = "|---|" + "|".join("---:" for _ in subs) + "|"
    lines.extend([header, sep])
    for cat in all_cats:
        vals = " | ".join(_fmt_people(cat_mix[s].get(cat, 0), min_signal_users) for s in subs)
        lines.append(f"| `{cat}` | {vals} |")

    lines.extend(["", "## 3. Top 10 Products per Subreddit", ""])
    lines.append("| Rank | " + " | ".join(f"`r/{s}` (unique users)" for s in subs) + " |")
    lines.append("|---:|" + "|".join("---" for _ in subs) + "|")
    for idx in range(10):
        cells = []
        for s in subs:
            if idx < len(top_prods[s]):
                comp, cat, u_cnt = top_prods[s][idx]
                cells.append(f"`{comp}` ({_fmt_people(u_cnt, min_signal_users)})")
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
                    small_note = f", small n" if dc.unique_users < SMALL_N_THRESHOLD else ""
                    cells.append(
                        f"**{_fmt_num(dc.median)} {dc.unit}** ({_fmt_num(dc.p25)}–{_fmt_num(dc.p75)}, n={dc.unique_users}{small_note}, {dc.consensus_label})"
                    )
                else:
                    cells.append("—")
            lines.append(f"| `{comp}` | " + " | ".join(cells) + " |")
    else:
        lines.append("_No shared compounds met the minimum dosage user threshold across both subreddits._")

    lines.extend(["", "## 5. Strongest Side-Effect Signals per Subreddit (Top ROR)", ""])
    lines.extend([f"*Counting **{_side_effect_filter_label(not all_experiences)}**. `ROR` compares users with similar message counts, so frequent posters do not create false links.*", ""])
    for s in subs:
        prov = provenance_by_sub[s]
        prov_tag = (
            f"rule={prov['symptom_rule']:,}, llm={prov['symptom_llm']:,} symptom rows"
            if prov["symptom_llm"] > 0
            else "Stage-A rules only"
        )
        lines.append(f"### `r/{s}` *({prov_tag})*")
        if top_signals[s]:
            lines.append("| Product | Side Effect | Unique Users | Single-Agent | ROR | 95% CI | FDR q | Flags |")
            lines.append("|---|---|---:|---:|---:|---|---:|---|")
            for sig in top_signals[s]:
                lines.append(
                    f"| `{sig.compound}` | `{sig.symptom}` | {sig.users_both} | {_fmt_people(sig.single_agent_users, min_signal_users)} | "
                    f"**{sig.ror:.2f}** | {sig.ci_low:.2f} – {sig.ci_high:.2f} | {sig.fdr_q:.4g} | {_format_ror_flags(sig)} |"
                )
        else:
            lines.append("_No signals above minimum threshold._")
        lines.append("")

    out.write_text("\n".join(lines), encoding="utf-8")
    return out
