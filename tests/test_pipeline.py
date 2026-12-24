"""Automated unit tests verifying privacy hashing, extraction rules, dose consensus/convergence, and ROR maths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reddit_research.analyze import (
    TimeSliceStats,
    compute_convergence_trend,
    compute_ror,
    generate_comparison_report,
    generate_report,
    summarize_user_doses,
)
from reddit_research.config import REPO_ROOT, Settings
from reddit_research.extract_rules import (
    attribute_doses,
    classify_experience,
    extract_doses,
    extract_routes,
    extract_timings,
    load_product_catalog,
    load_symptom_patterns,
    match_products,
    match_products_with_spans,
    match_symptoms,
    parse_doses,
    run_extraction,
)
from reddit_research.store import load_jsonl_into_db


def test_product_and_form_matching() -> None:
    patterns, _ = load_product_catalog(REPO_ROOT / "config" / "products.yaml")
    matches = match_products("I take 200mg mag glycinate and L-theanine before bed.", patterns)
    by_comp = {c: form for c, form, _ in matches}
    assert by_comp["magnesium"] == "magnesium_glycinate"
    assert "l_theanine" in by_comp


def test_dose_vial_and_food_rejection_and_proximity_attribution() -> None:
    patterns, meta_map = load_product_catalog(REPO_ROOT / "config" / "products.yaml")

    # Rejects vial sizes, reconstitution bac water, and food weights
    vial_text = "I reconstituted a 10mg vial of retatrutide with 2ml bac water and ate 400g chicken."
    assert parse_doses(vial_text) == []
    recon_text = "10mg with 1 ml bac water and 20mg with 2 ml bac water are the same concentration."
    assert parse_doses(recon_text) == []

    # Proximity attribution & unit conversion across a multi-product stack
    stack_text = "I pin 0.25 mg bpc-157 daily subq and 2 mg retatrutide once weekly, plus 5000 mg creatine."
    doses = parse_doses(stack_text)
    prods, spans = match_products_with_spans(stack_text, patterns)
    attributed = attribute_doses(doses, prods, spans, "direct", meta_map)
    by_comp = {comp: (val, unit) for comp, val, unit, _, _ in attributed}

    assert by_comp["bpc_157"] == (250.0, "mcg")  # 0.25 mg converted -> 250 mcg!
    assert by_comp["retatrutide"] == (2.0, "mg")
    assert by_comp["creatine"] == (5.0, "g")  # 5000 mg converted -> 5 g!

    assert "subq" in extract_routes(stack_text)
    assert "weekly" in extract_timings(stack_text)
    assert "daily" in extract_timings(stack_text)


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

    indication = match_symptoms("Taking Selank for anxiety and stopped taking anxiety meds.", sym_patterns)
    assert dict((s, n) for s, _, n, _ in indication)["anxiety_jitters"] is True

    pos = match_symptoms("Retatrutide gave me skin sensitivity (allodynia) and sulfur burps.", sym_patterns)
    by_sym_pos = {s: negated for s, _, negated, _ in pos}
    assert by_sym_pos["skin_sensitivity_allodynia"] is False
    assert by_sym_pos["sulfur_burps"] is False


def test_dosage_consensus_and_convergence_verdicts() -> None:
    tight = summarize_user_doses("creatine", "g", [5.0, 5.0, 5.0, 5.0, 3.0, 5.0])
    assert tight.median == 5.0
    assert tight.consensus_label == "Tight consensus"
    assert tight.pct_within_25 >= 80.0

    wild = summarize_user_doses("experimental_x", "mg", [0.5, 1.0, 5.0, 10.0, 20.0])
    assert wild.consensus_label == "No consensus (Wild West)"

    converging_slices = [
        TimeSliceStats("2026-09", 10, 3.0, 1.20, 30.0),
        TimeSliceStats("2026-12", 12, 4.0, 0.45, 75.0),
    ]
    assert compute_convergence_trend(converging_slices) == "Converging"

    diverging_slices = [
        TimeSliceStats("2026-09", 10, 2.0, 0.30, 80.0),
        TimeSliceStats("2026-12", 12, 3.5, 0.95, 40.0),
    ]
    assert compute_convergence_trend(diverging_slices) == "Diverging"


def test_ror_calculation() -> None:
    from reddit_research.analyze import benjamini_hochberg, fisher_exact_two_sided

    # Standardised Haldane-Anscombe (+0.5) applied to ALL cells (Issue #27)
    ror, lo, hi = compute_ror(20, 30, 10, 200)
    expected = (20.5 * 200.5) / (30.5 * 10.5)
    assert abs(ror - expected) < 1e-6
    assert lo > 1.0
    assert hi > ror

    ror_zero, lo_z, hi_z = compute_ror(5, 0, 10, 100)
    expected_zero = (5.5 * 100.5) / (0.5 * 10.5)
    assert abs(ror_zero - expected_zero) < 1e-6
    assert lo_z < ror_zero < hi_z

    # Exact two-sided Fisher's exact test boundary checks (stdlib only)
    assert abs(fisher_exact_two_sided(3, 1, 1, 3) - (17 / 35)) < 1e-6  # ~0.485714
    assert abs(fisher_exact_two_sided(5, 5, 5, 5) - 1.0) < 1e-9
    assert fisher_exact_two_sided(0, 10, 10, 0) < 1e-4

    # Benjamini-Hochberg FDR adjustment (Issue #26)
    qs = benjamini_hochberg([0.001, 0.02, 0.04, 0.50])
    assert qs[0] < 0.05
    assert abs(qs[0] - 0.004) < 1e-9
    assert abs(qs[1] - 0.04) < 1e-9
    assert abs(qs[2] - (0.04 * 4 / 3)) < 1e-9
    assert abs(qs[3] - 0.50) < 1e-9


def test_end_to_end_local_pipeline_with_consensus_and_comparison(tmp_path: Path) -> None:
    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )

    for sub in ("biohacking", "biohackers"):
        sub_dir = settings.raw_dir / sub
        sub_dir.mkdir(parents=True, exist_ok=True)
        posts = [
            {
                "id": f"{sub}_p1",
                "subreddit": sub,
                "author_hash": "u_post_author",
                "created_utc": 1760000000,
                "title": "Ashwagandha KSM-66 experience thread",
                "selftext": "Share your experiences with Ashwagandha.",
                "score": 42,
                "num_comments": 3,
            },
            {
                "id": f"{sub}_p2",
                "subreddit": sub,
                "author_hash": "u_post_author2",
                "created_utc": 1765000000,
                "title": "Creatine monohydrate 5g daily",
                "selftext": "I take 5g creatine monohydrate every morning for better focus and faster recovery.",
                "score": 15,
                "num_comments": 1,
            },
        ]
        comments = [
            {
                "id": f"{sub}_c1",
                "subreddit": sub,
                "link_id": f"{sub}_p1",
                "parent_id": f"t3_{sub}_p1",
                "author_hash": "u_alice",
                "created_utc": 1760001000,
                "body": "I took 600mg daily oral and it gave me awful anhedonia after 2 weeks.",
                "score": 10,
            },
            {
                "id": f"{sub}_c2",
                "subreddit": sub,
                "link_id": f"{sub}_p1",
                "parent_id": f"t3_{sub}_p1",
                "author_hash": "u_alice",
                "created_utc": 1760002000,
                "body": "Yep, ashwagandha 600mg definitely gave me anhedonia.",
                "score": 5,
            },
            {
                "id": f"{sub}_c3",
                "subreddit": sub,
                "link_id": f"{sub}_p1",
                "parent_id": f"t3_{sub}_p1",
                "author_hash": "u_bob",
                "created_utc": 1760003000,
                "body": "Same here, I started 600mg KSM-66 and felt emotionally flat within days.",
                "score": 8,
            },
            {
                "id": f"{sub}_c4",
                "subreddit": sub,
                "link_id": f"{sub}_p1",
                "parent_id": f"t3_{sub}_p1",
                "author_hash": "u_carol",
                "created_utc": 1760004000,
                "body": "I take 500mg ashwagandha daily with no issues.",
                "score": 4,
            },
            {
                "id": f"{sub}_c5",
                "subreddit": sub,
                "link_id": f"{sub}_p1",
                "parent_id": f"t3_{sub}_p1",
                "author_hash": "BOT:automoderator",
                "created_utc": 1760004500,
                "body": "Reminder: ashwagandha is not medical advice.",
                "score": 1,
            },
        ]
        (sub_dir / "posts.jsonl").write_text("\n".join(json.dumps(x) for x in posts) + "\n", encoding="utf-8")
        (sub_dir / "comments.jsonl").write_text("\n".join(json.dumps(x) for x in comments) + "\n", encoding="utf-8")

        load_res = load_jsonl_into_db(sub, settings)
        assert load_res.posts_loaded == 2
        assert load_res.comments_loaded == 4
        assert load_res.comments_skipped == 1

        ext_res = run_extraction(sub, settings)
        assert ext_res.dose_events_written >= 4

    report_path = generate_report("biohacking", settings, min_signal_users=2, min_dose_users=3)
    report_text = report_path.read_text(encoding="utf-8")
    assert "`ashwagandha`" in report_text
    assert "`anhedonia_blunting`" in report_text
    assert "Tight consensus" in report_text
    assert "| `ashwagandha` | `anhedonia_blunting` | 2 |" in report_text

    cmp_path = generate_comparison_report(["biohacking", "Biohackers"], settings, min_signal_users=2, min_dose_users=3)
    cmp_text = cmp_path.read_text(encoding="utf-8")
    assert "`r/biohacking`" in cmp_text
    assert "`r/biohackers`" in cmp_text
    assert "`ashwagandha`" in cmp_text

    # Verify standalone interactive HTML dashboard generates cleanly with zero raw post text leaked
    from reddit_research.dashboard import generate_dashboard_html

    dash_path = generate_dashboard_html(["biohacking", "Biohackers"], settings, min_signal_users=2, min_dose_users=3)
    dash_html = dash_path.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in dash_html
    assert "ashwagandha" in dash_html
    assert "Tight consensus" in dash_html
    assert "u_alice" not in dash_html  # No author hashes leaked
    assert "awful anhedonia after 2 weeks" not in dash_html  # No raw post text leaked


def test_bloodwork_lab_values_rejected_as_doses() -> None:
    lab_text = "My bloodwork showed LDL 110 mg/dL, total cholesterol 195 mg/dl, and triglycerides 80 mg/dL."
    assert parse_doses(lab_text) == []


def test_local_llm_spend_guardrail_and_indication_separation(tmp_path: Path, monkeypatch) -> None:
    import socket
    import pytest
    from reddit_research import extract_llm as llm_mod
    from reddit_research.extract_llm import (
        LLMExtractionPayload,
        LLMMention,
        _strip_json_fences,
        apply_llm_extractions_to_tables,
        call_local_llm,
        is_local_or_lan_url,
    )
    from reddit_research.store import connect_db

    # Mock DNS resolution so tests verify *.local/*.lan are actually resolved (Issue #14)
    fake_dns: dict[str, list[str]] = {
        "proxmox.local": ["192.168.1.50"],
        "ollama.lan": ["10.0.0.12"],
        "evil.local": ["93.184.216.34"],
        "mixed.lan": ["192.168.1.50", "8.8.8.8"],
        "api.openai.com": ["104.18.7.192"],
    }

    def fake_getaddrinfo(host: str, port: int, *_args, **_kwargs):
        ips = fake_dns.get(host)
        if ips is None:
            raise socket.gaierror(f"unresolved: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    monkeypatch.setattr(llm_mod.socket, "getaddrinfo", fake_getaddrinfo)

    # Localhost, private literal IPs, and private-resolving LAN hostnames allowed
    assert is_local_or_lan_url("http://127.0.0.1:11434/v1/chat/completions") is True
    assert is_local_or_lan_url("http://localhost:11434/v1/chat/completions") is True
    assert is_local_or_lan_url("http://192.168.1.50:11434/v1/chat/completions") is True
    assert is_local_or_lan_url("http://proxmox.local:11434/v1/chat/completions") is True
    assert is_local_or_lan_url("http://ollama.lan:11434/v1/chat/completions") is True

    # Public IPs, public-resolving *.local, mixed private+public, and unresolvable hosts blocked
    assert is_local_or_lan_url("https://api.openai.com/v1/chat/completions") is False
    assert is_local_or_lan_url("http://evil.local:11434/v1/chat/completions") is False
    assert is_local_or_lan_url("http://mixed.lan:11434/v1/chat/completions") is False
    assert is_local_or_lan_url("http://unresolvable.local:11434/v1/chat/completions") is False
    assert is_local_or_lan_url("http://0.0.0.0:11434/v1/chat/completions") is False

    with pytest.raises(ValueError, match="£0 external spend policy"):
        call_local_llm("test", "", endpoint="https://api.openai.com/v1/chat/completions")
    with pytest.raises(ValueError, match="£0 external spend policy"):
        call_local_llm("test", "", endpoint="http://evil.local:11434/v1/chat/completions")

    # Strips Qwen3 <think> blocks and markdown fences cleanly
    cleaned = _strip_json_fences('<think>reasoning here</think>\n```json\n{"mentions": []}\n```')
    assert cleaned == '{"mentions": []}'

    # Verify apply_llm writes true side_effects & doses while EXCLUDING indications!
    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "llm_test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    sub_dir = settings.raw_dir / "biohacking"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / "posts.jsonl").write_text(
        json.dumps(
            {
                "id": "m1",
                "subreddit": "biohacking",
                "author_hash": "u_tester",
                "created_utc": 1760000000,
                "title": "Taking Selank for anxiety, gave me headaches",
                "selftext": "I take 500 mcg Selank for anxiety. It gave me a headache.",
                "score": 5,
                "num_comments": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    load_jsonl_into_db("biohacking", settings)
    run_extraction("biohacking", settings)

    # Insert a cached Qwen extraction separating indication ("anxiety") from side_effect ("headache")
    payload = LLMExtractionPayload(
        mentions=[
            LLMMention(
                product_raw="Selank",
                experience_type="first_hand",
                dose_value=500.0,
                dose_unit="mcg",
                route="nasal",
                indications=["anxiety"],
                side_effects=["headache"],
                benefits=[],
                evidence_quote="500 mcg Selank for anxiety. It gave me a headache.",
            )
        ]
    )
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO llm_extractions VALUES (?, ?, ?, ?, ?)",
        ["m1", "biohacking", "qwen2.5:14b", payload.model_dump_json(), 1760000100],
    )
    conn.close()

    apply_res = apply_llm_extractions_to_tables("biohacking", settings, model_name="qwen2.5:14b")
    assert apply_res.extractions_read == 1
    assert apply_res.dose_events_written == 1
    assert apply_res.symptom_mentions_written == 1

    conn = connect_db(settings)
    syms = conn.execute("SELECT symptom FROM symptom_mentions WHERE message_id = 'm1'").fetchall()
    conn.close()
    assert syms == [("headache",)]  # "anxiety" indication was NOT recorded as a side effect!


def test_curly_quotes_and_ghk_cu_hair_loss_indication() -> None:
    sym_patterns = load_symptom_patterns(REPO_ROOT / "config" / "symptoms.yaml")

    # Mobile iOS curly apostrophe (`\u2019`) inside "I’ve noticed some hair thinning"
    ios_msg = "I\u2019ve recently started looking into GHK-Cu after I\u2019ve noticed some hair thinning."
    res1 = dict((s, n) for s, _, n, _ in match_symptoms(ios_msg, sym_patterns))
    assert res1["hair_loss"] is True

    # Parenthetical indication after "taking GHK-Cu for overall health benefits as well as hair growth"
    paren_msg = "I am taking GHK-Cu for overall health benefits as well as hair growth (perimenopause hair loss)."
    res2 = dict((s, n) for s, _, n, _ in match_symptoms(paren_msg, sym_patterns))
    assert res2["hair_loss"] is True

    # Curly apostrophe inside negation "didn’t cause insomnia"
    neg_ios = "It didn\u2019t cause insomnia at all."
    res3 = dict((s, n) for s, _, n, _ in match_symptoms(neg_ios, sym_patterns))
    assert res3["insomnia"] is True


def test_backfill_month_windows_aligned_to_july_2021() -> None:
    from datetime import datetime, timezone
    from reddit_research.backfill import build_month_windows

    w2021 = build_month_windows(2021, now_utc=datetime(2026, 12, 16, tzinfo=timezone.utc))
    assert [w.month_key for w in w2021] == [
        "2021-07",
        "2021-08",
        "2021-09",
        "2021-10",
        "2021-11",
        "2021-12",
    ]

    w2024 = build_month_windows(2024, now_utc=datetime(2026, 12, 16, tzinfo=timezone.utc))
    assert len(w2024) == 12
    assert w2024[0].month_key == "2024-01"
    assert w2024[-1].month_key == "2024-12"


def test_verified_nas_backup_exports_duckdb_parquet_and_manifest(tmp_path: Path) -> None:
    from reddit_research.backup import backup_database
    from reddit_research.store import connect_db

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "reddit_research.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO posts VALUES ('p1', 'biohacking', 'u_1', 1760000000, 'Test', 'Body', 1, 0)"
    )
    conn.close()

    nas_dir = tmp_path / "nas_r_drive"
    summary = backup_database(nas_dir, settings, tag="year_2026")
    assert summary.duckdb_copy.exists()
    assert len(summary.duckdb_sha256) == 64
    assert summary.table_counts["posts"] == 1
    assert (summary.parquet_dir / "posts.parquet").exists()
    manifest = json.loads((summary.backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["duckdb_sha256"] == summary.duckdb_sha256
    assert manifest["table_counts"]["posts"] == 1


def test_qwen_35b_a3b_model_presets_and_think_toggle() -> None:
    from reddit_research.extract_llm import (
        build_llm_request_body,
        format_model_presets,
        resolve_model_name,
    )

    assert resolve_model_name("qwen4-35b-a3b") == "qwen4:35b-a3b"
    assert resolve_model_name("qwen35ba3b") == "qwen4:35b-a3b"
    assert resolve_model_name("35b-a3b") == "qwen4:35b-a3b"
    assert resolve_model_name("qwen3.6-35b-a3b") == "qwen3.6:35b-a3b"
    assert resolve_model_name("qwen3.5-35b-a3b") == "qwen3.5:35b-a3b"
    assert resolve_model_name("qwen3.5:35b-a3b-q3_K_M") == "qwen3.5:35b-a3b-q3_K_M"

    # Qwen 35B-A3B disables thinking by default for fast JSON extraction; --think re-enables it
    body_default = build_llm_request_body("Took 2mg reta", "", model_name="qwen4-35b-a3b", think=False)
    assert body_default["model"] == "qwen4:35b-a3b"
    assert body_default["think"] is False

    body_think = build_llm_request_body("Took 2mg reta", "", model_name="qwen4-35b-a3b", think=True)
    assert "think" not in body_think

    listing = format_model_presets()
    assert "qwen4-35b-a3b" in listing
    assert "qwen3.6-35b-a3b" in listing
    assert "qwen3.5-35b-a3b" in listing


def test_fetch_omits_after_param_and_resumes_mid_month(tmp_path: Path, monkeypatch) -> None:
    from reddit_research import fetch as fetch_mod

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
        request_delay_seconds=0.0,
    )
    seen_urls: list[str] = []

    def fake_get_json(url: str, _settings: Settings) -> dict:
        seen_urls.append(url)
        # Crucial assertion: `after=` must NEVER appear in Arctic Shift sort=desc URLs!
        assert "after=" not in url
        # Return 2 items inside [1000, 2000] and 1 item older than after_utc=1000 to trigger clean stop
        return {
            "data": [
                {"id": "c2", "subreddit": "biohackers", "author": "alice", "created_utc": 1500, "body": "mid"},
                {"id": "c1", "subreddit": "biohackers", "author": "bob", "created_utc": 1005, "body": "tail"},
                {"id": "c0", "subreddit": "biohackers", "author": "carol", "created_utc": 995, "body": "before"},
            ]
        }

    monkeypatch.setattr(fetch_mod, "_http_get_json", fake_get_json)

    partial = tmp_path / "data" / "raw" / "biohackers" / "monthly" / "2025-03_comments.jsonl.partial"
    partial.parent.mkdir(parents=True, exist_ok=True)
    # Pre-seed 1 already-fetched record at created_utc=1800 to verify mid-month resume
    partial.write_text(
        json.dumps(
            {
                "id": "c3",
                "subreddit": "biohackers",
                "link_id": "p1",
                "parent_id": "t3_p1",
                "author_hash": "u_seed",
                "created_utc": 1800,
                "body": "already saved",
                "score": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res = fetch_mod.fetch_kind(
        "biohackers",
        "comments",
        settings,
        after_utc=1000,
        before_utc=2000,
        output_path=partial,
        resume=True,
    )
    assert len(seen_urls) == 1
    assert "before=1800" in seen_urls[0]  # Resumed from oldest saved timestamp, NOT 2000!
    assert res.fetched_count == 3  # c3 (seed) + c2 + c1; c0 (< 1000) excluded!
    ids = [json.loads(line)["id"] for line in partial.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert ids == ["c3", "c2", "c1"]


def test_retry_wait_honors_ratelimit_reset_header() -> None:
    from reddit_research.fetch import _compute_retry_wait, _step_down_limit

    # HTTP 429 honors x-ratelimit-reset / retry-after
    assert _compute_retry_wait({"x-ratelimit-reset": "45"}, attempt=0, status_code=429) == 47.0
    assert _compute_retry_wait({"retry-after": "30"}, attempt=0, status_code=429) == 32.0
    # HTTP 422 ignores top-of-minute x-ratelimit-reset and uses snappy 3s/5s/8s backoff
    assert _compute_retry_wait({"x-ratelimit-reset": "58"}, attempt=0, status_code=422) == 3.0
    assert _compute_retry_wait({"x-ratelimit-reset": "58"}, attempt=1, status_code=422) == 5.0
    assert _compute_retry_wait({"x-ratelimit-reset": "58"}, attempt=2, status_code=422) == 8.0
    # Ignores millisecond epoch headers and caps backoff cleanly
    assert _compute_retry_wait({"x-ratelimit-reset": "1797459720000"}, attempt=0, status_code=429) == 5.0
    assert _compute_retry_wait(None, attempt=6, status_code=429) == 60.0

    # Floored limit step-down: auto -> 100 -> 50 -> 50 (never shrinks below 50) and step-up back to auto
    from reddit_research.fetch import _extract_limit, _step_up_limit_value

    u = "https://example.test/api?limit=auto&sort=desc"
    for expected in (100, 50, 50):
        u = _step_down_limit(u)
        assert _extract_limit(u) == expected

    u_int = "https://example.test/api?limit=75&sort=desc"
    u_int = _step_down_limit(u_int)
    assert _extract_limit(u_int) == 50

    assert _step_up_limit_value(50, "auto") == 100
    assert _step_up_limit_value(100, "auto") == "auto"
    assert _step_up_limit_value("auto", "auto") == "auto"
    assert _step_up_limit_value(50, 100) == 100
    assert _step_up_limit_value(50, 75) == 75


def test_fetch_holds_steady_limit_auto_across_pages(tmp_path: Path, monkeypatch) -> None:
    from reddit_research import fetch as fetch_mod

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
        request_delay_seconds=1.5,
        page_limit="auto",
    )
    seen_urls: list[str] = []
    slept: list[float] = []

    def fake_sleep(sec: float) -> None:
        slept.append(sec)

    call_num = 0

    def fake_get_json(url: str, _settings: Settings) -> dict:
        nonlocal call_num
        call_num += 1
        seen_urls.append(url)
        if call_num == 1:
            # Even if page 1 needed retries/fallback internally, page 2 must stay at limit=auto & 1.5s!
            fetch_mod._LAST_RETRY_COUNT = 3
            fetch_mod._LAST_USED_LIMIT = 100
            return {
                "data": [
                    {"id": "c2", "subreddit": "biohackers", "author": "alice", "created_utc": 1500, "body": "p1"},
                ]
            }
        fetch_mod._LAST_RETRY_COUNT = 0
        fetch_mod._LAST_USED_LIMIT = "auto"
        return {
            "data": [
                {"id": "c1", "subreddit": "biohackers", "author": "bob", "created_utc": 900, "body": "before"},
            ]
        }

    monkeypatch.setattr(fetch_mod, "_http_get_json", fake_get_json)
    monkeypatch.setattr(fetch_mod.time, "sleep", fake_sleep)

    out = tmp_path / "out.jsonl"
    fetch_mod.fetch_kind(
        "biohackers",
        "comments",
        settings,
        after_utc=1000,
        before_utc=2000,
        output_path=out,
    )

    assert "limit=auto" in seen_urls[0]
    assert "limit=auto" in seen_urls[1]  # Never permanently collapses to 100/50
    assert slept == [1.5]                # Never permanently ratchets delay up to 7.5s

    # When a small explicit max_items (<100) is requested, use integer limit instead of 'auto'
    seen_small: list[str] = []

    def fake_get_small(url: str, _settings: Settings) -> dict:
        seen_small.append(url)
        return {"data": []}

    monkeypatch.setattr(fetch_mod, "_http_get_json", fake_get_small)
    fetch_mod.fetch_kind("biohackers", "comments", settings, max_items=25, output_path=tmp_path / "small.jsonl")
    assert "limit=25" in seen_small[0]


def test_fetch_progress_dots_emit_per_100_records(tmp_path: Path, monkeypatch, capsys) -> None:
    from reddit_research import fetch as fetch_mod

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
        request_delay_seconds=0.0,
    )
    pages = [
        [
            {"id": f"c_{i}", "subreddit": "biohackers", "author": "a", "created_utc": 2000 - i, "body": "x"}
            for i in range(150)
        ],
        [
            {"id": f"c_{150 + i}", "subreddit": "biohackers", "author": "a", "created_utc": 1800 - i, "body": "x"}
            for i in range(100)
        ],
        [],
    ]
    idx = 0

    def fake_get_json(_url: str, _settings: Settings) -> dict:
        nonlocal idx
        batch = pages[idx]
        idx += 1
        return {"data": batch}

    monkeypatch.setattr(fetch_mod, "_http_get_json", fake_get_json)

    fetch_mod.fetch_kind(
        "biohackers",
        "comments",
        settings,
        output_path=tmp_path / "dots.jsonl",
        progress_every=200,
    )
    captured = capsys.readouterr().out
    lines = captured.splitlines()
    # 250 items fetched across 2 pages (150 then 100) -> 2 dots (`..`) cleanly closed before progress line
    assert lines[0] == "    .."
    assert "... 250 comments fetched" in lines[1]
    assert fetch_mod._DOTS_OPEN is False


def test_classify_experience_prioritises_questions() -> None:
    # Issue #19: question patterns must win over incidental first-hand phrases like "I take"
    assert classify_experience("What dose should I take?") == "question"
    assert classify_experience("Should I take 5g creatine daily?") == "question"
    assert classify_experience("I take magnesium, is it safe to add zinc?") == "question"
    assert classify_experience("I took 400mg magnesium and slept great.") == "first_hand"
    assert classify_experience("Magnesium glycinate is widely discussed.") == "general"


def test_non_product_symptoms_and_user_level_ror_table(tmp_path: Path) -> None:
    from reddit_research.analyze import _compute_ror_signals
    from reddit_research.store import connect_db

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "ror_test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    sub_dir = settings.raw_dir / "biohacking"
    sub_dir.mkdir(parents=True, exist_ok=True)
    posts = [
        # 2 users mention ashwagandha + anhedonia
        {"id": "p1", "subreddit": "biohacking", "author_hash": "u1", "created_utc": 1760000000, "title": "Ashwagandha caused anhedonia", "selftext": "", "score": 1, "num_comments": 0},
        {"id": "p2", "subreddit": "biohacking", "author_hash": "u2", "created_utc": 1760000001, "title": "Ashwagandha gave me emotional blunting", "selftext": "", "score": 1, "num_comments": 0},
        # 1 user mentions ashwagandha only
        {"id": "p3", "subreddit": "biohacking", "author_hash": "u3", "created_utc": 1760000002, "title": "Ashwagandha 600mg daily", "selftext": "", "score": 1, "num_comments": 0},
        # 1 user mentions anhedonia WITHOUT any product (Issue #20!)
        {"id": "p4", "subreddit": "biohacking", "author_hash": "u4", "created_utc": 1760000003, "title": "Feeling awful anhedonia lately", "selftext": "", "score": 1, "num_comments": 0},
        # 1 user mentions neither product nor symptom
        {"id": "p5", "subreddit": "biohacking", "author_hash": "u5", "created_utc": 1760000004, "title": "Just started reading this sub", "selftext": "", "score": 1, "num_comments": 0},
    ]
    (sub_dir / "posts.jsonl").write_text("\n".join(json.dumps(x) for x in posts) + "\n", encoding="utf-8")
    load_jsonl_into_db("biohacking", settings)
    run_extraction("biohacking", settings)

    conn = connect_db(settings)
    try:
        # Non-product message p4 MUST now have a symptom_mentions row (Issue #20)
        p4_syms = conn.execute("SELECT symptom FROM symptom_mentions WHERE message_id = 'p4'").fetchall()
        assert p4_syms == [("anhedonia_blunting",)]

        exposed, signals = _compute_ror_signals(conn, "biohacking", first_hand_only=False, min_signal_users=2)
    finally:
        conn.close()

    assert exposed == 3  # u1, u2, u3
    sig = next(s for s in signals if s.compound == "ashwagandha" and s.symptom == "anhedonia_blunting")
    assert (sig.users_both, sig.users_product_only, sig.users_symptom_only, sig.users_neither) == (2, 1, 1, 1)
    assert sig.users_both + sig.users_product_only + sig.users_symptom_only + sig.users_neither == 5
    assert sig.small_cell is True
    assert sig.significant_ci is False  # very small n -> CI crosses 1
    assert 0.0 <= sig.p_value <= 1.0
    assert 0.0 <= sig.fdr_q <= 1.0

    report_text = generate_report("biohacking", settings, min_signal_users=2, min_dose_users=1, all_experiences=True).read_text(encoding="utf-8")
    assert "FDR q" in report_text
    assert "not sig. (CI≤1)" in report_text
    assert "small n (<10)" in report_text
    assert "## 11. Extraction Provenance" in report_text


def test_provenance_split_and_cross_post_dedup_in_compare(tmp_path: Path) -> None:
    from reddit_research.dashboard import collect_dashboard_payload
    from reddit_research.extract_llm import LLMExtractionPayload, LLMMention, apply_llm_extractions_to_tables
    from reddit_research.store import connect_db

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "cmp_test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    for idx, sub in enumerate(("biohacking", "biohackers")):
        sub_dir = settings.raw_dir / sub
        sub_dir.mkdir(parents=True, exist_ok=True)
        posts = [
            # Identical cross-post by u_cross across both subreddits
            {
                "id": f"cross_{idx}",
                "subreddit": sub,
                "author_hash": "u_cross",
                "created_utc": 1760000000 + idx,
                "title": "Creatine 5g daily experience",
                "selftext": "I take 5g creatine daily.",
                "score": 10,
                "num_comments": 0,
            },
            # Subreddit-specific post
            {
                "id": f"uniq_{idx}",
                "subreddit": sub,
                "author_hash": f"u_only_{idx}",
                "created_utc": 1760000100 + idx,
                "title": "Ashwagandha 600mg gave me headache",
                "selftext": "",
                "score": 5,
                "num_comments": 0,
            },
        ]
        (sub_dir / "posts.jsonl").write_text("\n".join(json.dumps(x) for x in posts) + "\n", encoding="utf-8")
        load_jsonl_into_db(sub, settings)
        run_extraction(sub, settings)

    # Apply one LLM extraction row in biohacking so tables are mixed rule + LLM
    payload = LLMExtractionPayload(
        mentions=[
            LLMMention(
                product_raw="ashwagandha",
                experience_type="first_hand",
                dose_value=600.0,
                dose_unit="mg",
                side_effects=["headache"],
                benefits=[],
                indications=[],
                evidence_quote="Ashwagandha 600mg gave me headache",
            )
        ]
    )
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO llm_extractions VALUES (?, ?, ?, ?, ?)",
        ["uniq_0", "biohacking", "qwen2.5:14b", payload.model_dump_json(), 1760000200],
    )
    conn.close()
    apply_llm_extractions_to_tables("biohacking", settings, model_name="qwen2.5:14b")

    cmp_text = generate_comparison_report(["biohacking", "Biohackers"], settings, min_signal_users=1, min_dose_users=1).read_text(encoding="utf-8")
    assert "Combined (deduplicated)" in cmp_text
    assert "**1** distinct user(s) appear in ≥2 subreddits" in cmp_text
    assert "**1** post(s) share the same author and normalised title" in cmp_text
    assert "rule=" in cmp_text and "llm=1 symptom rows" in cmp_text

    dash_payload = collect_dashboard_payload(["biohacking", "Biohackers"], settings, min_signal_users=1, min_dose_users=1)
    assert dash_payload["data"]["biohacking"]["provenance"]["symptom_llm"] == 1
    assert dash_payload["data"]["biohacking"]["provenance"]["dose_llm"] == 1
    assert "External API Cost: **£0.00**" in cmp_text and dash_payload["external_cost"] == "£0.00"

    # Answers from a paid API must be declared, not reported as £0.00
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO llm_extractions VALUES (?, ?, ?, ?, ?)",
        ["uniq_1", "biohackers", "deepseek-flash", payload.model_dump_json(), 1760000200],
    )
    conn.close()
    paid_text = generate_comparison_report(["biohacking", "Biohackers"], settings, min_signal_users=1, min_dose_users=1).read_text(encoding="utf-8")
    assert "External API Cost: **Paid (deepseek-flash" in paid_text and "£0.00" not in paid_text
    paid_dash = collect_dashboard_payload(["biohacking", "Biohackers"], settings, min_signal_users=1, min_dose_users=1)
    assert paid_dash["external_cost"].startswith("Paid (deepseek-flash")


def test_cli_small_n_defaults_raised() -> None:
    from reddit_research.cli import build_parser

    parser = build_parser()
    for cmd in ("analyze", "compare", "dashboard", "run-pilot"):
        args = parser.parse_args([cmd])
        assert args.min_users == 5
        assert args.min_dose_users == 5


def test_magnitude_request_body_and_spend_guardrail() -> None:
    import pytest
    from reddit_research.extract_llm import MAGNITUDE_ENDPOINT, build_llm_request_body, call_local_llm

    body = build_llm_request_body("msg", "", model_name="magnitude-qwen4-35b-a3b")
    assert body["model"].startswith("local:qwen4-35b-a3b")
    assert body["enable_thinking"] is False
    assert "think" not in body
    schema = body["response_format"]["json_schema"]["schema"]
    mention = schema["$defs"]["LLMMention"]
    assert set(mention["required"]) == set(mention["properties"])
    assert build_llm_request_body("msg", "", model_name="hf:a/b.gguf", think=True)["enable_thinking"] is True

    # Ollama requests are unchanged
    ollama = build_llm_request_body("msg", "", model_name="qwen4-35b-a3b")
    assert ollama["think"] is False
    assert "enable_thinking" not in ollama
    assert ollama["response_format"] == {"type": "json_object"}

    # A localhost Magnitude URL must not let a remote provider's model through
    with pytest.raises(ValueError, match="£0 external spend policy"):
        call_local_llm("msg", "", endpoint=MAGNITUDE_ENDPOINT, model_name="z-ai/glm-5.2")


def test_extract_llm_engine_defaults_and_progress_dots(tmp_path: Path, monkeypatch, capsys) -> None:
    import urllib.error

    from reddit_research import cli as cli_mod
    from reddit_research import extract_llm as llm_mod

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    pending = [(f"m{i}", "text", "") for i in range(25)]
    monkeypatch.setattr(cli_mod, "Settings", lambda: settings)
    monkeypatch.setattr(llm_mod, "get_candidate_messages", lambda *a, **k: (25, 0, pending))
    calls: list[dict] = []

    def fake_call(*_args, **kwargs):
        calls.append(kwargs)
        if len(calls) <= 5:
            raise urllib.error.URLError("down")
        return llm_mod.LLMExtractionPayload()

    monkeypatch.setattr(llm_mod, "call_local_llm", fake_call)
    real_run = llm_mod.run_local_llm_extraction
    workers_used: list[int] = []

    def spy_run(*args, **kwargs):
        workers_used.append(kwargs["workers"])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "run_local_llm_extraction", spy_run)
    assert cli_mod.main(["extract-llm", "--engine", "magnitude", "--dot-every", "2"]) == 0
    lines = capsys.readouterr().out.splitlines()
    # Failures count towards dots; the trailing partial row is closed before the summary
    assert lines[0] == "    .........."
    assert "20/25 done, 5 failed" in lines[1]
    assert lines[2] == "    .."
    assert "processed_now=20, failed=5" in lines[3]
    assert calls[0]["endpoint"] == llm_mod.MAGNITUDE_ENDPOINT
    assert [c["timeout_seconds"] for c in calls[:3]] == [600, 120, 120]  # first call allows for model load
    assert calls[0]["model_name"].startswith("local:qwen4-35b-a3b")

    calls.clear()
    assert cli_mod.main(["extract-llm", "--dot-every", "0"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1
    assert calls[0]["endpoint"] == llm_mod.DEFAULT_LOCAL_ENDPOINT
    assert calls[0]["model_name"] == llm_mod.DEFAULT_QWEN_MODEL
    assert cli_mod.main(["extract-llm", "--engine", "magnitude", "--workers", "2", "--dot-every", "0"]) == 0
    assert workers_used == [4, 1, 2]


def test_extract_llm_workers_run_in_parallel_after_first_message(tmp_path: Path, monkeypatch) -> None:
    import threading
    import urllib.error

    import pytest
    from reddit_research import extract_llm as llm_mod
    from reddit_research.store import connect_db

    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    pending = [(f"m{i}", f"m{i}", "") for i in range(9)]
    monkeypatch.setattr(llm_mod, "get_candidate_messages", lambda *a, **k: (9, 0, pending))
    barrier = threading.Barrier(4)
    first_done = threading.Event()

    def fake_call(text, *_args, **_kwargs):
        if text == "m0":
            first_done.set()
        else:
            assert first_done.is_set()
            barrier.wait(timeout=10)  # passes only if 4 requests are in flight together
        if text == "m3":
            raise urllib.error.URLError("down")
        return llm_mod.LLMExtractionPayload(mentions=[llm_mod.LLMMention(product_raw=text)])

    monkeypatch.setattr(llm_mod, "call_local_llm", fake_call)
    res = llm_mod.run_local_llm_extraction("biohacking", settings, workers=4)
    assert (res.processed_now, res.failed_count) == (8, 1)

    # Each result is stored against its own message, whatever order they finish in
    conn = connect_db(settings)
    rows = dict(conn.execute("SELECT message_id, extracted_json FROM llm_extractions").fetchall())
    conn.close()
    assert set(rows) == {m for m, _, _ in pending} - {"m3"}
    assert all(json.loads(v)["mentions"][0]["product_raw"] == k for k, v in rows.items())

    # Ctrl+C drops the queue rather than working through it. Five requests finish, which triggers
    # it; later ones stay in flight until the pool has been told to stop, so speed cannot matter.
    started: list[str] = []
    told_to_stop = threading.Event()

    class SignallingPool(llm_mod.ThreadPoolExecutor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            super().shutdown(wait=False, cancel_futures=cancel_futures)
            told_to_stop.set()
            super().shutdown(wait=wait)

    def held_call(text, *_args, **_kwargs):
        started.append(text)
        if int(text[1:]) >= 5:
            assert told_to_stop.wait(timeout=30)
        return llm_mod.LLMExtractionPayload()

    def press_ctrl_c(_count):
        raise KeyboardInterrupt

    pending[:] = [(f"m{i}", f"m{i}", "") for i in range(500)]
    monkeypatch.setattr(llm_mod, "call_local_llm", held_call)
    monkeypatch.setattr(llm_mod, "ThreadPoolExecutor", SignallingPool)
    monkeypatch.setattr(llm_mod, "_emit_progress_dots", press_ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        llm_mod.run_local_llm_extraction("biohacking", settings, workers=4, dot_every=5)
    assert len(started) <= 5 + 4  # the finished requests plus one in flight per worker


def _stack_test_settings(tmp_path: Path) -> Settings:
    return Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "stack_test.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )


def test_llm_side_effects_count_only_for_the_product_blamed(tmp_path: Path) -> None:
    from reddit_research.analyze import _compute_ror_signals
    from reddit_research.dashboard import collect_dashboard_payload
    from reddit_research.extract_llm import LLMExtractionPayload, LLMMention, apply_llm_extractions_to_tables
    from reddit_research.store import connect_db

    settings = _stack_test_settings(tmp_path)
    sub_dir = settings.raw_dir / "biohacking"
    sub_dir.mkdir(parents=True, exist_ok=True)
    titles = {
        "u1": "Magnesium and retatrutide: the reta gave me nausea, magnesium gave me better sleep",
        "u2": "Retatrutide gave me nausea",
        "u3": "Magnesium daily",
        "u4": "Nausea all week",
        "u5": "Magnesium gave me nausea",
    }
    posts = [
        {"id": f"p_{u}", "subreddit": "biohacking", "author_hash": u, "created_utc": 1760000000 + i, "title": t, "selftext": "", "score": 1, "num_comments": 0}
        for i, (u, t) in enumerate(titles.items())
    ]
    (sub_dir / "posts.jsonl").write_text("\n".join(json.dumps(x) for x in posts) + "\n", encoding="utf-8")
    load_jsonl_into_db("biohacking", settings)
    run_extraction("biohacking", settings)

    def cells() -> dict[str, tuple[int, int, int, int, int]]:
        conn = connect_db(settings)
        try:
            _, signals = _compute_ror_signals(conn, "biohacking", first_hand_only=False, min_signal_users=1)
        finally:
            conn.close()
        return {
            s.compound: (s.users_both, s.users_product_only, s.users_symptom_only, s.users_neither, s.single_agent_users)
            for s in signals
            if s.symptom == "nausea_vomiting"
        }

    # Rules alone cannot tell which product u1 blames, so both are counted
    assert cells() == {"retatrutide": (2, 0, 2, 1, 1), "magnesium": (2, 1, 2, 0, 1)}

    # Only u1's message goes through the LLM, which blames retatrutide
    payload = LLMExtractionPayload(
        mentions=[
            LLMMention(product_raw="retatrutide", experience_type="first_hand", side_effects=["nausea"]),
            LLMMention(product_raw="magnesium", experience_type="first_hand", benefits=["better sleep"]),
        ]
    )
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO llm_extractions VALUES (?, ?, ?, ?, ?)",
        ["p_u1", "biohacking", "qwen2.5:14b", payload.model_dump_json(), 1760000100],
    )
    conn.close()
    apply_llm_extractions_to_tables("biohacking", settings, model_name="qwen2.5:14b")

    # u1 moves to magnesium's "product only" cell exactly once; every table still sums to the 5 users
    after = cells()
    assert after == {"retatrutide": (2, 0, 2, 1, 1), "magnesium": (1, 2, 2, 0, 1)}
    assert all(sum(c[:4]) == 5 for c in after.values())

    benefits = collect_dashboard_payload(["biohacking"], settings, min_signal_users=1, min_dose_users=1)["data"]["biohacking"]["benefits"]
    assert [b["compound"] for b in benefits if b["benefit"] == "better_sleep"] == ["magnesium"]
    report = generate_report("biohacking", settings, min_signal_users=1, min_dose_users=1).read_text(encoding="utf-8")
    assert "| `magnesium` | `better_sleep` | 1 |" in report
    assert "| `retatrutide` | `better_sleep` |" not in report


def test_side_effects_count_first_hand_reports_by_default(tmp_path: Path) -> None:
    from reddit_research.cli import build_parser
    from reddit_research.dashboard import collect_dashboard_payload
    from reddit_research.store import connect_db

    settings = _stack_test_settings(tmp_path)
    conn = connect_db(settings)
    # Two people had nausea themselves; two others only say magnesium can cause headaches
    for i, (exp, symptom) in enumerate([("first_hand", "nausea_vomiting")] * 2 + [("general", "headache")] * 2):
        conn.execute(
            "INSERT INTO posts VALUES (?, 'biohacking', ?, 1760000000, 't', 't', 1, 0)",
            [f"p{i}", f"u{i}"],
        )
        conn.execute(
            "INSERT INTO product_mentions VALUES (?, 'post', 'biohacking', ?, 1760000000, 'magnesium', 'mineral', NULL, 'magnesium', 'direct', ?, '[]', '[]', '[]', 1)",
            [f"p{i}", f"u{i}", exp],
        )
        conn.execute(
            "INSERT INTO symptom_mentions VALUES (?, 'post', 'biohacking', ?, 1760000000, ?, 'side_effect', FALSE, ?, ?, 'magnesium')",
            [f"p{i}", f"u{i}", symptom, symptom, exp],
        )
    conn.close()

    limits = {"min_signal_users": 2, "min_dose_users": 1}
    for wide, label in ((False, "first-hand reports only"), (True, "all experience types")):
        report = generate_report("biohacking", settings, all_experiences=wide, **limits).read_text(encoding="utf-8")
        compare = generate_comparison_report(["biohacking"], settings, all_experiences=wide, **limits).read_text(encoding="utf-8")
        payload = collect_dashboard_payload(["biohacking"], settings, all_experiences=wide, **limits)
        for text in (report, compare):
            assert "| `magnesium` | `nausea_vomiting` |" in text
            assert ("| `magnesium` | `headache` |" in text) is wide
            assert f"Counting **{label}**" in text
        found = {s["symptom"] for s in payload["data"]["biohacking"]["signals"]}
        assert found == ({"nausea_vomiting", "headache"} if wide else {"nausea_vomiting"})
        assert payload["signal_filter"] == label
        # The other sections still count everyone who mentions a product
        assert payload["data"]["biohacking"]["overview"]["exposed_users"] == 4
        assert "| Distinct users mentioning ≥1 tracked product | 4 |" in report

    for command in ("analyze", "compare", "dashboard", "run-pilot"):
        assert build_parser().parse_args([command]).all_experiences is False
        assert build_parser().parse_args([command, "--all-experiences"]).all_experiences is True


def test_reports_hide_groups_of_fewer_than_five_people(tmp_path: Path) -> None:
    from reddit_research.analyze import ACCURACY_NOTE
    from reddit_research.dashboard import collect_dashboard_payload
    from reddit_research.store import connect_db

    settings = _stack_test_settings(tmp_path)
    conn = connect_db(settings)
    day = 86_400

    def add(i: int, compound: str, category: str, route: str, stack: int, symptom: str, polarity: str, ts: int) -> None:
        ids = [f"p{i}", f"u{i}", ts]
        conn.execute("INSERT INTO posts VALUES (?, 'biohacking', ?, ?, 't', 't', 1, 0)", ids)
        conn.execute(
            "INSERT INTO product_mentions VALUES (?, 'post', 'biohacking', ?, ?, ?, ?, 'capsule', ?, 'direct', 'first_hand', '[]', '[]', ?, ?)",
            [*ids, compound, category, compound, f'["{route}"]', stack],
        )
        conn.execute("INSERT INTO dose_events VALUES (?, 'biohacking', ?, ?, ?, 100, 'mg', '100mg', 'rule', 'first_hand')", [*ids, compound])
        conn.execute(
            "INSERT INTO symptom_mentions VALUES (?, 'post', 'biohacking', ?, ?, ?, ?, FALSE, ?, 'first_hand', ?)",
            [*ids, symptom, polarity, symptom, compound],
        )

    start = 1_760_000_000
    # Magnesium: 9 people, of whom 3 took it alone by a rare route and 4 posted in a later week
    for i in range(9):
        alone = i < 3
        add(i, "magnesium", "mineral", "topical" if alone else "oral", 1 if alone else 2, "nausea_vomiting", "side_effect", start + (30 * day if i < 4 else 0))
    # Taurine: only 4 people
    for i in range(20, 24):
        add(i, "taurine", "amino_acid", "oral", 1, "better_sleep", "benefit", start)
    conn.close()

    report = generate_report("biohacking", settings).read_text(encoding="utf-8")
    compare = generate_comparison_report(["biohacking"], settings).read_text(encoding="utf-8")
    payload = collect_dashboard_payload(["biohacking"], settings)
    data = payload["data"]["biohacking"]

    assert "`magnesium`" in report and "| `magnesium` | `nausea_vomiting` | 9 | <5 |" in report
    assert "taurine" not in report and "topical" not in report
    assert "| `amino_acid` | <5 |" in compare and "`taurine` (<5)" in compare
    assert data["signals"][0]["users"] == 9 and data["signals"][0]["single_agent"] is None
    assert [p["compound"] for p in data["products"]] == ["magnesium"]
    assert data["benefits"] == [] and data["convergence"] == []
    assert payload["min_group"] == 5

    def people_counts(value, key=""):
        if isinstance(value, dict):
            for k, v in value.items():
                yield from people_counts(v, k)
        elif isinstance(value, list):
            for v in value:
                yield from people_counts(v, key)
        elif key in ("users", "unique_users", "single_agent", "first_hand") and value is not None:
            yield value

    assert all(n == 0 or n >= 5 for n in people_counts(data))
    for text in (report, compare):
        assert ACCURACY_NOTE in text
    assert payload["accuracy_note"] == ACCURACY_NOTE

    # Asking for smaller groups still works
    assert "taurine" in generate_report("biohacking", settings, min_signal_users=1).read_text(encoding="utf-8")


def test_existing_database_gains_symptom_compound_column_without_losing_rows(tmp_path: Path) -> None:
    from reddit_research.store import connect_db

    settings = _stack_test_settings(tmp_path)
    conn = connect_db(settings)
    conn.execute("ALTER TABLE symptom_mentions DROP COLUMN compound")
    conn.execute(
        "INSERT INTO symptom_mentions VALUES ('m1', 'post', 'biohacking', 'u1', 1760000000, 'nausea', 'side_effect', FALSE, 'nausea', 'general')"
    )
    conn.close()

    for _ in range(2):  # opening again must be harmless
        conn = connect_db(settings)
        rows = conn.execute("SELECT message_id, symptom, compound FROM symptom_mentions").fetchall()
        conn.close()
        assert rows == [("m1", "nausea", None)]


def test_stratified_statistics_match_single_table_and_remove_shared_activity() -> None:
    from reddit_research.analyze import (
        activity_band,
        compute_stratified_ror,
        fisher_exact_two_sided,
        stratified_exact_two_sided,
    )

    assert [activity_band(n) for n in (1, 2, 3, 4, 7, 8, 100)] == [1, 2, 2, 3, 3, 4, 7]

    # One table must reproduce the ordinary ROR and Fisher's exact test
    for table in [(20, 30, 10, 200), (5, 0, 10, 100), (3, 1, 1, 3), (0, 10, 10, 0), (2, 40, 60, 900)]:
        assert compute_stratified_ror([table]) == pytest.approx(compute_ror(*table))
        assert stratified_exact_two_sided([table]) == pytest.approx(fisher_exact_two_sided(*table))

    # Two (1,1,1,1) tables: the total of `a` is 0..4 with weights 1,8,18,8,1 out of 36
    assert stratified_exact_two_sided([(1, 1, 1, 1), (2, 0, 0, 2)]) == pytest.approx(18 / 36)

    # Quiet users 1% / 1%, busy users 50% / 50%: no link within either group, a large one if merged
    quiet, busy = (1, 99, 99, 9801), (50, 50, 50, 50)
    assert compute_ror(*(x + y for x, y in zip(quiet, busy)))[1] > 10
    ror, low, high = compute_stratified_ror([quiet, busy])
    assert ror == pytest.approx(1.0, abs=0.02)
    assert low < 1 < high
    assert stratified_exact_two_sided([quiet, busy]) > 0.9

    # Bands where everybody or nobody qualifies carry no evidence and must not break the maths
    assert stratified_exact_two_sided([(5, 5, 0, 0)]) == 1.0
    ror, low, high = compute_stratified_ror([(5, 5, 0, 0)])
    assert low < 1 < high < float("inf")


def test_frequent_posters_do_not_create_a_side_effect_signal(tmp_path: Path) -> None:
    from reddit_research.analyze import _compute_ror_signals
    from reddit_research.store import connect_db

    settings = _stack_test_settings(tmp_path)
    sub_dir = settings.raw_dir / "biohacking"
    sub_dir.mkdir(parents=True, exist_ok=True)
    posts = []

    def add(user: str, titles: list[str]) -> None:
        for t in titles:
            posts.append({"id": f"p{len(posts)}", "subreddit": "biohacking", "author_hash": user, "created_utc": 1760000000 + len(posts), "title": t, "selftext": "", "score": 1, "num_comments": 0})

    # Busy users: magnesium and nausea each come up for half of them, independently.
    for i in range(40):
        add(f"busy{i}", ["Magnesium daily" if i % 2 else "Hello", "Nausea all week" if i % 4 < 2 else "Hi"] + ["Just reading"] * 8)
    # One-message users: neither comes up, except retatrutide users who really do report nausea.
    for i in range(200):
        add(f"quiet{i}", ["Just reading"])
    for i in range(12):
        add(f"reta{i}", ["Retatrutide gave me nausea" if i < 9 else "Retatrutide weekly"])
    (sub_dir / "posts.jsonl").write_text("\n".join(json.dumps(x) for x in posts) + "\n", encoding="utf-8")
    load_jsonl_into_db("biohacking", settings)
    run_extraction("biohacking", settings)
    conn = connect_db(settings)
    try:
        _, signals = _compute_ror_signals(conn, "biohacking", first_hand_only=False, min_signal_users=5)
    finally:
        conn.close()
    by_compound = {s.compound: s for s in signals if s.symptom == "nausea_vomiting"}

    magnesium = by_compound["magnesium"]
    assert (magnesium.users_both, magnesium.users_product_only) == (10, 10)
    assert magnesium.raw_ror > 5
    assert magnesium.ror == pytest.approx(1.0, abs=0.05)
    assert not magnesium.significant_ci and not magnesium.significant_fdr
    assert by_compound["retatrutide"].significant_fdr


def test_dictionaries_are_well_formed_and_llm_aliases_stay_out_of_raw_text() -> None:
    config = REPO_ROOT / "config"
    raw_products, _ = load_product_catalog(config / "products.yaml")
    llm_products, _ = load_product_catalog(config / "products.yaml", for_llm=True)
    raw_symptoms = load_symptom_patterns(config / "symptoms.yaml")
    llm_symptoms = load_symptom_patterns(config / "symptoms.yaml", for_llm=True)

    for patterns, key in ((llm_products, "compound"), (llm_symptoms, "symptom")):
        owners: dict[str, set[str]] = {}
        for p in patterns:
            owners.setdefault(p.alias.lower(), set()).add(getattr(p, key))
        assert {a: o for a, o in owners.items() if len(o) > 1} == {}

    def products(text: str, patterns) -> list[str]:
        return [m[0] for m in match_products_with_spans(text, patterns)[0]]

    # Ambiguous words are ignored in posts, and match the LLM's answers only as the whole phrase
    assert products("My blood test came back and my skin has a glow", raw_products) == []
    assert products("Test", llm_products) == ["trt_testosterone"]
    assert products("blood test", llm_products) == []
    assert products("Running klow and elora", raw_products) == ["eloralintide", "glow_klow_blend"]

    assert match_symptoms("I am so sick of burning money", raw_symptoms) == []
    assert [m[0] for m in match_symptoms("burning", llm_symptoms)] == ["injection_site_reaction"]
    assert match_symptoms("burning fat", llm_symptoms) == []


def test_products_only_the_llm_recognises_count_as_users_of_that_product(tmp_path: Path) -> None:
    from reddit_research.analyze import _compute_ror_signals
    from reddit_research.extract_llm import LLMExtractionPayload, LLMMention, apply_llm_extractions_to_tables
    from reddit_research.store import connect_db

    settings = _stack_test_settings(tmp_path)
    sub_dir = settings.raw_dir / "biohacking"
    sub_dir.mkdir(parents=True, exist_ok=True)
    post = {"id": "p1", "subreddit": "biohacking", "author_hash": "u1", "created_utc": 1760000000, "title": "Reta 2mg is fine but the glow gave me welts", "selftext": "", "score": 1, "num_comments": 0}
    (sub_dir / "posts.jsonl").write_text(json.dumps(post) + "\n", encoding="utf-8")
    load_jsonl_into_db("biohacking", settings)
    run_extraction("biohacking", settings)

    payload = LLMExtractionPayload(
        mentions=[
            LLMMention(product_raw="reta", experience_type="first_hand"),
            LLMMention(product_raw="glow", experience_type="first_hand", side_effects=["welts"]),
        ]
    )
    conn = connect_db(settings)
    conn.execute(
        "INSERT INTO llm_extractions VALUES (?, ?, ?, ?, ?)",
        ["p1", "biohacking", "qwen2.5:14b", payload.model_dump_json(), 1760000100],
    )
    conn.close()

    for _ in range(2):  # Applying twice must not duplicate anything
        apply_llm_extractions_to_tables("biohacking", settings, model_name="qwen2.5:14b")
        conn = connect_db(settings)
        try:
            rows = conn.execute(
                "SELECT compound, match_source, stack_size FROM product_mentions ORDER BY compound"
            ).fetchall()
            _, signals = _compute_ror_signals(conn, "biohacking", first_hand_only=False, min_signal_users=1)
        finally:
            conn.close()
        assert rows == [("glow_klow_blend", "llm", 2), ("retatrutide", "direct", 2)]
        assert [(s.compound, s.symptom, s.users_both) for s in signals] == [
            ("glow_klow_blend", "injection_site_reaction", 1)
        ]


def test_llm_request_sends_whole_long_message() -> None:
    from reddit_research.extract_llm import build_llm_request_body

    text = "I take creatine. " * 500 + "It gave me a headache."
    prompt = build_llm_request_body(text, "x" * 1000)["messages"][1]["content"]
    assert prompt.endswith(text)
    assert "x" * 450 in prompt and "x" * 451 not in prompt
