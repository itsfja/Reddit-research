# Reddit Biohacking Research (`itsfja/Reddit-research`)

> **What is this project?**  
> A **£0 / \$0 external-cost** research pipeline that downloads public Reddit posts and comments from biohacking communities (such as `r/biohacking` and `r/Biohackers`), turns messy human discussions into structured data, and analyses:
> 1. **Product usage** — which supplements, peptides, nootropics, and devices people actually take.
> 2. **Usage patterns** — typical doses, timing (e.g., morning vs. before bed), and common "stacks" (products taken together).
> 3. **Side effects** — which unwanted symptoms show up *disproportionately* alongside specific products, separating first-hand experiences from rumours.

---

## Results

**[Open the interactive dashboard](https://itsfja.github.io/Reddit-research/)** (works in any browser, nothing to download)

Or read the reports: **[the two groups compared](reports/2026-12-24/comparison.md)** · [r/biohacking](reports/2026-12-24/report_biohacking.md) · [r/Biohackers](reports/2026-12-24/report_biohackers.md)

They cover about 2.3 million posts and comments from 306,396 people, July 2021 to December 2026.

- **What people talk about:** the two groups differ sharply. Retatrutide dominates r/biohacking, while caffeine, magnesium and vitamin D lead in r/Biohackers.
- **Doses:** both groups agree closely on tadalafil (typically 5 mg). Retatrutide is typically 2 mg in both, but with no real agreement.
- **Side effects:** these pairs stand out in both groups, counting first-hand reports only:

| Product | Side effect | People, r/biohacking | People, r/Biohackers |
|---|---|---:|---:|
| GHK-Cu | Injection-site reactions | 393 | 90 |
| Retatrutide | Skin sensitivity | 225 | 16 |
| Tesamorelin | Water retention | 74 | 17 |
| PT-141 | Nausea or vomiting | 69 | 26 |
| HGH | Water retention | 62 | 37 |

> **Please read these with care.** They are self-reported Reddit posts, **not medical advice**, and a link does not show that a product caused a side effect. The posts were read by software, which makes mistakes: in 74 r/biohacking messages checked by one person, 24 of 28 first-hand side effects and 41 of 46 doses were right. **The r/Biohackers results have not been checked this way.** Figures covering fewer than 5 people are hidden.

---

## Strict Cost Rule

**Zero external spending is authorised without explicit written approval from the project owner (`itsfja`).**
- All data fetching uses free public archives (**Arctic Shift**).
- All storage and analysis runs locally using free, open-source Python tools (**DuckDB**, **PyYAML**, **Pydantic**).
- No paid APIs, cloud databases, or paid AI services are enabled by default.
- See [Cost & Ethics Policy](docs/03-cost-and-ethics-policy.md) for the budget ledger and approval rules.

---

## Start Here: Documentation (Written in Plain English)

If you are new to data pipelines, Reddit archives, or statistics, read these in order — every technical term is explained from scratch:

1. **[01 — Plain-English Guide ("For Idiots")](docs/01-plain-english-guide.md)**  
   What every part of this project does, why we built it this way, and a jargon-free glossary.
2. **[02 — Architecture & Data Flow](docs/02-architecture-and-data-flow.md)**  
   Diagrams showing how a Reddit comment becomes a side-effect statistic, plus exact folder and database layouts.
3. **[03 — Cost & Ethics Policy](docs/03-cost-and-ethics-policy.md)**  
   How we guarantee £0 spend, how we pseudonymise Reddit usernames, and what data is never uploaded to GitHub.
4. **[04 — Open Decisions & Roadmap](docs/04-decisions-and-roadmap.md)**  
   Key choices waiting for your input (e.g., `r/biohacking` vs `r/Biohackers`, pilot size, rule-based vs AI extraction).
5. **[05 — Academic & Commercial Data Reservoirs + Costs](docs/05-data-sources-and-costs.md)**  
   What free archives are still alive in Dec 2026, what happened to Academic Torrents, and real commercial pricing (Reddit API, Brandwatch, Bright Data, Apify).
6. **[06 — Dosage Consensus & Convergence Guide](docs/06-dosage-consensus-guide.md)**  
   How we filter out vial sizes & food weights, normalise units, measure whether users agree on a dose, and track convergence over time.
7. **[07 — Phase 1 Pilot Accuracy Audit & Scorecard](docs/07-pilot-audit-scorecard.md)**  
   Real failure modes caught in our 5,530-message pilot (mega-lists, lab values, confounding by indication) and the exact fixes applied.
8. **[08 — Local Qwen Setup & 16 GB / 64 GB Sizing Guide](docs/08-local-qwen-guide.md)**  
   Step-by-step guide to running `qwen4:35b-a3b`, `qwen3.6:35b-a3b`, `qwen3.5:35b-a3b`, `qwen2.5:14b`, or `qwen2.5:7b` locally on your own hardware at £0 cost.
9. **[09 — Windows 11 Home Full-Run & `R:` NAS Backup Guide](docs/09-windows11-home-full-run-guide.md)**  
   Copy-paste PowerShell walkthrough for running the aligned Jul 2021 → Dec 2026 annual backfill on Windows 11, backing up verified snapshots to `R:\`, and running Local Qwen.

---

## Quick Start (Windows 11 PowerShell — Primary Setup)

### 1. Set up Python environment (one-time)

**Windows 11 (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```
*(If PowerShell says script execution is disabled on `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then re-run `.\.venv\Scripts\Activate.ps1`. On **Linux / macOS**, use `python3 -m venv .venv` and `source .venv/bin/activate` instead.)*

### 2. Run the automated self-checks (tests)
```powershell
pytest
```

### 3. Create your private key for usernames (one-time)
```powershell
reddit-research secure-ids
```
Reddit usernames are replaced with IDs made from this key, and downloads will not start without it. Back up the file it names somewhere private, away from your database backups. If you already have data from an older version, the same command converts it in place: nothing is downloaded again, and saved LLM answers are kept.

### 4. Download, load, extract & analyse (100% free)
```powershell
reddit-research run-pilot --subreddit biohacking --days 30 --max-posts 300 --max-comments 1500
reddit-research run-pilot --subreddit Biohackers --days 30 --max-posts 300 --max-comments 1500
reddit-research compare --subreddits biohacking Biohackers --out reports\comparison.md
reddit-research dashboard --subreddits biohacking Biohackers --out reports\dashboard.html
```
Side effects count **first-hand reports only**. General talk ("X can cause Y") was mostly wrong when checked by hand; add `--all-experiences` to include it.

### 5. Multi-year annual backfill & verified NAS backup (Windows 11 / `R:\`)
```powershell
reddit-research backfill --subreddits biohacking Biohackers --year 2026 --backup-dest R:\Reddit-research-backups
reddit-research backfill --status
reddit-research backup --dest R:\Reddit-research-backups --tag manual_snapshot
```

### 6. Optional Stage B: Upgrade accuracy with Local Qwen (£0 on 16 GB / 64 GB box)
```powershell
# List all built-in Qwen presets (including 35B-A3B MoE & 14B/7B):
reddit-research extract-llm --list-models

# Check exact candidate count & GPU runtime estimate first (calls nothing):
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b --dry-run

# Run resumable local Qwen extraction & apply clean causal results:
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b
reddit-research apply-llm --subreddit biohacking --model qwen4-35b-a3b
```

---

## Repository Map

| Path | What lives here |
|---|---|
| `docs/` | Plain-English guides, architecture diagrams, cost rules, and roadmap |
| `config/products.yaml` | Editable dictionary of biohacking products, aliases, and chemical forms |
| `config/symptoms.yaml` | Editable dictionary of side effects & positive outcomes |
| `src/reddit_research/` | The Python pipeline code (fetch → store → extract → analyse) |
| `tests/` | Automated tests verifying every calculation and parsing rule |
| `data/` | Local-only raw downloads & DuckDB database (**gitignored** — never pushed to GitHub) |
| `reports/` | Milestone reports in dated folders: aggregated figures only, with groups of fewer than 5 people hidden. Replaced pilot reports are in `reports/archive/` |
