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

## Confirmed Scope (Owner Decisions — 15 Dec 2026)

1. **Non-commercial personal research:** Staying 100% on free Arctic Shift archives + local DuckDB (£0.00 external spend).
2. **Subreddits:** **Both** `r/biohacking` (peptide/GLP-1 heavy) and `r/Biohackers` (broad mainstream supplements/longevity/peptides), compared side by side.
3. **Coverage:** All peptides, supplements, regimens (route + schedule), normalised dosages, **dosage consensus & convergence over time**, and side effects.
4. **Compute path:** Stay strictly £0 using local Python/DuckDB + subscription-only auditing here; optional local LLM extraction later on the owner's 16 GB VRAM / 64 GB RAM hardware if deeper nuance is needed on full-archive runs.

---

## Phased Roadmap

- [x] **Phase 0 — Foundations & Docs:** Repo structure, plain-English guides, cost/privacy guardrails, editable YAML lexicons, working zero-cost pilot pipeline, and unit tests.
- [x] **Phase 1 — Dual-Subreddit Pilot, Dosage Consensus & Audit:** Expanded lexicons (~95 peptides/supplements/protocols, 27 side effects), built dosage consensus + time-convergence + regimen/route extraction + cross-subreddit comparison, ran a 4-month stratified pilot (`Sep–Dec 2026`, 5,530 usable messages across both subreddits), audited false positives (confounding-by-indication & reconstitution math), and tightened guards.
- [ ] **Phase 2 — Full Historical Backfill:** Download multi-year history for `r/biohacking` (2021–2026) and `r/Biohackers` (2012–2026) politely into local DuckDB to unlock true multi-year **quarterly convergence curves** and higher-powered side-effect ROR tables.
- [ ] **Phase 3 — Validation & Optional Local LLM Pass (16 GB / 64 GB box):** Hand-score a 200-comment gold set; optionally run an open-weights local model (e.g., Qwen/Llama via Ollama/vLLM at £0) on pre-filtered messages to cleanly separate complex stacks and subtle confounding-by-indication.
- [ ] **Phase 4 — Interactive Dashboard (Free):** Export an interactive standalone HTML explorer (charts, product search, dosage convergence timelines, side-effect ROR explorer, stack network) directly from anonymised DuckDB aggregates.
