# 08 — Running Local Qwen on Your 16 GB VRAM / 64 GB RAM Machine (£0 Cost)

This guide is written specifically for running **Qwen locally** on a **16 GB VRAM / 64 GB RAM** box (Windows 11 or Linux) so you get near-human extraction quality across a full multi-year Reddit archive with **£0.00 API spend**.

---

## 1. Why Run Local Qwen Only as "Stage B"?

Running an LLM on *every single* Reddit comment is wasteful — 80–90% of comments are jokes, *"thanks!"*, shipping questions, or off-topic chat.

Our pipeline already runs **Stage A (free rule engine)** in seconds to tag candidate messages. When you run `reddit-research extract-llm`:
- By default (`--symptoms-or-doses-only`), Qwen **only reads messages that matched a tracked product AND a dose or symptom** (our pilot showed **~10.8%** of raw messages!).
- That cuts GPU runtime by **~8×–9×** while focusing Qwen on the exact two jobs where rules struggle most:
  1. Separating **pre-existing indications** (*"I have terrible anxiety so I'm trying Selank"*, *"GHK-Cu for hair thinning"*) from **true side effects** (*"Retatrutide gave me nausea"*).
  2. Attributing doses & side effects cleanly inside multi-product stacks.

---

## 2. Built-In Qwen Model Presets (Including Qwen 35B-A3B MoE!)

Run `reddit-research extract-llm --list-models` anytime to see every built-in preset. You can pass **either** a friendly preset alias (`--model qwen4-35b-a3b` or `--model 35ba3b`) **or** any raw Ollama tag (`--model qwen3.5:35b-a3b-q4_K_M`).

| Preset Alias | Ollama Tag | Architecture | Memory on 16 GB VRAM / 64 GB RAM | Est. Speed | Best For |
|---|---|---|---|---:|---|
| **`qwen4-35b-a3b`** *(also `35ba3b`)* | `qwen4:35b-a3b` | **MoE** (35B total / **3B active**) | ~21–22 GB active (36 GB download incl. disk n-gram table); spills ~6 GB cleanly into your 64 GB RAM *(needs Ollama ≥ 0.40.21)* | ~3.5s / msg | **Highest quality** nuance & causality on complex stacks |
| **`qwen3.6-35b-a3b`** | `qwen3.6:35b-a3b` | **MoE** (35B total / **3B active**) | ~20–22 GB Q4_K_M; partial expert offload into 64 GB RAM stays brisk (~25–40 tok/s) | ~3.0s / msg | Strong agent/JSON extraction with MoE efficiency |
| **`qwen3.5-35b-a3b`** | `qwen3.5:35b-a3b` | **MoE** (35B total / **3B active**) | ~20–22 GB Q4_K_M *(or Q3_K_M ~16–17 GB)* | ~3.0s / msg | Widely tested Qwen3.5 MoE option |
| **`qwen2.5-14b`** *(default)* | `qwen2.5:14b` | Dense 14B | ~9.5–11 GB Q4_K_M (**100% inside 16 GB VRAM**, zero RAM spill) | ~3.0s / msg | Rock-solid full-GPU overnight runs |
| **`qwen2.5-7b`** | `qwen2.5:7b` | Dense 7B | ~5–6 GB Q4_K_M (**100% inside 16 GB VRAM**) | ~1.5s / msg | Maximum throughput on 50k+ candidate runs |

### Plain-English Note on MoE (`35B-A3B`) With 16 GB VRAM + 64 GB RAM
- **Memory follows the `35B` total; speed follows the `3B` active.**
- Because only 3B parameters fire per token, spilling ~5–7 GB of inactive experts into your fast 64 GB system RAM stays surprisingly brisk (~25–40 tok/s) — *unlike* a dense 32B model which crawls when spilled.
- **Thinking mode is disabled by default (`think: false`):** Qwen 3.5 / 3.6 / 4 35B-A3B enable long chain-of-thought reasoning by default, which can slow bulk JSON extraction by 4×. Our `extract_llm.py` automatically sends `think: false` (and strips any `<think>...</think>` blocks) unless you explicitly pass `--think`.

---

## 3. Realistic Full-Run Time Estimates (16 GB VRAM / 64 GB RAM)

Using our real pilot filter rate (**~11%** of raw messages become Stage-B candidates):

