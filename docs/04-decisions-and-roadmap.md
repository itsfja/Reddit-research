# 04 — Open Decisions & Roadmap

This project is set up so we can move fast with **£0 spend**, while pausing at key forks in the road so you stay in full control of scope and accuracy.

---

## Decisions to Confirm With You

### 1. Which subreddit(s) are in scope?
We checked Arctic Shift today (15 Dec 2026) and found two distinct communities:
- **`r/biohacking`** — ~163,500 subscribers, active since July 2021. Smaller, faster to backfill completely.
- **`r/Biohackers`** — ~932,900 subscribers, active since November 2012. ~6× larger and usually where most mainstream biohacking/supplement discussion happens.

**Recommendation:** Run the pilot on **`r/biohacking`** first (since your repo description specifically names `biohacking`), and optionally expand to **`r/Biohackers`** once we're happy with the dictionaries and reports. Both work identically with the same commands.

### 2. Pilot window vs. "Every message ever"
- **Phase 1 (Now):** Small pilot (e.g., last 7–30 days) to verify the pipeline end-to-end and tune our product/symptom dictionaries.
- **Phase 2 (Next):** Full historical backfill of every post & comment in the chosen subreddit(s). *(Because Arctic Shift times out on huge single queries, our fetcher automatically walks backwards in safe, resumable chunks.)*

### 3. Extraction accuracy: Free Rules vs. Local AI vs. Paid API
- **Built right now (£0):** Local dictionary + rule extractor (`extract_rules.py`). Fast, transparent, easy to tweak by editing YAML files.
- **Upgrade Path A (£0 external cost):** Run an open-weights model locally (e.g., Qwen or Llama via Ollama/vLLM on your own Proxmox/GPU hardware, if available) on just the *filtered* candidate comments.
- **Upgrade Path B (Requires your approval):** Run a cheap cloud Batch LLM API on *only* the pre-filtered comments (typically 15–25% of total messages), after we show you an exact cost estimate.

### 4. Specific product categories you care about most
Our starter `config/products.yaml` includes ~45 high-frequency biohacking supplements, peptides, nootropics, and interventions (magnesium forms, ashwagandha, creatine, vitamin D, omega-3, L-theanine, melatonin, NAC, NMN, BPC-157, semaglutide/GLP-1s, red light therapy, etc.).  
Tell us if you have a **specific niche focus** (e.g., peptides only, sleep supplements, nootropics, longevity/NAD+, wearables/CGMs) and we'll expand the dictionaries accordingly.

---

## Phased Roadmap

- [x] **Phase 0 — Foundations & Docs:** Repo structure, plain-English guides, cost/privacy guardrails, editable YAML lexicons, working zero-cost pilot pipeline, and unit tests.
- [ ] **Phase 1 — Pilot Review & Lexicon Tuning:** Pull 30 days of `r/biohacking` (and/or `r/Biohackers`), inspect false positives/negatives on ~100 real comments, and refine `products.yaml` / `symptoms.yaml`.
- [ ] **Phase 2 — Full Historical Backfill:** Download the entire subreddit history politely into local DuckDB, verify completeness (no date gaps), and generate full longitudinal trends + side-effect ROR tables.
- [ ] **Phase 3 — Validation & Optional AI Upgrade:** Hand-score a 200-comment "gold set" to measure real precision/recall; decide whether rule-based accuracy is enough or whether to add a local/approved LLM pass for complex stacks.
- [ ] **Phase 4 — Interactive Dashboard (Free):** Export an interactive standalone HTML explorer (charts, product search, side-effect breakdown, stack network) directly from the anonymised DuckDB aggregates.
