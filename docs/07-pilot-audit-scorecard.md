# 07 — Phase 1 Pilot Accuracy Audit & Gold-Set Scorecard

Before running a multi-year historical backfill across hundreds of thousands of messages, we audited our **4-month dual-subreddit pilot** (`5,530` usable messages across `r/biohacking` and `r/Biohackers`) to find every major failure mode and fix it first.

---

## 1. What We Audited (Strictly Local, £0.00)

1. **Unmatched Term Discovery Scan:** Checked every non-stopword appearing within ±45 characters of a dosage unit (`mg`, `mcg`, `iu`, `g`) that was *not* yet in `config/products.yaml`.
2. **Stratified Sample Audit:** Manually inspected random samples of extracted `dose_events` and non-negated `side_effect` pairs across both subreddits to check real-world precision.

---

## 2. Four Real Failure Modes Found & Fixed

| Failure Mode Caught in Pilot | Concrete Pattern Seen | Fix Applied |
|---|---|---|
| **1. Mega-list cross-multiplication** | Long "peptide tier list" or "57 ways to fix brain fog" posts (`stack_size` = 6–17) paired every product in the post with every symptom anywhere in the post. | Capped ROR side-effect calculation in `analyze.py` at **`stack_size ≤ 4`** (eliminating mega-lists from side-effect attribution while keeping them in overall mention trends). |
| **2. Bloodwork lab values near doses** | Posts sharing lab panels (`LDL 110 mg/dL`, `triglycerides 80 mg/dL`, `creatinine`) risked matching `mg` as a supplement dose. | Extended `NON_DOSE_FOLLOWING_REGEX` and `RECONSTITUTION_NEARBY_REGEX` in `extract_rules.py` to reject concentration units (`/dL`, `/L`, `/mL`, `/kg`) and lab biomarker contexts. |
| **3. Confounding by indication** | *"Taking Selank for anxiety"*, *"stopped taking anxiety meds"*, *"looking into GHK-Cu after noticing hair thinning"* were initially counted as side effects instead of the reason the user took the compound. | Added indication & trailing-noun exclusions (`for <symptom>`, `effects on`, `treat`, `after noticing`, `anxiety meds`) to `extract_rules.py`. |
| **4. Reconstitution math & missed compounds** | *"20mg with 2ml bac water"* slipped past single-word `vial` filtering; high-frequency `r/Biohackers` compounds (`tadalafil/cialis`, `astaxanthin`, `piracetam`/racetams, `biotin`, `epa`/`dha`, `finasteride`, `minoxidil`, `aromasin`) and dosing tokens (`pin`, `Mon/Wed/Fri`) were missing. | Added ±35-char reconstitution math guard, tightened `retatrutide` range to `[0.1, 15.0] mg`, added 17 newly discovered compounds + `epa`/`dha`, `pin` (`subq`), and `3x_weekly` schedules. |

---

## 3. Honest Rule-Engine Accuracy vs. Local Qwen Ceiling

| Extraction Task | Free Rule Engine (After Audit Fixes) | Why & When Local Qwen Helps |
|---|---|---|
| **Product / Peptide mentions** | **Very High (~90–95%+)** | Dictionary + whole-word matching + parent thread context is fast, consistent, and covers >110 biohacking compounds. |
| **Normalised dosages & consensus** | **High (~90%+)** | Unit conversion (`mcg`↔`mg`↔`g`), vial/lab/food-weight rejection, proximity attribution, and per-user medians produce very clean consensus tables. |
| **Regimens (routes & schedules)** | **Good (~80–85%)** | Captures explicit `subq`/`oral`/`nasal` and `weekly`/`daily`/`split_dose`/`titrating`; misses implied schedules. |
| **Side-effect attribution (causality)** | **Moderate (~60–75% after fixes)** | Rules catch clear single-agent reports (`retatrutide → nausea`, `cjc_1295 → flushing`, `melatonin → vivid dreams`), **but** still struggle when a user describes a pre-existing condition in Sentence 1 and a supplement they took to fix it in Sentence 2 (multi-sentence confounding by indication). |

### Bottom Line for Full-Run Architecture
Use a **two-stage hybrid pipeline** for the full multi-year run (still **£0.00 external spend**):
1. **Stage A (Rule Engine — runs in seconds):** Extracts all product trends, stacks, and baseline dosage consensus — **and acts as a pre-filter**, narrowing the corpus down to only the ~25–35% of messages that mention a tracked product + a dose or symptom.
2. **Stage B (Local Qwen on your 16 GB VRAM / 64 GB RAM machine — optional £0):** Reads *only* the Stage-A candidate messages (with parent thread context) using strict JSON output to separate true causal `side_effects` from `indications`, attribute multi-product stacks accurately, and distinguish `first_hand` experiences from rumours.

See **[08 — Local Qwen Setup & Full-Run Sizing Guide](08-local-qwen-guide.md)** for exact hardware recommendations, runtime estimates, and copy-paste commands.
