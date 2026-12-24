# 01 — Plain-English Guide ("For Idiots")

No prior coding, database, or statistics experience is assumed here. If a technical term appears anywhere in this repository, it is explained below in plain English.

---

## 1. What Are We Actually Trying to Do?

Imagine you wanted to read **every post and every comment** ever written in Reddit's biohacking community and keep a giant notebook answering three questions:

1. **What products are people taking?** (e.g., magnesium glycinate, ashwagandha, creatine, BPC-157, red light panels)
2. **How are they taking them?** (e.g., 200 mg before bed, daily, stacked with L-theanine)
3. **What side effects are they reporting?** (e.g., insomnia, vivid dreams, stomach upset, emotional numbness / anhedonia)

Reading hundreds of thousands of messages by hand would take years. This project automates that notebook in **four simple steps**:

1. **Fetch** — Download the Reddit posts and comments from a free public archive.
2. **Store** — Put them in a fast local database and glue replies back onto the conversation they belong to.
3. **Extract** — Scan each message to pull out structured facts (product name, dose, timing, side effects, and whether the writer *actually took it themselves*).
4. **Analyse** — Count unique users (not spammy repeat posts), find common product combinations ("stacks"), and calculate which side effects show up *unusually often* with a specific product.

---

## 2. Why Can't We Just Ask Reddit Directly?

Reddit's normal public API has a hard ceiling: it only lets you scroll back roughly **1,000 recent posts**. If you want months or years of history ("every message"), Reddit's standard API simply won't give it to you.

