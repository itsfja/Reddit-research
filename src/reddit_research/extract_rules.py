"""100% free local rule & lexicon extractor for products, doses, regimens, and symptoms.

How this works (plain English):
1. Reads your editable dictionaries (`config/products.yaml` and `config/symptoms.yaml`).
2. Matches products and chemical forms, remembering exact text positions so
   dosages can be attributed to the *nearest* product inside multi-item stacks.
3. Parses numeric doses (`2.5 mg`, `250 mcg`, `5,000 iu`, `2-4 mg`), filters out
   vial/bottle sizes ("10mg vial", "2ml bac water") and unrelated food weights,
   and converts mass units (`mcg` <-> `mg` <-> `g`) into each compound's
   canonical unit so we can calculate real dosage consensus and convergence.
4. Extracts regimen clues: route of administration (`subq`, `oral`, `nasal`,
   `topical`, `im`, `iv`) and dosing schedule/timing (`weekly`, `twice_weekly`,
   `split_dose`, `daily`, `before_bed`, `fasted`, `cycled`, `titrating`, etc.).
5. Classifies `experience_type` (`first_hand`, `question`, `general`) and flags
   negated symptom phrases ("no nausea", "didn't cause insomnia").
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
class ProductMeta:
    compound: str
    category: str
    dose_unit: str | None
    plausible_min: float | None
    plausible_max: float | None


@dataclass(frozen=True)
class ProductPattern:
    compound: str
    category: str
    product_form: str | None
    alias: str
    regex: re.Pattern[str]


@dataclass(frozen=True)
class SymptomPattern:
    symptom: str
    polarity: str
    alias: str
    regex: re.Pattern[str]


@dataclass(frozen=True)
class ParsedDose:
    raw: str
    value: float
    unit: str  # canonical unit token: mg, mcg, g, iu, ml
    start: int
    end: int


@dataclass
class ExtractionSummary:
    subreddit: str
    messages_scanned: int
    product_mentions_written: int
    dose_events_written: int
    symptom_mentions_written: int


# Numeric dose parser supporting single values ("2.5mg", "5,000 IU") and ranges ("2-4 mg")
NUMERIC_DOSE_REGEX = re.compile(
    r"(?<![a-z0-9.])"
    r"(\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:\s*(?:-|to)\s*(\d+(?:,\d{3})*(?:\.\d+)?))?"
    r"\s*(mg|mcg|ug|µg|grams?|g|iu|ml)\b",
    re.IGNORECASE,
)

# Reject container / reconstitution / food-weight / bloodwork concentration numbers (e.g. mg/dL, ng/mL, IU/L)
NON_DOSE_FOLLOWING_REGEX = re.compile(
    r"^\s*(?:/\s*(?:dl|l\b|ml|vial|bottle|kit|kg\b|lb\b)|vials?|bottles?|kits?|packs?|tubs?|containers?|"
    r"bac\b|bacteriostatic|water|syringe|protein|carbs?|fat\b|sugar|fiber|chicken|beef|meat|oats|rice|"
    r"cholesterol|triglycerides|creatinine|glucose|hdl|ldl)\b",
    re.IGNORECASE,
)

RECONSTITUTION_NEARBY_REGEX = re.compile(
    r"(?:with\s+\d+(?:\.\d+)?\s*ml\s*bac|-\s*\d+(?:\.\d+)?\s*ml\s*bac|\b\d+(?:\.\d+)?\s*ml\s*(?:of\s+)?bac\b|"
    r"\bvial\b|\breconstitut\w*\b|\b(?:ldl|hdl|cholesterol|triglycerides|apob|creatinine|glucose|fasting insulin)\b)",
    re.IGNORECASE,
)

NON_DOSE_PRECEDING_REGEX = re.compile(
    r"(?:reconstitut\w*\s+(?:a\s+|my\s+|the\s+)?|bought\s+(?:a\s+)?|ordered\s+(?:a\s+)?|protein\s*[:=]?\s*)$",
    re.IGNORECASE,
)

# Dosing schedules, cycling, titration, and timing hints
TIMING_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("weekly", re.compile(r"\b(?:once a week|once weekly|per week|a week|every week|weekly|q7d|every 7 days)\b", re.I)),
    ("twice_weekly", re.compile(r"\b(?:twice a week|twice weekly|2x\s*(?:a\s*)?week|every 3\.5 days|e3\.5d|every 3-4 days)\b", re.I)),
    ("3x_weekly", re.compile(r"\b(?:3x\s*(?:a\s*)?week|three times a week|mwf\b|mon/?wed/?fri|monday.{0,8}wednesday.{0,8}friday)\b", re.I)),
    ("split_dose", re.compile(r"\b(?:split\s*dos(?:e|ing)|splitting\s*(?:my\s*)?dose|micro\s*dos(?:e|ing))\b", re.I)),
    ("every_other_day", re.compile(r"\b(?:every other day|eod|every 2 days)\b", re.I)),
    ("5_on_2_off", re.compile(r"\b(?:5\s*days?\s*on|5\s*on\s*2\s*off|weekdays only)\b", re.I)),
    ("daily", re.compile(r"\b(?:every day|everyday|daily|once a day|ed\b|per day|a day)\b", re.I)),
    ("twice_daily", re.compile(r"\b(?:twice a day|twice daily|2x\s*(?:a\s*)?day|bid\b|am and pm)\b", re.I)),
    ("cycled", re.compile(r"\b(?:cycle|cycling|weeks on|weeks off|washout)\b", re.I)),
    ("titrating", re.compile(r"\b(?:titrat(?:e|ing|ion)|ramping up|moved up to|bumped up to|upped\s+(?:my\s+)?dose|starting dose|maintenance dose)\b", re.I)),
    ("before_bed", re.compile(r"\b(?:before bed|at night|bedtime|before sleep|at bedtime)\b", re.I)),
    ("morning", re.compile(r"\b(?:in the morning|every morning|first thing|upon waking|in the am)\b", re.I)),
    ("with_food", re.compile(r"\b(?:with food|with a meal|with meals|with dinner|with breakfast|with fat)\b", re.I)),
    ("empty_stomach", re.compile(r"\b(?:empty stomach|fasted|while fasting)\b", re.I)),
    ("pre_workout", re.compile(r"\b(?:pre-?workout|before working out|before training|before the gym)\b", re.I)),
]

# Route of administration patterns
ROUTE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("subq", re.compile(r"\b(?:subq|sub-q|subcutaneous|sq\b|pin|pinning|pinned|inject(?:ing|ed|ion)?|insulin syringe|belly fat|abdomen)\b", re.I)),
    ("im", re.compile(r"\b(?:intramuscular|im injection|pinned im)\b", re.I)),
    ("oral", re.compile(r"\b(?:oral|orally|capsule|capsules|pill|pills|tablet|tablets|softgel|powder|gummies)\b", re.I)),
    ("sublingual", re.compile(r"\b(?:sublingual|under (?:the|my) tongue|troche|drops)\b", re.I)),
    ("nasal", re.compile(r"\b(?:nasal spray|intranasal|nasal)\b", re.I)),
    ("topical", re.compile(r"\b(?:topical|topically|cream|serum|gel|lotion|patch)\b", re.I)),
    ("iv", re.compile(r"\b(?:iv drip|iv infusion|intravenous|nad iv)\b", re.I)),
]

# Heuristic signals for first-hand experience vs. question vs. general discussion
FIRST_HAND_REGEX = re.compile(
    r"\b(?:i take|i took|i've been taking|i have been taking|i started|i tried|"
    r"i use|i'm taking|i am taking|i'm on|i am on|i pin|i pinned|i inject|i injected|"
    r"my stack|my dose|my protocol|gave me|gives me|made me|makes me|"
    r"helped me|worked for me|for me it|personally i|i noticed|i experienced|"
    r"i stopped taking|when i stopped|after taking|been on it|been using|been running)\b",
    re.IGNORECASE,
)

QUESTION_REGEX = re.compile(
    r"(?:\?\s*$|^\s*(?:has anyone|does anyone|anyone tried|should i|would you|what is the best|is it safe|how much))",
    re.IGNORECASE | re.MULTILINE,
)

# Negation & confounding-by-indication cues checked right before a symptom phrase
# (Prevents "taking Selank for anxiety", "GHK-Cu for hair growth (perimenopause hair loss)", or "no nausea"
# from counting as a side effect)
NEGATION_REGEX = re.compile(
    r"(?:\b(?:no|not|never|zero|without|didn't|did not|doesn't|does not|don't|do not|"
    r"haven't|have not|hasn't|has not|cured my|fixed my|eliminated my|relieved my|stopped my|"
    r"helps? with|help with|treat(?:ing|ment for)?|combat(?:ing)?|prevent(?:ing)?|revers(?:e|ing)|"
    r"effects? on|after i(?:'ve| have)? noticed(?:\s+some)?|"
    r"suffering from|struggling with|dealing with|taking .{0,35} for|looking into .{0,35} for|"
    r"hair growth|regrow(?:th)?|perimenopause)\b|"
    r"\bfor(?:\s+(?:my|the|severe|chronic|some))?\s*$)",
    re.IGNORECASE,
)

SYMPTOM_TRAILING_EXCLUDE_REGEX = re.compile(r"^\s*(?:meds?|medication|relief|support|stack)\b", re.IGNORECASE)

_QUOTE_TRANS = str.maketrans(
    {
        "\u2018": "'",  # left single curly quote
        "\u2019": "'",  # right single curly quote (very common on Reddit iOS/mobile!)
        "\u201c": '"',  # left double curly quote
        "\u201d": '"',  # right double curly quote
        "\u2013": "-",  # en-dash
        "\u2014": "-",  # em-dash
        "\u00a0": " ",  # non-breaking space
    }
)


def normalise_text(text: str) -> str:
    """Normalise Unicode curly quotes/apostrophes and dashes to plain ASCII."""
    return text.translate(_QUOTE_TRANS)


MASS_TO_MG: dict[str, float] = {
    "mcg": 0.001,
    "mg": 1.0,
    "g": 1000.0,
}


def _compile_alias(alias: str) -> re.Pattern[str]:
    """Compile a case-insensitive whole-token regex that safely handles `+` and `-`."""
    escaped = re.escape(alias.strip())
    return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)


def _compile_whole_phrase(alias: str) -> re.Pattern[str]:
    """Compile a regex that matches only when the alias is the entire text."""
    return re.compile(rf"\A\s*{re.escape(alias.strip())}\s*\Z", re.IGNORECASE)


def _entry_aliases(entry: dict[str, Any], for_llm: bool) -> list[tuple[str, re.Pattern[str]]]:
    """Compile an entry's `aliases`, plus its whole-phrase `llm_aliases` when matching LLM answers."""
    compiled = [(str(a), _compile_alias(str(a))) for a in entry.get("aliases") or []]
    if for_llm:
        compiled += [(str(a), _compile_whole_phrase(str(a))) for a in entry.get("llm_aliases") or []]
    return compiled


