# 06 — Plain-English Guide to Dosage Consensus & Convergence

Biohacking forums are famous for people throwing wildly different numbers around (*"take 500 mcg"*, *"no, take 5 mg!"*, *"split it twice a week!"*).  
This guide explains how our pipeline measures:
1. **Whether a community agrees on a dosage right now (Consensus)**, and
2. **Whether they are slowly settling on an answer over time (Convergence)**.

---

## 1. Making Doses Apples-to-Apples First

Before calculating any numbers, our extractor (`extract_rules.py`) cleans up three classic Reddit traps:

1. **Unit conversion:** If User A says *"0.25 mg of BPC-157"* and User B says *"250 mcg of BPC-157"*, they are taking the **exact same dose**. Every compound in `config/products.yaml` has a canonical unit (`mcg`, `mg`, `g`, `iu`, or `ml`), and mass units convert automatically (`1 g = 1,000 mg = 1,000,000 mcg`).
2. **Rejecting vial sizes & food weights:** In peptide threads, *"I reconstituted a 10 mg vial with 2 ml bac water"* is **not** a 10 mg dose! Likewise, *"I ate 400 g of chicken and took zinc"* is **not** 400 g of zinc! We automatically discard numbers followed by container/food words (`vial`, `bottle`, `kit`, `bac water`, `protein`, `chicken`) and reject values outside a generous `plausible_range`.
3. **Proximity matching in stacks:** If someone writes *"I pin 2 mg retatrutide weekly and take 5 g creatine daily"*, each number is linked to the **nearest product** (within 55 characters) and checked against its unit/range so `5 g` never gets blamed on Retatrutide.
4. **One vote per person:** If one user posts *"I take 4 mg"* 12 times in a month, we first take **that user's own median dose** so they only get **1 vote** in the community stats.

---

## 2. How to Read the Dosage Consensus Table

| Column | Plain-English Meaning |
|---|---|
| **Users (`n`)** | How many *distinct anonymised people* reported a clean dose for this compound. |
| **Median** | The exact middle user's dose (half take less, half take more). Much more honest than a plain average, which gets ruined by one person claiming a crazy outlier dose. |
| **Mode** | The single most popular exact dose (e.g., `5 g` for creatine). |
| **Middle 50% (IQR)** | The **25th to 75th percentile** — where the middle half of users sit. |
| **Within ±25%** | Percentage of users taking a dose within 25% of the median (higher = stronger agreement!). |
| **Spread (`IQR / Median`)** | Our simple consensus score: width of the middle 50% divided by the median. |

### Plain-English Verdicts (Based on Spread)
- **`Tight consensus` (`Spread ≤ 0.35`):** The crowd largely agrees on a standard dose. *Example: Creatine — almost everyone sits at 5 g/day (`Spread ≈ 0.00`).*
- **`Banded / moderate` (`0.35 < Spread ≤ 0.80`):** Users cluster around a couple of common tiers (very normal for **titrated peptides** like Retatrutide where beginners are at 2 mg and experienced users are at 4–6 mg, or Magnesium at 200–400 mg).
- **`No consensus (Wild West)` (`Spread > 0.80`):** Users are all over the map — either experimental protocols, conflicting advice, or mixing micro-dosing with megadosing.

---

## 3. How We Measure Convergence Over Time ("Do the Buggers Ever Agree?")

To see if a community is *converging* on a standard dose over time, we slice the `dose_events` chronologically into time buckets:
- **Weekly buckets** for short pilots (≤ 95 days),
- **Monthly buckets** for multi-month datasets (≤ 400 days),
- **Quarterly buckets** for multi-year full archives.

For any compound with at least **2 populated buckets** (≥ 3 unique users per bucket), we compare the **earliest bucket's spread** against the **latest bucket's spread**:

| Verdict | What Happened |
|---|---|
| **`Stable consensus`** | Spread started tight (`≤ 0.35`) and stayed tight. |
| **`Converging`** | Spread shrank meaningfully (`late spread ≤ 80% of early spread`, or dropped by `≥ 0.15`) — the community is narrowing in on an agreed dose! |
| **`Diverging`** | Spread widened (`late spread ≥ 125% of early spread` and rose by `≥ 0.10`) — new competing protocols (e.g., micro-dosing vs. high-dose titration) are pulling users apart. |
| **`Fluctuating / no convergence yet`** | Spread bounced around without a clear tightening or widening trend yet. |

