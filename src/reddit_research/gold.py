"""Gold-set accuracy check: draw a sample of LLM extractions, score it by hand, report accuracy.

The scoring page contains raw post text, so it is written under `data/gold/` (gitignored).
It runs offline in a browser and keeps answers there until they are exported.
"""

from __future__ import annotations

import json
import math
import random
from collections import Counter
from pathlib import Path
from typing import Any

from .config import Settings
from .extract_llm import LLMExtractionPayload, resolve_model_name
from .extract_rules import load_symptom_patterns, match_symptoms
from .store import connect_db

STRATA: dict[str, str] = {
    "side_effect": "Model reported a side effect",
    "possible_miss": "Text names a symptom, model reported no side effect",
    "other": "Everything else",
}
# Half the sample goes on side-effect claims, the hardest and most important task
STRATUM_SHARE = {"side_effect": 0.5, "possible_miss": 0.25, "other": 0.25}


def _claims(payload: LLMExtractionPayload) -> list[dict[str, str]]:
    claims: list[dict[str, str]] = []
    for m in payload.mentions:
        for effect in m.side_effects:
            claims.append({"kind": "side_effect", "text": f"{m.product_raw} caused: {effect}", "quote": m.evidence_quote})
        if m.dose_value is not None and m.dose_unit:
            claims.append(
                {"kind": "dose", "text": f"{m.product_raw} dose taken: {m.dose_value:g} {m.dose_unit}", "quote": m.evidence_quote}
            )
    return claims


def draw_gold_sample(
    subreddit: str, settings: Settings, *, model_name: str, size: int = 200, seed: int = 1
) -> dict[str, Any]:
    """Draw a reproducible stratified sample with at most one message per user."""
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    resolved = resolve_model_name(model_name)
    patterns = load_symptom_patterns(settings.config_dir / "symptoms.yaml")
    conn = connect_db(settings)
    try:
        rows = conn.execute(
            """
            SELECT m.message_id, m.author_hash, m.text, m.context_text, le.extracted_json
            FROM llm_extractions le
            JOIN messages_with_context m ON m.message_id = le.message_id AND m.subreddit = le.subreddit
            WHERE le.subreddit = ? AND le.model_name = ?
            ORDER BY m.message_id
            """,
            [sub_clean, resolved],
        ).fetchall()
    finally:
        conn.close()

    by_stratum: dict[str, list[tuple[str, dict[str, Any]]]] = {s: [] for s in STRATA}
    for msg_id, author, text, context, raw_json in rows:
        claims = _claims(LLMExtractionPayload.model_validate_json(raw_json))
        if any(c["kind"] == "side_effect" for c in claims):
            stratum = "side_effect"
        elif any(pol == "side_effect" and not neg for _, pol, neg, _ in match_symptoms(text, patterns)):
            stratum = "possible_miss"
        else:
            stratum = "other"
        item = {"id": msg_id, "stratum": stratum, "text": text, "context": context or "", "claims": claims}
        by_stratum[stratum].append((author, item))

    rng = random.Random(seed)
    items: list[dict[str, Any]] = []
    seen_authors: set[str] = set()
    for stratum, pool in by_stratum.items():
        rng.shuffle(pool)
        taken = 0
        for author, item in pool:
            if taken >= round(size * STRATUM_SHARE[stratum]):
                break
            if author != "DELETED" and author in seen_authors:
                continue
            seen_authors.add(author)
            items.append(item)
            taken += 1
    rng.shuffle(items)
    return {
        "subreddit": sub_clean,
        "model": resolved,
        "seed": seed,
        "population": {s: len(pool) for s, pool in by_stratum.items()},
        "items": items,
    }


