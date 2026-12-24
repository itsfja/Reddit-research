# 09 — Windows 11 Home Full-Run & `R:` NAS Backup Guide ("For Idiots")

This step-by-step guide walks you through running the **complete Jul 2021 → Dec 2026 archive** for **both `r/biohacking` and `r/Biohackers`** on your **Windows 11 (16 GB VRAM / 64 GB RAM)** machine, in **annual increments**, backed up safely to your **`R:`** NAS mount — at **£0.00 external spend**.

---

## 1. Golden Rule: Local SSD for Working, `R:` NAS for Backups

> **Important:** Keep the *active* database (`data\db\reddit_research.duckdb`) on your local Windows SSD (e.g., `C:\Users\<You>\Reddit-research\`), **NOT** directly on `R:\` while downloading or running Qwen.
>
> **Why?** DuckDB uses fast local file locks and temporary `.wal` logs. Running live writes over an SMB/NFS network share is much slower and risks corruption if the network hiccups. Instead, our `backup` command safely flushes DuckDB (`CHECKPOINT`), exports compressed Parquet files, copies the database to `R:\`, and verifies the **SHA-256 checksum** byte-for-byte!

### How Big Should Your `R:` NAS Mount Be?
| Item (Jul 2021 → Dec 2026, both subreddits) | Rough Size |
|---|---|
| Raw monthly JSONL files (`data\raw\`) | ~0.5 – 1.5 GB |
| Live DuckDB file (`reddit_research.duckdb`) | ~0.5 – 2.0 GB |
| Each verified NAS backup snapshot (DuckDB + ZSTD Parquet) | ~0.8 – 2.5 GB |
| **Recommended `R:` share size** | **50 GB – 100 GB** *(plenty of room for 10+ historical snapshots & room to grow)* |

---

## 2. One-Time Windows 11 Setup (PowerShell)

Open **PowerShell** (Start → type `PowerShell` → Open) and run these commands one block at a time:

### Step 1: Check Python & Git are installed
```powershell
python --version
git --version
```
*(You want Python **3.10–3.12**. If missing, install **Python 3.12** from [python.org](https://www.python.org/downloads/) and tick **"Add python.exe to PATH"**, plus **Git for Windows** from [git-scm.com](https://git-scm.com/download/win).)*

### Step 2: Clone your repo onto your local SSD
```powershell
cd $HOME
git clone https://github.com/itsfja/Reddit-research.git
cd Reddit-research
```

### Step 3: Create the Python environment & verify tests pass
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest -v
```
*(If PowerShell says "running scripts is disabled on this system" on the `Activate.ps1` line, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then re-run `.\.venv\Scripts\Activate.ps1`.)*

### Step 4: Create your private key for usernames
```powershell
reddit-research secure-ids
```
Downloads will not start without this key. Copy the file it names somewhere private, such as a password manager, but **not** to the `R:` backup folder: anyone with both could work out who your users are. If you already have data from an older version, this command also converts it.

### Step 5: Verify your `R:` NAS drive is mounted & writable
```powershell
New-Item -ItemType Directory -Force -Path "R:\Reddit-research-backups"
```
If that succeeds with no error, your `R:` NAS backup folder is ready!

---

## 3. Running the Multi-Year Backfill in Annual Increments (Jul 2021 → Dec 2026)

Both subreddits are automatically aligned to **July 2021** (when `r/biohacking` started):
- **`2021`** fetches **Jul–Dec 2021** (6 months)
- **`2022`–`2025`** fetch **Jan–Dec** (12 months each)
- **`2026`** fetches **Jan–present** (current month refreshes automatically on future runs)

Every completed month is saved in DuckDB's `backfill_progress` checkpoint table. **You can press `Ctrl+C` or reboot Windows at any time** — re-running the exact same command skips completed months and picks up cleanly where it left off!

### Option A (Recommended): Run One Year at a Time + Auto-Backup to `R:`
Start with **2026** (most active & recent) so you get instant full-year results, then step backwards year by year:

```powershell
# Make sure (.venv) is active in PowerShell!
reddit-research backfill --subreddits biohacking Biohackers --year 2026 --backup-dest R:\Reddit-research-backups
```

Once 2026 finishes cleanly, run each earlier year whenever convenient (overnight or while doing other work):
```powershell
reddit-research backfill --subreddits biohacking Biohackers --year 2025 --backup-dest R:\Reddit-research-backups
reddit-research backfill --subreddits biohacking Biohackers --year 2024 --backup-dest R:\Reddit-research-backups
reddit-research backfill --subreddits biohacking Biohackers --year 2023 --backup-dest R:\Reddit-research-backups
reddit-research backfill --subreddits biohacking Biohackers --year 2022 --backup-dest R:\Reddit-research-backups
reddit-research backfill --subreddits biohacking Biohackers --year 2021 --backup-dest R:\Reddit-research-backups
```

### Option B: Run All Years (2021 → 2026) Unattended With Yearly NAS Backups
```powershell
reddit-research backfill --subreddits biohacking Biohackers --from-year 2021 --to-year 2026 --backup-dest R:\Reddit-research-backups
```

### Check Your Progress Anytime
```powershell
reddit-research backfill --status
```

---

## 4. Run Stage-A Extraction, Reports & Interactive Dashboard (Takes Seconds!)

After any year (or after all 6 years are downloaded), run the fast free Stage-A rule engine and regenerate your Markdown reports + interactive HTML dashboard:

```powershell
reddit-research extract --subreddit biohacking
reddit-research extract --subreddit Biohackers

reddit-research analyze --subreddit biohacking --min-users 5 --min-dose-users 5 --out reports\full_2021_2026_biohacking.md
reddit-research analyze --subreddit Biohackers --min-users 5 --min-dose-users 5 --out reports\full_2021_2026_biohackers.md
reddit-research compare --subreddits biohacking Biohackers --min-users 5 --min-dose-users 5 --out reports\full_2021_2026_comparison.md
reddit-research dashboard --subreddits biohacking Biohackers --min-users 5 --min-dose-users 5 --out reports\dashboard_full_2021_2026.html
```

Double-click `reports\dashboard_full_2021_2026.html` in Windows Explorer to open the interactive explorer in Chrome/Edge — with multi-year **quarterly dosage convergence curves** (`2021-Q3` → `2026-Q4`)!

---

## 5. Optional Stage B: Upgrade Side-Effect Accuracy With Local Qwen (16 GB VRAM)

Once Stage A has filtered the full multi-year archive down to only the ~10–15% of messages that mention a product + dose or symptom:

### Step 1: Install Ollama for Windows & pull Qwen
Download and install the latest Ollama (v0.40.21+ for Qwen4) from [ollama.com/download/windows](https://ollama.com/download/windows), then in PowerShell:
```powershell
# List all built-in presets & memory notes:
reddit-research extract-llm --list-models

# Option A: Qwen 35B-A3B MoE (uses 16 GB VRAM + partial 64 GB RAM offload; think=false by default):
ollama pull qwen4:35b-a3b      # or qwen3.6:35b-a3b / qwen3.5:35b-a3b

# Option B: Dense 14B (fits 100% inside 16 GB VRAM, zero CPU spill):
ollama pull qwen2.5:14b
```

### Step 2: Dry-run first to see exact candidate counts & GPU time estimate
```powershell
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b --dry-run
reddit-research extract-llm --subreddit Biohackers --model qwen4-35b-a3b --dry-run
```

### Step 3: Run resumable Local Qwen extraction & apply clean causal results
```powershell
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b
reddit-research apply-llm --subreddit biohacking --model qwen4-35b-a3b

reddit-research extract-llm --subreddit Biohackers --model qwen4-35b-a3b
reddit-research apply-llm --subreddit Biohackers --model qwen4-35b-a3b
```

### Step 4: Back up your Qwen-enriched DuckDB to `R:` & rebuild the final dashboard!
```powershell
reddit-research backup --dest R:\Reddit-research-backups --tag post_qwen
reddit-research analyze --subreddit biohacking --min-users 5 --min-dose-users 5 --out reports\qwen_2021_2026_biohacking.md
reddit-research analyze --subreddit Biohackers --min-users 5 --min-dose-users 5 --out reports\qwen_2021_2026_biohackers.md
reddit-research compare --subreddits biohacking Biohackers --min-users 5 --min-dose-users 5 --out reports\qwen_2021_2026_comparison.md
reddit-research dashboard --subreddits biohacking Biohackers --min-users 5 --min-dose-users 5 --out reports\dashboard_qwen_2021_2026.html
```

---

## 6. How to Restore Your Database From `R:` (If Your PC Ever Dies)

Every folder inside `R:\Reddit-research-backups\backup_<date>_<tag>\` contains:
- `reddit_research.duckdb` — ready-to-use DuckDB database (SHA-256 verified)
- `parquet\*.parquet` — universal ZSTD-compressed Parquet files for every table
- `manifest.json` — exact row counts and SHA-256 checksum

To restore on a fresh PC:
```powershell
Copy-Item "R:\Reddit-research-backups\backup_YYYYMMDD_HHMMSS_post_qwen\reddit_research.duckdb" `
          "$HOME\Reddit-research\data\db\reddit_research.duckdb"
```
Verify everything is intact with `reddit-research backfill --status`.

---

## 7. Pushing Anonymised Results Back to GitHub (Safe!)

Because `.gitignore` blocks `data/` (`*.duckdb`, `*.jsonl`, `*.parquet`), `git status` will **only** show your anonymised `reports\*.md` and `reports\*.html` files:
```powershell
git status
git add reports\
git commit -m "Add 2021-2026 full-run anonymised reports and dashboard"
git push
```
Raw Reddit posts and your DuckDB stay privately on your local SSD and `R:` NAS forever.
