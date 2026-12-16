# 08 — Running Local Qwen on Your 16 GB VRAM / 64 GB RAM Machine (£0 Cost)

This guide is written specifically for running **Qwen locally** on a **16 GB VRAM / 64 GB RAM** box (desktop GPU or Proxmox GPU passthrough) so you get near-human extraction quality across a full multi-year Reddit archive with **£0.00 API spend**.

---

## 1. Why Run Local Qwen Only as "Stage B"?

Running an LLM on *every single* Reddit comment is wasteful — 65–75% of comments are jokes, *"thanks!"*, shipping questions, or off-topic chat.

Our pipeline already runs **Stage A (free rule engine)** in seconds to tag candidate messages. When you run `reddit-research extract-llm`:
- By default (`--symptoms-or-doses-only`), Qwen **only reads messages that matched a tracked product AND a dose or symptom** (typically **~15–25%** of the whole archive!).
- That cuts runtime by **4× to 6×** while focusing Qwen's brainpower on the exact two jobs where rules struggle most:
  1. Separating **pre-existing indications** (*"I have terrible anxiety so I'm trying Selank"*) from **true side effects** (*"Selank gave me anxiety"*).
  2. Attributing doses & side effects cleanly inside multi-product stacks.

---

## 2. Which Qwen Model Fits 16 GB VRAM Best?

All models below fit **100% inside 16 GB VRAM** (no slow CPU spilling — your 64 GB RAM stays free for DuckDB and OS!):

| Model (Ollama tag) | Quantized VRAM | Speed on 16 GB GPU (typical) | Accuracy on Biohacking JSON | Best Use Case |
|---|---:|---:|---|---|
| **`qwen2.5:7b`** (or `qwen3:8b` non-thinking) | ~5–6 GB | ~70–120 tok/s (~1.5s / msg) | Very good | **Full multi-year archive** (20k–100k pre-filtered messages) |
| **`qwen2.5:14b`** *(Recommended default)* | ~9.5–11 GB | ~35–65 tok/s (~2.5–3.5s / msg) | **Excellent** (sharp on subtle causality & sarcasm) | **Pilots & 5k–25k pre-filtered messages** (overnight runs) |

> **Tip if using Qwen3 (`qwen3:8b` / `qwen3:14b`):** Disable chain-of-thought thinking mode (`ollama run` / API non-thinking mode) for bulk extraction — thinking tokens can slow throughput by 4× without improving simple JSON extraction. Our `extract_llm.py` automatically strips `<think>...</think>` blocks if they appear.

---

## 3. Realistic Full-Run Time Estimates (16 GB VRAM)

Assuming **~180 output tokens** per extracted JSON response and **Stage-A pre-filtering** (`~20%` of raw comments need LLM inspection):

| Raw Subreddit Messages | Stage-A Candidates for Qwen | `qwen2.5:7b` (~1.5s / msg) | `qwen2.5:14b` (~3.0s / msg) | External Cost |
|---:|---:|---:|---:|---:|
| **5,500** *(current pilot)* | ~900 | **~22 minutes** | **~45 minutes** | **£0.00** |
| **50,000** *(~1 year)* | ~9,000 | **~3.7 hours** | **~7.5 hours** *(1 overnight run)* | **£0.00** |
| **250,000** *(multi-year)* | ~45,000 | **~18 hours** | **~37 hours** *(2 nights)* | **£0.00** |

*Because every message is checkpointed immediately to DuckDB (`llm_extractions` table), you can press `Ctrl+C` anytime, turn off the PC, and resume right where you left off the next night.*

---

## 4. Step-by-Step Setup (Copy & Paste)

### Step 1: Install Ollama & pull Qwen (on your 16 GB / 64 GB machine)
```bash
# Install Ollama (Linux)
curl -fsSL https://ollama.com/install.sh | sh

# Pull Qwen 2.5 14B (fits comfortably in 16 GB VRAM)
ollama pull qwen2.5:14b
```
*(If Ollama runs on another machine on your home LAN, e.g., a Proxmox VM at `192.168.1.50`, start Ollama with `OLLAMA_HOST=0.0.0.0:11434` and pass `--endpoint http://192.168.1.50:11434/v1/chat/completions`.)*

### Step 2: Dry-run first (see exact candidate count — calls nothing)
```bash
reddit-research extract-llm --subreddit biohacking --model qwen2.5:14b --dry-run
```

### Step 3: Test on 50 messages first
```bash
reddit-research extract-llm --subreddit biohacking --model qwen2.5:14b --limit 50
```

### Step 4: Run the rest (auto-resumes) & apply Qwen's clean results
```bash
reddit-research extract-llm --subreddit biohacking --model qwen2.5:14b
reddit-research apply-llm --subreddit biohacking --model qwen2.5:14b

# Regenerate Markdown reports & interactive HTML dashboard with Qwen's upgraded data!
reddit-research analyze --subreddit biohacking --out reports/qwen_biohacking.md
reddit-research dashboard --subreddits biohacking Biohackers --out reports/dashboard_qwen.html
```

---

## 5. Built-In Spend Safety Guardrail

`extract_llm.py` enforces a hard check: **it refuses any endpoint outside `localhost` / `127.0.0.1` / private LAN IPs (`192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`)** unless you deliberately pass `--allow-remote`. It is impossible to accidentally send requests to a paid cloud API.