def load_product_catalog(
    path: Path, *, for_llm: bool = False
) -> tuple[list[ProductPattern], dict[str, ProductMeta]]:
    """Load product & chemical-form regexes plus canonical dose metadata.

    Pass `for_llm=True` only when matching the local LLM's answers: it adds the `llm_aliases`,
    which are too ambiguous to search for in raw posts.
    """
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    patterns: list[ProductPattern] = []
    meta_map: dict[str, ProductMeta] = {}

    for entry in raw.get("products", []):
        compound = str(entry["compound"]).strip().lower()
        category = str(entry.get("category", "other")).strip().lower()
        dose_unit = entry.get("dose_unit")
        if dose_unit is not None:
            dose_unit = str(dose_unit).strip().lower()
        prange = entry.get("plausible_range")
        p_min = float(prange[0]) if isinstance(prange, list) and len(prange) == 2 else None
        p_max = float(prange[1]) if isinstance(prange, list) and len(prange) == 2 else None

        meta_map[compound] = ProductMeta(
            compound=compound,
            category=category,
            dose_unit=dose_unit,
            plausible_min=p_min,
            plausible_max=p_max,
        )

        for form_name, form_aliases in (entry.get("forms") or {}).items():
            for alias in form_aliases:
                patterns.append(
                    ProductPattern(
                        compound=compound,
                        category=category,
                        product_form=str(form_name).strip().lower(),
                        alias=str(alias),
                        regex=_compile_alias(str(alias)),
                    )
                )
        for alias, regex in _entry_aliases(entry, for_llm):
            patterns.append(
                ProductPattern(
                    compound=compound,
                    category=category,
                    product_form=None,
                    alias=alias,
                    regex=regex,
                )
            )
    patterns.sort(key=lambda p: (p.product_form is None, -len(p.alias)))
    return patterns, meta_map