def write_scoring_page(sample: dict[str, Any], out_dir: Path) -> Path:
    """Write the offline scoring page and return its path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"score_{sample['subreddit']}.html"
    # Escape "<" so post text can never close the script tag
    data = json.dumps(sample, ensure_ascii=False).replace("<", "\\u003c")
    out.write_text(_PAGE.replace("__DATA__", data), encoding="utf-8")
    return out


def _wilson(k: int, n: int) -> tuple[float, float]:
    """95% Wilson interval, which stays sensible for small n and rates near 0 or 1."""
    z = 1.96
    p = k / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, mid - half), min(1.0, mid + half)


def _rate(label: str, k: int, n: int) -> str:
    if n == 0:
        return f"{label}: nothing scored"
    lo, hi = _wilson(k, n)
    return f"{label}: {k}/{n} = {100 * k / n:.0f}% (likely {100 * lo:.0f}-{100 * hi:.0f}%)"


def score_gold_answers(answers: dict[str, Any]) -> str:
    """Summarise exported answers. "Unsure" and unanswered questions are left out of every rate."""
    claims: dict[str, Counter[str]] = {"side_effect": Counter(), "dose": Counter()}
    missed: dict[str, Counter[str]] = {s: Counter() for s in STRATA}
    for item in answers["items"]:
        for claim in item["claims"]:
            claims[claim["kind"]][claim.get("answer") or "unanswered"] += 1
        missed[item["stratum"]][item.get("missed") or "unanswered"] += 1

    lines = [f"Accuracy of {answers['model']} on r/{answers['subreddit']}"]
    for kind, label in (("side_effect", "Side effects correct"), ("dose", "Doses correct")):
        c = claims[kind]
        wrong = {k: v for k, v in c.items() if k not in {"right", "unsure", "unanswered"}}
        lines.append(_rate(label, c["right"], c["right"] + sum(wrong.values())))
        if wrong:
            lines.append("  Errors: " + ", ".join(f"{k} {v}" for k, v in sorted(wrong.items())))
        if c["unsure"] or c["unanswered"]:
            lines.append(f"  Left out: {c['unsure']} unsure, {c['unanswered']} unanswered")
    lines.append("Messages where the model missed a side effect:")
    for stratum, label in STRATA.items():
        c = missed[stratum]
        lines.append("  " + _rate(label, c["yes"], c["yes"] + c["no"]))
    return "\n".join(lines)


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Score the model</title><style>
:root{color-scheme:light dark;--line:#8886;--on:#2563eb}
body{font:16px/1.5 system-ui,sans-serif;max-width:820px;margin:0 auto;padding:16px}
header{position:sticky;top:0;background:Canvas;padding:8px 0;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#progress{flex:1;min-width:180px}
.text{white-space:pre-wrap;overflow-wrap:anywhere;border:1px solid var(--line);border-radius:8px;padding:12px;margin:8px 0}
.context{opacity:.75;font-size:14px;max-height:9em;overflow:auto}
.q{border-top:1px solid var(--line);padding:12px 0}.q p{margin:0 0 6px}.quote{font-size:14px;opacity:.75}
button{font:inherit;padding:6px 12px;margin:2px;border:1px solid var(--line);border-radius:6px;background:transparent;color:inherit;cursor:pointer}
button[aria-pressed=true]{background:var(--on);border-color:var(--on);color:#fff}
button:focus-visible{outline:3px solid var(--on);outline-offset:2px}
</style></head><body>
<header><span id="progress" role="status"></span><button id="prev">Back</button><button id="next">Next</button>
<button id="todo">Next unfinished</button><button id="export">Export answers</button></header>
<details><summary>How to score</summary><ul>
<li><b>Right</b>: the post says this person, or someone they describe, got this from this product.</li>
<li><b>Wrong product</b>: a real side effect, but the post blames something else.</li>
<li><b>Not a side effect</b>: it is why they took it, a question, a worry, a general fact, or they said it did not happen.</li>
<li>For doses, <b>Wrong</b> includes vial sizes, planned doses and other people's advice.</li>
<li>Judge only what the post says, not whether it is medically true. Use <b>Unsure</b> freely.</li>
</ul></details>
<main id="card"></main>
<script id="data" type="application/json">__DATA__</script><script>
const S=JSON.parse(document.getElementById('data').textContent),$=i=>document.getElementById(i);
const KEY=['gold',S.subreddit,S.model,S.seed,S.items.length].join('|');
let A=JSON.parse(localStorage.getItem(KEY)||'{}'),at=0;
const OPT={side_effect:[['right','Right'],['wrong_product','Wrong product'],['not_side_effect','Not a side effect'],['unsure','Unsure']],
dose:[['right','Right'],['wrong','Wrong'],['unsure','Unsure']],missed:[['no','No'],['yes','Yes'],['unsure','Unsure']]};
const ans=i=>A[S.items[i].id]||{};
const done=i=>!!ans(i).missed&&S.items[i].claims.every((c,k)=>ans(i)[k]);
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
function question(title,quote,key,opts){const q=el('div','q');q.append(el('p','',title));if(quote)q.append(el('p','quote','Model quoted: "'+quote+'"'));
 for(const [v,l] of opts){const b=el('button','',l);b.setAttribute('aria-pressed',ans(at)[key]===v);
  b.onclick=()=>{const id=S.items[at].id;A[id]={...A[id],[key]:v};localStorage.setItem(KEY,JSON.stringify(A));
   for(const o of q.querySelectorAll('button'))o.setAttribute('aria-pressed',o===b);progress()};q.append(b)}return q}
function progress(){$('progress').textContent='Message '+(at+1)+' of '+S.items.length+' \\u00b7 '+S.items.filter((_,i)=>done(i)).length+' finished'}
function show(){const m=S.items[at],c=$('card');c.replaceChildren();
 if(m.context){c.append(el('p','quote','Replying to:'),el('div','text context',m.context))}
 c.append(el('div','text',m.text));
 m.claims.forEach((k,i)=>c.append(question(k.text,k.quote,i,OPT[k.kind])));
 c.append(question('Did the model miss a side effect the post describes?','','missed',OPT.missed));progress();scrollTo(0,0)}
const go=i=>{at=Math.max(0,Math.min(S.items.length-1,i));show()};
$('prev').onclick=()=>go(at-1);$('next').onclick=()=>go(at+1);
$('todo').onclick=()=>{for(let k=1;k<=S.items.length;k++){const i=(at+k)%S.items.length;if(!done(i))return go(i)}$('progress').textContent='All finished. Export your answers.'};
$('export').onclick=()=>{const out={subreddit:S.subreddit,model:S.model,seed:S.seed,population:S.population,items:S.items.map((m,i)=>({id:m.id,stratum:m.stratum,
 claims:m.claims.map((c,k)=>({kind:c.kind,answer:ans(i)[k]||null})),missed:ans(i).missed||null}))};
 const a=el('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(out)],{type:'application/json'}));a.download='gold_answers_'+S.subreddit+'.json';a.click()};
const first=S.items.findIndex((_,i)=>!done(i));go(first<0?0:first);
</script></body></html>
"""