> **Pilot caveat:** Over a short 1–4 month pilot, you will mostly see early directional hints. Once we run a full multi-year historical backfill, the quarterly convergence curves will show true multi-year shifts (for example, how Retatrutide or BPC-157 dosing norms evolved from 2023 to 2026!).

---

## 4. Appendix: How to Read Side-Effect Signals (ROR Methodology & Caveats)

Alongside dosage consensus, our reports and dashboard calculate a **Reporting Odds Ratio (ROR)** for each `(product, side_effect)` pair. This metric is borrowed from real-world pharmacovigilance (e.g., FDA FAERS / MHRA Yellow Card spontaneous-report databases), and—just like FAERS—it measures **disproportionate co-reporting in a self-selected community**, **not** clinical incidence or proof of causation.

Keep these five methodological caveats firmly in mind when reading any ROR table:

1. **Full-corpus user-level 2×2 table:**
   The ROR universe `N` covers all distinct non-deleted authors in the subreddit (including non-product messages, since `extract_rules.py` records `symptom_mentions` across the full corpus). Both exposure (`U_x`, capped at `stack_size ≤ 4` compounds per message) and symptom (`U_y`, non-negated side effects) are defined consistently at the **user level**: `a` = users of X whose Y counts towards X, `b = |U_x| - a`, `c = |U_y \ U_x|`, `d = N - (a + b + c)`. A side effect read by the local LLM counts only towards the product it was attributed to. A rule-extracted one is not linked to a product, so for those a user who mentions Product X and Symptom Y in separate threads is still counted in `a`; check the `Single-Agent` column (same-message `stack_size = 1` co-occurrence) to gauge stack confounding.
2. **Comparing like with like on posting activity:**
   Someone who posts 100 times mentions more products *and* more symptoms than someone who posts once, so an unsplit table makes almost every pair look linked. The table is therefore split into bands of users with similar message counts in the subreddit (1, 2–3, 4–7, 8–15, … doubling), and each band is compared only with itself. `ROR` is the pooled **Mantel–Haenszel** estimate across bands with a Robins–Breslow–Greenland 95% interval. `Raw ROR` is the unsplit figure, shown so you can see how much posting activity was inflating it; do not rank by it.
3. **Continuity correction & exact test:**
   The `+0.5` Haldane–Anscombe correction is always applied, shared across the bands that carry information. The p-value is a **two-sided stratified exact test**, which is Fisher's exact test when there is only one band. The confidence interval is less reliable when any cell is `< 5`.
4. **Multiple comparisons & 95% confidence interval (`CI`) interpretation:**
   Scanning dozens or hundreds of `(product, symptom)` pairs at once inflates false positives (the **multiplicity problem**). The pipeline now applies **Benjamini–Hochberg FDR (`q`)** across **all** tested pairs before truncating tables, and explicitly flags rows:
   - If the lower bound **`ci_low ≤ 1.0`**, the row is flagged `not sig. (CI≤1)` even if the headline ROR > 2.0.
   - Rows passing both `ci_low > 1.0` and `q < 0.05` are flagged `FDR sig. (q<0.05)`.
5. **Small-`n` instability, reporting bias & confounding by indication:**
   - **Small `n`:** The default CLI threshold is `--min-users 5` / `--min-dose-users 5`, and rows with `n < 10` (or `min(a,b,c,d) < 5` / wide CI ratio `> 10×`) are explicitly flagged in reports and the dashboard. Put much more weight on signals backed by **10+ distinct users** with a tight CI well above `1.0`.
   - **Notoriety / self-selection bias:** Redditors post when something notable or unpleasant happens and rarely write *"Took magnesium today, nothing happened."* Conversely, viral topics (like Retatrutide skin sensitivity / allodynia) prompt users to chime in more frequently.
   - **Confounding by indication:** People take compounds *for* pre-existing conditions (e.g., Selank *for* anxiety, GHK-Cu *for* hair loss). While our Stage-A negation/indication rules and Stage-B local Qwen extractor filter most of these out, residual confounding is always possible in raw text.
   - **Mixed rule/LLM provenance:** When Stage-B local Qwen extractions are applied, reports and the dashboard surface the exact split between Stage-A rule rows and Stage-B LLM rows (and note Stage-B's pre-filter selection bias).