def load_product_patterns(path: Path) -> list[ProductPattern]:
    """Backwards-compatible helper returning compiled product patterns."""
    patterns, _ = load_product_catalog(path)
    return patterns


def load_symptom_patterns(path: Path, *, for_llm: bool = False) -> list[SymptomPattern]:
    """Load canonical side-effect and benefit regexes (see `load_product_catalog` for `for_llm`)."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    patterns: list[SymptomPattern] = []
    for entry in raw.get("symptoms", []):
        symptom = str(entry["symptom"]).strip().lower()
        polarity = str(entry.get("polarity", "side_effect")).strip().lower()
        for alias, regex in _entry_aliases(entry, for_llm):
            patterns.append(
                SymptomPattern(
                    symptom=symptom,
                    polarity=polarity,
                    alias=alias,
                    regex=regex,
                )
            )
    patterns.sort(key=lambda p: -len(p.alias))
    return patterns


def classify_experience(text: str) -> str:
    """Classify a message as question, first_hand, or general.

    Priority order:
    1. ``question`` — questions (e.g. "What dose should I take?") often contain
       first-hand substrings like "I take", so check question patterns first.
    2. ``first_hand`` — personal-experience statements.
    3. ``general`` — everything else.
    """
    clean = normalise_text(text)
    if QUESTION_REGEX.search(clean):
        return "question"
    if FIRST_HAND_REGEX.search(clean):
        return "first_hand"
    return "general"


def _normalise_unit(unit_raw: str) -> str:
    u = unit_raw.strip().lower()
    if u in {"ug", "µg", "mcg"}:
        return "mcg"
    if u in {"gram", "grams", "g"}:
        return "g"
    return u


def convert_dose_unit(value: float, from_unit: str, target_unit: str | None) -> tuple[float, str] | None:
    """Convert a parsed dose into the compound's canonical unit when compatible."""
    if not target_unit or from_unit == target_unit:
        return value, from_unit
    if from_unit in MASS_TO_MG and target_unit in MASS_TO_MG:
        in_mg = value * MASS_TO_MG[from_unit]
        return in_mg / MASS_TO_MG[target_unit], target_unit
    # Incompatible units (e.g., `ml` reconstitution volume for an `mg` peptide)
    return None