| Raw Subreddit Messages | Stage-B Candidates (~11%) | `qwen2.5-7b` (~1.5s) | `qwen2.5-14b` / `qwen3.6-35b-a3b` (~3.0s) | `qwen4-35b-a3b` (~3.5s) | External Cost |
|---:|---:|---:|---:|---:|---:|
| **5,530** *(pilot)* | ~600 | **~15 min** | **~30 min** | **~35 min** | **£0.00** |
| **50,000** *(~1 year)* | ~5,500 | **~2.3 hrs** | **~4.6 hrs** | **~5.3 hrs** | **£0.00** |
| **250,000** *(multi-year)* | ~27,500 | **~11.5 hrs** | **~23 hrs** | **~27 hrs** | **£0.00** |

*Every message is checkpointed immediately to DuckDB (`llm_extractions` table) — press `Ctrl+C` anytime, shut down Windows, and resume cleanly the next evening.*

---

## 4. Step-by-Step Commands (Copy & Paste)

### Step 1: Pull your chosen Qwen model in Ollama
```powershell
# Example A: Qwen4 35B-A3B (requires Ollama 0.40.21+)
ollama pull qwen4:35b-a3b

# Example B: Qwen3.6 or Qwen3.5 35B-A3B
ollama pull qwen3.6:35b-a3b
ollama pull qwen3.5:35b-a3b

# Example C: Dense 14B (fits 100% in 16 GB VRAM)
ollama pull qwen2.5:14b
```

### Step 2: Inspect presets & dry-run candidate count (calls nothing)
```powershell
reddit-research extract-llm --list-models
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b --dry-run
```

### Step 3: Smoke-test 50 messages first, then run & apply
```powershell
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b --limit 50
reddit-research extract-llm --subreddit biohacking --model qwen4-35b-a3b
reddit-research apply-llm --subreddit biohacking --model qwen4-35b-a3b

# Regenerate Markdown reports & interactive HTML dashboard with Qwen's upgraded data!
reddit-research analyze --subreddit biohacking --out reports\qwen_biohacking.md
reddit-research dashboard --subreddits biohacking Biohackers --out reports\dashboard_qwen.html
```

### Alternative: Use Magnitude Instead of Ollama
With [Magnitude](https://magnitude.dev) running, add `--engine magnitude`. It defaults to the `magnitude-qwen4-35b-a3b` alias (your LM Studio Qwen4 35B-A3B):
```powershell
reddit-research extract-llm --subreddit biohacking --engine magnitude --limit 50
reddit-research apply-llm --subreddit biohacking --model magnitude-qwen4-35b-a3b
```
For another model, pass its exact ID from `http://127.0.0.1:10100/inference/v1/models` to `--model`, and use the same ID with `apply-llm`. Results are cached per model, so Magnitude runs do not reuse Ollama results.

If you ran `apply-llm` before side effects were linked to products, run it again with the same `--model`. It reuses the cached results, so nothing is sent to the model.

### After editing the dictionaries

Run `extract` and then `apply-llm` again, in that order (`extract` rebuilds the tables that `apply-llm` updates). The LLM's saved answers are matched against the new words without rerunning the model.

Put a word under `llm_aliases` instead of `aliases` when it is too ambiguous to search for in ordinary posts, such as "test" or "burning". It is then used only on the LLM's answers, and only when it is the whole phrase. Products that only the LLM recognised are added to `product_mentions` with `match_source = 'llm'`.

### Sending Several Messages at Once
`--workers N` sends N messages to the engine at a time. Magnitude defaults to 4 and Ollama to 1 (not benchmarked). Measured with Qwen4 35B-A3B on Magnitude (RX 9070 XT, the same 100 messages):

| Workers | Seconds per message | Slowest message |
|---:|---:|---:|
| 1 | 4.0-4.3 | 13s |
| 2 | 3.6 | 28s |
| **4** | **2.9** | 43s |
| 8 | 4.2 | 99s (close to the 120s limit) |

### Progress Dots
`extract-llm` prints one dot per 25 messages attempted (including failures), and a status line with failures, speed and time left every 10 dots. Change this with `--dot-every 100`, or turn it off with `--dot-every 0`.

---

## 5. Built-In Spend Safety Guardrail

`extract_llm.py` enforces a hard check: **it refuses any endpoint outside `localhost` / `127.0.0.1` / private LAN IPs (`192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`)** unless you deliberately pass `--allow-remote`.

Magnitude can itself be configured with paid remote providers, so on Magnitude endpoints only model IDs starting `local:` or `hf:` are accepted unless you pass `--allow-remote`.
