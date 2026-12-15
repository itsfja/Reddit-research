"""100% free local rule & lexicon extractor for products, usage, and symptoms.

How this works (plain English):
1. Reads your editable dictionaries (`config/products.yaml` and `config/symptoms.yaml`).
2. Scans every post and comment for product names (including specific chemical
   forms like `magnesium_glycinate`), dosage patterns (`200 mg`, `5000 iu`),
   timing hints (`before bed`, `empty stomach`), and symptom/outcome phrases.
3. Checks whether the message sounds like a first-hand experience (`I took...`,
   `gave me...`), a question (`anyone tried...?`), or general discussion.
4. Checks for simple negation phrases right before a symptom (`no insomnia`,
   `didn't cause anxiety`) so "no side effects" doesn't get miscounted as a
   side effect.
5. If a comment mentions no product directly, peeks at the parent post title
   (`match_source='context'`) so replies like "200mg gave me insomnia" still
   link back to the product being discussed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import Settings
from .store import connect_db


@dataclass(frozen=True)
class ProductPattern:
    compound: str
    product_form: str | None
    alias: str
    regex: re.Pattern[str]


@dataclass(frozen=True)
class SymptomPattern:
    symptom: str
    polarity: str
    alias: str
    regex: re.Pattern[str]


@dataclass
class ExtractionSummary:
    subreddit: str
    messages_scanned: int
    product_mentions_written: int
    symptom_mentions_written: int


# Dosage pattern: matches e.g. "200mg", "200 mg", "5,000 IU", "2.5 g", "500mcg", "10 ml"
DOSE_REGEX = re.compile(
    r"(?<![a-z0-9])(\d+(?:[.,]\d+)?(?:\s*-\s*\d+(?:[.,]\d+)?)?\s*(?:mg|mcg|ug|µg|g|grams?|iu|ml|drops?|caps?(?:ules?)?|pills?))(?![a-z0-9])",
    re.IGNORECASE,
)

# Common usage timing & frequency patterns
TIMING_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("before_bed", re.compile(r"\b(?:before bed|at night|bedtime|before sleep|at bedtime)\b", re.I)),
    ("morning", re.compile(r"\b(?:in the morning|every morning|first thing|upon waking|in the am)\b", re.I)),
    ("with_food", re.compile(r"\b(?:with food|with a meal|with meals|with dinner|with breakfast|with fat)\b", re.I)),
    ("empty_stomach", re.compile(r"\b(?:empty stomach|fasted|while fasting)\b", re.I)),
    ("daily", re.compile(r"\b(?:every day|everyday|daily|once a day|twice a day|twice daily)\b", re.I)),
    ("cycled", re.compile(r"\b(?:cycle|cycling|5 days on|days off|every other day|eod)\b", re.I)),
    ("pre_workout", re.compile(r"\b(?:pre-?workout|before working out|before training|before the gym)\b", re.I)),
]

# Heuristic signals for first-hand experience vs. question vs. general discussion
FIRST_HAND_REGEX = re.compile(
    r"\b(?:i take|i took|i've been taking|i have been taking|i started|i tried|"
    r"i use|i'm taking|i am taking|my stack|gave me|gives me|made me|makes me|"
    r"helped me|worked for me|for me it|personally i|i noticed|i experienced|"
    r"i stopped taking|when i stopped|after taking|been on it|been using)\b",
    re.IGNORECASE,
)

QUESTION_REGEX = re.compile(
    r"(?:\?\s*$|^\s*(?:has anyone|does anyone|anyone tried|should i|would you|what is the best|is it safe))",
    re.IGNORECASE | re.MULTILINE,
)

# Negation cues checked in the ~40 characters immediately before a symptom phrase
NEGATION_REGEX = re.compile(
    r"\b(?:no|not|never|zero|without|didn't|did not|doesn't|does not|don't|do not|"
    r"haven't|have not|hasn't|has not|cured my|fixed my|eliminated my|relieved my|stopped my|helps? with|for my)\b",
    re.IGNORECASE,
)


def _compile_alias(alias: str) -> re.Pattern[str]:
    """Compile a case-insensitive whole-token regex that safely handles `+` and `-`."""
    escaped = re.escape(alias.strip())
    return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)


def load_product_patterns(path: Path) -> list[ProductPattern]:
    """Load product & chemical-form regexes (most specific aliases first)."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    patterns: list[ProductPattern] = []
    for entry in raw.get("products", []):
        compound = str(entry["compound"]).strip().lower()
        for form_name, form_aliases in (entry.get("forms") or {}).items():
            for alias in form_aliases:
                patterns.append(
                    ProductPattern(
                        compound=compound,
                        product_form=str(form_name).strip().lower(),
                        alias=str(alias),
                        regex=_compile_alias(str(alias)),
                    )
                )
        for alias in entry.get("aliases", []):
            patterns.append(
                ProductPattern(
                    compound=compound,
                    product_form=None,
                    alias=str(alias),
                    regex=_compile_alias(str(alias)),
                )
            )
    # Longest / most specific aliases first so "magnesium glycinate" beats "magnesium"
    patterns.sort(key=lambda p: (p.product_form is None, -len(p.alias)))
    return patterns