def parse_doses(text: str) -> list[ParsedDose]:
    """Extract numeric doses while rejecting vial sizes, reconstitution volumes, and food weights."""
    clean = normalise_text(text)
    results: list[ParsedDose] = []
    for m in NUMERIC_DOSE_REGEX.finditer(clean):
        trailing = clean[m.end() : m.end() + 30]
        if NON_DOSE_FOLLOWING_REGEX.search(trailing):
            continue
        leading = clean[max(0, m.start() - 35) : m.start()]
        if NON_DOSE_PRECEDING_REGEX.search(leading):
            continue
        nearby = clean[max(0, m.start() - 25) : min(len(clean), m.end() + 35)]
        if RECONSTITUTION_NEARBY_REGEX.search(nearby):
            continue

        val1 = float(m.group(1).replace(",", ""))
        val2_str = m.group(2)
        value = (val1 + float(val2_str.replace(",", ""))) / 2.0 if val2_str else val1
        if value <= 0:
            continue
        unit = _normalise_unit(m.group(3))
        raw = re.sub(r"\s+", " ", m.group(0).strip().lower())
        results.append(ParsedDose(raw=raw, value=value, unit=unit, start=m.start(), end=m.end()))
    return results


def extract_doses(text: str) -> list[str]:
    """Return deduplicated raw dose strings extracted from text."""
    seen: list[str] = []
    for d in parse_doses(text):
        if d.raw not in seen:
            seen.append(d.raw)
    return seen