**Our free solution: Arctic Shift**  
[Arctic Shift](https://arctic-shift.photon-reddit.com/) is a community-maintained, free public archive of Reddit posts and comments (continuing the tradition of the old Pushshift archive). We verified that Arctic Shift has live data for both:
- **`r/biohacking`** (~163,000 subscribers, active since July 2021)
- **`r/Biohackers`** (~933,000 subscribers, active since November 2012)

Both are updated right up to the present day and cost **£0** to query politely.

---

## 3. Why "Thread Context" Matters So Much

Suppose someone writes this comment on Reddit:

> *"200mg before bed gave me terrible insomnia after 3 days."*

If you read that comment by itself, **you have no idea what product they are talking about!**  
You only know it's **magnesium glycinate** because the original post title above it said: *"Anyone else get wired from Magnesium Glycinate?"*

That's why Step 2 (**Store**) connects every comment to:
- Its **post title** (the thread headline), and
- Its **parent comment** (the message it directly replied to).

When Step 3 (**Extract**) reads a comment that doesn't name a product directly, it can check the parent post title so it still knows what's being discussed—while tagging that the product came from parent context so we can stay honest about confidence.

---

## 4. The Two Ways to Extract Information (and Why We Start With the Free One)

Turning messy human sentences into clean spreadsheet rows can be done in two ways:

| Method | How it works | Cost | Accuracy |
|---|---|---|---|
| **Option A: Local Rule & Dictionary Engine** *(Built right now!)* | Uses our editable word lists (`config/products.yaml` and `config/symptoms.yaml`) plus smart pattern matching for doses (`200 mg`), timing (`before bed`), and first-hand clues (`"I took"`, `"gave me"`). | **£0** (runs locally on your machine) | Good for fast baselines, mention trends, stacks, and rough side-effect signals. Can get tricked by sarcasm, complex negations (*"didn't cause insomnia"*), or unknown slang. |
| **Option B: AI / LLM Structured Extraction** *(Optional Phase 2)* | Sends filtered comments to a small AI model (either a free local model on your own GPU/Proxmox box, or a cheap cloud Batch API if explicitly approved). | **£0** if run locally on your own hardware; **paid** if using a cloud API (requires your explicit approval first). | Much higher accuracy on nuance, dosage attribution across multi-product stacks, and separating *"I took X"* from *"I heard X causes Y"*. |

**Why start with Option A?**
1. It costs **£0** and runs in seconds.
2. It lets us inspect real data immediately and see what products, slang, and spam exist in the subreddit.
3. Even if you later enable Option B (AI), Option A acts as a **free pre-filter** so you only ever send relevant messages (e.g., 15–25% of comments) instead of paying to read jokes and one-word replies!

---

## 5. How Do We Spot *Real* Side Effects Instead of Just Popular Products?

Imagine **Magnesium** is mentioned 1,000 times and **Ashwagandha** is mentioned 100 times.
- Magnesium + "headache": 20 users (2% of magnesium users)
- Ashwagandha + "anhedonia" (emotional numbness): 15 users (15% of ashwagandha users)

If you only looked at raw counts, "headache with magnesium (20)" looks bigger than "anhedonia with ashwagandha (15)" — even though headache is common everywhere and anhedonia is a massive standout signal for ashwagandha!

### The Solution: Reporting Odds Ratio (ROR)
This is the exact same basic maths drug safety agencies (like the FDA and MHRA) use to spot side-effect signals in spontaneous reports.

Think of a simple 2×2 box for one product (say **Ashwagandha**) and one symptom (say **Anhedonia**):

| | Mentions **Anhedonia** | Does NOT mention Anhedonia |
|---|---|---|
| Mentions **Ashwagandha** | `a` (both) | `b` (product only) |
| Mentions **Other products** | `c` (symptom only) | `d` (neither) |

Then:

$$\text{ROR} = \frac{a \times d}{b \times c}$$

- **ROR ≈ 1.0**: This symptom shows up with this product at the normal background rate (nothing special).
- **ROR > 2.0** (with enough unique users, e.g., at least 5+ distinct people): This symptom is reported **disproportionately often** alongside this product — a real signal worth investigating!
- **ROR < 1.0**: Reported *less* often than average with this product.

*(We also apply a tiny "+0.5" mathematical safeguard called the Haldane–Anscombe correction if any cell is zero, and we always show the raw unique-user count next to the ROR so tiny 1-person flukes don't fool you.)*

**One more step:** people who post a lot mention more products *and* more symptoms, which makes everything look linked to everything. So we only compare people who post about as often as each other, then combine the results. The reports show this fairer number as **ROR**, and the simple version above as **Raw ROR**.

---

## 6. Five Traps That Ruin Reddit Health Analysis (And How We Guard Against Them)

1. **One loud person spamming 20 comments:**  
   *Fix:* We replace each Reddit username with a code like `u2_9f3a1c...`, made with a private key, and count **unique users** per `(product, symptom)`, not raw comments.
2. **Rumours vs. real experience:**  
   *"I heard ashwagandha causes anhedonia"* is NOT a real side-effect report!  
   *Fix:* We classify messages into **first-hand** (*"I took..."*, *"gave me..."*), **question** (*"Does anyone get..."*), or **second-hand/general**, and count only **first-hand** reports as side effects. Add `--all-experiences` to `analyze`, `compare` or `dashboard` to count the rest too.
3. **Stacks (taking 8 things at once):**  
   If someone takes 8 supplements and feels anxious, you can't be sure which one caused it.  
   *Fix:* We record how many products appear in the same message (`stack_size`) so you can compare **single-product reports** against **multi-product stacks**.
4. **Chemical forms matter:**  
   Magnesium *oxide* (cheap, laxative), Magnesium *glycinate* (sleep/calming, occasionally stimulating), and Magnesium *L-threonate* (cognitive) behave very differently.  
   *Fix:* Our product dictionary maps every mention to both a **parent compound** (`magnesium`) and a **specific form** (`magnesium_glycinate`).
5. **Reddit is NOT a clinical trial:**  
   People don't go on Reddit to say *"I took Vitamin D today and felt completely normal."* They post when something works amazingly or goes badly wrong. Treat results as **community signal discovery**, never as true medical incidence percentages.

---

## 7. Jargon Glossary (Cheat Sheet)

| Term | Plain-English Meaning |
|---|---|
| **Subreddit** | A specific Reddit forum/group, like `r/biohacking` or `r/Biohackers`. |
| **Submission / Post** | The main conversation starter (has a title and optional body text). |
| **Comment** | A reply inside a post (can reply to the post or to another comment). |
| **JSONL** | "JSON Lines" — a plain text file where every single line is one Reddit post or comment. Easy to stream and resume if interrupted. |
| **DuckDB** | A free, super-fast local database that lives in a single file on disk (like a turbocharged spreadsheet you can query with SQL). No server needed. |
| **Hashing (`author_hash`)** | Running a username through a one-way mathematical blender (`SHA-256`) so `john_doe` becomes `8b3c1f...`. You can tell two comments came from the *same* person without ever storing their real username. |
| **Lexicon / Ontology** | An organised word list that knows `"mag gly"`, `"magnesium bisglycinate"`, and `"Mg glycinate"` all mean the exact same product. |
| **Stack** | Multiple supplements or interventions taken together as a routine. |
| **ROR (Reporting Odds Ratio)** | A standard pharmacovigilance score showing how much *more often than expected* a side effect appears with a specific product. |
| **CLI** | Command-Line Interface — typing a command like `reddit-research analyze ...` into your terminal. |
| **PR (Pull Request)** | A safe way on GitHub to review proposed code/docs changes before merging them into the main branch. |
