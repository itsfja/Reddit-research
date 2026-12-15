"""Automated unit tests verifying privacy hashing, extraction rules, thread context, and ROR maths."""

from __future__ import annotations

import json
from pathlib import Path

from reddit_research.analyze import compute_ror, generate_report
from reddit_research.config import REPO_ROOT, Settings, hash_author
from reddit_research.extract_rules import (
    classify_experience,
    extract_doses,
    extract_timings,
    load_product_patterns,
    load_symptom_patterns,
    match_products,
    match_symptoms,
    run_extraction,
)
from reddit_research.store import load_jsonl_into_db


def test_author_hashing_is_deterministic_and_anonymised() -> None:
    h1 = hash_author("BioHacker_Jane", salt="test-salt")
    h2 = hash_author("biohacker_jane", salt="test-salt")
    assert h1 == h2
    assert h1.startswith("u_")
    assert "jane" not in h1.lower()
    assert hash_author("[deleted]") == "DELETED"
    assert hash_author("AutoModerator") == "BOT:automoderator"


def test_product_and_form_matching() -> None:
    patterns = load_product_patterns(REPO_ROOT / "config" / "products.yaml")
    matches = match_products("I take 200mg mag glycinate and L-theanine before bed.", patterns)
    by_comp = {c: form for c, form, _ in matches}
    assert by_comp["magnesium"] == "magnesium_glycinate"
    assert "l_theanine" in by_comp


def test_dose_timing_and_experience_extraction() -> None:
    text = "I took 400 mg of magnesium glycinate before bed daily and it gave me vivid dreams."
    assert extract_doses(text) == ["400 mg"]
    assert "before_bed" in extract_timings(text)
    assert "daily" in extract_timings(text)
    assert classify_experience(text) == "first_hand"
    assert classify_experience("Has anyone tried ashwagandha?") == "question"


def test_symptom_negation_guard() -> None:
    sym_patterns = load_symptom_patterns(REPO_ROOT / "config" / "symptoms.yaml")
    neg = match_symptoms("I had no insomnia and it didn't cause anxiety at all.", sym_patterns)
    by_sym = {s: negated for s, _, negated, _ in neg}
    assert by_sym["insomnia"] is True
    assert by_sym["anxiety_jitters"] is True

    pos = match_symptoms("It gave me terrible insomnia and severe anhedonia.", sym_patterns)
    by_sym_pos = {s: negated for s, _, negated, _ in pos}
    assert by_sym_pos["insomnia"] is False
    assert by_sym_pos["anhedonia_blunting"] is False


def test_ror_calculation() -> None:
    # Strong disproportionate signal: a=20, b=30, c=10, d=200 -> ROR = (20*200)/(30*10) = 13.33
    ror, lo, hi = compute_ror(20, 30, 10, 200)
    assert abs(ror - (4000 / 300)) < 1e-6
    assert lo > 1.0
    assert hi > ror

    # Continuity correction handles zero cells safely without ZeroDivisionError
    ror_zero, lo_z, hi_z = compute_ror(5, 0, 10, 100)
    assert ror_zero > 1.0
    assert lo_z < ror_zero < hi_z


def test_end_to_end_local_pipeline_with_context_and_user_dedup(tmp_path: Path) -> None:
    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    sub_dir = settings.raw_dir / "biohacking"
    sub_dir.mkdir(parents=True, exist_ok=True)

    # Create synthetic posts + comments where comment relies on parent post title!
    posts = [
        {
            "id": "p1",
            "subreddit": "biohacking",
            "author_hash": "u_post_author",
            "created_utc": 1700000000,
            "title": "Ashwagandha KSM-66 experience thread",
            "selftext": "Share your experiences with Ashwagandha.",
            "score": 42,
            "num_comments": 3,
        },
        {
            "id": "p2",
            "subreddit": "biohacking",
            "author_hash": "u_post_author2",
            "created_utc": 1700000100,
            "title": "Creatine monohydrate 5g daily",
            "selftext": "I take 5g creatine monohydrate every morning for better focus and faster recovery.",
            "score": 15,
            "num_comments": 1,
        },
    ]
    comments = [
        # Relies on parent title p1 ("Ashwagandha") — doesn't mention product directly!
        {
            "id": "c1",
            "subreddit": "biohacking",
            "link_id": "p1",
            "parent_id": "t3_p1",
            "author_hash": "u_alice",
            "created_utc": 1700000200,
            "body": "I took 600mg daily and it gave me awful anhedonia after 2 weeks.",
            "score": 10,
        },
        # Duplicate report by same user u_alice — should deduplicate in user counts!
        {
            "id": "c2",
            "subreddit": "biohacking",
            "link_id": "p1",
            "parent_id": "t3_p1",
            "author_hash": "u_alice",
            "created_utc": 1700000300,
            "body": "Yep, ashwagandha definitely gave me anhedonia.",
            "score": 5,
        },
        # Second distinct user reporting anhedonia
        {
            "id": "c3",
            "subreddit": "biohacking",
            "link_id": "p1",
            "parent_id": "t3_p1",
            "author_hash": "u_bob",
            "created_utc": 1700000400,
            "body": "Same here, I started KSM-66 and felt emotionally flat within days.",
            "score": 8,
        },
        # Bot comment should be filtered out completely
        {
            "id": "c4",
            "subreddit": "biohacking",
            "link_id": "p1",
            "parent_id": "t3_p1",
            "author_hash": "BOT:automoderator",
            "created_utc": 1700000450,
            "body": "Reminder: ashwagandha is not medical advice.",
            "score": 1,
        },
    ]

    (sub_dir / "posts.jsonl").write_text("\n".join(json.dumps(x) for x in posts) + "\n", encoding="utf-8")
    (sub_dir / "comments.jsonl").write_text("\n".join(json.dumps(x) for x in comments) + "\n", encoding="utf-8")

    load_res = load_jsonl_into_db("biohacking", settings)
    assert load_res.posts_loaded == 2
    assert load_res.comments_loaded == 3
    assert load_res.comments_skipped == 1  # AutoModerator skipped

    ext_res = run_extraction("biohacking", settings)
    assert ext_res.messages_scanned == 5
    assert ext_res.product_mentions_written >= 4

    report_path = generate_report("biohacking", settings, min_signal_users=2)
    report_text = report_path.read_text(encoding="utf-8")
    assert "`ashwagandha`" in report_text
    assert "`anhedonia_blunting`" in report_text
    # Ensure u_alice (2 comments) + u_bob (1 comment) counted as 2 unique users, NOT 3!
    assert "| `ashwagandha` | `anhedonia_blunting` | 2 |" in report_text