def extract_timings(text: str) -> list[str]:
    """Extract canonical schedule, frequency, and timing tags."""
    clean = normalise_text(text)
    return [label for label, rx in TIMING_PATTERNS if rx.search(clean)]


def extract_routes(text: str) -> list[str]:
    """Extract canonical route-of-administration tags (subq, oral, nasal, etc.)."""
    clean = normalise_text(text)
    return [label for label, rx in ROUTE_PATTERNS if rx.search(clean)]


def match_products_with_spans(
    text: str, patterns: list[ProductPattern]
) -> tuple[list[tuple[str, str, str | None, str]], list[tuple[str, int, int]]]:
    """Return deduplicated products AND all character spans where each compound appeared."""
    clean = normalise_text(text)
    best_by_compound: dict[str, tuple[str, str | None, str]] = {}
    spans: list[tuple[str, int, int]] = []

    for pat in patterns:
        found_any = False
        for m in pat.regex.finditer(clean):
            found_any = True
            spans.append((pat.compound, m.start(), m.end()))
        if found_any:
            existing = best_by_compound.get(pat.compound)
            if existing is None:
                best_by_compound[pat.compound] = (pat.category, pat.product_form, pat.alias)
            elif existing[1] is None and pat.product_form is not None:
                best_by_compound[pat.compound] = (pat.category, pat.product_form, pat.alias)

    deduped = [(comp, cat, form, alias) for comp, (cat, form, alias) in best_by_compound.items()]
    return deduped, spans


def match_products(
    text: str, patterns: list[ProductPattern]
) -> list[tuple[str, str | None, str]]:
    """Backwards-compatible helper returning (compound, product_form, matched_alias)."""
    deduped, _ = match_products_with_spans(text, patterns)
    return [(comp, form, alias) for comp, _, form, alias in deduped]


def attribute_doses(
    parsed_doses: list[ParsedDose],
    products: list[tuple[str, str, str | None, str]],
    product_spans: list[tuple[str, int, int]],
    match_source: str,
    meta_map: dict[str, ProductMeta],
    max_proximity_chars: int = 55,
) -> list[tuple[str, float, str, str, str]]:
    """Link numeric doses cleanly to compounds, converting units & enforcing plausible ranges.

    Returns list of (compound, normalized_value, normalized_unit, raw_dose, attribution).
    """
    if not parsed_doses or not products:
        return []

    attributed: list[tuple[str, float, str, str, str]] = []
    seen_keys: set[tuple[str, float, str]] = set()

    for dose in parsed_doses:
        target_compound: str | None = None
        attribution = "single_product"

        if len(products) == 1:
            target_compound = products[0][0]
            attribution = "single_product" if match_source == "direct" else "context_single"
        elif match_source == "direct" and product_spans:
            # Multi-product stack: attach dose to the closest compound within ±max_proximity_chars
            best_dist = max_proximity_chars + 1
            for comp, p_start, p_end in product_spans:
                if dose.end <= p_start:
                    dist = p_start - dose.end
                elif p_end <= dose.start:
                    dist = dose.start - p_end
                else:
                    dist = 0
                if dist < best_dist:
                    best_dist = dist
                    target_compound = comp
            attribution = "proximity"

        if not target_compound:
            continue

        meta = meta_map.get(target_compound)
        if meta and meta.dose_unit:
            converted = convert_dose_unit(dose.value, dose.unit, meta.dose_unit)
            if converted is None:
                continue
            norm_val, norm_unit = converted
            if meta.plausible_min is not None and norm_val < meta.plausible_min:
                continue
            if meta.plausible_max is not None and norm_val > meta.plausible_max:
                continue
        else:
            norm_val, norm_unit = dose.value, dose.unit

        rounded = round(norm_val, 4)
        key = (target_compound, rounded, norm_unit)
        if key not in seen_keys:
            seen_keys.add(key)
            attributed.append((target_compound, rounded, norm_unit, dose.raw, attribution))

    return attributed


