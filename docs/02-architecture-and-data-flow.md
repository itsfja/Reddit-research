# 02 — Architecture & Data Flow

This document shows exactly how data moves from Reddit into your final Markdown report, where every file lives, and what tables exist in the local database.

---

## 1. End-to-End Pipeline Diagram

```mermaid
flowchart TD
    A["Arctic Shift Public Archive (Free)"] -->|"1. fetch.py (rate-limited, resumable)"| B["Local Raw Files: data/raw/<subreddit>/*.jsonl"]
    B -->|"Usernames hashed on ingestion (SHA-256)"| C["2. store.py -> DuckDB: data/db/reddit_research.duckdb"]
    C -->|"Joins comments to parent post + parent comment"| D["Clean Thread-Context View"]
    E["Editable Dictionaries: config/products.yaml & config/symptoms.yaml"] --> F["3. extract_rules.py (100% Free Local Engine)"]
    D --> F
    F -->|"Writes structured records into DuckDB"| G["mentions & side_effects tables"]
    G -->|"4. analyze.py (User-deduplicated stats & ROR)"| H["Anonymised Report: reports/<name>.md"]
```

---

## 2. Module-by-Module Breakdown

| File | Responsibility | External Cost |
|---|---|---|
| `src/reddit_research/config.py` | Central settings: file paths, polite request delays, per-run safety caps, and the location of the private username key. | £0 |
| `src/reddit_research/author_ids.py` | Turns usernames into IDs using your private key, and converts data downloaded before the key existed (`secure-ids`). | £0 |
| `src/reddit_research/fetch.py` | Downloads posts and comments from Arctic Shift in time windows, respects rate limits & backoff on `429`/`422`, strips raw usernames into `author_hash`, and saves resumable `.jsonl` files. | £0 |
| `src/reddit_research/store.py` | Loads `.jsonl` files into DuckDB (`posts` and `comments` tables), removes bots & `[deleted]`/`[removed]` items, deduplicates by Reddit ID, and builds a `messages_with_context` SQL view that attaches each comment's post title and parent text. | £0 |
| `src/reddit_research/extract_rules.py` | Reads `config/products.yaml` and `config/symptoms.yaml`, scans every message + context, detects product aliases (mapping to `compound` + `form`), extracts dosages (`200 mg`), timing (`before bed`), `experience_type` (`first_hand` / `question` / `other`), negations (`no side effects`, `didn't cause`), and symptom mentions. Writes results into DuckDB. | £0 |
| `src/reddit_research/analyze.py` | Runs SQL aggregations in DuckDB: top products, chemical form breakdowns, common stacks (co-occurrence pairs), typical dosage patterns, and user-deduplicated Reporting Odds Ratios (ROR) for `(product, symptom)` pairs, comparing users with similar message counts. Outputs a clean Markdown report. | £0 |
| `src/reddit_research/cli.py` | Friendly command-line wrapper (`fetch`, `load`, `extract`, `analyze`, `run-pilot`). | £0 |

---

## 3. Database Schema (DuckDB)

All local data is stored in a single file: `data/db/reddit_research.duckdb` (gitignored so raw Reddit text never gets pushed to GitHub).

### Table: `posts`
| Column | Type | Purpose |
|---|---|---|
| `id` | `VARCHAR` (PK) | Reddit post ID (e.g., `1abc2de`) |
| `subreddit` | `VARCHAR` | Lowercase subreddit name (e.g., `biohacking`) |
| `author_hash` | `VARCHAR` | One-way SHA-256 hash of username (or `DELETED`) |
| `created_utc` | `BIGINT` | Unix timestamp (seconds) |
| `title` | `VARCHAR` | Post headline |
| `selftext` | `VARCHAR` | Post body text |
| `score` | `INTEGER` | Net upvotes at archive time |
| `num_comments` | `INTEGER` | Comment count at archive time |

### Table: `comments`
| Column | Type | Purpose |
|---|---|---|
| `id` | `VARCHAR` (PK) | Reddit comment ID |
| `subreddit` | `VARCHAR` | Lowercase subreddit name |
| `link_id` | `VARCHAR` | Parent post ID (stripped of `t3_` prefix) |
| `parent_id` | `VARCHAR` | Direct parent ID (either `t3_<post>` or `t1_<comment>`) |
| `author_hash` | `VARCHAR` | One-way SHA-256 hash of username |
| `created_utc` | `BIGINT` | Unix timestamp (seconds) |
| `body` | `VARCHAR` | Comment text |
| `score` | `INTEGER` | Net upvotes at archive time |

### Table: `product_mentions`
| Column | Type | Purpose |
|---|---|---|
| `message_id` | `VARCHAR` | Post or comment ID |
| `message_type` | `VARCHAR` | `post` or `comment` |
| `subreddit` | `VARCHAR` | Subreddit name |
| `author_hash` | `VARCHAR` | Keyed user ID (for deduplication) |
| `created_utc` | `BIGINT` | Timestamp |
| `compound` | `VARCHAR` | Canonical parent ingredient (e.g., `magnesium`) |
| `product_form` | `VARCHAR` | Specific form if mentioned (e.g., `magnesium_glycinate`) |
| `matched_alias` | `VARCHAR` | Exact text matched (e.g., `mag glycinate`) |
| `match_source` | `VARCHAR` | `direct` (in the message itself) or `context` (inherited from post title) |
| `experience_type` | `VARCHAR` | `first_hand`, `question`, or `general` |
| `doses_json` | `VARCHAR` | Extracted dosage strings (e.g., `["200 mg"]`) |
| `timings_json` | `VARCHAR` | Extracted timing hints (e.g., `["before bed"]`) |
| `stack_size` | `INTEGER` | How many distinct compounds were mentioned in this message |

### Table: `symptom_mentions`
| Column | Type | Purpose |
|---|---|---|
| `message_id` | `VARCHAR` | Post or comment ID |
| `subreddit` | `VARCHAR` | Subreddit name |
| `author_hash` | `VARCHAR` | Keyed user ID |
| `created_utc` | `BIGINT` | Timestamp |
| `symptom` | `VARCHAR` | Canonical symptom/outcome (e.g., `insomnia`, `anhedonia`) |
| `polarity` | `VARCHAR` | `side_effect` or `benefit` |
| `negated` | `BOOLEAN` | `true` if text said *"no insomnia"* / *"didn't cause anxiety"* |
| `matched_alias` | `VARCHAR` | Exact phrase matched |
| `experience_type` | `VARCHAR` | `first_hand`, `question`, or `general` |
| `compound` | `VARCHAR` | Product the local LLM linked this symptom to. Empty for rule-extracted rows, which are not linked to a product |

---

## 4. Why This Scales Cleanly From Pilot → Full Archive

- **Pilot (a few days or weeks):** Downloads in seconds, runs on a laptop or small VM, takes a few megabytes of disk.
- **Full history (hundreds of thousands of comments):**
  - `fetch.py` saves progress incrementally by timestamp (`before` cursor), so if it stops halfway, it picks up cleanly without re-downloading.
  - DuckDB handles millions of rows in a few seconds on a single CPU with < 2 GB RAM.
  - If we later add an optional AI extraction step (Phase 2), it plugs directly into the same `messages_with_context` view and writes into the exact same structured tables — no rewrite required.