def load_symptom_patterns(path: Path) -> list[SymptomPattern]:
    """Load canonical side-effect and benefit regexes."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    patterns: list[SymptomPattern] = []
    for entry in raw.get("symptoms", []):
        symptom = str(entry["symptom"]).strip().lower()
        polarity = str(entry.get("polarity", "side_effect")).strip().lower()
        for alias in entry.get("aliases", []):
            patterns.append(
                SymptomPattern(
                    symptom=symptom,
                    polarity=polarity,
                    alias=str(alias),
                    regex=_compile_alias(str(alias)),
                )
            )
    patterns.sort(key=lambda p: -len(p.alias))
    return patterns


def classify_experience(text: str) -> str:
    """Classify a message as first_hand, question, or general."""
    has_first_hand = bool(FIRST_HAND_REGEX.search(text))
    if has_first_hand:
        return "first_hand"
    if QUESTION_REGEX.search(text):
        return "question"
    return "general"


def extract_doses(text: str) -> list[str]:
    """Extract normalised dosage strings (e.g. '200 mg', '5000 iu')."""
    seen: list[str] = []
    for m in DOSE_REGEX.finditer(text):
        norm = re.sub(r"\s+", " ", m.group(1).strip().lower())
        if norm not in seen:
            seen.append(norm)
    return seen


def extract_timings(text: str) -> list[str]:
    """Extract canonical timing/frequency tags."""
    return [label for label, rx in TIMING_PATTERNS if rx.search(text)]


def match_products(
    text: str, patterns: list[ProductPattern]
) -> list[tuple[str, str | None, str]]:
    """Return deduplicated (compound, product_form, matched_alias) tuples for text."""
    # Keep best match per compound (preferring a specific chemical form over generic)
    best_by_compound: dict[str, tuple[str | None, str]] = {}
    for pat in patterns:
        if pat.regex.search(text):
            existing = best_by_compound.get(pat.compound)
            if existing is None:
                best_by_compound[pat.compound] = (pat.product_form, pat.alias)
            elif existing[0] is None and pat.product_form is not None:
                best_by_compound[pat.compound] = (pat.product_form, pat.alias)
    return [(comp, form, alias) for comp, (form, alias) in best_by_compound.items()]


def match_symptoms(
    text: str, patterns: list[SymptomPattern]
) -> list[tuple[str, str, bool, str]]:
    """Return deduplicated (symptom, polarity, negated, matched_alias) tuples."""
    found: dict[str, tuple[str, bool, str]] = {}
    for pat in patterns:
        if pat.symptom in found:
            continue
        m = pat.regex.search(text)
        if not m:
            continue
        # Look at the preceding ~40 characters (within the same sentence/clause)
        window_start = max(0, m.start() - 40)
        prefix = text[window_start : m.start()]
        # Don't cross sentence boundaries for negation checks
        for sep in (".", "!", "?", "\n"):
            if sep in prefix:
                prefix = prefix.rsplit(sep, 1)[-1]
        negated = bool(NEGATION_REGEX.search(prefix))
        found[pat.symptom] = (pat.polarity, negated, pat.alias)
    return [(sym, pol, neg, alias) for sym, (pol, neg, alias) in found.items()]


def run_extraction(subreddit: str, settings: Settings) -> ExtractionSummary:
    """Run rule-based extraction over all loaded messages for a subreddit."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    product_patterns = load_product_patterns(settings.config_dir / "products.yaml")
    symptom_patterns = load_symptom_patterns(settings.config_dir / "symptoms.yaml")

    conn = connect_db(settings)
    try:
        # Clear prior extractions for this subreddit so re-runs are idempotent
        conn.execute("DELETE FROM product_mentions WHERE subreddit = ?", [sub_clean])
        conn.execute("DELETE FROM symptom_mentions WHERE subreddit = ?", [sub_clean])

        rows = conn.execute(
            """
            SELECT message_id, message_type, subreddit, author_hash, created_utc, text, context_text
            FROM messages_with_context
            WHERE subreddit = ?
            """,
            [sub_clean],
        ).fetchall()

        product_rows: list[tuple[Any, ...]] = []
        symptom_rows: list[tuple[Any, ...]] = []

        for msg_id, msg_type, sub, author_hash, created_utc, text, context_text in rows:
            exp_type = classify_experience(text)
            doses = extract_doses(text)
            timings = extract_timings(text)

            direct_products = match_products(text, product_patterns)
            match_source = "direct"
            products = direct_products

            # If a comment didn't name a product directly, inherit from parent post title/comment
            if not products and context_text:
                products = match_products(context_text, product_patterns)
                match_source = "context"

            stack_size = len(products)
            doses_json = json.dumps(doses)
            timings_json = json.dumps(timings)

            for compound, product_form, alias in products:
                product_rows.append(
                    (
                        msg_id,
                        msg_type,
                        sub,
                        author_hash,
                        created_utc,
                        compound,
                        product_form,
                        alias,
                        match_source,
                        exp_type,
                        doses_json,
                        timings_json,
                        stack_size,
                    )
                )

            # Only store symptom matches when at least one product is present (direct or context)
            if products:
                for symptom, polarity, negated, alias in match_symptoms(text, symptom_patterns):
                    symptom_rows.append(
                        (
                            msg_id,
                            msg_type,
                            sub,
                            author_hash,
                            created_utc,
                            symptom,
                            polarity,
                            negated,
                            alias,
                            exp_type,
                        )
                    )

        if product_rows:
            conn.executemany(
                """
                INSERT INTO product_mentions (
                    message_id, message_type, subreddit, author_hash, created_utc,
                    compound, product_form, matched_alias, match_source, experience_type,
                    doses_json, timings_json, stack_size
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                product_rows,
            )

        if symptom_rows:
            conn.executemany(
                """
                INSERT INTO symptom_mentions (
                    message_id, message_type, subreddit, author_hash, created_utc,
                    symptom, polarity, negated, matched_alias, experience_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                symptom_rows,
            )
    finally:
        conn.close()

    return ExtractionSummary(
        subreddit=sub_clean,
        messages_scanned=len(rows),
        product_mentions_written=len(product_rows),
        symptom_mentions_written=len(symptom_rows),
    )
