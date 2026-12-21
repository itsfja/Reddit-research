"""Tests for the hand-scored accuracy sample."""

from __future__ import annotations

import json
from pathlib import Path

from reddit_research.config import REPO_ROOT, Settings
from reddit_research.extract_llm import LLMExtractionPayload, LLMMention
from reddit_research.gold import draw_gold_sample, score_gold_answers, write_scoring_page
from reddit_research.store import connect_db


def test_gold_sample_is_stratified_repeatable_and_safe_to_embed(tmp_path: Path) -> None:
    settings = Settings(
        repo_root=REPO_ROOT,
        data_dir=tmp_path / "data",
        raw_dir=tmp_path / "data" / "raw",
        db_path=tmp_path / "data" / "db" / "gold.duckdb",
        config_dir=REPO_ROOT / "config",
        reports_dir=tmp_path / "reports",
    )
    nausea = LLMMention(product_raw="retatrutide", side_effects=["nausea"], dose_value=2.0, dose_unit="mg")
    dose_only = LLMMention(product_raw="creatine", dose_value=5.0, dose_unit="g")
    kinds = {
        "side_effect": ("Reta gave me nausea </script><b>", [nausea]),
        "possible_miss": ("Magnesium and a headache", []),
        "other": ("Creatine 5g", [dose_only]),
    }
    conn = connect_db(settings)
    for kind, (text, mentions) in kinds.items():
        for i in range(12):
            msg_id = f"{kind}_{i}"
            # The first two messages of each kind share one author
            author = f"u_{kind}_{max(i, 1)}"
            conn.execute("INSERT INTO posts VALUES (?, 'biohacking', ?, 1760000000, ?, '', 1, 0)", [msg_id, author, text])
            conn.execute(
                "INSERT INTO llm_extractions VALUES (?, 'biohacking', 'm', ?, 1760000000)",
                [msg_id, LLMExtractionPayload(mentions=mentions).model_dump_json()],
            )
    conn.close()

    sample = draw_gold_sample("biohacking", settings, model_name="m", size=16)
    assert sample == draw_gold_sample("biohacking", settings, model_name="m", size=16)
    assert sample["population"] == {"side_effect": 12, "possible_miss": 12, "other": 12}
    strata = [item["stratum"] for item in sample["items"]]
    assert {s: strata.count(s) for s in kinds} == {"side_effect": 8, "possible_miss": 4, "other": 4}

    # One message per user: 11 distinct authors are available in each stratum
    everyone = draw_gold_sample("biohacking", settings, model_name="m", size=100)
    assert len(everyone["items"]) == 33

    page = write_scoring_page(sample, settings.data_dir / "gold").read_text(encoding="utf-8")
    assert "nausea </script>" not in page
    embedded = page.split('type="application/json">', 1)[1].split("</script>", 1)[0]
    assert json.loads(embedded) == sample


def test_gold_score_leaves_out_unsure_and_unanswered() -> None:
    def item(stratum: str, missed: str | None, *answers: tuple[str, str | None]) -> dict:
        return {"id": "x", "stratum": stratum, "missed": missed, "claims": [{"kind": k, "answer": a} for k, a in answers]}

    text = score_gold_answers(
        {
            "subreddit": "biohacking",
            "model": "m",
            "items": [
                item("side_effect", "no", ("side_effect", "right"), ("side_effect", "wrong_product"), ("dose", "right")),
                item("side_effect", "yes", ("side_effect", "right"), ("side_effect", "right"), ("side_effect", "unsure")),
                item("possible_miss", None, ("side_effect", None)),
            ],
        }
    )
    assert "Side effects correct: 3/4 = 75%" in text
    assert "Errors: wrong_product 1" in text
    assert "Left out: 1 unsure, 1 unanswered" in text
    assert "Doses correct: 1/1 = 100%" in text
    assert "Model reported a side effect: 1/2 = 50%" in text
    assert "Text names a symptom, model reported no side effect: nothing scored" in text
