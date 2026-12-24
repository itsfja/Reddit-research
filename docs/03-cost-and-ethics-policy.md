# 03 — Cost, Privacy & Ethics Policy

## 1. Strict Zero-Cost Policy

> **Rule set by project owner (`itsfja`):**  
> *No cost other than conversational token usage is authorised without being explicitly requested and approved beforehand.*

### What costs £0 (Pre-approved)
- Public GitHub repository hosting (`itsfja/Reddit-research`).
- Free public Reddit archives (**Arctic Shift API**; see [05 — Data Sources & Costs](05-data-sources-and-costs.md) for current archive status).
- Free, open-source Python packages (`duckdb`, `pydantic`, `pyyaml`, `pytest`, etc.).
- Local computation on the development VM or the owner's own hardware (e.g., local rule extraction, DuckDB SQL queries, or—if ever chosen later—self-hosted open-weights models on the owner's own Proxmox/GPU machine).

### What requires explicit written approval BEFORE any use
- Any paid cloud LLM API calls (OpenAI, Anthropic, Google Gemini API, Mistral API, etc.).
- Any paid cloud servers, storage buckets, or managed databases.
- Any paid Reddit commercial API tier or third-party scraping service.

If we ever want to propose a paid step (for example, running a Batch LLM pass over filtered comments for higher extraction accuracy), we must first present:
1. Exact estimated item count,
2. Estimated total cost in £/\$ (with a hard spend cap), and
3. Expected accuracy gain vs. the free baseline,

and wait for explicit approval before making a single paid API call.

---

## 2. Budget & Spend Ledger

| Date | Item | Provider | Authorised? | Cost |
|---|---|---|---|---|
| 2026-12-15 | Repository scaffolding, docs, Arctic Shift pilot fetcher, DuckDB & local rule extractor | Local / Open Source / Arctic Shift | Pre-approved (£0) | **£0.00** |
| 2026-12-15 | Phase 1 dual-subreddit 4-month pilot (`r/biohacking` + `r/Biohackers`, 5,530 usable messages), dosage consensus/convergence engine, and accuracy audit | Local / Open Source / Arctic Shift | Pre-approved (£0) | **£0.00** |
| 2026-12-22 | LLM extraction of `r/Biohackers` (116,994 messages answered), including a 300-message test. Message text only; IDs left out and `u/` names masked | DeepSeek API (`deepseek-flash`) | Approved by owner in three steps (limits $0.25, $20 and $1.50) | **$14.76** |
| 2026-12-22 | Re-read of the 4,763 `r/Biohackers` messages over 1,800 characters, which the first run had cut short | DeepSeek API (`deepseek-flash`) | Approved by owner (limit $3) | **$1.17** |

---

## 3. Privacy & Data Hygiene

Reddit posts in biohacking communities contain sensitive, self-disclosed health information (medications, mental health symptoms, dosages, lab results). Even though the posts are public:

1. **Pseudonymise usernames immediately on download:**  
   `fetch.py` replaces every username with an ID made with **HMAC-SHA256 and a random secret key** (`author_hash`) before saving. Without the key, the ID cannot be reversed by trying known usernames. The key is created once by `reddit-research secure-ids` and lives in your user folder (`~/.reddit-research/author_key`), outside the repository and the data folder. Downloads stop if it is missing.
   - **Back up the key privately, and not next to your database backups.** If it is lost, new downloads cannot be matched to existing users.
   - **This is pseudonymisation, not anonymisation.** The local database also holds post text and Reddit message IDs, which can lead back to the original post and its author, so keep it private.
2. **Never commit raw Reddit data to GitHub:**  
   `data/raw/`, `data/db/`, `*.jsonl`, and `*.duckdb` are strictly `.gitignore`d. Only code, configuration dictionaries, documentation, and **aggregated, anonymised statistics** (never raw post dumps or identifying quotes) belong in this repository.
   - **Hide small groups:** published figures must cover at least 5 people. Reports and dashboards do this by default, so do not publish any made with a lower `--min-users` or `--min-dose-users`.
3. **Respect polite rate limits:**  
   Arctic Shift is a community-funded free service. Our fetcher uses a descriptive `User-Agent`, polite pacing between requests, and exponential backoff on rate-limit responses so we never abuse it.
4. **Honest interpretation of findings:**  
   All reports explicitly state that Reddit data represents *self-reported community signals*, not medical advice or clinical incidence rates.