def match_symptoms(
    text: str, patterns: list[SymptomPattern]
) -> list[tuple[str, str, bool, str]]:
    """Return deduplicated (symptom, polarity, negated, matched_alias) tuples."""
    clean = normalise_text(text)
    found: dict[str, tuple[str, bool, str]] = {}
    for pat in patterns:
        if pat.symptom in found:
            continue
        m = pat.regex.search(clean)
        if not m:
            continue
        window_start = max(0, m.start() - 80)
        prefix = clean[window_start : m.start()]
        for sep in (".", "!", "?", "\n"):
            if sep in prefix:
                prefix = prefix.rsplit(sep, 1)[-1]
        trailing = clean[m.end() : m.end() + 25]
        negated = bool(NEGATION_REGEX.search(prefix) or SYMPTOM_TRAILING_EXCLUDE_REGEX.search(trailing))
        found[pat.symptom] = (pat.polarity, negated, pat.alias)
    return [(sym, pol, neg, alias) for sym, (pol, neg, alias) in found.items()]


def run_extraction(subreddit: str, settings: Settings) -> ExtractionSummary:
    """Run rule-based extraction over all loaded messages for a subreddit."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    product_patterns, meta_map = load_product_catalog(settings.config_dir / "products.yaml")
    symptom_patterns = load_symptom_patterns(settings.config_dir / "symptoms.yaml")

    conn = connect_db(settings)
    try:
        conn.execute("DELETE FROM product_mentions WHERE subreddit = ?", [sub_clean])
        conn.execute("DELETE FROM dose_events WHERE subreddit = ?", [sub_clean])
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
        dose_rows: list[tuple[Any, ...]] = []
        symptom_rows: list[tuple[Any, ...]] = []

        for msg_id, msg_type, sub, author_hash, created_utc, text, context_text in rows:
            exp_type = classify_experience(text)
            parsed_doses = parse_doses(text)
            raw_doses = [d.raw for d in parsed_doses]
            timings = extract_timings(text)
            routes = extract_routes(text)

            direct_products, direct_spans = match_products_with_spans(text, product_patterns)
            match_source = "direct"
            products = direct_products
            spans = direct_spans

            if not products and context_text:
                products, spans = match_products_with_spans(context_text, product_patterns)
                match_source = "context"

            stack_size = len(products)
            doses_json = json.dumps(raw_doses)
            timings_json = json.dumps(timings)
            routes_json = json.dumps(routes)

            for compound, category, product_form, alias in products:
                product_rows.append(
                    (
                        msg_id,
                        msg_type,
                        sub,
                        author_hash,
                        created_utc,
                        compound,
                        category,
                        product_form,
                        alias,
                        match_source,
                        exp_type,
                        doses_json,
                        timings_json,
                        routes_json,
                        stack_size,
                    )
                )

            if products and parsed_doses:
                for comp, val, unit, raw_d, attr in attribute_doses(
                    parsed_doses, products, spans, match_source, meta_map
                ):
                    dose_rows.append(
                        (
                            msg_id,
                            sub,
                            author_hash,
                            created_utc,
                            comp,
                            val,
                            unit,
                            raw_d,
                            attr,
                            exp_type,
                        )
                    )

            # Record symptom mentions from ALL messages (not just product-matched ones)
            # so side-effect ROR has an unbiased corpus-wide symptom baseline (Issue #20).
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
                    compound, category, product_form, matched_alias, match_source,
                    experience_type, doses_json, timings_json, routes_json, stack_size
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                product_rows,
            )

        if dose_rows:
            conn.executemany(
                """
                INSERT INTO dose_events (
                    message_id, subreddit, author_hash, created_utc,
                    compound, dose_value, dose_unit, raw_dose, attribution, experience_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                dose_rows,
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
        dose_events_written=len(dose_rows),
        symptom_mentions_written=len(symptom_rows),
    )
