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

---

## 3. Privacy & Data Hygiene

Reddit posts in biohacking communities contain sensitive, self-disclosed health information (medications, mental health symptoms, dosages, lab results). Even though the posts are public:

1. **Pseudonymise usernames immediately on download:**  
   `fetch.py` replaces every `author` string with a **pseudonymised keyed/salted SHA-256 hash** (`author_hash`) before saving locally. Real Reddit usernames are never stored in our database or reports. Because low-entropy usernames can be brute-forced if the salt is known (tracked in issue `#25`), this is **pseudonymisation**, not mathematically irreversible anonymisation — do not treat the local database as anonymous. *(The `REDDIT_RESEARCH_HASH_SALT` rotation is deferred until the active backfill finishes so user IDs remain consistent across months.)*
2. **Never commit raw Reddit data to GitHub:**  
   `data/raw/`, `data/db/`, `*.jsonl`, and `*.duckdb` are strictly `.gitignore`d. Only code, configuration dictionaries, documentation, and **aggregated, anonymised statistics** (never raw post dumps or identifying quotes) belong in this repository.
3. **Respect polite rate limits:**  
   Arctic Shift is a community-funded free service. Our fetcher uses a descriptive `User-Agent`, polite pacing between requests, and exponential backoff on rate-limit responses so we never abuse it.
4. **Honest interpretation of findings:**  
   All reports explicitly state that Reddit data represents *self-reported community signals*, not medical advice or clinical incidence rates.
